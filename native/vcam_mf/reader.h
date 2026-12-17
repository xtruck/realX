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
    return std::memcmp(h.magic, "RXMF", 4) == 0 && h.version == 1 && h.format == 1 && h.width >= 16 &&
           h.height >= 16 && h.width <= maxW && h.height <= maxH && (h.width % 2) == 0 && (h.height % 2) == 0 &&
           h.payload == h.width * h.height * 3 / 2;
}

class PipeReader {
public:
    ~PipeReader() { Close(); }

    // Returns true and fills `nv12` when a whole, valid picture was read. Any malformed message closes the pipe so
    // the next call reconnects: a damaged stream is never shown.
    bool ReadFrame(Header& out, std::vector<uint8_t>& nv12) {
        if (h_ == INVALID_HANDLE_VALUE && !Connect()) return false;
        if (!ReadExact(&out, sizeof(out)) || !HeaderOk(out)) { Close(); return false; }
        nv12.resize(out.payload);
        if (!ReadExact(nv12.data(), out.payload)) { Close(); return false; }
        return true;
    }

    void Close() {
        if (h_ != INVALID_HANDLE_VALUE) { CloseHandle(h_); h_ = INVALID_HANDLE_VALUE; }
    }

private:
    bool Connect() {
        h_ = CreateFileW(kPipeName, GENERIC_READ, 0, nullptr, OPEN_EXISTING, SECURITY_SQOS_PRESENT | SECURITY_ANONYMOUS, nullptr);
        return h_ != INVALID_HANDLE_VALUE;
    }
    bool ReadExact(void* dst, uint32_t n) {
        auto* p = static_cast<uint8_t*>(dst);
        while (n) {
            DWORD got = 0;
            if (!ReadFile(h_, p, n, &got, nullptr) || got == 0) return false;
            p += got; n -= got;
        }
        return true;
    }
    HANDLE h_ = INVALID_HANDLE_VALUE;
};

}  // namespace realx
