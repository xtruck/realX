// Reader for the realX mfcam pipe (see src/realx/mfcam.py for the wire format). Header-only, no Media Foundation here,
// so it can be unit-tested on its own. The media source calls ReadFrame() once per sample.
#pragma once
#include <windows.h>
#include <cstdint>
#include <cstring>
#include <vector>

namespace realx {

constexpr wchar_t kPipeName[] = L"\\\\.\\pipe\\realx-mfcam-v1";  // fixed: never taken from any input

#pragma pack(push, 1)
struct Header {            // 32 bytes, little endian
    char     magic[4];     // "RXMF"
    uint32_t version;      // 1
    uint32_t width;
    uint32_t height;
    uint32_t format;       // 1 = NV12
    uint64_t sequence;
    uint32_t payload;      // width * height * 3 / 2
};
#pragma pack(pop)
static_assert(sizeof(Header) == 32, "wire header must be 32 bytes");

inline bool HeaderOk(const Header& h, uint32_t maxW = 3840, uint32_t maxH = 2160) {
    if (std::memcmp(h.magic, "RXMF", 4) != 0 || h.version != 1 || h.format != 1) return false;
    if (h.width < 16 || h.height < 16 || h.width > maxW || h.height > maxH) return false;
    if ((h.width % 2) != 0 || (h.height % 2) != 0) return false;
    const uint64_t expected = static_cast<uint64_t>(h.width) * static_cast<uint64_t>(h.height) * 3ULL / 2ULL;
    return static_cast<uint64_t>(h.payload) == expected;
}

class PipeReader {
public:
    ~PipeReader() { Close(); }

    // Returns true and fills `nv12` when a whole, valid picture was read. Any malformed message closes the pipe so
    // the next call reconnects: a damaged stream is never shown.
    bool ReadFrame(Header& out, std::vector<uint8_t>& nv12, HANDLE stopEvent = nullptr,
                   uint32_t exactW = 0, uint32_t exactH = 0) {
        if (h_ == INVALID_HANDLE_VALUE && !Connect()) return false;
        if (!ReadExact(&out, sizeof(out), stopEvent) || !HeaderOk(out)) { Close(); return false; }
        if ((exactW && out.width != exactW) || (exactH && out.height != exactH)) { Close(); return false; }
        nv12.resize(out.payload);
        if (!ReadExact(nv12.data(), out.payload, stopEvent)) { Close(); return false; }
        return true;
    }

    void Close() {
        if (h_ != INVALID_HANDLE_VALUE) { CloseHandle(h_); h_ = INVALID_HANDLE_VALUE; }
    }

private:
    bool Connect() {
        h_ = CreateFileW(
            kPipeName,
            GENERIC_READ,
            0,
            nullptr,
            OPEN_EXISTING,
            SECURITY_SQOS_PRESENT | SECURITY_ANONYMOUS | FILE_FLAG_OVERLAPPED,
            nullptr);
        return h_ != INVALID_HANDLE_VALUE;
    }

    bool ReadExact(void* dst, uint32_t n, HANDLE stopEvent) {
        auto* p = static_cast<uint8_t*>(dst);
        HANDLE ev = CreateEventW(nullptr, TRUE, FALSE, nullptr);
        if (!ev) return false;
        bool ok = true;
        while (n) {
            ResetEvent(ev);
            OVERLAPPED ov{};
            ov.hEvent = ev;
            DWORD got = 0;
            BOOL res = ReadFile(h_, p, n, &got, &ov);
            if (!res) {
                DWORD err = GetLastError();
                if (err != ERROR_IO_PENDING) { ok = false; break; }
                HANDLE waits[2] = {ev, stopEvent};
                DWORD count = stopEvent ? 2 : 1;
                DWORD w = WaitForMultipleObjects(count, waits, FALSE, INFINITE);
                if (w != WAIT_OBJECT_0) {
                    CancelIoEx(h_, &ov);
                    DWORD dummy = 0;
                    GetOverlappedResult(h_, &ov, &dummy, TRUE);
                    ok = false;
                    break;
                }
                if (!GetOverlappedResult(h_, &ov, &got, FALSE)) { ok = false; break; }
            }
            if (got == 0) { ok = false; break; }
            p += got;
            n -= got;
        }
        CloseHandle(ev);
        return ok;
    }

    HANDLE h_ = INVALID_HANDLE_VALUE;
};

}  // namespace realx
