# syntax=docker/dockerfile:1.7

# Stage 1: Download and pre-quantize Whisper small.en to int8 on the host CPU.
# CTranslate2 model artifacts are architecture-independent, so this avoids QEMU
# and eliminates duplicate Hugging Face Xet caches from the final image.
FROM --platform=$BUILDPLATFORM ghcr.io/astral-sh/uv:python3.14-bookworm-slim AS model

ARG WHISPER_SOURCE_REPO=openai/whisper-small.en
ARG WHISPER_SOURCE_REVISION=e8727524f962ee844a7319d92be39ac1bd25655a

ENV HF_HUB_DISABLE_XET=1 \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=0

RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=cache,target=/root/.cache/huggingface \
    uv venv /tmp/model-venv \
    && uv pip install --python /tmp/model-venv/bin/python \
        --index-url https://download.pytorch.org/whl/cpu \
        torch \
    && uv pip install --python /tmp/model-venv/bin/python \
        ctranslate2==4.8.2 \
        huggingface-hub \
        safetensors \
        transformers \
    && WHISPER_SOURCE_REPO="${WHISPER_SOURCE_REPO}" \
       WHISPER_SOURCE_REVISION="${WHISPER_SOURCE_REVISION}" \
       /tmp/model-venv/bin/python - <<'PY' && rm -rf /tmp/model-venv /tmp/whisper-src
import os
import shutil
from pathlib import Path

from ctranslate2.converters import TransformersConverter
from huggingface_hub import snapshot_download
from transformers import AutoTokenizer

src_dir = Path("/tmp/whisper-src")
out_dir = Path("/out/faster-whisper-small.en")

snapshot_download(
    repo_id=os.environ["WHISPER_SOURCE_REPO"],
    revision=os.environ["WHISPER_SOURCE_REVISION"],
    local_dir=str(src_dir),
    allow_patterns=[
        "*.json",
        "model.safetensors",
        "vocab.*",
        "merges.txt",
    ],
)

if not (src_dir / "tokenizer.json").is_file():
    AutoTokenizer.from_pretrained(str(src_dir)).save_pretrained(str(src_dir))

copy_files = [
    name
    for name in ("tokenizer.json", "preprocessor_config.json")
    if (src_dir / name).is_file()
]
TransformersConverter(str(src_dir), copy_files=copy_files).convert(
    str(out_dir),
    quantization="int8",
    force=True,
)

cache_dir = out_dir / ".cache"
if cache_dir.exists():
    shutil.rmtree(cache_dir)

for required in ("model.bin", "config.json", "tokenizer.json"):
    if not (out_dir / required).is_file():
        raise FileNotFoundError(f"Converted model missing required file: {required}")
if not list(out_dir.glob("vocabulary.*")):
    raise FileNotFoundError("Converted model missing vocabulary.*")

model_size = (out_dir / "model.bin").stat().st_size
if not (150_000_000 < model_size < 300_000_000):
    raise RuntimeError(f"Unexpected int8 model.bin size: {model_size} bytes")
print(f"Packaged int8 Whisper model.bin: {model_size / (1024 * 1024):.1f} MiB")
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

# Copy the locked virtual environment and pre-quantized int8 Whisper model.
COPY --from=builder /firmware/.venv /firmware/.venv
ENV WHISPER_MODEL_PATH=/firmware/models/faster-whisper-small.en
COPY --from=model /out/faster-whisper-small.en /firmware/models/faster-whisper-small.en

# Copy runtime audio prompts and application source (without tests).
COPY media /firmware/media
COPY src /firmware/src
RUN rm -rf /firmware/src/tests

# Verify PyAV decoding, native shared libraries, and offline int8 Whisper loading on ARM64.
RUN --mount=type=bind,source=src/tests/smoke/test_audio_decoder.py,target=/tmp/test_audio_decoder.py \
    /firmware/.venv/bin/python3 /tmp/test_audio_decoder.py \
    && PYTHONPATH=/firmware/src /firmware/.venv/bin/python3 -c "\
import ctypes, balena, bluez_peripheral, bme68x, gpiod, httpx, numpy, PIL, pyaudio, pyrealsense2; \
ctypes.CDLL('liblgpio.so.1'); \
from drivers.sensors.AudioTranscriber import AudioTranscriber; \
AudioTranscriber('/firmware/models/faster-whisper-small.en')"

COPY entrypoint.sh /firmware/entrypoint.sh
RUN chmod +x /firmware/entrypoint.sh

ENTRYPOINT ["/firmware/entrypoint.sh"]

ENV PATH="/firmware/.venv/bin:$PATH"

LABEL io.balena.contract.requires="[]"

WORKDIR /firmware/src
CMD ["/firmware/.venv/bin/python", "-u", "main.py"]
