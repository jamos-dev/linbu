from __future__ import annotations

from pathlib import Path

from .config import Config
from .errors import LinbuError
from .image import is_mounted
from .log import Logger
from .proc import run


def ensure_virtual(cfg: Config, logger: Logger) -> None:
    lfs = cfg.build.lfs
    logger.step("mount virtual filesystems inside $LFS")
    targets = [
        (lfs / "dev", None, "/dev", ["--bind"]),
        (lfs / "dev/pts", None, "/dev/pts", ["--bind"]),
        (lfs / "dev/shm", None, "/dev/shm", ["--bind"]),
        (lfs / "proc", "proc", "proc", []),
        (lfs / "sys", "sysfs", "sysfs", []),
        (lfs / "run", "tmpfs", "tmpfs", []),
    ]
    for target, fstype, source, opts in targets:
        if opts == ["--bind"] and not Path(source).exists():
            logger.detail(f"skip {target}: {source} not present")
            continue
        target.mkdir(parents=True, exist_ok=True)
        if is_mounted(target):
            continue
        argv = ["mount", "-v", *opts]
        if fstype:
            argv += ["-t", fstype, source, str(target)]
        else:
            argv += [source, str(target)]
        run(argv)


def unmount_virtual(cfg: Config, logger: Logger) -> None:
    lfs = cfg.build.lfs
    for target in (lfs / "run", lfs / "sys", lfs / "proc",
                   lfs / "dev/shm", lfs / "dev/pts", lfs / "dev"):
        if is_mounted(target):
            run(["umount", "-l", str(target)], check=False, echo=False)
            logger.detail(f"unmounted {target}")


def check_lfs(cfg: Config, logger: Logger) -> None:
    lfs = cfg.build.lfs
    if not is_mounted(lfs):
        raise LinbuError(f"{lfs} is not mounted; run `linbu build` or `linbu mount` first")
    logger.detail(f"$LFS = {lfs}")
