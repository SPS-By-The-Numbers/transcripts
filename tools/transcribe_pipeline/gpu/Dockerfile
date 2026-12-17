#syntax=docker/dockerfile:1.4

# WhisperX and its models, for a rented vast.ai GPU. The home server drives it over
# SSH (see ../sps_transcribe/gpu.py), so it contains no code or credentials of ours.

# Only Python is needed here. The torch wheels bring their own CUDA libraries.
FROM python:3.12-slim-trixie AS whisperx

# vast.ai's SSH setup expects bash, and is quicker with the server already installed.
RUN <<EOF
  set -e
  apt-get -y update
  apt-get -y install --no-install-recommends ffmpeg curl ca-certificates openssh-server procps tmux rsync
  rm -rf /var/lib/apt/lists/*
EOF

ARG WHISPERX_VERSION=3.8.6
RUN <<EOF
  set -e
  python -m venv /workspace/venv/whisperx
  /workspace/venv/whisperx/bin/pip install --no-cache-dir whisperx==${WHISPERX_VERSION}
EOF

# Pull requests build only up to here, as they cannot have the Hugging Face token.
FROM whisperx

# Put the models in the image. The second run is what happens in production, offline
# and without a token, so a model missing from the image fails the build instead.
COPY prime_model.mp4 /tmp/
RUN --mount=type=secret,id=HF_TOKEN <<EOF
  set -e
  . /workspace/venv/whisperx/bin/activate
  prime() {
    whisperx --model=large-v3-turbo --language=en --threads=4 --diarize --output_format=json \
      --compute_type=int8 --device=cpu --output_dir=/tmp/prime "$@" -- /tmp/prime_model.mp4
  }
  prime --hf_token="$(cat /run/secrets/HF_TOKEN)"
  rm /tmp/prime/prime_model.json
  HF_HUB_OFFLINE=1 prime
  test -s /tmp/prime/prime_model.json
  rm -rf /tmp/prime /tmp/prime_model.mp4
EOF
