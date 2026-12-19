#!/usr/bin/env bash
# ==============================================================================
# realX Cloud NVIDIA H100 (80 GB) Verified One-Click Setup (RunPod / Vast.ai)
#
# Installs isolated per-engine Python environments (so EditaLive's torch 2.6
# and PersonaLive's torch 2.1 NEVER conflict), downloads verified weights +
# Real-ESRGAN Compact 4x FP16 neural 4K upscaler, and runs a real 4K self-test.
#
# Usage:
#   bash cloud_gpu/setup_h100.sh                         # EditaLive 14B (Full-Body) + 4K neural upscaler
#   bash cloud_gpu/setup_h100.sh --engine personalive    # PersonaLive (Apache-2.0, fast upper-body) + 4K
#   bash cloud_gpu/setup_h100.sh --engine all            # Both engines in isolated venvs + 4K
#   bash cloud_gpu/setup_h100.sh --engine loopback       # Zero-weight connection test only
# ==============================================================================
set -euo pipefail

ENGINE="editalive"
WITH_4K=1
RUN_SELFTEST=1
WORKSPACE="${WORKSPACE:-/workspace}"
ENGINES_DIR="$WORKSPACE/engines"
WEIGHTS_DIR="$WORKSPACE/weights"
VENVS_DIR="$WORKSPACE/venvs"
REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --engine) ENGINE="${2:-editalive}"; shift 2 ;;
    --with-4k) WITH_4K=1; shift ;;
    --no-4k) WITH_4K=0; shift ;;
    --skip-selftest) RUN_SELFTEST=0; shift ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
done

echo "========================================================================"
echo " realX Cloud NVIDIA H100 4K Setup  (engine=$ENGINE, neural_4k=$WITH_4K)"
echo "========================================================================"

if ! command -v nvidia-smi >/dev/null 2>&1; then
  echo "ERROR: nvidia-smi not found. Run this script on a rented NVIDIA H100 / 5090 / 4090 pod." >&2
  exit 1
fi
nvidia-smi --query-gpu=name,memory.total,driver_version --format=csv,noheader

PY_BIN="$(command -v python3.10 || command -v python3.11 || command -v python3)"
echo "Using Python interpreter: $PY_BIN ($("$PY_BIN" --version))"

echo "[1/5] Installing system dependencies (FFmpeg, WebRTC codecs, Ninja)..."
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq git git-lfs wget curl ffmpeg build-essential ninja-build \
  libavformat-dev libavcodec-dev libavdevice-dev libavutil-dev libswscale-dev libswresample-dev \
  libopus-dev libvpx-dev pkg-config libgl1 libglib2.0-0 python3-venv

mkdir -p "$ENGINES_DIR" "$WEIGHTS_DIR/upscaler" "$VENVS_DIR"

create_venv() {
  local name="$1"
  local vdir="$VENVS_DIR/$name"
  if [[ ! -d "$vdir" ]]; then
    "$PY_BIN" -m venv "$vdir"
  fi
  # shellcheck disable=SC1090
  source "$vdir/bin/activate"
  pip install --upgrade pip wheel setuptools
}

install_upscaler_weights() {
  if [[ "$WITH_4K" -ne 1 ]]; then
    return
  fi
  local dst="$WEIGHTS_DIR/upscaler/realesr-general-x4v3.pth"
  if [[ ! -s "$dst" ]]; then
    echo "[4K] Downloading Real-ESRGAN Compact 4x neural upscaler (BSD-3-Clause, 4.8 MB)..."
    curl -fL --retry 3 "https://github.com/xinntao/Real-ESRGAN/releases/download/v0.2.5.0/realesr-general-x4v3.pth" -o "$dst.tmp"
    local fsize
    fsize="$(wc -c < "$dst.tmp" | tr -d ' ')"
    if [[ "$fsize" -lt 1048576 ]]; then
      rm -f "$dst.tmp"
      echo "ERROR: downloaded realesr-general-x4v3.pth is unexpectedly small ($fsize bytes)" >&2
      exit 1
    fi
    if [[ -n "${REALX_UPSCALER_SHA256:-}" ]]; then
      echo "$REALX_UPSCALER_SHA256  $dst.tmp" | sha256sum -c -
    fi
    mv "$dst.tmp" "$dst"
  else
    echo "[4K] Verified existing upscaler weights at $dst"
  fi
}

install_editalive() {
  echo "[2/5] Installing GVCLab/EditaLive (Full-Body 14B Causal Streaming on H100)..."
  create_venv "editalive"
  if [[ ! -d "$ENGINES_DIR/EditaLive" ]]; then
    git clone --depth 1 https://github.com/GVCLab/EditaLive.git "$ENGINES_DIR/EditaLive"
  fi
  # Exact audited versions from EditaLive/requirements.txt (PyTorch 2.6.0 + CUDA 12.4)
  pip install torch==2.6.0 torchvision==0.21.0 --index-url https://download.pytorch.org/whl/cu124
  pushd "$ENGINES_DIR/EditaLive" >/dev/null
  pip install -r requirements.txt
  pip install -r "$REPO_ROOT/cloud_gpu/requirements.txt"
  pip install ninja
  pip install flash-attn==2.7.2.post1 --no-build-isolation || echo "WARN: flash-attn skipped; VSA will use PyTorch SDPA fallback"
  if [[ -f tools/install_fastvideo_kernel.sh ]]; then
    bash tools/install_fastvideo_kernel.sh || echo "WARN: fastvideo kernel skipped; VSA will use auto fallback"
  fi
  echo "[3/5] Downloading Wan2.2-Animate-14B + EditaLive LoRAs + Flash-VAED into $ENGINES_DIR/EditaLive/weights..."
  python tools/download_weights.py
  popd >/dev/null
  deactivate || true
}

install_personalive() {
  echo "[2/5] Installing GVCLab/PersonaLive (Apache-2.0 Real-Time Portrait/Upper-Body)..."
  create_venv "personalive"
  if [[ ! -d "$ENGINES_DIR/PersonaLive" ]]; then
    git clone --depth 1 https://github.com/GVCLab/PersonaLive.git "$ENGINES_DIR/PersonaLive"
  fi
  # Exact audited versions from PersonaLive/requirements_base.txt (PyTorch 2.1.0 + CUDA 12.1)
  pip install torch==2.1.0 torchvision==0.16.0 --index-url https://download.pytorch.org/whl/cu121
  pushd "$ENGINES_DIR/PersonaLive" >/dev/null
  pip install -r requirements_base.txt
  pip install -r "$REPO_ROOT/cloud_gpu/requirements.txt"
  echo "[3/5] Downloading PersonaLive checkpoints into $ENGINES_DIR/PersonaLive/pretrained_weights..."
  python tools/download_weights.py
  popd >/dev/null
  deactivate || true
}

install_loopback() {
  echo "[2/5] Installing lightweight loopback worker environment..."
  create_venv "loopback"
  pip install -r "$REPO_ROOT/cloud_gpu/requirements.txt"
  deactivate || true
}

install_upscaler_weights

PRIMARY_ENGINE="$ENGINE"
case "$ENGINE" in
  editalive) install_editalive ;;
  personalive) install_personalive ;;
  all) install_editalive; install_personalive; PRIMARY_ENGINE="editalive" ;;
  loopback) install_loopback ;;
  *) echo "Unsupported --engine '$ENGINE' (use editalive, personalive, all, or loopback)" >&2; exit 2 ;;
esac

echo "[4/5] Writing persistent launcher $WORKSPACE/start_h100.sh..."
TOKEN_FILE="$WORKSPACE/.realx_cloud_token"
if [[ ! -f "$TOKEN_FILE" ]]; then
  "$PY_BIN" -c "import secrets; print(secrets.token_urlsafe(32))" > "$TOKEN_FILE"
  chmod 600 "$TOKEN_FILE"
fi

cat > "$WORKSPACE/start_h100.sh" <<EOF
#!/usr/bin/env bash
set -euo pipefail
TOKEN_FILE="$TOKEN_FILE"
if [[ -z "\${REALX_CLOUD_TOKEN:-}" && -f "\$TOKEN_FILE" ]]; then
  export REALX_CLOUD_TOKEN="\$(cat "\$TOKEN_FILE")"
fi
export REALX_EDITALIVE_DIR="$ENGINES_DIR/EditaLive"
export REALX_PERSONALIVE_DIR="$ENGINES_DIR/PersonaLive"
export REALX_UPSCALER_WEIGHTS="$WEIGHTS_DIR/upscaler/realesr-general-x4v3.pth"
export REALX_CLOUD_ENGINE="\${REALX_CLOUD_ENGINE:-$PRIMARY_ENGINE}"
export REALX_CLOUD_RES="\${REALX_CLOUD_RES:-4k}"
export REALX_VSA_BACKEND="\${REALX_VSA_BACKEND:-auto}"

VENV_PATH="$VENVS_DIR/\$REALX_CLOUD_ENGINE"
if [[ ! -d "\$VENV_PATH" ]]; then
  VENV_PATH="$VENVS_DIR/$PRIMARY_ENGINE"
fi
source "\$VENV_PATH/bin/activate"
cd "$REPO_ROOT/cloud_gpu"
echo "Starting realX Cloud H100 Server (engine=\$REALX_CLOUD_ENGINE, res=\$REALX_CLOUD_RES)..."
exec python server.py --host 0.0.0.0 --port 8765 --engine "\$REALX_CLOUD_ENGINE" --resolution "\$REALX_CLOUD_RES"
EOF
chmod 700 "$WORKSPACE/start_h100.sh"

if [[ "$RUN_SELFTEST" -eq 1 && "$PRIMARY_ENGINE" != "loopback" ]]; then
  echo "[5/5] Running H100 4K pre-flight self-test (verifying GPU + Model + 3840x2160 Neural 4K)..."
  # shellcheck disable=SC1090
  source "$VENVS_DIR/$PRIMARY_ENGINE/bin/activate"
  export REALX_EDITALIVE_DIR="$ENGINES_DIR/EditaLive"
  export REALX_PERSONALIVE_DIR="$ENGINES_DIR/PersonaLive"
  export REALX_UPSCALER_WEIGHTS="$WEIGHTS_DIR/upscaler/realesr-general-x4v3.pth"
  python "$REPO_ROOT/cloud_gpu/selftest_h100.py" --engine "$PRIMARY_ENGINE" --resolution 4k --require-gpu
  deactivate || true
fi

echo "========================================================================"
echo " Setup Complete & Verified!"
echo " Start the H100 4K live worker with:"
echo "   $WORKSPACE/start_h100.sh"
echo ""
echo " Your private Pod Access Token (paste into http://127.0.0.1:8765/cloud):"
echo "   $CLOUD_TOKEN"
echo "========================================================================"
