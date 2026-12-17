from __future__ import annotations

import os
import shlex
from pathlib import Path

from .config import Config
from .errors import LinbuError
from .log import Logger
from .proc import run


def _script_dir(lfs: Path) -> Path:
    path = lfs / ".linbu"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _write_script(path: Path, script: str) -> None:
    text = "set -e\nset -o pipefail\n" + script
    if not text.endswith("\n"):
        text += "\n"
    path.write_text(text)
    path.chmod(0o755)


def chroot_env(cfg: Config, *, tests: bool = False) -> dict[str, str]:
    env = {
        "HOME": "/root",
        "TERM": "xterm",
        "PATH": "/usr/bin:/usr/sbin",
        "LANG": "C.UTF-8",
        "LC_ALL": "POSIX",
        "LFS_TGT": cfg.build.tools_target,
        "MAKEFLAGS": f"-j{cfg.build.jobs}",
    }
    if tests:
        env["TESTSUITEFLAGS"] = f"-j{cfg.build.jobs}"
    return env


def run_in_chroot(
    cfg: Config,
    script: str,
    *,
    name: str,
    log: Path,
    logger: Logger,
    cwd: str = "/",
    extra_env: dict[str, str] | None = None,
) -> None:
    lfs = cfg.build.lfs
    if not (lfs / "usr/bin/env").exists():
        raise LinbuError(f"chroot is not ready: {lfs}/usr/bin/env is missing")
    directory = _script_dir(lfs)
    host_script = directory / f"{name}.sh"
    _write_script(host_script, script)
    env = chroot_env(cfg, tests=cfg.build.tests)
    if extra_env:
        env.update(extra_env)
    env_args = [f"{k}={v}" for k, v in env.items()]
    argv = [
        "chroot", str(lfs), "/usr/bin/env", "-i", *env_args,
        "/bin/bash", "-e", f"/.linbu/{name}.sh",
    ]
    try:
        if cwd not in {"", "/"}:
            wrapped = f"cd {shlex.quote(cwd)}\n{script}"
            _write_script(host_script, wrapped)
        run(argv, log=log, echo=True)
    finally:
        host_script.unlink(missing_ok=True)


def run_as_lfs(
    cfg: Config,
    script: str,
    *,
    name: str,
    log: Path,
    logger: Logger,
    cwd: Path,
    extra_env: dict[str, str] | None = None,
) -> None:
    lfs = cfg.build.lfs
    sources = lfs / "sources"
    sources.mkdir(parents=True, exist_ok=True)
    host_script = sources / f".linbu-{name}.sh"
    _write_script(host_script, script)
    os.chown(host_script, _uid("lfs"), _gid("lfs"))
    env = {
        "HOME": "/home/lfs",
        "TERM": "xterm",
        "LFS": str(lfs),
        "LFS_TGT": cfg.build.tools_target,
        "LC_ALL": "POSIX",
        "PATH": f"{lfs}/tools/bin:/usr/bin:/bin",
        "CONFIG_SITE": f"{lfs}/usr/share/config.site",
        "MAKEFLAGS": f"-j{cfg.build.jobs}",
    }
    if extra_env:
        env.update(extra_env)
    env_args = [f"{k}={v}" for k, v in env.items()]
    argv = [
        "runuser", "-u", "lfs", "--",
        "/usr/bin/env", "-i", *env_args,
        "/bin/bash", "-e", str(host_script),
    ]
    try:
        run(argv, cwd=cwd, log=log, echo=True)
    finally:
        host_script.unlink(missing_ok=True)


def _uid(name: str) -> int:
    import pwd

    return pwd.getpwnam(name).pw_uid


def _gid(name: str) -> int:
    import grp

    return grp.getgrnam(name).gr_gid


def ensure_lfs_user(cfg: Config, logger: Logger) -> None:
    import pwd

    try:
        pwd.getpwnam("lfs")
        return
    except KeyError:
        pass
    logger.step("create host user 'lfs'")
    run(["groupadd", "-f", "lfs"], check=False)
    run(["useradd", "-s", "/bin/bash", "-g", "lfs", "-m", "-k", "/dev/null", "lfs"])
    logger.detail("user lfs created (no password; builds use runuser)")
