"""Work in progress on disk. The files present say which stages are finished."""

import json
import os
import shutil


class WorkItem:
    def __init__(self, root, category, video_id):
        self.category = category
        self.video_id = video_id
        self.dir = root / "work" / category / video_id
        self.audio = self.dir / "audio.opus"
        self.info = self.dir / "info.json"
        self.transcript = self.dir / "transcript.json"
        self.log_dir = root / "logs" / video_id

    def __repr__(self):
        return f"{self.category}/{self.video_id}"

    @property
    def downloaded(self):
        return self.audio.exists() and self.info.exists()

    @property
    def transcribed(self):
        return self.info.exists() and self.transcript.exists()

    @property
    def duration(self):
        return json.loads(self.info.read_text())["duration"]

    @property
    def metadata(self):
        return json.loads(self.info.read_text())["metadata"]

    def discard(self):
        shutil.rmtree(self.dir, ignore_errors=True)


def write_atomic(path, data):
    """A file either has its whole contents or does not exist, even after a crash."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    with open(temp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    temp.rename(path)


def items(root):
    for directory in sorted((root / "work").glob("*/*")):
        yield WorkItem(root, directory.parent.name, directory.name)


def prune_logs(root, keep=200):
    logs = sorted((root / "logs").glob("*"), key=lambda p: p.stat().st_mtime, reverse=True)
    for old in logs[keep:]:
        shutil.rmtree(old, ignore_errors=True)
