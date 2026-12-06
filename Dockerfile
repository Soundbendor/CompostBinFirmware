#code/Dockerfile
FROM ghcr.io/astral-sh/uv:python3.14-bookworm

# Copy our code to the firmware directory
WORKDIR /firmware

# Update apt sources
RUN apt-get update

# Enable bytecode compilation
ENV UV_COMPILE_BYTECODE=1

# Copy from the cache instead of linking since it's a mounted volume
ENV UV_LINK_MODE=copy

# Omit development dependencies
ENV UV_NO_DEV=1

# Ensure installed tools can be executed out of the box
ENV UV_TOOL_BIN_DIR=/usr/local/bin

# Install apt dependencies
RUN apt-get -y install portaudio19-dev \
                       python3-pyaudio \
                       ffmpeg \
                       alsa-utils \
                       libbluetooth-dev \
                       network-manager \
                       wireless-tools \
                       swig \
                       unzip \
                       wget

# Download, compile, and install the lgpio C library from source
RUN wget https://github.com/joan2937/lg/archive/master.zip \
    && unzip master.zip \
    && cd lg-master \
    && make \
    && make install \
    && ldconfig \
    && cd .. \
    && rm -rf master.zip lg-master

# Ensure installed tools can be executed out of the box
ENV UV_TOOL_BIN_DIR=/usr/local/bin

# Install the project's dependencies using the lockfile and settings
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --locked --no-install-project --extra pi

# Exercise the native decoder on the target architecture before packaging models.
COPY src/tests/smoke/test_audio_decoder.py /tmp/test_audio_decoder.py
RUN /firmware/.venv/bin/python3 /tmp/test_audio_decoder.py

# Compile BSEC library into a wheel without leaving setuptools or vendor sources in runtime
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=bme68x-python-library-bsec2.6.1.0,target=/mnt/bme68x-src \
    cp -r /mnt/bme68x-src /tmp/bme68x-src \
    && uv venv /tmp/build-venv \
    && uv pip install --python /tmp/build-venv/bin/python setuptools==81.0.0 wheel \
    && (cd /tmp/bme68x-src && BSEC2=64 /tmp/build-venv/bin/python setup.py bdist_wheel --dist-dir /tmp/wheels) \
    && uv pip install --python /firmware/.venv/bin/python --no-cache --no-deps /tmp/wheels/bme68x-*.whl \
    && rm -rf /tmp/bme68x-src /tmp/build-venv /tmp/wheels

# Package a fixed model snapshot. Runtime transcription never downloads models.
ARG WHISPER_MODEL_REVISION=d1d751a5f8271d482d14ca55d9e2deeebbae577f
ENV WHISPER_MODEL_PATH=/firmware/models/faster-whisper-small.en
RUN /firmware/.venv/bin/python3 -c "import os; from huggingface_hub import snapshot_download; snapshot_download(repo_id='Systran/faster-whisper-small.en', revision=os.environ['WHISPER_MODEL_REVISION'], local_dir=os.environ['WHISPER_MODEL_PATH'], allow_patterns=['config.json', 'model.bin', 'tokenizer.json', 'vocabulary.*'])"

# Install native RealSense libraries into standard loader and site-packages paths
COPY dependencies/realsense/librealsense2.so.2.57 /usr/local/lib/librealsense2.so.2.57
COPY dependencies/realsense/pyrealsense2.cpython-314-aarch64-linux-gnu.so /firmware/.venv/lib/python3.14/site-packages/pyrealsense2.cpython-314-aarch64-linux-gnu.so
RUN ldconfig

COPY media /firmware/media
COPY src /firmware/src

# Reset the entrypoint, don't invoke `uv`
ENTRYPOINT []

ENV PATH="/firmware/.venv/bin:$PATH"

LABEL io.balena.contract.requires="[]"

WORKDIR  /firmware/src
