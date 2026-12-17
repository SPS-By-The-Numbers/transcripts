"""Runs WhisperX on a rented vast.ai machine, driven over SSH.

The machine gets audio and gives back JSON and logs. It never holds credentials
for the queue, YouTube, or our vast.ai account.
"""

import contextlib
import json
import logging
import math
import pathlib
import shlex
import subprocess
import tempfile
import time

from . import config
from .store import write_atomic
from .vast import VastError, ssh_addresses

logger = logging.getLogger(__name__)

# Marks machines as ours. Anything with this label that a run did not start is a leftover.
LABEL = "sps-transcribe-pi"
DISK_GB = 40
JOB_ROOT = "/workspace/job"

BOOT_TIMEOUT_S = 20 * 60
MAX_BOOT_ATTEMPTS = 3
POLL_S = 30
LOST_AFTER_FAILED_POLLS = 10

# Runs take about a tenth of the audio's length. These leave a wide margin.
BUDGET_SPEED = 5
TIMEOUT_SPEED = 3
MAX_SESSION_S = 9 * 3600

# Longer audio gets a machine with more memory.
LONG_AUDIO_S = 3 * 3600


class TranscriptionFailed(Exception):
    """WhisperX ran and did not produce a usable transcript."""


class HostLost(Exception):
    """The machine stopped responding."""


class NoMachine(Exception):
    """Could not get a working machine."""


def session_seconds(durations):
    work = sum(d / BUDGET_SPEED + 5 * 60 for d in durations)
    return int(min(BOOT_TIMEOUT_S + work + 30 * 60, MAX_SESSION_S))


def timeout_seconds(duration):
    return int(duration / TIMEOUT_SPEED + 15 * 60)


def reap(vast):
    """Destroys every machine of ours. Runs never overlap, so any that exist are leftovers."""
    for instance in vast.instances(LABEL):
        logger.warning("destroying leftover instance %s", instance["id"])
        vast.destroy(instance["id"])


def onstart_script(public_key, lifetime_s):
    """Authorizes our key, and makes the machine destroy itself if we never come back.

    CONTAINER_API_KEY is set by vast.ai and can only control this one machine.
    """
    destroy = (
        'curl -sS -X DELETE -H "Authorization: Bearer $CONTAINER_API_KEY" '
        "-H 'Content-Type: application/json' -d '{}' "
        '"https://console.vast.ai/api/v0/instances/$CONTAINER_ID/"')
    return (
        "mkdir -p /root/.ssh; chmod 700 /root/.ssh; touch /root/.no_auto_tmux; "
        f"echo {shlex.quote(public_key)} >> /root/.ssh/authorized_keys; "
        "chmod 600 /root/.ssh/authorized_keys; "
        f"(sleep {int(lifetime_s)}; while true; do {destroy}; sleep 60; done) "
        ">/root/self_destruct.log 2>&1 &")


def job_script(directory, threads, limit_s, hf_token=None):
    command = [
        "timeout", "--kill-after=60", str(limit_s),
        "whisperx", f"--model={config.MODEL}", "--compute_type=float32", "--language=en",
        "--initial_prompt=Avoid using all capitals", f"--threads={threads}",
        "--diarize", "--output_format=json", f"--output_dir={directory}/out"]
    if hf_token:
        command.append(f"--hf_token={hf_token}")
    command += ["--", f"{directory}/audio.opus"]
    # The models are baked into the image, so without a token use only those.
    offline = "" if hf_token else "export HF_HUB_OFFLINE=1\n"
    return f"""#!/bin/bash
cd {directory}
source /workspace/venv/whisperx/bin/activate
{offline}(while true; do
  echo "$(date -u +%T) $(free -m | sed -n 2p) gpu: $(nvidia-smi --query-gpu=memory.used,memory.total,utilization.gpu --format=csv,noheader)"
  sleep 30
done) > resources.log 2>&1 &
monitor=$!
{shlex.join(command)} > whisperx.log 2>&1
code=$?
kill $monitor
{{ echo "exit code $code"; cat /sys/fs/cgroup/memory.max /sys/fs/cgroup/memory.events; }} >> resources.log 2>&1
echo $code > exit_code.tmp && mv exit_code.tmp exit_code
"""


def clean_transcript(raw):
    """Parses WhisperX output into something the server accepts.

    WhisperX writes NaN or null where it could not align a word. NaN is not JSON, and
    the server's schema rejects null, but it does allow the fields to be absent.
    """
    try:
        data = json.loads(raw, parse_constant=lambda _: None)
    except ValueError as e:
        raise TranscriptionFailed(f"output is not JSON: {e}") from None

    def strip(value):
        if isinstance(value, dict):
            return {k: strip(v) for k, v in value.items() if v is not None}
        if isinstance(value, list):
            return [strip(v) for v in value]
        return value

    data = strip(data)
    if not data.get("segments") or not data.get("language"):
        raise TranscriptionFailed("output has no segments")
    return data


class Machine:
    """A shell on a rented machine."""

    def __init__(self, host, port, key_dir, run=subprocess.run):
        self.run = run
        self.base = [
            "ssh", "-F", "/dev/null", "-i", str(key_dir / "key"), "-p", str(port),
            "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", "LogLevel=ERROR",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", f"UserKnownHostsFile={key_dir / 'known_hosts'}",
            "-o", "ConnectTimeout=15", "-o", "ServerAliveInterval=15",
            "-o", "ServerAliveCountMax=4", f"root@{host}"]

    def sh(self, command, stdin=None, timeout=60):
        """Returns stdout, or raises HostLost for anything that went wrong."""
        source = {"stdin": stdin} if hasattr(stdin, "fileno") else {"input": stdin or b""}
        try:
            result = self.run([*self.base, command], capture_output=True, timeout=timeout, **source)
        except subprocess.TimeoutExpired:
            raise HostLost(f"timed out: {command[:80]}") from None
        if result.returncode != 0:
            raise HostLost(f"ssh exit {result.returncode}: {result.stderr.decode(errors='replace')[-300:]}")
        return result.stdout

    def retry(self, command, attempts=4, sleep=time.sleep, **kwargs):
        for attempt in range(attempts):
            try:
                return self.sh(command, **kwargs)
            except HostLost:
                if attempt == attempts - 1:
                    raise
                sleep(10 * (attempt + 1))


class Session:
    def __init__(self, machine, threads, deadline, hf_token=None, clock=time.monotonic, sleep=time.sleep):
        self.machine = machine
        self.threads = threads
        self.deadline = deadline
        self.hf_token = hf_token
        self.clock = clock
        self.sleep = sleep

    def has_time_for(self, item):
        return self.clock() + item.duration / BUDGET_SPEED < self.deadline

    def transcribe(self, item):
        """Writes item.transcript. Logs come back whether or not it worked."""
        directory = f"{JOB_ROOT}/{item.video_id}"
        # Relative to the script's own directory, as an ID can start with a dash.
        quoted = shlex.quote(directory)
        self.machine.retry(f"rm -rf {quoted} && mkdir -p {quoted}/out")
        self._upload(item, quoted)

        limit = min(timeout_seconds(item.duration), int(self.deadline - self.clock()))
        script = job_script(quoted, self.threads, limit, self.hf_token)
        self.machine.retry(f"cat > {quoted}/run.sh", stdin=script.encode())
        started = self.clock()
        # The job outlives this connection, so a network blip does not cost us the work.
        self.machine.sh(f"setsid nohup bash {quoted}/run.sh > /dev/null 2>&1 < /dev/null & echo started")

        code = self._wait(quoted, started + limit + 5 * 60)
        logger.info("%s: whisperx exit %s after %.0f min", item, code, (self.clock() - started) / 60)
        log = self._fetch_logs(item, quoted)
        if code != 0:
            hint = {124: " (timed out)", 137: " (killed, probably out of memory)"}.get(code, "")
            raise TranscriptionFailed(f"whisperx exit {code}{hint}: {log[-600:]}")

        raw = self.machine.retry(f"cat {quoted}/out/audio.json", timeout=600)
        item.transcript.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(item.transcript, json.dumps(clean_transcript(raw)).encode())
        self.machine.retry(f"rm -rf {quoted}")

    def _upload(self, item, quoted):
        size = item.audio.stat().st_size
        for attempt in range(3):
            try:
                with open(item.audio, "rb") as f:
                    self.machine.sh(f"cat > {quoted}/audio.opus", stdin=f, timeout=1800)
                if int(self.machine.sh(f"stat -c %s {quoted}/audio.opus")) == size:
                    return
            except HostLost as e:
                logger.warning("upload attempt %d: %s", attempt + 1, e)
            self.sleep(10)
        raise HostLost("could not upload the audio")

    def _wait(self, quoted, deadline):
        failures = 0
        while self.clock() < deadline:
            self.sleep(POLL_S)
            try:
                output = self.machine.sh(f"cat {quoted}/exit_code 2>/dev/null || echo running")
                failures = 0
            except HostLost:
                failures += 1
                if failures >= LOST_AFTER_FAILED_POLLS:
                    raise
                continue
            status = output.decode().strip()
            if status.lstrip("-").isdigit():
                return int(status)
        raise HostLost("job never reported an exit code")

    def _fetch_logs(self, item, quoted):
        item.log_dir.mkdir(parents=True, exist_ok=True)
        text = b""
        for name in ("resources.log", "whisperx.log"):
            with contextlib.suppress(HostLost):
                text = self.machine.retry(f"tail -c 2000000 {quoted}/{name}", timeout=120)
                write_atomic(item.log_dir / name, text)
        return text.decode(errors="replace")


@contextlib.contextmanager
def rent(vast, durations, hf_token=None):
    """Yields a Session on a working machine, and destroys the machine no matter what."""
    lifetime = session_seconds(durations)
    min_ram_gb = 64 if max(durations) > LONG_AUDIO_S else 32
    reap(vast)
    with tempfile.TemporaryDirectory(prefix="sps-ssh-") as temp:
        key_dir = pathlib.Path(temp)
        # A fresh key for every run, so there is none to protect between runs.
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "sps-transcribe",
                        "-f", str(key_dir / "key")], check=True)
        onstart = onstart_script((key_dir / "key.pub").read_text().strip(), lifetime + 15 * 60)
        try:
            machine, offer, started = _boot(vast, key_dir, onstart, lifetime, min_ram_gb)
            threads = max(1, math.floor(offer["cpu_cores_effective"]))
            yield Session(machine, threads, started + lifetime, hf_token)
        finally:
            # By label rather than ID. That also catches one whose creation reported an error.
            reap(vast)


def _boot(vast, key_dir, onstart, lifetime, min_ram_gb):
    offers = vast.offers(hours=math.ceil(lifetime / 3600) + 1, min_ram_gb=min_ram_gb,
                         max_dph=config.MAX_DOLLARS_PER_HOUR, disk_gb=DISK_GB)
    if not offers:
        raise NoMachine("no suitable offers")
    tried = set()
    for offer in offers:
        if len(tried) >= MAX_BOOT_ATTEMPTS:
            break
        if offer["machine_id"] in tried:
            continue
        tried.add(offer["machine_id"])
        logger.info("renting %s in %s for $%.3f/h", offer.get("gpu_name"),
                    offer.get("geolocation"), offer["dph_total"])
        started = time.monotonic()
        try:
            instance_id = vast.create(offer["id"], image=config.IMAGE, label=LABEL,
                                      disk_gb=DISK_GB, onstart=onstart)
            machine = _wait_until_usable(vast, instance_id, key_dir, started + BOOT_TIMEOUT_S)
            logger.info("instance %s ready after %.0f min", instance_id, (time.monotonic() - started) / 60)
            return machine, offer, started
        except (VastError, NoMachine) as e:
            logger.warning("machine %s did not work out: %s", offer["machine_id"], e)
            reap(vast)
    raise NoMachine(f"none of {len(tried)} machines came up")


def _wait_until_usable(vast, instance_id, key_dir, deadline):
    status = "unknown"
    while time.monotonic() < deadline:
        time.sleep(15)
        instance = vast.instance(instance_id)
        if instance is None:
            raise NoMachine("instance disappeared")
        status = f"{instance.get('actual_status')}: {instance.get('status_msg')}"
        if instance.get("actual_status") in ("exited", "offline"):
            raise NoMachine(status)
        if instance.get("actual_status") != "running":
            continue
        for host, port in ssh_addresses(instance):
            machine = Machine(host, port, key_dir)
            with contextlib.suppress(HostLost):
                machine.sh("nvidia-smi -L && test -x /workspace/venv/whisperx/bin/whisperx", timeout=30)
                return machine
    raise NoMachine(f"not usable in time ({status})")
