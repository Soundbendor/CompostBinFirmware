# syntax=docker/dockerfile:1.7

# Stage 1: Download pinned int8 NVIDIA Parakeet-TDT-0.6B-v3 and Silero VAD ONNX
# artifacts on the host CPU. ONNX models are architecture-independent, so this
# avoids QEMU and keeps huggingface-hub out of the runtime image.
FROM --platform=$BUILDPLATFORM ghcr.io/astral-sh/uv:python3.14-bookworm-slim AS model

ARG ASR_MODEL_REPO=istupakov/parakeet-tdt-0.6b-v3-onnx
ARG ASR_MODEL_REVISION=8f23f0c03c8761650bdb5b40aaf3e40d2c15f1ce
ARG VAD_MODEL_REPO=istupakov/silero-vad-onnx
ARG VAD_MODEL_REVISION=97001b57f56c1d04527594beeeafa6f5f21466dc

ENV HF_HUB_DISABLE_XET=1 \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=0

RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=cache,target=/root/.cache/huggingface \
    uv venv /tmp/model-venv \
    && uv pip install --python /tmp/model-venv/bin/python \
        huggingface-hub \
    && ASR_MODEL_REPO="${ASR_MODEL_REPO}" \
       ASR_MODEL_REVISION="${ASR_MODEL_REVISION}" \
       VAD_MODEL_REPO="${VAD_MODEL_REPO}" \
       VAD_MODEL_REVISION="${VAD_MODEL_REVISION}" \
       /tmp/model-venv/bin/python - <<'PY' && rm -rf /tmp/model-venv
import json
import os
import shutil
from pathlib import Path

from huggingface_hub import snapshot_download

asr_dir = Path("/out/parakeet-tdt-0.6b-v3")
vad_dir = Path("/out/silero-vad")

snapshot_download(
    repo_id=os.environ["ASR_MODEL_REPO"],
    revision=os.environ["ASR_MODEL_REVISION"],
    local_dir=str(asr_dir),
    allow_patterns=[
        "config.json",
        "vocab.txt",
        "encoder-model.int8.onnx",
        "decoder_joint-model.int8.onnx",
    ],
)

snapshot_download(
    repo_id=os.environ["VAD_MODEL_REPO"],
    revision=os.environ["VAD_MODEL_REVISION"],
    local_dir=str(vad_dir),
    allow_patterns=[
        "config.json",
        "silero_vad.onnx",
    ],
)

for directory in (asr_dir, vad_dir):
    cache_dir = directory / ".cache"
    if cache_dir.exists():
        shutil.rmtree(cache_dir)

for required in (
    "config.json",
    "vocab.txt",
    "encoder-model.int8.onnx",
    "decoder_joint-model.int8.onnx",
):
    if not (asr_dir / required).is_file():
        raise FileNotFoundError(f"Packaged ASR model missing required file: {required}")

for required in ("config.json", "silero_vad.onnx"):
    if not (vad_dir / required).is_file():
        raise FileNotFoundError(f"Packaged VAD model missing required file: {required}")

json.loads((asr_dir / "config.json").read_text(encoding="utf-8"))
json.loads((vad_dir / "config.json").read_text(encoding="utf-8"))
if (asr_dir / "vocab.txt").stat().st_size == 0:
    raise RuntimeError("Packaged ASR vocab.txt is empty")

encoder_size = (asr_dir / "encoder-model.int8.onnx").stat().st_size
if not (500_000_000 < encoder_size < 750_000_000):
    raise RuntimeError(f"Unexpected int8 encoder size: {encoder_size} bytes")

decoder_size = (asr_dir / "decoder_joint-model.int8.onnx").stat().st_size
if not (5_000_000 < decoder_size < 50_000_000):
    raise RuntimeError(f"Unexpected int8 decoder_joint size: {decoder_size} bytes")

vad_size = (vad_dir / "silero_vad.onnx").stat().st_size
if not (500_000 < vad_size < 10_000_000):
    raise RuntimeError(f"Unexpected silero_vad.onnx size: {vad_size} bytes")

print(
    f"Packaged Parakeet-TDT-0.6B-v3 int8: "
    f"encoder={encoder_size / (1024 * 1024):.1f} MiB, "
    f"decoder_joint={decoder_size / (1024 * 1024):.1f} MiB, "
    f"silero_vad={vad_size / (1024 * 1024):.2f} MiB"
)
PY

# Stage 2: Build native C libraries (lgpio, BSEC/bme68x) and locked Python venv.
FROM ghcr.io/astral-sh/uv:python3.14-bookworm AS builder

ARG LGPIO_VERSION=0.2.2
ARG LGPIO_SHA256=b08d8569d6dc8fa91a42ba1e37f620fdcb19d6bf2330e4b7d7301431ddbe124c

WORKDIR /firmware

ENV UV_COMPILE_BYTECODE=0 \
    UV_LINK_MODE=copy \
    UV_NO_DEV=1

RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates \
        portaudio19-dev \
        swig \
        wget \
    && rm -rf /var/lib/apt/lists/*

# Download, verify, compile, and install the pinned lgpio C library.
RUN wget -qO /tmp/lg.tar.gz "https://github.com/joan2937/lg/archive/refs/tags/v${LGPIO_VERSION}.tar.gz" \
    && echo "${LGPIO_SHA256}  /tmp/lg.tar.gz" | sha256sum -c - \
    && tar -xzf /tmp/lg.tar.gz -C /tmp \
    && make -C "/tmp/lg-${LGPIO_VERSION}" \
    && make -C "/tmp/lg-${LGPIO_VERSION}" install \
    && ldconfig \
    && rm -rf /tmp/lg.tar.gz "/tmp/lg-${LGPIO_VERSION}"

# Install locked runtime + Raspberry Pi GPIO dependencies.
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --locked --no-install-project --extra pi

# Build vendored BSEC/bme68x into a wheel in an isolated build venv so neither
# setuptools nor the 38 MB BSEC vendor tree enters the runtime image.
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=bme68x-python-library-bsec2.6.1.0,target=/mnt/bme68x-src \
    cp -r /mnt/bme68x-src /tmp/bme68x-src \
    && uv venv /tmp/build-venv \
    && uv pip install --python /tmp/build-venv/bin/python setuptools==81.0.0 wheel \
    && (cd /tmp/bme68x-src && BSEC2=64 /tmp/build-venv/bin/python setup.py bdist_wheel --dist-dir /tmp/wheels) \
    && uv pip install --python /firmware/.venv/bin/python --no-cache --no-deps /tmp/wheels/bme68x-*.whl \
    && rm -rf /tmp/bme68x-src /tmp/build-venv /tmp/wheels

# Install the prebuilt ARM64 Python 3.14 pyrealsense2 extension into the venv.
COPY dependencies/realsense/pyrealsense2.cpython-314-aarch64-linux-gnu.so \
     /firmware/.venv/lib/python3.14/site-packages/pyrealsense2.cpython-314-aarch64-linux-gnu.so

# Stage 3: Minimal ARM64 runtime image.
FROM python:3.14-slim-bookworm AS runtime

WORKDIR /firmware

RUN apt-get update && apt-get install -y --no-install-recommends \
        alsa-utils \
        ca-certificates \
        libportaudio2 \
        libusb-1.0-0 \
        network-manager \
        wireless-tools \
    && rm -rf /var/lib/apt/lists/*

# Install native shared libraries (liblgpio + librealsense2) into /usr/local/lib.
COPY --from=builder /usr/local/lib/liblgpio.so* /usr/local/lib/
COPY dependencies/realsense/librealsense2.so.2.57 /usr/local/lib/librealsense2.so.2.57
RUN ldconfig

# Copy the locked virtual environment and packaged ONNX ASR + Silero VAD models.
COPY --from=builder /firmware/.venv /firmware/.venv
ENV ASR_MODEL_PATH=/firmware/models/parakeet-tdt-0.6b-v3 \
    VAD_MODEL_PATH=/firmware/models/silero-vad
COPY --from=model /out/parakeet-tdt-0.6b-v3 /firmware/models/parakeet-tdt-0.6b-v3
COPY --from=model /out/silero-vad /firmware/models/silero-vad

# Copy runtime audio prompts and application source (without tests).
COPY media /firmware/media
COPY src /firmware/src
RUN rm -rf /firmware/src/tests

# Verify audio DSP decoding, native shared libraries, and offline ONNX ASR + VAD loading on ARM64.
RUN --mount=type=bind,source=src/tests/smoke/test_audio_decoder.py,target=/tmp/test_audio_decoder.py \
    PYTHONPATH=/firmware/src /firmware/.venv/bin/python3 /tmp/test_audio_decoder.py \
    && PYTHONPATH=/firmware/src /firmware/.venv/bin/python3 -c "\
import ctypes, tempfile, wave, balena, bluez_peripheral, bme68x, gpiod, httpx, numpy, onnx_asr, onnxruntime, PIL, pyaudio, pyrealsense2; \
ctypes.CDLL('liblgpio.so.1'); \
from drivers.sensors.AudioTranscriber import AudioTranscriber; \
t = AudioTranscriber('/firmware/models/parakeet-tdt-0.6b-v3', '/firmware/models/silero-vad'); \
with tempfile.NamedTemporaryFile(suffix='.wav') as tmp: \
    w = wave.open(tmp.name, 'wb'); w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000); w.writeframes(b'\x00\x00' * 16000); w.close(); \
    assert t.transcribe(tmp.name) == ''"

COPY entrypoint.sh /firmware/entrypoint.sh
RUN chmod +x /firmware/entrypoint.sh

ENTRYPOINT ["/firmware/entrypoint.sh"]

ENV PATH="/firmware/.venv/bin:$PATH"

LABEL io.balena.contract.requires="[]"

WORKDIR /firmware/src
CMD ["/firmware/.venv/bin/python", "-u", "main.py"]
