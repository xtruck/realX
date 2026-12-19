#!/usr/bin/env python3
"""realX Cloud H100 Media Server (WebSocket Binary 4K Stream + WebRTC + HTTP fallback).

Runs on a rented NVIDIA H100 (80 GB) pod (RunPod / Vast.ai) or locally in loopback test mode.
Supports:
  1. Persistent binary WebSocket streaming (`/ws/stream`) — works 100% out of the box through
     RunPod's built-in HTTPS proxy (`wss://<pod-id>-8765.proxy.runpod.net/ws/stream`) with zero
     UDP firewall or TURN setup, at full 720p / 1080p / 4K (3840x2160) resolution!
  2. Authenticated WebRTC (`/api/offer`) with high-bitrate 4K SDP negotiation when direct UDP
     or a TURN relay is available.
  3. Diagnostic HTTP frame endpoint (`/api/frame`).

Security:
  - Every HTTP route requires `Authorization: Bearer <REALX_CLOUD_TOKEN>`.
  - `/ws/stream` authenticates via the first JSON frame (never puts tokens in URLs/logs).
  - Reference images and live frames stay strictly in RAM/VRAM (zero disk storage) and are wiped on disconnect.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hmac
import json
import logging
import os
import re
import secrets
from typing import Any

import cv2
import numpy as np
from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response
from pydantic import BaseModel, Field

from engines import CloudPipeline, MAX_REFERENCE_BYTES, RESOLUTIONS, VALID_ENGINES, VALID_UPSCALERS, check_image_header_dims

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
log = logging.getLogger("realx.cloud_gpu.server")

try:
    from aiortc import (  # type: ignore
        MediaStreamTrack,
        RTCConfiguration,
        RTCIceServer,
        RTCPeerConnection,
        RTCSessionDescription,
    )
    from av import VideoFrame  # type: ignore

    HAS_AIORTC = True
except ImportError:
    HAS_AIORTC = False
    MediaStreamTrack = object  # type: ignore

BITRATE_KBPS: dict[str, int] = {
    "720p": 5000,
    "1080p": 12000,
    "4k": 28000,
}

_DATA_URI_RE = re.compile(r"^data:image/(png|jpeg|jpg|webp);base64,([A-Za-z0-9+/=\s]+)$", re.IGNORECASE)


def _decode_reference_data_uri(data_uri: str) -> bytes:
    if not isinstance(data_uri, str):
        raise ValueError("image_data_uri must be a data:image/...;base64,... string")
    m = _DATA_URI_RE.match(data_uri.strip())
    if not m:
        raise ValueError("image_data_uri must be a valid base64 PNG, JPEG, or WebP data URI")
    b64_clean = re.sub(r"\s+", "", m.group(2))
    try:
        raw = base64.b64decode(b64_clean, validate=True)
    except Exception as exc:
        raise ValueError("invalid base64 image data") from exc
    if not raw or len(raw) > MAX_REFERENCE_BYTES:
        raise ValueError(f"reference image must be 1 byte..{MAX_REFERENCE_BYTES // (1024 * 1024)} MB")
    return raw

WS_JPEG_QUALITY: dict[str, int] = {
    "720p": 74,
    "1080p": 78,
    "4k": 82,
}


def jpeg_quality_for_resolution(resolution: str) -> int:
    """Return balanced JPEG quality per resolution so tunnels stay fast without visible blocking."""
    return WS_JPEG_QUALITY.get(resolution, 76)


def inject_video_bitrate_sdp(sdp: str, resolution: str) -> str:
    """Inject bandwidth hint (`b=AS:<kbps>`) under m=video so WebRTC does not crush 1080p/4K streams."""
    kbps = BITRATE_KBPS.get(resolution, 12000)
    out: list[str] = []
    in_video = False
    inserted = False
    for line in sdp.splitlines():
        if line.startswith("m="):
            in_video = line.startswith("m=video")
            inserted = False
        if in_video and line.startswith("b=AS:"):
            continue
        out.append(line)
        if in_video and not inserted and line.startswith("c=IN "):
            out.append(f"b=AS:{kbps}")
            inserted = True
    return "\r\n".join(out) + ("\r\n" if sdp.endswith("\n") else "")


class ConfigPayload(BaseModel):
    engine: str | None = Field(default=None)
    resolution: str | None = Field(default=None)
    upscaler: str | None = Field(default=None)
    prompt: str | None = Field(default=None, max_length=300)


class OfferPayload(BaseModel):
    sdp: str = Field(..., max_length=65536)
    type: str = Field(..., max_length=32)
    ice_servers: list[dict[str, Any]] | None = None


MAX_ACTIVE_PEERS = 8
MAX_FRAME_BYTES = 8 * 1024 * 1024


def _default_ice_servers() -> list[dict[str, Any]]:
    servers: list[dict[str, Any]] = [{"urls": ["stun:stun.l.google.com:19302"]}]
    turn_url = os.environ.get("REALX_TURN_URL", "").strip()
    if turn_url:
        entry: dict[str, Any] = {"urls": [turn_url]}
        if os.environ.get("REALX_TURN_USER"):
            entry["username"] = os.environ["REALX_TURN_USER"]
        if os.environ.get("REALX_TURN_PASS"):
            entry["credential"] = os.environ["REALX_TURN_PASS"]
        servers.append(entry)
    return servers


if HAS_AIORTC:

    class H100VideoTransformTrack(MediaStreamTrack):
        """Receives live webcam WebRTC video, drops stale frames if busy, runs H100 inference, returns video."""

        kind = "video"

        def __init__(self, source_track: MediaStreamTrack, pipeline: CloudPipeline) -> None:
            super().__init__()
            self._source = source_track
            self._pipeline = pipeline
            self._latest: tuple[np.ndarray, Any, Any] | None = None
            self._event = asyncio.Event()
            self._closed = False
            self._reader = asyncio.create_task(self._drain_source())

        async def _drain_source(self) -> None:
            try:
                while not self._closed:
                    frame = await self._source.recv()
                    bgr = frame.to_ndarray(format="bgr24")
                    self._latest = (bgr, frame.pts, frame.time_base)
                    self._event.set()
            except Exception as exc:
                log.warning("WebRTC source drain stopped: %s", type(exc).__name__)
                self._closed = True
                self._event.set()

        async def recv(self):
            while self._latest is None and not self._closed:
                await self._event.wait()
                self._event.clear()
            if self._latest is None:
                raise asyncio.CancelledError("upstream video track ended")
            bgr, pts, time_base = self._latest
            self._latest = None
            loop = asyncio.get_running_loop()
            out_bgr = await loop.run_in_executor(None, self._pipeline.process_frame, bgr)
            out_frame = VideoFrame.from_ndarray(out_bgr, format="bgr24")
            out_frame.pts = pts
            out_frame.time_base = time_base
            return out_frame

        def stop(self) -> None:
            self._closed = True
            self._event.set()
            if not self._reader.done():
                self._reader.cancel()
            super().stop()


def create_app(
    *,
    token: str | None = None,
    engine_id: str = "editalive",
    resolution: str = "4k",
    upscaler: str = "auto",
) -> FastAPI:
    active_token = (token or os.environ.get("REALX_CLOUD_TOKEN") or "").strip()
    if not active_token:
        active_token = secrets.token_urlsafe(32)
        log.warning("REALX_CLOUD_TOKEN not set; generated ephemeral session token")

    pipeline = CloudPipeline(engine_id=engine_id, resolution=resolution, upscaler_mode=upscaler)
    pcs: set[Any] = set()
    ws_clients: set[WebSocket] = set()

    app = FastAPI(title="realX Cloud H100 4K Live Worker", version="1.1.0")
    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=r"^https?://(127\.0\.0\.1|localhost)(:\d+)?$",
        allow_credentials=False,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type"],
    )

    def _token_ok(supplied: str) -> bool:
        return hmac.compare_digest(supplied.encode("utf-8", "replace"), active_token.encode("utf-8"))

    def require_auth(authorization: str | None = Header(default=None)) -> None:
        if not authorization or not authorization.lower().startswith("bearer "):
            raise HTTPException(status_code=401, detail="Bearer access token required")
        if not _token_ok(authorization[7:].strip()):
            raise HTTPException(status_code=401, detail="Invalid access token")

    @app.get("/healthz")
    async def healthz() -> dict[str, bool]:
        return {"ok": True}

    @app.get("/api/health", dependencies=[Depends(require_auth)])
    async def health() -> dict[str, Any]:
        doc = pipeline.health()
        doc["webrtc_ready"] = HAS_AIORTC
        doc["ws_ready"] = True
        doc["active_peers"] = len(pcs) + len(ws_clients)
        doc["default_ice_servers"] = _default_ice_servers()
        return doc

    @app.post("/api/config", dependencies=[Depends(require_auth)])
    async def configure(payload: ConfigPayload) -> dict[str, Any]:
        try:
            doc = pipeline.configure(
                engine=payload.engine,
                resolution=payload.resolution,
                upscaler=payload.upscaler,
                prompt=payload.prompt,
            )
            doc["webrtc_ready"] = HAS_AIORTC
            doc["ws_ready"] = True
            doc["default_ice_servers"] = _default_ice_servers()
            return doc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

    @app.post("/api/reference", dependencies=[Depends(require_auth)])
    async def upload_reference(
        file: UploadFile = File(...),
        prompt: str = Form(default=""),
        consent_sha256: str = Form(default=""),
    ) -> dict[str, Any]:
        raw = await file.read(MAX_REFERENCE_BYTES + 1)
        if len(raw) > MAX_REFERENCE_BYTES:
            raise HTTPException(status_code=413, detail="Reference image exceeds 16 MB limit")
        try:
            return pipeline.set_reference_bytes(raw, prompt=prompt, expected_sha256=consent_sha256)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

    @app.websocket("/ws/stream")
    async def ws_stream(ws: WebSocket) -> None:
        """High-speed binary WebSocket stream — works through RunPod HTTPS Proxy at full 1080p/4K with zero UDP setup."""
        await ws.accept()
        try:
            auth_raw = await asyncio.wait_for(ws.receive_text(), timeout=10.0)
            auth_msg = json.loads(auth_raw)
            if auth_msg.get("type") != "auth" or not _token_ok(str(auth_msg.get("token") or "").strip()):
                await ws.close(code=4401, reason="Invalid access token")
                return
        except Exception:
            await ws.close(code=4401, reason="Authentication required")
            return

        if len(pcs) + len(ws_clients) >= MAX_ACTIVE_PEERS:
            await ws.close(code=4429, reason="Too many active peers")
            return

        ws_clients.add(ws)
        await ws.send_text(json.dumps({"type": "ready", "health": pipeline.health()}))
        latest_bytes: list[bytes | None] = [None]
        frame_ready = asyncio.Event()
        closed = False

        async def _reader() -> None:
            nonlocal closed
            try:
                while not closed:
                    msg = await ws.receive()
                    if msg.get("type") == "websocket.disconnect":
                        break
                    text = msg.get("text")
                    if text is not None:
                        if len(text) > 22 * 1024 * 1024:
                            await ws.send_text(json.dumps({"type": "control_error", "detail": "control message too large"}))
                            continue
                        try:
                            ctrl = json.loads(text)
                            if not isinstance(ctrl, dict):
                                raise ValueError("control message must be a JSON object")
                            ctype = ctrl.get("type")
                            if ctype == "config":
                                pipeline.configure(
                                    engine=ctrl.get("engine"),
                                    resolution=ctrl.get("resolution"),
                                    upscaler=ctrl.get("upscaler"),
                                    prompt=ctrl.get("prompt"),
                                )
                                await ws.send_text(json.dumps({"type": "config_ack", "ok": True, "health": pipeline.health()}))
                            elif ctype == "switch_reference":
                                raw_img = _decode_reference_data_uri(ctrl.get("image_data_uri", ""))
                                res = pipeline.set_reference_bytes(
                                    raw_img,
                                    prompt=str(ctrl.get("prompt") or ""),
                                    expected_sha256=str(ctrl.get("consent_sha256") or ""),
                                )
                                await ws.send_text(json.dumps({"type": "reference_ack", "ok": True, **res}))
                            else:
                                raise ValueError(f"unknown control type: {ctype}")
                        except ValueError as exc:
                            await ws.send_text(json.dumps({"type": "control_error", "detail": str(exc)[:200]}))
                        except Exception:
                            await ws.send_text(json.dumps({"type": "control_error", "detail": "invalid control payload"}))
                        continue
                    data = msg.get("bytes")
                    if data and len(data) <= 8 * 1024 * 1024:
                        # Latest-frame overwrite: never accumulate queue latency!
                        latest_bytes[0] = data
                        frame_ready.set()
            except WebSocketDisconnect:
                pass
            except Exception:
                log.exception("unexpected error in /ws/stream reader")
            finally:
                closed = True
                frame_ready.set()

        reader_task = asyncio.create_task(_reader())
        loop = asyncio.get_running_loop()
        try:
            while not closed:
                await frame_ready.wait()
                frame_ready.clear()
                raw = latest_bytes[0]
                latest_bytes[0] = None
                if raw is None:
                    continue

                def _run_one(buf: bytes) -> bytes | None:
                    try:
                        check_image_header_dims(buf)
                    except ValueError:
                        return None
                    arr = np.frombuffer(buf, dtype=np.uint8)
                    bgr = cv2.imdecode(arr, cv2.IMREAD_COLOR)
                    if bgr is None or bgr.size == 0:
                        return None
                    out = pipeline.process_frame(bgr)
                    quality = jpeg_quality_for_resolution(pipeline.resolution)
                    ok, enc = cv2.imencode(".jpg", out, [int(cv2.IMWRITE_JPEG_QUALITY), quality])
                    return enc.tobytes() if ok else None

                encoded = await loop.run_in_executor(None, _run_one, raw)
                if encoded and not closed:
                    await ws.send_bytes(encoded)
        except Exception:
            log.exception("unexpected error in /ws/stream inference loop")
            try:
                await ws.close(code=1011, reason="Internal stream error")
            except Exception:
                pass
        finally:
            closed = True
            reader_task.cancel()
            ws_clients.discard(ws)
            if not pcs and not ws_clients:
                pipeline.clear_session()
                log.info("WSS client disconnected; wiped reference & session state from RAM/VRAM")

    @app.post("/api/offer", dependencies=[Depends(require_auth)])
    async def webrtc_offer(payload: OfferPayload) -> dict[str, str]:
        if not HAS_AIORTC:
            raise HTTPException(status_code=503, detail="aiortc is not installed on this worker; use /ws/stream or install aiortc")
        if len(pcs) + len(ws_clients) >= MAX_ACTIVE_PEERS:
            raise HTTPException(status_code=429, detail="Too many active peers")
        ice_dicts = payload.ice_servers or _default_ice_servers()
        ice_objs = [
            RTCIceServer(
                urls=item["urls"],
                username=item.get("username"),
                credential=item.get("credential"),
            )
            for item in ice_dicts
            if isinstance(item, dict) and item.get("urls")
        ]
        pc = RTCPeerConnection(configuration=RTCConfiguration(iceServers=ice_objs))
        pcs.add(pc)
        tracks: list[H100VideoTransformTrack] = []

        @pc.on("connectionstatechange")
        async def _on_state() -> None:
            log.info("WebRTC peer state -> %s", pc.connectionState)
            if pc.connectionState in ("failed", "closed", "disconnected"):
                for tr in tracks:
                    tr.stop()
                pcs.discard(pc)
                await pc.close()
                if not pcs and not ws_clients:
                    pipeline.clear_session()
                    log.info("Last peer disconnected; wiped reference & session state from RAM/VRAM")

        @pc.on("track")
        def _on_track(track: Any) -> None:
            if track.kind == "video":
                transformed = H100VideoTransformTrack(track, pipeline)
                tracks.append(transformed)
                pc.addTrack(transformed)

        await pc.setRemoteDescription(RTCSessionDescription(sdp=payload.sdp, type=payload.type))
        answer = await pc.createAnswer()
        await pc.setLocalDescription(answer)
        boosted_sdp = inject_video_bitrate_sdp(pc.localDescription.sdp, pipeline.resolution)
        return {"sdp": boosted_sdp, "type": pc.localDescription.type}

    @app.post("/api/frame", dependencies=[Depends(require_auth)])
    async def process_single_frame(request: Request) -> Response:
        """Diagnostic HTTP single-frame fallback (JPEG in -> JPEG out)."""
        chunks: list[bytes] = []
        total = 0
        async for chunk in request.stream():
            total += len(chunk)
            if total > MAX_FRAME_BYTES:
                raise HTTPException(status_code=413, detail="Frame JPEG exceeds 8 MB limit")
            chunks.append(chunk)
        raw = b"".join(chunks)
        if not raw:
            raise HTTPException(status_code=400, detail="Frame JPEG must be 1 byte..8 MB")
        try:
            check_image_header_dims(raw)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        arr = np.frombuffer(raw, dtype=np.uint8)
        bgr = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if bgr is None or bgr.size == 0:
            raise HTTPException(status_code=400, detail="Invalid JPEG frame")
        loop = asyncio.get_running_loop()
        out = await loop.run_in_executor(None, pipeline.process_frame, bgr)
        ok, enc = cv2.imencode(".jpg", out, [int(cv2.IMWRITE_JPEG_QUALITY), 88])
        if not ok:
            raise HTTPException(status_code=500, detail="JPEG encode failed")
        return Response(content=enc.tobytes(), media_type="image/jpeg")

    @app.post("/api/session/clear", dependencies=[Depends(require_auth)])
    async def clear_session() -> dict[str, Any]:
        for pc in list(pcs):
            await pc.close()
            pcs.discard(pc)
        for ws in list(ws_clients):
            try:
                await ws.close(code=1000, reason="Session cleared")
            except Exception:
                pass
            ws_clients.discard(ws)
        pipeline.clear_session()
        return {"ok": True, "cleared": True}

    @app.on_event("shutdown")
    async def _shutdown() -> None:
        for pc in list(pcs):
            await pc.close()
        pcs.clear()
        pipeline.clear_session()

    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="realX Cloud NVIDIA H100 4K Live Media Server")
    parser.add_argument("--host", default="0.0.0.0", help="Bind address (default 0.0.0.0 inside rented cloud pod)")
    parser.add_argument("--port", type=int, default=8765, help="HTTP/WSS/WebRTC port (default 8765)")
    parser.add_argument("--engine", default=os.environ.get("REALX_CLOUD_ENGINE", "editalive"), choices=VALID_ENGINES)
    parser.add_argument("--resolution", default=os.environ.get("REALX_CLOUD_RES", "4k"), choices=tuple(RESOLUTIONS))
    parser.add_argument("--upscaler", default=os.environ.get("REALX_CLOUD_UPSCALER", "auto"), choices=VALID_UPSCALERS)
    parser.add_argument("--token", default=None, help="Bearer access token (defaults to REALX_CLOUD_TOKEN)")
    args = parser.parse_args()

    import uvicorn

    app = create_app(
        token=args.token,
        engine_id=args.engine,
        resolution=args.resolution,
        upscaler=args.upscaler,
    )
    uvicorn.run(app, host=args.host, port=args.port, log_level="info", ws_max_size=16 * 1024 * 1024)


if __name__ == "__main__":
    main()
