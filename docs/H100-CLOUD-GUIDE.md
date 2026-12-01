# realX Cloud NVIDIA H100 (80 GB) — Verified 4K Full-Body Live Streaming Guide

Run **photorealistic full-body live swapping up to true 4K (`3840×2160`)** from any laptop with **no local NVIDIA GPU**, by streaming your webcam over encrypted **WSS 4K / WebRTC** to a rented **NVIDIA H100 80 GB** GPU pod on **RunPod** or **Vast.ai**.

> **How to test cheaply first (under \$0.50 total):**
> Before booking long hours, rent an on-demand H100 for 15 minutes (~**\$0.50–\$0.75** on Vast.ai/RunPod). `setup_h100.sh` automatically runs `cloud_gpu/selftest_h100.py --require-gpu` to prove your GPU, neural swap weights, and true `3840×2160` neural 4K upscaler all pass before you even open a video call!

---

## 1. What Runs on the H100 (Exact Audited Stack)

| Component | Upstream Project | Role | Resolution & Speed on H100 80 GB | License |
| --- | --- | --- | --- | --- |
| **Full-Body Neural Swap** | [`GVCLab/EditaLive`](https://github.com/GVCLab/EditaLive) (`Wan2.2-Animate-14B` + Flash-VAED + YOLOv10m/ViTPose-H) | True neural full-body, clothes, hair, hands, mouth & expression swap | Native `832×480` FP8 (~38 GB VRAM, ~14.5 FPS) | Academic Research |
| **Fast Portrait / Upper-Body** | [`GVCLab/PersonaLive`](https://github.com/GVCLab/PersonaLive) | Faster single-photo portrait/upper-body streaming (~12 GB VRAM) | Native `512×512` FP16 (~16–20 FPS) | Apache-2.0 |
| **Neural 4K Super-Resolution** | [`xinntao/Real-ESRGAN`](https://github.com/xinntao/Real-ESRGAN) (`realesr-general-x4v3.pth` via `spandrel` FP16) | Real-time 4× neural super-resolution on H100 Tensor Cores (~6–10 ms/frame) | Exact **`3840×2160` (4K UHD)** | BSD-3-Clause |
| **Transport** | Encrypted **WSS Binary Stream (`/ws/stream`)** + **WebRTC (`/api/offer`)** | Works out of the box through RunPod's HTTPS Proxy (`*.proxy.runpod.net`) with zero UDP/TURN issues | 720p / 1080p / **4K** | MIT |

> **Why separate Python environments matter:** `EditaLive` is audited on `torch==2.6.0` + `diffusers==0.37.0`, whereas `PersonaLive` requires `torch==2.1.0` + `diffusers==0.27.0`. `cloud_gpu/setup_h100.sh` installs each engine in its own isolated venv under `/workspace/venvs/` so they **never** conflict.

---

## 2. Rent & Launch Your NVIDIA H100 Pod (5 Minutes)

### Option A: RunPod (Easiest — Built-in HTTPS/WSS Proxy, Zero Firewall Setup)
1. Go to [RunPod Pods](https://www.runpod.io/console/pods) → **Deploy**.
2. Select **1× H100 SXM** or **1× H100 PCIe** (80 GB VRAM, ~\$1.99–\$3.49/hr on-demand).
3. Choose template: **RunPod PyTorch 2.4+ (CUDA 12.4, Ubuntu 22.04)**.
4. Click **Edit Template**:
   - **Volume Disk (`/workspace`):** `100 GB` (holds Wan2.2-Animate-14B + EditaLive LoRAs + Real-ESRGAN 4K weights persistently so you never re-download!).
   - **Expose HTTP Ports:** add **`8765`**.
5. Deploy, open the **Web Terminal** (or SSH), and run:
   ```bash
   cd /workspace
   git clone -b photoreal-fullbody-cpu https://github.com/xtruck/realX.git
   cd /workspace/realX
   bash cloud_gpu/setup_h100.sh --engine editalive
   ```
   *(Or use `--engine personalive` for Apache-2.0 fast upper-body, or `--engine all` to install both.)*
6. Watch the automatic **Pre-Flight Self-Test (`[5/5]`)** print:
   `PASS: realX Cloud GPU pipeline verified at 3840x2160 (4K)!`
7. Start the live server:
   ```bash
   /workspace/start_h100.sh
   ```
8. Copy:
   - Your **Pod HTTPS URL** from RunPod's **Connect → HTTP Service [Port 8765]**:
     `https://<your-pod-id>-8765.proxy.runpod.net`
   - Your private **Pod Access Token** printed at the end of `setup_h100.sh` (also saved in `/workspace/.realx_cloud_token`).

### Option B: Vast.ai (Lowest Hourly Price, ~\$1.50–\$2.20/hr)
1. Pick an **NVIDIA H100 80 GB** host with **100+ GB disk**, **500+ Mbps upload/download**, and a **CUDA 12.4 PyTorch Ubuntu** image.
2. Expose port `8765` (or forward it over SSH: `ssh -L 8765:127.0.0.1:8765 root@<vast-ip> -p <ssh-port>` and connect to `http://127.0.0.1:8765` from `/cloud`!).
3. Run the exact same `setup_h100.sh` and `/workspace/start_h100.sh` commands above.

---

## 3. Connect From Your Laptop & Stream in 4K to Zoom / Google Meet / Teams

1. Start realX locally on your laptop:
   ```powershell
   realx serve
   ```
2. Open the local studio URL printed in your terminal and click **☁️ Cloud H100 GPU** (top-right, `/cloud`).
3. Paste your **Pod URL** and **Pod Access Token**, leave Transport on **Auto**, and click **Check H100 Pod**.
   - Verify the HUD displays your **NVIDIA H100 80GB**, **`ready`**, and **`4K (Neural 4K)`**.
4. Choose your reference photo, tick both consent boxes, select **4K (3840×2160)**, and click **🚀 Start Live H100 Stream**.
5. Click **📡 Clean OBS Stage** (hides all controls; press `Esc` to return):
   - In **OBS Studio**: **Settings → Video → Base/Output Resolution = `3840×2160`** (or `1920×1080` for Zoom/Meet).
   - Add a **Window Capture** of the realX Chrome window, then click **Start Virtual Camera**.
   - Select **OBS Virtual Camera** inside Zoom, Google Meet, Microsoft Teams, or Discord!

---

## 4. Safety, Privacy & Cost Control

- **RAM/VRAM-only:** Neither your reference photo nor live frames are ever saved to disk on the pod. Clicking **Stop & Wipe GPU** or closing the tab immediately wipes RAM/VRAM.
- **Zero unlabelled output:** A visible `Virtual face | Cloud H100 (4K)` badge is burned directly into every output frame on the GPU and guarded in the browser.
- **Stop your pod when done!** Always **Stop** (or terminate) your RunPod/Vast.ai pod right after your call so you stop paying hourly GPU billing (keep the `/workspace` volume if you want instant 10-second restarts next time!).
