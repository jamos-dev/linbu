from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .errors import ConfigError

MIN_IMAGE_SIZE = 20 * 1024**3


def parse_size(value: str) -> int | None:
    """Parse '10G', '512M' or '1024' into bytes; return None if invalid."""
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([KMGT]?)i?B?\s*", value, re.IGNORECASE)
    if not m:
        return None
    factor = {"": 1, "K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}
    return int(float(m.group(1)) * factor[m.group(2).upper()])


def _table(data: dict[str, Any], key: str) -> dict[str, Any]:
    value = data.get(key, {})
    if not isinstance(value, dict):
        raise ConfigError(f"[{key}] must be a table")
    return value


def _str(t: dict[str, Any], key: str, default: str, where: str) -> str:
    v = t.get(key, default)
    if not isinstance(v, str):
        raise ConfigError(f"{where}.{key} must be a string")
    return v


def _bool(t: dict[str, Any], key: str, default: bool, where: str) -> bool:
    v = t.get(key, default)
    if not isinstance(v, bool):
        raise ConfigError(f"{where}.{key} must be true or false")
    return v


def _int(t: dict[str, Any], key: str, default: int, where: str) -> int:
    v = t.get(key, default)
    if not isinstance(v, int) or isinstance(v, bool) or v <= 0:
        raise ConfigError(f"{where}.{key} must be a positive integer")
    return v


def _str_list(t: dict[str, Any], key: str, default: list[str], where: str) -> list[str]:
    v = t.get(key, default)
    if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
        raise ConfigError(f"{where}.{key} must be an array of strings")
    return v


@dataclass
class User:
    name: str
    password_hash: str = ""
    password: str = ""
    shell: str = "/bin/bash"
    groups: list[str] = field(default_factory=list)
    authorized_keys: list[str] = field(default_factory=list)
    create_home: bool = True


@dataclass
class BuildOptions:
    book: str = "13.1-systemd"
    arch: str = "x86_64"
    jobs: int = os.cpu_count() or 1
    tests: bool = False
    keep_going: bool = False
    strip: bool = True
    cleanup: bool = True
    keep_sources: bool = False
    lfs: Path = Path("/mnt/lfs")
    workdir: Path = Path("build")
    sources: Path = Path("build/sources")
    logs: Path = Path("build/logs")
    state: Path = Path("build/state.json")
    recipes: Path = Path("recipes/13.1-systemd")
    tools_target: str = "x86_64-lfs-linux-gnu"


@dataclass
class ImageOptions:
    path: Path = Path("build/linbu.img")
    size: str = "30G"
    partition_table: str = "msdos"
    boot: str = "bios"
    filesystem: str = "ext4"
    label: str = "LFS"
    root_device: str = ""


@dataclass
class QemuOptions:
    memory: int = 2048
    cpus: int = 2
    display: bool = False
    kvm: bool = True
    extra_args: list[str] = field(default_factory=list)


@dataclass
class NetworkOptions:
    mode: str = "dhcp"  # dhcp | static
    interface_match: list[str] = field(default_factory=lambda: ["en*", "eth*"])
    address: str = "192.168.0.2/24"
    gateway: str = ""
    dns: list[str] = field(default_factory=list)


@dataclass
class SystemOptions:
    hostname: str = "linbu"
    timezone: str = "UTC"
    locale: str = "C.UTF-8"
    keymap: str = "us"
    console: str = "ttyS0"
    root_password_hash: str = ""
    root_password: str = ""
    root_authorized_keys: list[str] = field(default_factory=list)
    os_name: str = "Linux From Scratch"
    os_version: str = "13.1-systemd"
    extra_users: list[User] = field(default_factory=list)


@dataclass
class SshOptions:
    enabled: bool = True
    port: int = 22
    permit_root_login: str = "prohibit-password"
    password_authentication: bool = False
    authorized_keys: list[str] = field(default_factory=list)


@dataclass
class KernelOptions:
    version: str = "7.1.8"
    base: str = "defconfig"
    options: dict[str, str] = field(default_factory=dict)
    extra_cmdline: str = ""


@dataclass
class PackagesOptions:
    record: bool = True
    compression: str = "gzip"


@dataclass
class ExtrasOptions:
    ssh: bool = True
    curl: bool = True
    wget: bool = True
    ca_bundle_url: str = "https://curl.se/ca/cacert.pem"
    ca_bundle_sha256: str = ""


@dataclass
class Config:
    path: Path
    root: Path
    build: BuildOptions
    image: ImageOptions
    qemu: QemuOptions
    network: NetworkOptions
    system: SystemOptions
    ssh: SshOptions
    kernel: KernelOptions
    packages: PackagesOptions
    extras: ExtrasOptions

    def _packaged(self, *parts: str) -> Path:
        """Resolve a data file from the project tree, then the installed package."""
        local = self.root.joinpath("linbu", *parts)
        if local.exists():
            return local
        from importlib.resources import files

        return Path(str(files("linbu").joinpath(*parts)))

    @property
    def book_dir(self) -> Path:
        return self._packaged("data", self.build.book)

    @property
    def sources_manifest(self) -> Path:
        return self.book_dir / "sources.txt"

    @property
    def extras_manifest(self) -> Path:
        return self.book_dir / "extras.txt"

    @property
    def target_dir(self) -> Path:
        return self._packaged("target")

    @property
    def templates_dir(self) -> Path:
        return self._packaged("templates")

    @property
    def sources_dir(self) -> Path:
        return self.build.sources

    @property
    def logs_dir(self) -> Path:
        return self.build.logs

    def kernel_image_name(self) -> str:
        return f"vmlinuz-{self.kernel.version}-lfs"

    def root_device(self) -> str:
        if self.image.root_device:
            return self.image.root_device
        if self.image.boot == "uefi":
            return "/dev/vda2"
        return "/dev/vda1"


def _resolve(root: Path, value: str | Path) -> Path:
    p = Path(value).expanduser()
    return p if p.is_absolute() else (root / p).resolve()


def load(path: Path | str) -> Config:
    path = Path(path).expanduser().resolve()
    if not path.exists():
        raise ConfigError(f"config file not found: {path}")
    with path.open("rb") as fh:
        try:
            data = tomllib.load(fh)
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(f"invalid TOML in {path}: {exc}") from exc

    root = path.parent
    b = _table(data, "build")
    i = _table(data, "image")
    q = _table(data, "qemu")
    n = _table(data, "network")
    s = _table(data, "system")
    sh = _table(data, "ssh")
    k = _table(data, "kernel")
    p = _table(data, "packages")
    e = _table(data, "extras")

    workdir = _resolve(root, _str(b, "workdir", "build", "build"))
    build = BuildOptions(
        book=_str(b, "book", "13.1-systemd", "build"),
        arch=_str(b, "arch", "x86_64", "build"),
        jobs=_int(b, "jobs", os.cpu_count() or 1, "build"),
        tests=_bool(b, "tests", False, "build"),
        keep_going=_bool(b, "keep_going", False, "build"),
        strip=_bool(b, "strip", True, "build"),
        cleanup=_bool(b, "cleanup", True, "build"),
        keep_sources=_bool(b, "keep_sources", False, "build"),
        lfs=_resolve(root, _str(b, "lfs", "/mnt/lfs", "build")),
        workdir=workdir,
        sources=_resolve(root, _str(b, "sources", str(workdir / "sources"), "build")),
        logs=_resolve(root, _str(b, "logs", str(workdir / "logs"), "build")),
        state=_resolve(root, _str(b, "state", str(workdir / "state.json"), "build")),
        recipes=_resolve(root, _str(b, "recipes", "recipes/13.1-systemd", "build")),
        tools_target=_str(b, "tools_target", "x86_64-lfs-linux-gnu", "build"),
    )

    if build.arch not in {"x86_64"}:
        raise ConfigError("build.arch currently supports only 'x86_64'")
    boot = _str(i, "boot", "bios", "image")
    if boot not in {"bios", "uefi"}:
        raise ConfigError("image.boot must be 'bios' or 'uefi'")
    partition_table = _str(i, "partition_table", "msdos" if boot == "bios" else "gpt", "image")
    if partition_table not in {"msdos", "gpt"}:
        raise ConfigError("image.partition_table must be 'msdos' or 'gpt'")
    if boot == "bios" and partition_table == "gpt":
        raise ConfigError("BIOS boot requires image.partition_table = 'msdos'")
    filesystem = _str(i, "filesystem", "ext4", "image")
    if filesystem != "ext4":
        raise ConfigError("image.filesystem currently supports only 'ext4'")
    size = _str(i, "size", "30G", "image")
    size_bytes = parse_size(size)
    if size_bytes is None:
        raise ConfigError(f"image.size is not a valid size: {size!r} (try '30G')")
    if size_bytes < MIN_IMAGE_SIZE:
        raise ConfigError(
            "image.size must be at least 20G: LFS keeps source trees and build "
            "directories inside the image (30G is recommended)"
        )
    image = ImageOptions(
        path=_resolve(root, _str(i, "path", "build/linbu.img", "image")),
        size=size,
        partition_table=partition_table,
        boot=boot,
        filesystem=filesystem,
        label=_str(i, "label", "LFS", "image"),
        root_device=_str(i, "root_device", "", "image"),
    )

    qemu = QemuOptions(
        memory=_int(q, "memory", 2048, "qemu"),
        cpus=_int(q, "cpus", 2, "qemu"),
        display=_bool(q, "display", False, "qemu"),
        kvm=_bool(q, "kvm", True, "qemu"),
        extra_args=_str_list(q, "extra_args", [], "qemu"),
    )

    network_mode = _str(n, "mode", "dhcp", "network")
    if network_mode not in {"dhcp", "static"}:
        raise ConfigError("network.mode must be 'dhcp' or 'static'")
    network = NetworkOptions(
        mode=network_mode,
        interface_match=_str_list(n, "interface_match", ["en*", "eth*"], "network"),
        address=_str(n, "address", "192.168.0.2/24", "network"),
        gateway=_str(n, "gateway", "", "network"),
        dns=_str_list(n, "dns", [], "network"),
    )

    extra_users = []
    raw_users = s.get("users", {})
    if not isinstance(raw_users, dict):
        raise ConfigError("[system.users] must be a table")
    for name, raw in raw_users.items():
        if not isinstance(raw, dict):
            raise ConfigError(f"[system.users.{name}] must be a table")
        extra_users.append(
            User(
                name=name,
                password_hash=_str(raw, "password_hash", "", f"system.users.{name}"),
                password=_str(raw, "password", "", f"system.users.{name}"),
                shell=_str(raw, "shell", "/bin/bash", f"system.users.{name}"),
                groups=_str_list(raw, "groups", [], f"system.users.{name}"),
                authorized_keys=_str_list(raw, "authorized_keys", [], f"system.users.{name}"),
                create_home=_bool(raw, "create_home", True, f"system.users.{name}"),
            )
        )

    system = SystemOptions(
        hostname=_str(s, "hostname", "linbu", "system"),
        timezone=_str(s, "timezone", "UTC", "system"),
        locale=_str(s, "locale", "C.UTF-8", "system"),
        keymap=_str(s, "keymap", "us", "system"),
        console=_str(s, "console", "ttyS0", "system"),
        root_password_hash=_str(s, "root_password_hash", "", "system"),
        root_password=_str(s, "root_password", "", "system"),
        root_authorized_keys=_str_list(s, "root_authorized_keys", [], "system"),
        os_name=_str(s, "os_name", "Linux From Scratch", "system"),
        os_version=_str(s, "os_version", "13.1-systemd", "system"),
        extra_users=extra_users,
    )

    permit = _str(sh, "permit_root_login", "prohibit-password", "ssh")
    if permit not in {"yes", "no", "prohibit-password", "forced-commands-only"}:
        raise ConfigError("ssh.permit_root_login has an invalid value")
    ssh = SshOptions(
        enabled=_bool(sh, "enabled", True, "ssh"),
        port=_int(sh, "port", 22, "ssh"),
        permit_root_login=permit,
        password_authentication=_bool(sh, "password_authentication", False, "ssh"),
        authorized_keys=_str_list(sh, "authorized_keys", [], "ssh"),
    )

    kernel_options = k.get("options", {})
    if not isinstance(kernel_options, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in kernel_options.items()
    ):
        raise ConfigError("[kernel.options] must map CONFIG_* names to strings")
    kernel = KernelOptions(
        version=_str(k, "version", "7.1.8", "kernel"),
        base=_str(k, "base", "defconfig", "kernel"),
        options=dict(kernel_options),
        extra_cmdline=_str(k, "extra_cmdline", "", "kernel"),
    )

    packages = PackagesOptions(
        record=_bool(p, "record", True, "packages"),
        compression=_str(p, "compression", "gzip", "packages"),
    )
    if packages.compression not in {"gzip", "zstd", "xz"}:
        raise ConfigError("packages.compression must be gzip, zstd or xz")

    extras = ExtrasOptions(
        ssh=_bool(e, "ssh", True, "extras"),
        curl=_bool(e, "curl", True, "extras"),
        wget=_bool(e, "wget", True, "extras"),
        ca_bundle_url=_str(e, "ca_bundle_url", "https://curl.se/ca/cacert.pem", "extras"),
        ca_bundle_sha256=_str(e, "ca_bundle_sha256", "", "extras"),
    )

    return Config(
        path=path,
        root=root,
        build=build,
        image=image,
        qemu=qemu,
        network=network,
        system=system,
        ssh=ssh,
        kernel=kernel,
        packages=packages,
        extras=extras,
    )
