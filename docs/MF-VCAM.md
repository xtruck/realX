# Media Foundation virtual camera (for the Microsoft Store WhatsApp)

Status (2026-12-17): **prepared, not built, not registered, not tested in WhatsApp.**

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
* Native side: `native/vcam_mf/` - skeleton only. The media source is to be adapted from Microsoft's public
  `VCamSample` (Windows-classic-samples, MIT licence): replace its test-pattern generator with the pipe reader in
  `reader.h`; when no picture has arrived for 1 s, output a black frame with the visible text "realX - no picture".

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

1. Port `VCamSample` media source with `reader.h` (owner OK to compile).
2. Register for the current user, check that "realX" appears in WhatsApp Store camera settings.
3. Measure latency and fps; update `docs/PROGRESS.md` with the real result.
