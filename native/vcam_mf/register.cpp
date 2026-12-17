// realx_vcam_register.exe: switches the realX camera on for the current user while this program runs.
// The camera is created with session lifetime: closing this program (Enter, or Ctrl+C) removes it.
// It takes no argument and reads nothing: the camera name and the source CLSID are constants.
// Run it as the owner, after the DLL was registered once with regsvr32 (administrator rights).
#include <windows.h>
#include <mfapi.h>
#include <mfidl.h>
#include <mfvirtualcamera.h>
#include <cstdio>

static const wchar_t kClsid[] = L"{7B3A1F52-5C0E-4D8A-9B61-2E4F8A6C1D30}";
static const wchar_t kName[] = L"realX";

int wmain() {
    if (FAILED(CoInitializeEx(nullptr, COINIT_MULTITHREADED)) || FAILED(MFStartup(MF_VERSION))) {
        std::fputs("Media Foundation could not start.\n", stderr);
        return 1;
    }
    IMFVirtualCamera* cam = nullptr;
    HRESULT hr = MFCreateVirtualCamera(MFVirtualCameraType_SoftwareCameraSource, MFVirtualCameraLifetime_Session,
                                       MFVirtualCameraAccess_CurrentUser, kName, kClsid, nullptr, 0, &cam);
    if (FAILED(hr)) {
        std::fprintf(stderr, "MFCreateVirtualCamera failed: 0x%08lx (is the DLL registered? is this Windows 11?)\n", hr);
        MFShutdown();
        return 2;
    }
    hr = cam->Start(nullptr);
    if (FAILED(hr)) {
        std::fprintf(stderr, "Start failed: 0x%08lx\n", hr);
        cam->Release();
        MFShutdown();
        return 3;
    }
    std::puts("The realX camera is on. Press Enter to switch it off.");
    std::getchar();
    cam->Shutdown();
    cam->Remove();
    cam->Release();
    MFShutdown();
    return 0;
}
