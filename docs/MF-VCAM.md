# Media Foundation virtual camera (for the Microsoft Store WhatsApp)

Status (2026-12-17): **source written and compiled/linked with MSVC /W4 (DLL + register program). NOT registered, NOT run, NOT seen in WhatsApp.**

## Why

The WhatsApp app from the Microsoft Store lists only cameras created with `MFCreateVirtualCamera` (Windows 11).
OBS Virtual Camera, pyvirtualcam and Softcam are DirectShow cameras: they work in WhatsApp Web (Chrome) but not there.

## Design

```
studio page -> /api/vcam/frame -> VirtualCamera.prepare (label bar + watermark) -> MfCamBackend
   -> named pipe \\.\pipe\realx-mfcam-v1 (NV12 messages) -> vcam_mf source DLL (in Frame Server) -> WhatsApp
```

* The label bar and the watermark are drawn in Python **before** the backend. The native side only copies pixels.
* Python side: `src/realx/mfcam.py` (`MfCamBackend`, NV12 conversion, message format) - done and tested
  (`tests/test_mfcam.py`, including a real pipe round trip).
* Native side: `native/vcam_mf/` - written, compiled and linked, never run. `source.cpp` is the camera source
  (structure of Microsoft's public `VCamSample`, with the pipe reader of `reader.h` instead of a test pattern; NV12
  1280x720 @ 30 fps, other picture sizes are ignored; with no valid picture for 1 s it shows a plain dark-grey frame).
  `register.cpp` switches the camera on for the current user while it runs (session lifetime).

## Rules the native side must keep

1. It reads pictures from the pipe and nothing else: no file path, DLL name, URL or pipe name from any input.
2. It never draws over or removes the label bar; it never creates pictures of faces.
3. The pipe is created by realX with `FILE_FLAG_FIRST_PIPE_INSTANCE`; the reader connects to that exact name only.
4. Registration (`regsvr32`, `MFCreateVirtualCamera`) needs administrator rights: always the owner's action.

## Open risks (verify before promising anything)

* Frame Server runs as a service account: confirm it can open the pipe (the default pipe ACL gives Everyone read).
* `MFCreateVirtualCamera` with `MFVirtualCameraAccess_CurrentUser` must be re-created at every logon.
* Windows may refuse an unsigned DLL for the Store apps' camera broker; code signing may become necessary.
* Latency of the pipe + Frame Server path is unmeasured.

## Toolchain found on this PC

Visual Studio Build Tools 18 (MSVC 14.51), Windows SDK 10.0.26100.0 with `mfvirtualcamera.h`. Nothing was installed.

## Next steps

1. Owner registers once, as administrator: `regsvr32 realx_vcam_mf.dll`, then runs `realx_vcam_register.exe`.
2. Check that "realX" appears in WhatsApp Store camera settings.
3. Measure latency and fps; update `docs/PROGRESS.md` with the real result.
