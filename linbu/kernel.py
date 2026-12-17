from __future__ import annotations

import shlex

from .chroot import run_in_chroot
from .config import Config
from .log import Logger

DEFAULT_OPTIONS = {
    "CONFIG_DEVTMPFS": "y",
    "CONFIG_DEVTMPFS_MOUNT": "y",
    "CONFIG_EXT4_FS": "y",
    "CONFIG_EXT4_USE_FOR_EXT2": "y",
    "CONFIG_VIRTIO": "y",
    "CONFIG_VIRTIO_PCI": "y",
    "CONFIG_VIRTIO_BLK": "y",
    "CONFIG_VIRTIO_NET": "y",
    "CONFIG_E1000": "y",
    "CONFIG_SERIAL_8250": "y",
    "CONFIG_SERIAL_8250_CONSOLE": "y",
    "CONFIG_TMPFS": "y",
    "CONFIG_PROC_FS": "y",
    "CONFIG_SYSFS": "y",
    "CONFIG_UNIX": "y",
    "CONFIG_INET": "y",
    "CONFIG_PACKET": "y",
    "CONFIG_NET": "y",
    "CONFIG_CGROUPS": "y",
    "CONFIG_NAMESPACES": "y",
    "CONFIG_SECCOMP": "y",
    "CONFIG_SECCOMP_FILTER": "y",
    "CONFIG_INOTIFY_USER": "y",
    "CONFIG_FANOTIFY": "y",
    "CONFIG_EFI_PARTITION": "y",
    "CONFIG_MSDOS_PARTITION": "y",
}


def _config_commands(options: dict[str, str]) -> list[str]:
    commands = []
    for key, value in sorted(options.items()):
        q = shlex.quote(key)
        if value == "y":
            commands.append(f"scripts/config --file .config --enable {q}")
        elif value == "n":
            commands.append(f"scripts/config --file .config --disable {q}")
        elif value == "m":
            commands.append(f"scripts/config --file .config --module {q}")
        else:
            commands.append(
                f"scripts/config --file .config --set-str {q} {shlex.quote(value)}"
            )
    return commands


def build(cfg: Config, logger: Logger) -> None:
    logger.stage(f"Linux kernel {cfg.kernel.version}")
    k = cfg.kernel
    source = f"/sources/linux-{k.version}"
    archive = f"/sources/linux-{k.version}.tar.xz"

    options = dict(DEFAULT_OPTIONS)
    if cfg.image.boot == "uefi":
        options.update({
            "CONFIG_EFI": "y",
            "CONFIG_EFI_STUB": "y",
            "CONFIG_EFI_VARS": "y",
            "CONFIG_FB_EFI": "y",
        })
    options.update(k.options)

    cmdline = [f"console={cfg.system.console},115200", "rootwait", "quiet"]
    if k.extra_cmdline:
        cmdline.append(k.extra_cmdline)

    commands = [
        f"rm -rf {shlex.quote(source)}",
        f"tar -xf {shlex.quote(archive)} -C /sources",
        f"cd {shlex.quote(source)}",
        "make mrproper",
        f"make {shlex.quote(k.base)}",
        *_config_commands(options),
        "make olddefconfig",
        f"make -j{cfg.build.jobs}",
        "make modules_install",
        f"cp -v arch/x86/boot/bzImage {shlex.quote('/boot/' + cfg.kernel_image_name())}",
        f"cp -v System.map /boot/System.map-{k.version}",
        f"cp -v .config /boot/config-{k.version}",
    ]
    run_in_chroot(
        cfg, "\n".join(commands),
        name="kernel",
        log=cfg.logs_dir / "kernel.log",
        logger=logger,
    )
    logger.detail(f"kernel cmdline: {' '.join(cmdline)}")


def cmdline(cfg: Config) -> str:
    parts = [f"console={cfg.system.console},115200", "rootwait", "quiet"]
    if cfg.kernel.extra_cmdline:
        parts.append(cfg.kernel.extra_cmdline)
    return " ".join(parts)
