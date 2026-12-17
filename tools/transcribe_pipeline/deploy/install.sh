#!/bin/bash
# Installs or updates the pipeline on the home server. Run as root from a copy of
# tools/transcribe_pipeline. Safe to run again. Does not enable the timer.
set -euo pipefail
cd "$(dirname "$0")/.."

DENO_VERSION=v2.9.9
DENO_SHA256=038787cef2029b4c8260abfea17bbfd7b7af2d62e023d4d629d0006848c36df1

NAME=sps-transcribe
APP=/opt/$NAME
CONF=/etc/$NAME
YTDLP=/var/lib/$NAME-ytdlp

[[ $EUID == 0 ]] || { echo "run as root" >&2; exit 1; }
[[ $(uname -m) == aarch64 ]] || { echo "the pinned deno is for aarch64" >&2; exit 1; }

apt-get update -q
apt-get install -yq --no-install-recommends ffmpeg python3-venv unzip curl openssh-client

# No password, no shell, no home directory, no extra groups.
id -u $NAME >/dev/null 2>&1 || useradd --system --user-group --no-create-home \
  --home-dir /nonexistent --shell /usr/sbin/nologin $NAME

# Code and the venv that sees the vast.ai key belong to root.
install -d -m 755 $APP $APP/bin
rm -rf $APP/sps_transcribe
cp -r sps_transcribe requirements.txt requirements-fetch.txt $APP/
find $APP/sps_transcribe -name __pycache__ -prune -exec rm -rf {} +
[[ -x $APP/venv/bin/python ]] || python3 -m venv $APP/venv
$APP/venv/bin/pip install -q --disable-pip-version-check -r requirements.txt
chown -R root:root $APP
chmod -R u=rwX,go=rX $APP

if [[ "$(/usr/local/bin/deno --version 2>/dev/null | head -1)" != "deno ${DENO_VERSION#v} "* ]]; then
  temp=$(mktemp -d)
  trap 'rm -rf "$temp"' EXIT
  curl -fsSL -o "$temp/deno.zip" \
    "https://github.com/denoland/deno/releases/download/$DENO_VERSION/deno-aarch64-unknown-linux-gnu.zip"
  echo "$DENO_SHA256  $temp/deno.zip" | sha256sum -c -
  unzip -q "$temp/deno.zip" -d "$temp"
  install -m 755 "$temp/deno" /usr/local/bin/deno
fi

# yt-dlp has its own venv because it updates itself as the service user.
install -d -m 700 -o $NAME -g $NAME $YTDLP
[[ -x $YTDLP/venv/bin/python ]] || (cd / && runuser -u $NAME -- python3 -m venv $YTDLP/venv)

# systemd reads these as root and hands each service only the ones it lists.
install -d -m 700 $CONF/credentials
for name in api_auth_code vast_api_key hf_token healthcheck_url; do
  [[ -e $CONF/credentials/$name ]] || install -m 600 /dev/null $CONF/credentials/$name
done
[[ -e $CONF/env ]] || install -m 644 /dev/null $CONF/env

install -m 644 deploy/*.service deploy/*.timer /etc/systemd/system/
install -d /etc/systemd/system/sps-.service.d
install -m 644 deploy/sps-.service.d/sandbox.conf /etc/systemd/system/sps-.service.d/
systemctl daemon-reload
systemctl start sps-ytdlp-update.service
echo "installed"
