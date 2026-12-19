// realX Media Foundation virtual camera source (runs inside the Windows Frame Server).
//
// Structure follows Microsoft's public VCamSample (software camera source = IMFActivate + IMFMediaSourceEx +
// IMFMediaStream2). The test-pattern generator of the sample is replaced by pictures read from the realX pipe.
//
// Rules (docs/MF-VCAM.md):
//   * pictures come ONLY from the fixed pipe in reader.h; no path, DLL name or URL is ever read from any input;
//   * pictures are copied untouched: the realX label bar and watermark were drawn by Python before the pipe;
//   * with no valid picture for one second the stream shows a plain grey frame, never an old face.
#include <windows.h>
#include <initguid.h>
#include <ks.h>
#include <ksmedia.h>
#include <ksproxy.h>
#include <mfapi.h>
#include <mfidl.h>
#include <mferror.h>
#include <atomic>
#include <chrono>
#include <condition_variable>
#include <deque>
#include <mutex>
#include <thread>
#include <vector>
#include "reader.h"

// {7B3A1F52-5C0E-4D8A-9B61-2E4F8A6C1D30}
DEFINE_GUID(CLSID_RealxVCam, 0x7b3a1f52, 0x5c0e, 0x4d8a, 0x9b, 0x61, 0x2e, 0x4f, 0x8a, 0x6c, 0x1d, 0x30);

namespace {

constexpr UINT32 kWidth = 1280, kHeight = 720, kFpsNum = 30, kFpsDen = 1;
constexpr size_t kFrameBytes = size_t(kWidth) * kHeight * 3 / 2;
constexpr ULONGLONG kStaleMs = 1000;
std::atomic<long> g_objects{0}, g_locks{0};
HMODULE g_module = nullptr;

// ---- latest picture, filled by the pipe thread, read by the stream thread -------------------------------------------
class FrameStore {
public:
    FrameStore() : data_(kFrameBytes, 0), grey_(kFrameBytes, 0) {
        Grey(data_);
        Grey(grey_);
        stopEvent_ = CreateEventW(nullptr, TRUE, FALSE, nullptr);
    }
    ~FrameStore() {
        Stop();
        if (stopEvent_) { CloseHandle(stopEvent_); stopEvent_ = nullptr; }
    }
    void Start() {
        stop_ = false;
        if (stopEvent_) ResetEvent(stopEvent_);
        th_ = std::thread([this] { Run(); });
    }
    void Stop() {
        stop_ = true;
        if (stopEvent_) SetEvent(stopEvent_);
        if (th_.joinable()) {
            th_.join();
        }
    }
    void Copy(uint8_t* dst) {
        std::lock_guard<std::mutex> lk(m_);
        const ULONGLONG now = GetTickCount64();
        const std::vector<uint8_t>& src = (now - last_ > kStaleMs) ? grey_ : data_;
        std::memcpy(dst, src.data(), kFrameBytes);
    }

private:
    static void Grey(std::vector<uint8_t>& v, bool resize = false) {
        if (resize || v.size() != kFrameBytes) v.assign(kFrameBytes, 0);
        std::memset(v.data(), 0x50, size_t(kWidth) * kHeight);            // dark grey luma
        std::memset(v.data() + size_t(kWidth) * kHeight, 0x80, size_t(kWidth) * kHeight / 2);  // neutral chroma
    }
    void Run() {
        realx::PipeReader reader;
        realx::Header h{};
        std::vector<uint8_t> nv12;
        while (!stop_) {
            if (reader.ReadFrame(h, nv12, stopEvent_, kWidth, kHeight)) {
                if (h.width == kWidth && h.height == kHeight && nv12.size() == kFrameBytes) {
                    std::lock_guard<std::mutex> lk(m_);
                    data_.swap(nv12);
                    last_ = GetTickCount64();
                }
            } else {
                if (stopEvent_) {
                    if (WaitForSingleObject(stopEvent_, 100) == WAIT_OBJECT_0) break;
                } else {
                    Sleep(100);
                }
            }
        }
    }
    std::mutex m_;
    std::vector<uint8_t> data_, grey_;
    ULONGLONG last_ = 0;
    std::atomic<bool> stop_{false};
    HANDLE stopEvent_ = nullptr;
    std::thread th_;
};

// ---- the stream -----------------------------------------------------------------------------------------------------
class Source;

class Stream : public IMFMediaStream2 {
public:
    Stream(IMFMediaSource* src, IMFStreamDescriptor* sd, FrameStore* store) : src_(src), sd_(sd), store_(store) {
        if (sd_) sd_->AddRef();
        ++g_objects;
    }
    ~Stream() {
        Shutdown();
        if (sd_) { sd_->Release(); sd_ = nullptr; }
        --g_objects;
    }
    HRESULT Init() { return MFCreateEventQueue(&q_); }

    // IUnknown
    STDMETHODIMP QueryInterface(REFIID r, void** p) override {
        if (!p) return E_POINTER;
        if (r == IID_IUnknown || r == IID_IMFMediaEventGenerator || r == IID_IMFMediaStream || r == IID_IMFMediaStream2)
            *p = static_cast<IMFMediaStream2*>(this);
        else { *p = nullptr; return E_NOINTERFACE; }
        AddRef();
        return S_OK;
    }
    STDMETHODIMP_(ULONG) AddRef() override { return ++ref_; }
    STDMETHODIMP_(ULONG) Release() override { ULONG n = --ref_; if (!n) delete this; return n; }

    // IMFMediaEventGenerator
    STDMETHODIMP GetEvent(DWORD f, IMFMediaEvent** e) override {
        IMFMediaEventQueue* q = SnapshotQueue();
        if (!q) return MF_E_SHUTDOWN;
        HRESULT hr = q->GetEvent(f, e);
        q->Release();
        return hr;
    }
    STDMETHODIMP BeginGetEvent(IMFAsyncCallback* c, IUnknown* s) override {
        IMFMediaEventQueue* q = SnapshotQueue();
        if (!q) return MF_E_SHUTDOWN;
        HRESULT hr = q->BeginGetEvent(c, s);
        q->Release();
        return hr;
    }
    STDMETHODIMP EndGetEvent(IMFAsyncResult* r, IMFMediaEvent** e) override {
        IMFMediaEventQueue* q = SnapshotQueue();
        if (!q) return MF_E_SHUTDOWN;
        HRESULT hr = q->EndGetEvent(r, e);
        q->Release();
        return hr;
    }
    STDMETHODIMP QueueEvent(MediaEventType t, REFGUID g, HRESULT hr, const PROPVARIANT* v) override {
        IMFMediaEventQueue* q = SnapshotQueue();
        if (!q) return MF_E_SHUTDOWN;
        HRESULT out = q->QueueEventParamVar(t, g, hr, v);
        q->Release();
        return out;
    }

    // IMFMediaStream
    STDMETHODIMP GetMediaSource(IMFMediaSource** s) override {
        if (!s) return E_POINTER;
        std::lock_guard<std::mutex> lk(m_);
        if (shut_ || !src_) return MF_E_SHUTDOWN;
        *s = src_;
        src_->AddRef();
        return S_OK;
    }
    STDMETHODIMP GetStreamDescriptor(IMFStreamDescriptor** d) override {
        if (!d) return E_POINTER;
        std::lock_guard<std::mutex> lk(m_);
        if (shut_ || !sd_) return MF_E_SHUTDOWN;
        *d = sd_;
        sd_->AddRef();
        return S_OK;
    }
    STDMETHODIMP RequestSample(IUnknown* token) override {
        std::lock_guard<std::mutex> lk(m_);
        if (shut_) return MF_E_SHUTDOWN;
        if (!running_) return MF_E_MEDIA_SOURCE_WRONGSTATE;
        if (token) token->AddRef();
        pending_.push_back(token);
        cv_.notify_one();
        return S_OK;
    }

    // IMFMediaStream2
    STDMETHODIMP SetStreamState(MF_STREAM_STATE s) override {
        std::lock_guard<std::mutex> lk(m_);
        state_ = s;
        return S_OK;
    }
    STDMETHODIMP GetStreamState(MF_STREAM_STATE* s) override {
        if (!s) return E_POINTER;
        std::lock_guard<std::mutex> lk(m_);
        *s = state_;
        return S_OK;
    }

    void Start() {
        {
            std::lock_guard<std::mutex> lk(m_);
            if (shut_ || running_) return;
            running_ = true;
            stop_ = false;
        }
        worker_ = std::thread([this] { Deliver(); });
        if (IMFMediaEventQueue* q = SnapshotQueue()) {
            PROPVARIANT v;
            PropVariantInit(&v);
            q->QueueEventParamVar(MEStreamStarted, GUID_NULL, S_OK, &v);
            q->Release();
        }
    }
    void Stop() {
        {
            std::lock_guard<std::mutex> lk(m_);
            if (!running_) return;
            running_ = false;
            stop_ = true;
            cv_.notify_all();
        }
        if (worker_.joinable()) worker_.join();
        {
            std::lock_guard<std::mutex> lk(m_);
            for (IUnknown* t : pending_) if (t) t->Release();
            pending_.clear();
        }
        if (IMFMediaEventQueue* q = SnapshotQueue()) {
            PROPVARIANT v;
            PropVariantInit(&v);
            q->QueueEventParamVar(MEStreamStopped, GUID_NULL, S_OK, &v);
            q->Release();
        }
    }
    void Shutdown() {
        Stop();
        IMFMediaEventQueue* q = nullptr;
        {
            std::lock_guard<std::mutex> lk(m_);
            shut_ = true;
            src_ = nullptr;
            q = q_;
            q_ = nullptr;
        }
        if (q) {
            q->Shutdown();
            q->Release();
        }
    }

private:
    IMFMediaEventQueue* SnapshotQueue() {
        std::lock_guard<std::mutex> lk(m_);
        if (shut_ || !q_) return nullptr;
        q_->AddRef();
        return q_;
    }
    void Deliver() {
        using clock = std::chrono::steady_clock;
        const auto period = std::chrono::nanoseconds(1000000000LL * kFpsDen / kFpsNum);
        auto next = clock::now();
        for (;;) {
            IUnknown* token = nullptr;
            {
                std::unique_lock<std::mutex> lk(m_);
                cv_.wait(lk, [this] { return stop_ || !pending_.empty(); });
                if (stop_) return;
                token = pending_.front();
                pending_.pop_front();
            }
            std::this_thread::sleep_until(next);
            next += period;
            if (clock::now() > next + period) next = clock::now();  // behind: do not burst to catch up

            IMFMediaBuffer* buf = nullptr;
            IMFSample* sample = nullptr;
            if (SUCCEEDED(MFCreateMemoryBuffer(DWORD(kFrameBytes), &buf))) {
                BYTE* p = nullptr;
                if (SUCCEEDED(buf->Lock(&p, nullptr, nullptr))) {
                    store_->Copy(p);
                    buf->Unlock();
                    buf->SetCurrentLength(DWORD(kFrameBytes));
                    if (SUCCEEDED(MFCreateSample(&sample))) {
                        sample->AddBuffer(buf);
                        sample->SetSampleTime(MFGetSystemTime());
                        sample->SetSampleDuration(10000000LL * kFpsDen / kFpsNum);
                        if (token) sample->SetUnknown(MFSampleExtension_Token, token);
                        if (IMFMediaEventQueue* q = SnapshotQueue()) {
                    q->QueueEventParamUnk(MEMediaSample, GUID_NULL, S_OK, sample);
                    q->Release();
                }
                    }
                }
            }
            if (sample) sample->Release();
            if (buf) buf->Release();
            if (token) token->Release();
        }
    }

    std::atomic<ULONG> ref_{1};
    IMFMediaSource* src_;  // weak: the source owns this stream
    IMFStreamDescriptor* sd_;
    FrameStore* store_;
    IMFMediaEventQueue* q_ = nullptr;
    std::mutex m_;
    std::condition_variable cv_;
    std::deque<IUnknown*> pending_;
    std::thread worker_;
    bool running_ = false, stop_ = false, shut_ = false;
    MF_STREAM_STATE state_ = MF_STREAM_STATE_STOPPED;
};

// ---- the source -----------------------------------------------------------------------------------------------------
class Source : public IMFMediaSourceEx, public IMFGetService, public IKsControl {
public:
    Source() { ++g_objects; }
    ~Source() { --g_objects; }

    HRESULT Init() {
        HRESULT hr = MFCreateEventQueue(&q_);
        if (FAILED(hr)) return hr;
        hr = MFCreateAttributes(&attrs_, 1);
        if (FAILED(hr)) return hr;
        hr = MFCreateAttributes(&streamAttrs_, 4);
        if (FAILED(hr)) return hr;
        streamAttrs_->SetGUID(MF_DEVICESTREAM_STREAM_CATEGORY, PINNAME_VIDEO_CAPTURE);
        streamAttrs_->SetUINT32(MF_DEVICESTREAM_STREAM_ID, 0);
        streamAttrs_->SetUINT32(MF_DEVICESTREAM_FRAMESERVER_SHARED, 1);

        IMFMediaType* mt = nullptr;
        hr = MFCreateMediaType(&mt);
        if (FAILED(hr)) return hr;
        mt->SetGUID(MF_MT_MAJOR_TYPE, MFMediaType_Video);
        mt->SetGUID(MF_MT_SUBTYPE, MFVideoFormat_NV12);
        MFSetAttributeSize(mt, MF_MT_FRAME_SIZE, kWidth, kHeight);
        MFSetAttributeRatio(mt, MF_MT_FRAME_RATE, kFpsNum, kFpsDen);
        MFSetAttributeRatio(mt, MF_MT_PIXEL_ASPECT_RATIO, 1, 1);
        mt->SetUINT32(MF_MT_INTERLACE_MODE, MFVideoInterlace_Progressive);
        mt->SetUINT32(MF_MT_ALL_SAMPLES_INDEPENDENT, TRUE);
        mt->SetUINT32(MF_MT_DEFAULT_STRIDE, kWidth);
        mt->SetUINT32(MF_MT_SAMPLE_SIZE, UINT32(kFrameBytes));
        hr = MFCreateStreamDescriptor(0, 1, &mt, &sd_);
        if (SUCCEEDED(hr)) {
            IMFMediaTypeHandler* h = nullptr;
            if (SUCCEEDED(sd_->GetMediaTypeHandler(&h))) { h->SetCurrentMediaType(mt); h->Release(); }
            sd_->SetGUID(MF_DEVICESTREAM_STREAM_CATEGORY, PINNAME_VIDEO_CAPTURE);
            sd_->SetUINT32(MF_DEVICESTREAM_STREAM_ID, 0);
            sd_->SetUINT32(MF_DEVICESTREAM_FRAMESERVER_SHARED, 1);
        }
        mt->Release();
        if (FAILED(hr)) return hr;
        stream_ = new (std::nothrow) Stream(this, sd_, &store_);
        if (!stream_) return E_OUTOFMEMORY;
        hr = stream_->Init();
        if (FAILED(hr)) { stream_->Release(); stream_ = nullptr; return hr; }
        store_.Start();
        return S_OK;
    }

    // IUnknown
    STDMETHODIMP QueryInterface(REFIID r, void** p) override {
        if (!p) return E_POINTER;
        if (r == IID_IUnknown || r == IID_IMFMediaEventGenerator || r == IID_IMFMediaSource || r == IID_IMFMediaSourceEx)
            *p = static_cast<IMFMediaSourceEx*>(this);
        else if (r == IID_IMFGetService) *p = static_cast<IMFGetService*>(this);
        else if (r == __uuidof(IKsControl)) *p = static_cast<IKsControl*>(this);
        else { *p = nullptr; return E_NOINTERFACE; }
        AddRef();
        return S_OK;
    }
    STDMETHODIMP_(ULONG) AddRef() override { return ++ref_; }
    STDMETHODIMP_(ULONG) Release() override {
        ULONG n = --ref_;
        if (!n) {
            Shutdown();
            delete this;
        }
        return n;
    }

    // IMFMediaEventGenerator
    STDMETHODIMP GetEvent(DWORD f, IMFMediaEvent** e) override {
        IMFMediaEventQueue* q = SnapshotQueue();
        if (!q) return MF_E_SHUTDOWN;
        HRESULT hr = q->GetEvent(f, e);
        q->Release();
        return hr;
    }
    STDMETHODIMP BeginGetEvent(IMFAsyncCallback* c, IUnknown* s) override {
        IMFMediaEventQueue* q = SnapshotQueue();
        if (!q) return MF_E_SHUTDOWN;
        HRESULT hr = q->BeginGetEvent(c, s);
        q->Release();
        return hr;
    }
    STDMETHODIMP EndGetEvent(IMFAsyncResult* r, IMFMediaEvent** e) override {
        IMFMediaEventQueue* q = SnapshotQueue();
        if (!q) return MF_E_SHUTDOWN;
        HRESULT hr = q->EndGetEvent(r, e);
        q->Release();
        return hr;
    }
    STDMETHODIMP QueueEvent(MediaEventType t, REFGUID g, HRESULT hr, const PROPVARIANT* v) override {
        IMFMediaEventQueue* q = SnapshotQueue();
        if (!q) return MF_E_SHUTDOWN;
        HRESULT out = q->QueueEventParamVar(t, g, hr, v);
        q->Release();
        return out;
    }

    // IMFMediaSource
    STDMETHODIMP GetCharacteristics(DWORD* c) override {
        if (!c) return E_POINTER;
        *c = MFMEDIASOURCE_IS_LIVE;
        return S_OK;
    }
    STDMETHODIMP CreatePresentationDescriptor(IMFPresentationDescriptor** pd) override {
        if (!pd) return E_POINTER;
        std::lock_guard<std::mutex> lk(m_);
        if (shut_ || !sd_) return MF_E_SHUTDOWN;
        IMFStreamDescriptor* sds[1] = {sd_};
        HRESULT hr = MFCreatePresentationDescriptor(1, sds, pd);
        if (SUCCEEDED(hr)) (*pd)->SelectStream(0);
        return hr;
    }
    STDMETHODIMP Start(IMFPresentationDescriptor*, const GUID* fmt, const PROPVARIANT* pos) override {
        if (fmt && *fmt != GUID_NULL) return MF_E_UNSUPPORTED_TIME_FORMAT;
        IMFMediaEventQueue* q = nullptr;
        Stream* st = nullptr;
        {
            std::lock_guard<std::mutex> lk(m_);
            if (shut_ || !q_ || !stream_) return MF_E_SHUTDOWN;
            q = q_; q->AddRef();
            st = stream_; st->AddRef();
        }
        q->QueueEventParamUnk(MENewStream, GUID_NULL, S_OK, static_cast<IMFMediaStream2*>(st));
        st->Start();
        PROPVARIANT v;
        PropVariantInit(&v);
        HRESULT hr = q->QueueEventParamVar(MESourceStarted, GUID_NULL, S_OK, pos ? pos : &v);
        st->Release();
        q->Release();
        return hr;
    }
    STDMETHODIMP Stop() override {
        IMFMediaEventQueue* q = nullptr;
        Stream* st = nullptr;
        {
            std::lock_guard<std::mutex> lk(m_);
            if (shut_ || !q_ || !stream_) return MF_E_SHUTDOWN;
            q = q_; q->AddRef();
            st = stream_; st->AddRef();
        }
        st->Stop();
        PROPVARIANT v;
        PropVariantInit(&v);
        HRESULT hr = q->QueueEventParamVar(MESourceStopped, GUID_NULL, S_OK, &v);
        st->Release();
        q->Release();
        return hr;
    }
    STDMETHODIMP Pause() override { return MF_E_INVALID_STATE_TRANSITION; }
    STDMETHODIMP Shutdown() override {
        Stream* st = nullptr;
        IMFMediaEventQueue* q = nullptr;
        IMFStreamDescriptor* sd = nullptr;
        IMFAttributes* attrs = nullptr;
        IMFAttributes* streamAttrs = nullptr;
        {
            std::lock_guard<std::mutex> lk(m_);
            if (shut_.exchange(true)) return S_OK;
            st = stream_; stream_ = nullptr;
            q = q_; q_ = nullptr;
            sd = sd_; sd_ = nullptr;
            attrs = attrs_; attrs_ = nullptr;
            streamAttrs = streamAttrs_; streamAttrs_ = nullptr;
        }
        if (st) { st->Shutdown(); st->Release(); }
        store_.Stop();
        if (q) { q->Shutdown(); q->Release(); }
        if (sd) sd->Release();
        if (attrs) attrs->Release();
        if (streamAttrs) streamAttrs->Release();
        return S_OK;
    }

    // IMFMediaSourceEx
    STDMETHODIMP GetSourceAttributes(IMFAttributes** a) override {
        if (!a) return E_POINTER;
        std::lock_guard<std::mutex> lk(m_);
        if (shut_ || !attrs_) return MF_E_SHUTDOWN;
        *a = attrs_;
        attrs_->AddRef();
        return S_OK;
    }
    STDMETHODIMP GetStreamAttributes(DWORD id, IMFAttributes** a) override {
        if (!a) return E_POINTER;
        if (id != 0) return MF_E_INVALIDSTREAMNUMBER;
        std::lock_guard<std::mutex> lk(m_);
        if (shut_ || !streamAttrs_) return MF_E_SHUTDOWN;
        *a = streamAttrs_;
        streamAttrs_->AddRef();
        return S_OK;
    }
    STDMETHODIMP SetD3DManager(IUnknown*) override { return S_OK; }

    // IMFGetService
    STDMETHODIMP GetService(REFGUID, REFIID, LPVOID*) override { return MF_E_UNSUPPORTED_SERVICE; }

    // IKsControl: no controls are offered
    STDMETHODIMP KsProperty(PKSPROPERTY, ULONG, LPVOID, ULONG, ULONG*) override { return HRESULT_FROM_WIN32(ERROR_SET_NOT_FOUND); }
    STDMETHODIMP KsMethod(PKSMETHOD, ULONG, LPVOID, ULONG, ULONG*) override { return HRESULT_FROM_WIN32(ERROR_SET_NOT_FOUND); }
    STDMETHODIMP KsEvent(PKSEVENT, ULONG, LPVOID, ULONG, ULONG*) override { return HRESULT_FROM_WIN32(ERROR_SET_NOT_FOUND); }

private:
    IMFMediaEventQueue* SnapshotQueue() {
        std::lock_guard<std::mutex> lk(m_);
        if (shut_ || !q_) return nullptr;
        q_->AddRef();
        return q_;
    }

    std::mutex m_;
    std::atomic<ULONG> ref_{1};
    std::atomic<bool> shut_{false};
    IMFMediaEventQueue* q_ = nullptr;
    IMFAttributes* attrs_ = nullptr;
    IMFAttributes* streamAttrs_ = nullptr;
    IMFStreamDescriptor* sd_ = nullptr;
    Stream* stream_ = nullptr;
    FrameStore store_;
};

// ---- IMFActivate: what MFCreateVirtualCamera instantiates; forwards the attribute methods to a real store ------------
class Activate : public IMFActivate {
public:
    Activate() { ++g_objects; }
    ~Activate() { if (a_) a_->Release(); --g_objects; }
    HRESULT Init() { return MFCreateAttributes(&a_, 4); }

    STDMETHODIMP QueryInterface(REFIID r, void** p) override {
        if (!p) return E_POINTER;
        if (r == IID_IUnknown || r == IID_IMFAttributes || r == IID_IMFActivate) *p = static_cast<IMFActivate*>(this);
        else { *p = nullptr; return E_NOINTERFACE; }
        AddRef();
        return S_OK;
    }
    STDMETHODIMP_(ULONG) AddRef() override { return ++ref_; }
    STDMETHODIMP_(ULONG) Release() override { ULONG n = --ref_; if (!n) delete this; return n; }

    STDMETHODIMP ActivateObject(REFIID riid, void** ppv) override {
        if (!ppv) return E_POINTER;
        *ppv = nullptr;
        Source* s = new (std::nothrow) Source();
        if (!s) return E_OUTOFMEMORY;
        HRESULT hr = s->Init();
        if (SUCCEEDED(hr)) hr = s->QueryInterface(riid, ppv);
        s->Release();
        return hr;
    }
    STDMETHODIMP ShutdownObject() override { return S_OK; }
    STDMETHODIMP DetachObject() override { return S_OK; }

    // IMFAttributes -> forwarded
    STDMETHODIMP GetItem(REFGUID k, PROPVARIANT* v) override { return a_->GetItem(k, v); }
    STDMETHODIMP GetItemType(REFGUID k, MF_ATTRIBUTE_TYPE* t) override { return a_->GetItemType(k, t); }
    STDMETHODIMP CompareItem(REFGUID k, REFPROPVARIANT v, BOOL* r) override { return a_->CompareItem(k, v, r); }
    STDMETHODIMP Compare(IMFAttributes* o, MF_ATTRIBUTES_MATCH_TYPE t, BOOL* r) override { return a_->Compare(o, t, r); }
    STDMETHODIMP GetUINT32(REFGUID k, UINT32* v) override { return a_->GetUINT32(k, v); }
    STDMETHODIMP GetUINT64(REFGUID k, UINT64* v) override { return a_->GetUINT64(k, v); }
    STDMETHODIMP GetDouble(REFGUID k, double* v) override { return a_->GetDouble(k, v); }
    STDMETHODIMP GetGUID(REFGUID k, GUID* v) override { return a_->GetGUID(k, v); }
    STDMETHODIMP GetStringLength(REFGUID k, UINT32* n) override { return a_->GetStringLength(k, n); }
    STDMETHODIMP GetString(REFGUID k, LPWSTR s, UINT32 n, UINT32* l) override { return a_->GetString(k, s, n, l); }
    STDMETHODIMP GetAllocatedString(REFGUID k, LPWSTR* s, UINT32* l) override { return a_->GetAllocatedString(k, s, l); }
    STDMETHODIMP GetBlobSize(REFGUID k, UINT32* n) override { return a_->GetBlobSize(k, n); }
    STDMETHODIMP GetBlob(REFGUID k, UINT8* b, UINT32 n, UINT32* l) override { return a_->GetBlob(k, b, n, l); }
    STDMETHODIMP GetAllocatedBlob(REFGUID k, UINT8** b, UINT32* n) override { return a_->GetAllocatedBlob(k, b, n); }
    STDMETHODIMP GetUnknown(REFGUID k, REFIID r, LPVOID* o) override { return a_->GetUnknown(k, r, o); }
    STDMETHODIMP SetItem(REFGUID k, REFPROPVARIANT v) override { return a_->SetItem(k, v); }
    STDMETHODIMP DeleteItem(REFGUID k) override { return a_->DeleteItem(k); }
    STDMETHODIMP DeleteAllItems() override { return a_->DeleteAllItems(); }
    STDMETHODIMP SetUINT32(REFGUID k, UINT32 v) override { return a_->SetUINT32(k, v); }
    STDMETHODIMP SetUINT64(REFGUID k, UINT64 v) override { return a_->SetUINT64(k, v); }
    STDMETHODIMP SetDouble(REFGUID k, double v) override { return a_->SetDouble(k, v); }
    STDMETHODIMP SetGUID(REFGUID k, REFGUID v) override { return a_->SetGUID(k, v); }
    STDMETHODIMP SetString(REFGUID k, LPCWSTR v) override { return a_->SetString(k, v); }
    STDMETHODIMP SetBlob(REFGUID k, const UINT8* b, UINT32 n) override { return a_->SetBlob(k, b, n); }
    STDMETHODIMP SetUnknown(REFGUID k, IUnknown* u) override { return a_->SetUnknown(k, u); }
    STDMETHODIMP LockStore() override { return a_->LockStore(); }
    STDMETHODIMP UnlockStore() override { return a_->UnlockStore(); }
    STDMETHODIMP GetCount(UINT32* n) override { return a_->GetCount(n); }
    STDMETHODIMP GetItemByIndex(UINT32 i, GUID* k, PROPVARIANT* v) override { return a_->GetItemByIndex(i, k, v); }
    STDMETHODIMP CopyAllItems(IMFAttributes* d) override { return a_->CopyAllItems(d); }

private:
    std::atomic<ULONG> ref_{1};
    IMFAttributes* a_ = nullptr;
};

class Factory : public IClassFactory {
public:
    STDMETHODIMP QueryInterface(REFIID r, void** p) override {
        if (!p) return E_POINTER;
        if (r == IID_IUnknown || r == IID_IClassFactory) { *p = static_cast<IClassFactory*>(this); AddRef(); return S_OK; }
        *p = nullptr;
        return E_NOINTERFACE;
    }
    STDMETHODIMP_(ULONG) AddRef() override { return 2; }   // lives for the whole process
    STDMETHODIMP_(ULONG) Release() override { return 1; }
    STDMETHODIMP CreateInstance(IUnknown* outer, REFIID r, void** p) override {
        if (!p) return E_POINTER;
        *p = nullptr;
        if (outer) return CLASS_E_NOAGGREGATION;
        Activate* a = new (std::nothrow) Activate();
        if (!a) return E_OUTOFMEMORY;
        HRESULT hr = a->Init();
        if (SUCCEEDED(hr)) hr = a->QueryInterface(r, p);
        a->Release();
        return hr;
    }
    STDMETHODIMP LockServer(BOOL l) override { l ? ++g_locks : --g_locks; return S_OK; }
};
Factory g_factory;

}  // namespace

BOOL WINAPI DllMain(HINSTANCE h, DWORD reason, LPVOID) {
    if (reason == DLL_PROCESS_ATTACH) { g_module = h; DisableThreadLibraryCalls(h); }
    return TRUE;
}

STDAPI DllGetClassObject(REFCLSID clsid, REFIID riid, void** ppv) {
    if (clsid != CLSID_RealxVCam) return CLASS_E_CLASSNOTAVAILABLE;
    return g_factory.QueryInterface(riid, ppv);
}

STDAPI DllCanUnloadNow() { return (g_objects == 0 && g_locks == 0) ? S_OK : S_FALSE; }

// Registration is the owner's action (administrator rights, regsvr32). It writes this DLL's own path only.
STDAPI DllRegisterServer() {
    wchar_t path[MAX_PATH];
    DWORD len = GetModuleFileNameW(g_module, path, MAX_PATH);
    if (len == 0 || len >= MAX_PATH) return HRESULT_FROM_WIN32(len ? ERROR_INSUFFICIENT_BUFFER : GetLastError());
    HKEY key = nullptr;
    const wchar_t* sub = L"Software\\Classes\\CLSID\\{7B3A1F52-5C0E-4D8A-9B61-2E4F8A6C1D30}\\InprocServer32";
    LSTATUS s = RegCreateKeyExW(HKEY_LOCAL_MACHINE, sub, 0, nullptr, 0, KEY_WRITE, nullptr, &key, nullptr);
    if (s != ERROR_SUCCESS) return HRESULT_FROM_WIN32(s);
    s = RegSetValueExW(key, nullptr, 0, REG_SZ, reinterpret_cast<const BYTE*>(path), DWORD((wcslen(path) + 1) * sizeof(wchar_t)));
    if (s == ERROR_SUCCESS) {
        const wchar_t* model = L"Both";
        s = RegSetValueExW(key, L"ThreadingModel", 0, REG_SZ, reinterpret_cast<const BYTE*>(model), DWORD((wcslen(model) + 1) * sizeof(wchar_t)));
    }
    RegCloseKey(key);
    return (s == ERROR_SUCCESS) ? S_OK : HRESULT_FROM_WIN32(s);
}

STDAPI DllUnregisterServer() {
    LSTATUS s = RegDeleteTreeW(HKEY_LOCAL_MACHINE, L"Software\\Classes\\CLSID\\{7B3A1F52-5C0E-4D8A-9B61-2E4F8A6C1D30}");
    if (s == ERROR_SUCCESS || s == ERROR_FILE_NOT_FOUND) return S_OK;
    return HRESULT_FROM_WIN32(s);
}
