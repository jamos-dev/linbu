from __future__ import annotations

import os
import time
from pathlib import Path

from .config import Config, parse_size
from .errors import LinbuError
from .log import Logger
from .proc import output, run, which


def _part_device(loop: str, number: int) -> str:
    return f"{loop}p{number}"


def loop_for_image(path: Path) -> str | None:
    text = output(["losetup", "-j", str(path), "--noheadings", "--output", "NAME"], check=False)
    for line in text.splitlines():
        line = line.strip()
        if line:
            return line
    return None


def attach(cfg: Config, logger: Logger) -> str:
    path = cfg.image.path
    if not path.exists():
        raise LinbuError(f"image does not exist: {path}")
    loop = loop_for_image(path)
    if loop:
        logger.detail(f"reuse loop device {loop}")
        return loop
    loop = output(["losetup", "--find", "--show", "--partscan", str(path)]).strip()
    if not loop:
        raise LinbuError("losetup did not return a device")
    logger.detail(f"attached {path} -> {loop}")
    # Give udev (or the kernel) a moment to publish partition devices.
    if which("udevadm"):
        output(["udevadm", "settle"], check=False)
    wanted = (1, 2) if cfg.image.boot == "uefi" else (1,)
    for _ in range(50):
        if all(os.path.exists(_part_device(loop, n)) for n in wanted):
            break
        time.sleep(0.1)
    if not all(os.path.exists(_part_device(loop, n)) for n in wanted):
        output(["partx", "-u", loop], check=False)
        time.sleep(0.3)
    return loop


def detach(cfg: Config, logger: Logger) -> None:
    loop = loop_for_image(cfg.image.path)
    if not loop:
        return
    run(["losetup", "-d", loop], check=False, echo=False)
    logger.detail(f"detached {loop}")


def root_partition(cfg: Config, loop: str) -> str:
    return _part_device(loop, 2 if cfg.image.boot == "uefi" else 1)


def is_mounted(path: Path) -> bool:
    return os.path.ismount(path)


def mount(cfg: Config, logger: Logger) -> str:
    loop = attach(cfg, logger)
    lfs = cfg.build.lfs
    lfs.mkdir(parents=True, exist_ok=True)
    root = root_partition(cfg, loop)
    if is_mounted(lfs):
        current = output(["findmnt", "-n", "-o", "SOURCE", "--target", str(lfs)], check=False).strip()
        if current.startswith(root):
            logger.detail(f"{lfs} already mounted from {root}")
            return loop
        raise LinbuError(f"{lfs} is already a mountpoint ({current}); unmount it first")

    run(["mount", root, str(lfs)])
    if cfg.image.boot == "uefi":
        efi = lfs / "boot" / "efi"
        efi.mkdir(parents=True, exist_ok=True)
        if not is_mounted(efi):
            run(["mount", _part_device(loop, 1), str(efi)])
    logger.detail(f"{root} mounted on {lfs}")
    return loop


def unmount(cfg: Config, logger: Logger) -> None:
    lfs = cfg.build.lfs
    efi = lfs / "boot" / "efi"
    if is_mounted(efi):
        run(["umount", str(efi)], check=False)
    if is_mounted(lfs):
        run(["umount", str(lfs)], check=False)
        logger.detail(f"unmounted {lfs}")
    detach(cfg, logger)


def extend_partition(path: Path, number: int) -> None:
    """Extend a partition in an image file to the end of the disk."""
    sfdisk = which("sfdisk") or "sfdisk"
    run([sfdisk, "--force", "-N", str(number), str(path)],
        input_text=", +\n", echo=False)


def grow(cfg: Config, logger: Logger, size: str | None = None) -> None:
    """Grow the image file, its root partition and filesystem in place."""
    path = cfg.image.path
    if not path.exists():
        raise LinbuError(f"image does not exist: {path}")
    requested = size or cfg.image.size
    target = parse_size(requested)
    if target is None:
        raise LinbuError(f"invalid image size: {requested!r}")
    current = path.stat().st_size
    if target <= current:
        raise LinbuError(
            f"image is already {current / 1024**3:.1f} GiB; "
            f"{target / 1024**3:.1f} GiB is not larger"
        )
    if is_mounted(cfg.build.lfs):
        raise LinbuError(f"{cfg.build.lfs} is still mounted; run `linbu umount` first")

    detach(cfg, logger)
    logger.step(f"grow image from {current / 1024**3:.1f} GiB "
                f"to {target / 1024**3:.1f} GiB")
    run(["truncate", "-s", str(target), str(path)])
    extend_partition(path, 2 if cfg.image.boot == "uefi" else 1)

    loop = attach(cfg, logger)
    try:
        device = root_partition(cfg, loop)
        fsck = which("e2fsck") or "e2fsck"
        code = run([fsck, "-f", "-y", device], check=False, echo=False)
        if code not in (0, 1):
            raise LinbuError(f"e2fsck failed on {device} (exit status {code})")
        run([which("resize2fs") or "resize2fs", device])
    finally:
        detach(cfg, logger)
    logger.success(f"image grown to {target / 1024**3:.1f} GiB")


def create(cfg: Config, logger: Logger, force: bool = False) -> None:
    path = cfg.image.path
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        if not force:
            raise LinbuError(f"image already exists: {path} (use --force to recreate)")
        logger.warning(f"recreating image {path}")
        path.unlink()

    if cfg.image.boot == "bios" and cfg.image.partition_table == "gpt":
        raise LinbuError("BIOS boot requires image.partition_table = \"msdos\"")

    logger.step(f"create {cfg.image.size} image {path}")
    if (parse_size(cfg.image.size) or 0) < 30 * 1024**3:
        logger.warning(
            "image.size is below the 30G recommendation: source trees and "
            "build directories live inside the image"
        )
    run(["truncate", "-s", cfg.image.size, str(path)])

    if cfg.image.boot == "uefi":
        script = "label: gpt\nsize=512M, type=U\n, type=L\n"
    else:
        script = "label: dos\n,,83,*\n"
    run(["sfdisk", "--quiet", str(path)], input_text=script, echo=False)

    loop = attach(cfg, logger)
    try:
        if cfg.image.boot == "uefi":
            run(["mkfs.vfat", "-F", "32", "-n", "EFI", _part_device(loop, 1)])
            run(["mkfs.ext4", "-F", "-L", cfg.image.label, _part_device(loop, 2)])
        else:
            run(["mkfs.ext4", "-F", "-L", cfg.image.label, _part_device(loop, 1)])
    finally:
        detach(cfg, logger)
    logger.success("image created")
