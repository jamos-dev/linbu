from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any

from .errors import StateError

RUNNING = "running"
DONE = "done"
FAILED = "failed"


class State:
    """Resumable unit state stored as JSON."""

    def __init__(self, path: Path):
        self.path = path
        self.data: dict[str, Any] = {"version": 1, "units": {}}
        if path.exists():
            try:
                text = path.read_text()
            except OSError as exc:
                raise StateError(
                    f"cannot read state file {path}: {exc.strerror}. "
                    "The state is written by root, so run this command with sudo"
                ) from exc
            try:
                self.data = json.loads(text)
            except json.JSONDecodeError as exc:
                raise StateError(f"cannot parse state file {path}: {exc}") from exc
        self.data.setdefault("version", 1)
        self.data.setdefault("units", {})

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".state-")
        try:
            with os.fdopen(fd, "w") as fh:
                json.dump(self.data, fh, indent=2, sort_keys=True)
                fh.write("\n")
            os.replace(tmp, self.path)
            # mkstemp creates 0600 files; the state is written by root but
            # `linbu status`/`plan` are usually run as the normal user.
            try:
                os.chmod(self.path, 0o644)
            except OSError:
                pass
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def unit(self, name: str) -> dict[str, Any]:
        return self.data["units"].get(name, {})

    def status(self, name: str) -> str | None:
        return self.unit(name).get("status")

    def is_done(self, name: str) -> bool:
        return self.status(name) == DONE

    def start(self, name: str) -> None:
        self.data["units"][name] = {
            "status": RUNNING,
            "started": time.time(),
        }
        self.save()

    def finish(self, name: str, **info: Any) -> None:
        unit = self.data["units"].setdefault(name, {})
        unit.update(info)
        unit["status"] = DONE
        unit["finished"] = time.time()
        self.save()

    def fail(self, name: str, message: str) -> None:
        unit = self.data["units"].setdefault(name, {})
        unit["status"] = FAILED
        unit["error"] = message
        unit["finished"] = time.time()
        self.save()

    def clear(self, prefix: str | None = None) -> int:
        if prefix is None:
            n = len(self.data["units"])
            self.data["units"] = {}
        else:
            keys = [k for k in self.data["units"] if k.startswith(prefix)]
            for k in keys:
                del self.data["units"][k]
            n = len(keys)
        self.save()
        return n

    def get(self, key: str, default: Any = None) -> Any:
        return self.data.get(key, default)

    def set(self, key: str, value: Any) -> None:
        self.data[key] = value
        self.save()
