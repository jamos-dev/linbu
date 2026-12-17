from __future__ import annotations

import os
import shlex
from pathlib import Path
from string import Template

from .chroot import run_in_chroot
from .config import Config
from .errors import LinbuError
from .log import Logger


def _tpl(cfg: Config, name: str, **values: str) -> str:
    path = cfg.templates_dir / name
    if not path.exists():
        raise LinbuError(f"template not found: {path}")
    return Template(path.read_text()).safe_substitute(**values)


def _write(cfg: Config, path: str, content: str, mode: int = 0o644) -> None:
    full = cfg.build.lfs / path.lstrip("/")
    full.parent.mkdir(parents=True, exist_ok=True)
    if full.is_symlink():
        full.unlink()
    full.write_text(content)
    full.chmod(mode)


def _symlink(cfg: Config, target: str, path: str) -> None:
    full = cfg.build.lfs / path.lstrip("/")
    full.parent.mkdir(parents=True, exist_ok=True)
    if full.is_symlink() or full.exists():
        if full.is_dir() and not full.is_symlink():
            raise LinbuError(f"cannot replace directory with symlink: {path}")
        full.unlink()
    os.symlink(target, full)


def _network_files(cfg: Config) -> None:
    match = "\n".join(f"Name={pattern}" for pattern in cfg.network.interface_match)
    base = "/etc/systemd/network/20-wired.network"
    if cfg.network.mode == "dhcp":
        _write(cfg, base, _tpl(cfg, "network-dhcp.network", match=match))
        _symlink(cfg, "/run/systemd/resolve/stub-resolv.conf", "/etc/resolv.conf")
    else:
        gateway = f"Gateway={cfg.network.gateway}" if cfg.network.gateway else ""
        dns = "\n".join(f"DNS={server}" for server in cfg.network.dns)
        _write(cfg, base, _tpl(cfg, "network-static.network",
                               match=match, address=cfg.network.address,
                               gateway=gateway, dns=dns))
        content = "".join(f"nameserver {server}\n" for server in cfg.network.dns)
        _write(cfg, "/etc/resolv.conf", content or "# no nameservers configured\n")


def _ssh_config(cfg: Config, logger: Logger) -> None:
    if not (cfg.extras.ssh and cfg.ssh.enabled):
        return
    if not (cfg.build.lfs / "etc/ssh/sshd_config").exists():
        logger.warning("openssh is not installed in the image; skipping sshd configuration")
        return
    additions = _tpl(
        cfg, "sshd_config",
        port=str(cfg.ssh.port),
        permit_root_login=cfg.ssh.permit_root_login,
        password_authentication="yes" if cfg.ssh.password_authentication else "no",
    )
    existing = (cfg.build.lfs / "etc/ssh/sshd_config").read_text()
    marker = "# Begin sshd_config additions from linbu"
    if marker in existing:
        existing = existing.split(marker)[0].rstrip() + "\n"
    _write(cfg, "/etc/ssh/sshd_config", existing.rstrip() + "\n\n" + additions)


def _authorized_keys(cfg: Config, home: Path, keys: list[str]) -> None:
    if not keys:
        return
    sshdir = home / ".ssh"
    sshdir.mkdir(parents=True, exist_ok=True)
    sshdir.chmod(0o700)
    path = sshdir / "authorized_keys"
    path.write_text("\n".join(keys) + "\n")
    path.chmod(0o600)
    if home == cfg.build.lfs / "root":
        os.chown(sshdir, 0, 0)
        os.chown(path, 0, 0)


def configure(cfg: Config, logger: Logger) -> None:
    logger.stage("system configuration")
    lfs = cfg.build.lfs
    s = cfg.system

    _write(cfg, "/etc/hostname", s.hostname + "\n")
    _write(cfg, "/etc/hosts", (
        "127.0.0.1   localhost\n"
        f"127.0.1.1   {s.hostname}\n"
        "::1         localhost ip6-localhost ip6-loopback\n"
        "ff02::1     ip6-allnodes\n"
        "ff02::2     ip6-allrouters\n"
    ))
    _write(cfg, "/etc/locale.conf", f"LANG={s.locale}\n")
    _write(cfg, "/etc/vconsole.conf", f"KEYMAP={s.keymap}\n")
    _write(cfg, "/etc/adjtime", "0.0 0 0.0\n0\nUTC\n")
    _write(cfg, "/etc/os-release", _tpl(cfg, "os-release",
                                       os_name=s.os_name, os_version=s.os_version))
    _write(cfg, "/etc/profile", _tpl(cfg, "profile"))
    _write(cfg, "/etc/inputrc", _tpl(cfg, "inputrc"))
    _write(cfg, "/etc/shells", _tpl(cfg, "shells"))

    if not (lfs / "usr/share/zoneinfo" / s.timezone).exists():
        raise LinbuError(f"unknown timezone: {s.timezone}")
    _symlink(cfg, f"/usr/share/zoneinfo/{s.timezone}", "/etc/localtime")
    _network_files(cfg)
    _ssh_config(cfg, logger)

    # Install the target-side package database helper.
    helper = cfg.target_dir / "linbu-pkg"
    if helper.exists():
        dest = lfs / "usr/sbin/linbu-pkg"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(helper.read_bytes())
        dest.chmod(0o755)

    _configure_accounts(cfg, logger)
    _enable_services(cfg, logger)


def _keys_commands(path: str, owner: str, keys: list[str]) -> list[str]:
    if not keys:
        return []
    body = "\n".join(keys)
    return [
        f"install -d -m 700 -o {owner} -g {owner} {shlex.quote(path + '/.ssh')}",
        f"cat > {shlex.quote(path + '/.ssh/authorized_keys')} <<'LINBU_KEYS'\n{body}\nLINBU_KEYS",
        f"chmod 600 {shlex.quote(path + '/.ssh/authorized_keys')}",
        f"chown {owner}:{owner} {shlex.quote(path + '/.ssh/authorized_keys')}",
    ]


def _configure_accounts(cfg: Config, logger: Logger) -> None:
    s = cfg.system
    commands = [
        "set -e",
        # The C locale is always useful; generate the configured one as well.
        "localedef -i C -f UTF-8 C.UTF-8",
    ]
    if s.locale and s.locale != "C.UTF-8":
        base, _, charset = s.locale.partition(".")
        if not charset:
            charset = "UTF-8"
        if "@" in base:
            base = base.split("@", 1)[0]
        commands.append(
            f"localedef -i {shlex.quote(base)} -f {shlex.quote(charset)} "
            f"{shlex.quote(s.locale)}"
        )

    if s.root_password_hash:
        commands.append(
            "echo " + shlex.quote(f"root:{s.root_password_hash}") + " | chpasswd -e"
        )
    elif s.root_password:
        commands.append(
            "echo " + shlex.quote(f"root:{s.root_password}") + " | chpasswd"
        )
    else:
        commands.append("usermod -p '*' root")
    commands.extend(_keys_commands("/root", "root",
                                   s.root_authorized_keys + cfg.ssh.authorized_keys))

    for user in s.extra_users:
        for group in user.groups:
            commands.append(
                f"getent group {shlex.quote(group)} >/dev/null || "
                f"groupadd {shlex.quote(group)}"
            )
        args = ["useradd", "-m" if user.create_home else "-M", "-s", user.shell]
        if user.groups:
            args += ["-G", ",".join(user.groups)]
        args.append(user.name)
        create = " ".join(shlex.quote(a) for a in args)
        commands.append(
            f"id -u {shlex.quote(user.name)} >/dev/null 2>&1 || {create}"
        )
        if user.password_hash:
            commands.append(
                "echo " + shlex.quote(f"{user.name}:{user.password_hash}") + " | chpasswd -e"
            )
        elif user.password:
            commands.append(
                "echo " + shlex.quote(f"{user.name}:{user.password}") + " | chpasswd"
            )
        else:
            commands.append(f"usermod -p '*' {shlex.quote(user.name)}")
        commands.extend(_keys_commands(f"/home/{user.name}", user.name,
                                       user.authorized_keys))

    run_in_chroot(
        cfg, "\n".join(commands),
        name="accounts",
        log=cfg.logs_dir / "system-accounts.log",
        logger=logger,
    )


def _enable_services(cfg: Config, logger: Logger) -> None:
    ssh_enabled = (
        cfg.extras.ssh
        and cfg.ssh.enabled
        and (cfg.build.lfs / "etc/ssh/sshd_config").exists()
    )
    services = ["systemd-networkd"]
    if cfg.network.mode == "dhcp":
        services.append("systemd-resolved")
    if ssh_enabled:
        services.append("sshd")
    commands = [
        "systemctl disable systemd-networkd-wait-online || true",
        f"systemctl enable {' '.join(services)}",
        "systemctl set-default multi-user.target",
    ]
    if ssh_enabled:
        commands.append("ssh-keygen -A")
    run_in_chroot(
        cfg, "\n".join(commands),
        name="services",
        log=cfg.logs_dir / "system-services.log",
        logger=logger,
    )


def write_fstab(cfg: Config, logger: Logger) -> None:
    root_device = cfg.root_device()
    root_line = f"{root_device}  /  {cfg.image.filesystem}  defaults  0  1"
    extra = ""
    if cfg.image.boot == "uefi":
        esp = root_device.rsplit("2", 1)[0] + "1"
        extra = f"{esp}  /boot/efi  vfat  umask=0077  0  2\n"
    content = _tpl(cfg, "fstab", root_line=root_line)
    if extra:
        content = content.replace("proc           /proc", extra + "proc           /proc")
    _write(cfg, "/etc/fstab", content)
    logger.detail(f"fstab root device: {root_device}")
