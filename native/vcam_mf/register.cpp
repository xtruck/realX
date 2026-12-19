// realx_vcam_register.exe: manages and probes the realX Media Foundation virtual camera.
//
// Modes:
//   (no args) : interactive toggle for manual runs ("Press Enter to switch it off.").
//   probe     : checks CLSID registry entry, DLL presence on disk, and MFCreateVirtualCamera; prints JSON and exits 0/1.
//   install   : registers sibling realx_vcam_mf.dll via DllRegisterServer (requires Administrator rights).
//   remove    : unregisters sibling realx_vcam_mf.dll via DllUnregisterServer (requires Administrator rights).
//   run       : headless daemon for realX Python backend; prints JSON ready/error on stdout and exits cleanly on stdin EOF.
#include <windows.h>
#include <mfapi.h>
#include <mfidl.h>
#include <mfvirtualcamera.h>
#include <cstdio>
#include <cwchar>

static const wchar_t kClsid[] = L"{7B3A1F52-5C0E-4D8A-9B61-2E4F8A6C1D30}";
static const wchar_t kName[] = L"realX";
static const wchar_t kRegSubkey[] = L"SOFTWARE\\Classes\\CLSID\\{7B3A1F52-5C0E-4D8A-9B61-2E4F8A6C1D30}\\InprocServer32";

static int RunProbe() {
    wchar_t dllPath[MAX_PATH] = {};
    DWORD bytes = sizeof(dllPath);
    LONG regStatus = RegGetValueW(
        HKEY_LOCAL_MACHINE, kRegSubkey, nullptr, RRF_RT_REG_SZ, nullptr, dllPath, &bytes);
    bool clsidRegistered = (regStatus == ERROR_SUCCESS && dllPath[0] != L'\0');
    bool dllExists = false;
    if (clsidRegistered) {
        DWORD attrs = GetFileAttributesW(dllPath);
        dllExists = (attrs != INVALID_FILE_ATTRIBUTES && (attrs & FILE_ATTRIBUTE_DIRECTORY) == 0);
    }

    bool mfOk = false;
    HRESULT hr = CoInitializeEx(nullptr, COINIT_MULTITHREADED);
    bool comInit = SUCCEEDED(hr);
    if (comInit) {
        hr = MFStartup(MF_VERSION);
        if (SUCCEEDED(hr)) {
            IMFVirtualCamera* cam = nullptr;
            hr = MFCreateVirtualCamera(
                MFVirtualCameraType_SoftwareCameraSource,
                MFVirtualCameraLifetime_Session,
                MFVirtualCameraAccess_CurrentUser,
                kName,
                kClsid,
                nullptr,
                0,
                &cam);
            if (SUCCEEDED(hr) && cam) {
                mfOk = true;
                cam->Remove();
                cam->Release();
            }
            MFShutdown();
        }
        CoUninitialize();
    }

    bool ok = clsidRegistered && dllExists && mfOk;
    std::printf(
        "{\"event\":\"probe\",\"ok\":%s,\"clsid_registered\":%s,\"dll_exists\":%s,\"mf_ok\":%s,\"hresult\":\"0x%08lx\"}\n",
        ok ? "true" : "false",
        clsidRegistered ? "true" : "false",
        dllExists ? "true" : "false",
        mfOk ? "true" : "false",
        static_cast<unsigned long>(hr));
    std::fflush(stdout);
    return ok ? 0 : 1;
}

static bool GetSiblingDllPath(wchar_t out[MAX_PATH]) {
    DWORD len = GetModuleFileNameW(nullptr, out, MAX_PATH);
    if (len == 0 || len >= MAX_PATH) return false;
    wchar_t* slash = std::wcsrchr(out, L'\\');
    if (!slash) return false;
    const wchar_t* dll = L"realx_vcam_mf.dll";
    size_t prefixLen = static_cast<size_t>(slash - out + 1);
    if (prefixLen + std::wcslen(dll) + 1 > MAX_PATH) return false;
    std::wcscpy(slash + 1, dll);
    return true;
}

static int RunComRegistration(bool doInstall) {
    const char* ev = doInstall ? "install" : "remove";
    wchar_t dllPath[MAX_PATH] = {};
    if (!GetSiblingDllPath(dllPath)) {
        std::printf("{\"event\":\"%s\",\"ok\":false,\"needs_admin\":false,\"hresult\":\"0x%08lx\"}\n",
                    ev, static_cast<unsigned long>(E_FAIL));
        std::fflush(stdout);
        return 1;
    }
    HMODULE mod = LoadLibraryExW(dllPath, nullptr, LOAD_LIBRARY_SEARCH_DLL_LOAD_DIR | LOAD_LIBRARY_SEARCH_SYSTEM32);
    if (!mod) {
        HRESULT hr = HRESULT_FROM_WIN32(GetLastError());
        std::printf("{\"event\":\"%s\",\"ok\":false,\"needs_admin\":false,\"hresult\":\"0x%08lx\"}\n",
                    ev, static_cast<unsigned long>(hr));
        std::fflush(stdout);
        return 1;
    }
    using RegFn = HRESULT(STDAPICALLTYPE*)();
    auto fn = reinterpret_cast<RegFn>(GetProcAddress(mod, doInstall ? "DllRegisterServer" : "DllUnregisterServer"));
    HRESULT hr = fn ? fn() : HRESULT_FROM_WIN32(GetLastError());
    FreeLibrary(mod);
    bool ok = SUCCEEDED(hr);
    bool needsAdmin = (hr == HRESULT_FROM_WIN32(ERROR_ACCESS_DENIED));
    std::printf("{\"event\":\"%s\",\"ok\":%s,\"needs_admin\":%s,\"hresult\":\"0x%08lx\"}\n",
                ev, ok ? "true" : "false", needsAdmin ? "true" : "false", static_cast<unsigned long>(hr));
    std::fflush(stdout);
    return ok ? 0 : 1;
}

static int RunHeadless() {
    HRESULT hr = CoInitializeEx(nullptr, COINIT_MULTITHREADED);
    if (FAILED(hr)) {
        std::printf("{\"event\":\"error\",\"detail\":\"com-init\",\"hresult\":\"0x%08lx\"}\n",
                    static_cast<unsigned long>(hr));
        std::fflush(stdout);
        return 1;
    }
    hr = MFStartup(MF_VERSION);
    if (FAILED(hr)) {
        std::printf("{\"event\":\"error\",\"detail\":\"mf-startup\",\"hresult\":\"0x%08lx\"}\n",
                    static_cast<unsigned long>(hr));
        std::fflush(stdout);
        CoUninitialize();
        return 1;
    }

    IMFVirtualCamera* cam = nullptr;
    hr = MFCreateVirtualCamera(
        MFVirtualCameraType_SoftwareCameraSource,
        MFVirtualCameraLifetime_Session,
        MFVirtualCameraAccess_CurrentUser,
        kName,
        kClsid,
        nullptr,
        0,
        &cam);
    if (FAILED(hr) || !cam) {
        std::printf("{\"event\":\"error\",\"detail\":\"camera-create\",\"hresult\":\"0x%08lx\"}\n",
                    static_cast<unsigned long>(hr));
        std::fflush(stdout);
        MFShutdown();
        CoUninitialize();
        return 2;
    }

    hr = cam->Start(nullptr);
    if (FAILED(hr)) {
        std::printf("{\"event\":\"error\",\"detail\":\"camera-start\",\"hresult\":\"0x%08lx\"}\n",
                    static_cast<unsigned long>(hr));
        std::fflush(stdout);
        cam->Remove();
        cam->Release();
        MFShutdown();
        CoUninitialize();
        return 3;
    }

    std::printf("{\"event\":\"ready\",\"backend\":\"media-foundation\",\"name\":\"realX\",\"width\":1280,\"height\":720}\n");
    std::fflush(stdout);

    char buf[64];
    while (std::fread(buf, 1, sizeof(buf), stdin) > 0) {
        // Parent keeps stdin open while the virtual camera should stay live.
    }

    cam->Shutdown();
    cam->Remove();
    cam->Release();
    MFShutdown();
    CoUninitialize();
    return 0;
}

int wmain(int argc, wchar_t** argv) {
    SetDefaultDllDirectories(LOAD_LIBRARY_SEARCH_SYSTEM32);
    if (argc >= 2) {
        if (std::wcscmp(argv[1], L"probe") == 0) {
            return RunProbe();
        }
        if (std::wcscmp(argv[1], L"install") == 0) {
            return RunComRegistration(true);
        }
        if (std::wcscmp(argv[1], L"remove") == 0) {
            return RunComRegistration(false);
        }
        if (std::wcscmp(argv[1], L"run") == 0) {
            return RunHeadless();
        }
        std::fputs("Usage: realx_vcam_register [probe|install|remove|run]\n", stderr);
        return 64;
    }

    if (FAILED(CoInitializeEx(nullptr, COINIT_MULTITHREADED))) {
        std::fputs("COM could not start.\n", stderr);
        return 1;
    }
    if (FAILED(MFStartup(MF_VERSION))) {
        std::fputs("Media Foundation could not start.\n", stderr);
        CoUninitialize();
        return 1;
    }
    IMFVirtualCamera* cam = nullptr;
    HRESULT hr = MFCreateVirtualCamera(MFVirtualCameraType_SoftwareCameraSource, MFVirtualCameraLifetime_Session,
                                       MFVirtualCameraAccess_CurrentUser, kName, kClsid, nullptr, 0, &cam);
    if (FAILED(hr)) {
        std::fprintf(stderr, "MFCreateVirtualCamera failed: 0x%08lx (is the DLL registered? is this Windows 11?)\n", hr);
        MFShutdown();
        CoUninitialize();
        return 2;
    }
    hr = cam->Start(nullptr);
    if (FAILED(hr)) {
        std::fprintf(stderr, "Start failed: 0x%08lx\n", hr);
        cam->Remove();
        cam->Release();
        MFShutdown();
        CoUninitialize();
        return 3;
    }
    std::puts("The realX camera is on. Press Enter to switch it off.");
    std::getchar();
    cam->Shutdown();
    cam->Remove();
    cam->Release();
    MFShutdown();
    CoUninitialize();
    return 0;
}
