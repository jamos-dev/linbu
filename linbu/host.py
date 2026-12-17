from __future__ import annotations

import os
import shutil
from dataclasses import dataclass

from .config import parse_size
from .log import Logger
from .proc import output, which

REQUIRED_TOOLS = [
    "bash", "bison", "gcc", "g++", "make", "patch", "perl", "python3",
    "sed", "tar", "xz", "gzip", "bzip2", "find", "grep", "awk", "m4",
    "diff", "install", "ld", "ar", "makeinfo",
]

BUILD_TOOLS = [
    "sfdisk", "losetup", "mkfs.ext4", "mount", "umount", "chroot",
    "useradd", "runuser", "tar", "curl",
]


@dataclass
class Check:
    name: str
    ok: bool
    detail: str = ""
    required: bool = True


def _awk_is_gawk() -> tuple[bool, str]:
    path = which("awk")
    if not path:
        return False, "awk not found"
    try:
        text = output(["awk", "--version"])
    except Exception:  # noqa: BLE001
        return False, f"{path} is not GNU awk"
    if "GNU Awk" in text:
        return True, path
    return False, f"{path} is not GNU awk"


def _gcc_version() -> str:
    try:
        return output(["gcc", "-dumpfullversion"]).strip()
    except Exception:  # noqa: BLE001
        return ""


def checks(cfg, include_build: bool = True) -> list[Check]:
    result: list[Check] = []

    for tool in REQUIRED_TOOLS:
        path = which(tool)
        result.append(Check(f"tool: {tool}", bool(path), path or "not found"))

    ok, detail = _awk_is_gawk()
    result.append(Check("GNU awk (gawk)", ok, detail))

    build_tools = list(BUILD_TOOLS)
    if getattr(cfg, "image", None) is not None and cfg.image.boot == "uefi":
        build_tools.append("mkfs.vfat")
    for tool in build_tools:
        path = which(tool)
        result.append(Check(f"tool: {tool}", bool(path), path or "not found",
                            required=include_build))

    result.append(Check("root privileges", os.geteuid() == 0,
                        "run with sudo" if os.geteuid() != 0 else "yes",
                        required=include_build))

    # LFS needs a reasonably recent host toolchain; warn, do not block.
    gcc = _gcc_version()
    result.append(Check("gcc >= 12", bool(gcc) and int(gcc.split(".")[0]) >= 12,
                        gcc or "unknown", required=False))

    try:
        make = output(["make", "--version"]).splitlines()[0]
    except Exception:  # noqa: BLE001
        make = "unknown"
    result.append(Check("GNU make", "GNU Make" in make, make, required=False))

    workdir = getattr(getattr(cfg, "build", None), "workdir", None)
    probe = workdir
    while probe is not None and not probe.exists():
        probe = probe.parent
    usage = shutil.disk_usage(probe or "/")
    image_size = getattr(getattr(cfg, "image", None), "size", "")
    needed = (parse_size(image_size) or 0) * 2 + 2 * 1024**3
    result.append(Check(
        f"free disk space >= {needed / 1024**3:.0f}G",
        usage.free >= needed,
        f"{usage.free / 1024**3:.0f}G free on {probe or '/'}",
        required=False,
    ))
    return result


def doctor(cfg, logger: Logger, include_build: bool = True) -> bool:
    logger.stage(f"Host check for {cfg.build.book}")
    ok = True
    for check in checks(cfg, include_build=include_build):
        if check.ok:
            logger.detail(f"\033[32mok\033[0m   {check.name}: {check.detail}")
        else:
            mark = "\033[31mFAIL\033[0m" if check.required else "\033[33mwarn\033[0m"
            logger.detail(f"{mark} {check.name}: {check.detail}")
            if check.required:
                ok = False
    if not ok:
        logger.note(
            """
            Host is missing required tools. On Debian/Ubuntu:
                sudo apt install build-essential bison gawk m4 texinfo python3 xz-utils zstd wget curl parted e2fsprogs util-linux
            """
        )
    return ok
