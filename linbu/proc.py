from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from .errors import CommandFailed


def run(
    argv: list[str] | str,
    *,
    cwd: Path | str | None = None,
    env: dict[str, str] | None = None,
    input_text: str | None = None,
    log: Path | str | None = None,
    echo: bool = True,
    check: bool = True,
    timeout: float | None = None,
) -> int:
    """Run a command, streaming output to the log and optionally the console."""
    shell = isinstance(argv, str)
    printable = argv if shell else " ".join(argv)

    log_handle = None
    if log is not None:
        log_path = Path(log)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_handle = log_path.open("ab")
        log_handle.write(f"\n$ {printable}\n".encode())
        log_handle.flush()

    if echo:
        print(f"\033[1;34m$\033[0m {printable}", flush=True)

    full_env = os.environ.copy()
    if env:
        full_env.update(env)

    try:
        proc = subprocess.Popen(
            argv,
            shell=shell,
            cwd=str(cwd) if cwd else None,
            env=full_env,
            stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
    except FileNotFoundError as exc:
        if log_handle:
            log_handle.close()
        raise CommandFailed(printable, 127, str(log) if log else None) from exc

    if input_text is not None:
        assert proc.stdin is not None
        proc.stdin.write(input_text)
        proc.stdin.close()

    assert proc.stdout is not None
    for line in proc.stdout:
        if echo:
            sys.stdout.write(line)
            sys.stdout.flush()
        if log_handle:
            log_handle.write(line.encode())
    returncode = proc.wait(timeout=timeout)
    if log_handle:
        log_handle.close()

    if check and returncode != 0:
        raise CommandFailed(printable, returncode, str(log) if log else None)
    return returncode


def output(
    argv: list[str] | str,
    *,
    cwd: Path | str | None = None,
    env: dict[str, str] | None = None,
    input_text: str | None = None,
    check: bool = True,
) -> str:
    """Run a command and return its stdout (stderr is merged)."""
    shell = isinstance(argv, str)
    proc = subprocess.run(
        argv,
        shell=shell,
        cwd=str(cwd) if cwd else None,
        env={**os.environ, **(env or {})},
        input=input_text,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        check=False,
    )
    if check and proc.returncode != 0:
        raise CommandFailed(argv, proc.returncode)
    return proc.stdout


def which(name: str) -> str | None:
    from shutil import which as _which

    found = _which(name)
    if found:
        return found
    # Build tools live in sbin directories, which are not always on a normal
    # user's PATH (the build itself runs under sudo).
    for directory in ("/usr/local/sbin", "/usr/sbin", "/sbin"):
        candidate = Path(directory) / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def is_root() -> bool:
    return os.geteuid() == 0
