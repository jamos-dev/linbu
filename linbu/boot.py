from __future__ import annotations

import shlex

from .chroot import run_in_chroot
from .config import Config
from .errors import LinbuError
from .image import loop_for_image
from .log import Logger
from .system import _tpl, _write


def grub_config(cfg: Config, logger: Logger) -> None:
    content = _tpl(
        cfg, "grub.cfg",
        kernel_version=cfg.kernel.version,
        kernel_image=cfg.kernel_image_name(),
        root_device=cfg.root_device(),
        root_fstype=cfg.image.filesystem,
        cmdline=_cmdline(cfg),
    )
    _write(cfg, "/boot/grub/grub.cfg", content)
    logger.detail("wrote /boot/grub/grub.cfg")


def _cmdline(cfg: Config) -> str:
    parts = [f"console={cfg.system.console},115200", "rootwait", "quiet"]
    if cfg.kernel.extra_cmdline:
        parts.append(cfg.kernel.extra_cmdline)
    return " ".join(parts)


def install(cfg: Config, logger: Logger) -> None:
    logger.stage("install GRUB")
    loop = loop_for_image(cfg.image.path)
    if not loop:
        raise LinbuError(f"image is not attached: {cfg.image.path}")

    if cfg.image.boot == "uefi":
        command = (
            f"grub-install --target=x86_64-efi --efi-directory=/boot/efi "
            f"--boot-directory=/boot --removable --recheck {shlex.quote(loop)}"
        )
    else:
        command = (
            f"grub-install --target=i386-pc --boot-directory=/boot "
            f"--recheck {shlex.quote(loop)}"
        )

    run_in_chroot(
        cfg, command,
        name="grub-install",
        log=cfg.logs_dir / "grub-install.log",
        logger=logger,
    )
    logger.success(f"GRUB installed on {loop}")
