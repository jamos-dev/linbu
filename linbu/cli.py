from __future__ import annotations

import argparse
import getpass
import os
import shutil
import sys
from pathlib import Path

from . import __version__, image, mounts
from .chroot import chroot_env
from .config import Config, load
from .errors import LinbuError
from .fetch import all_sources, fetch, missing
from .host import doctor
from .log import Logger
from .proc import output, run
from .stages import Builder
from .state import State

DEFAULT_CONFIG = "linbu.toml"


def _config(args: argparse.Namespace) -> Config:
    return load(args.config)


def _state(cfg: Config) -> State:
    return State(cfg.build.state)


def _builder(cfg: Config, logger: Logger, allow_fetch: bool = True) -> Builder:
    builder = Builder(cfg, logger, _state(cfg))
    builder.allow_fetch = allow_fetch
    return builder


def cmd_init(args: argparse.Namespace) -> int:
    from importlib.resources import files

    target = Path(args.path)
    if target.exists() and not args.force:
        print(f"{target} already exists", file=sys.stderr)
        return 1
    example = files("linbu").joinpath("data/linbu.toml.example")
    target.write_text(example.read_text())
    print(f"wrote {target}")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    cfg = _config(args)
    logger = Logger()
    # Without root the build-only checks cannot be enforced; show them as
    # warnings instead of failing an otherwise usable host.
    return 0 if doctor(cfg, logger, include_build=os.geteuid() == 0) else 1


def cmd_fetch(args: argparse.Namespace) -> int:
    cfg = _config(args)
    logger = Logger()
    fetch(cfg, logger)
    return 0


def cmd_build(args: argparse.Namespace) -> int:
    cfg = _config(args)
    logger = Logger()
    if args.jobs:
        cfg.build.jobs = args.jobs
    if args.tests is not None:
        cfg.build.tests = args.tests
    if args.keep_going:
        cfg.build.keep_going = True

    builder = _builder(cfg, logger, allow_fetch=not args.no_fetch)
    builder.build(
        from_unit=_normalize_from(args.from_unit),
        only=args.only,
        force=args.force,
        keep_mounted=args.keep_mounted,
    )
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    cfg = _config(args)
    state = _state(cfg)
    units = state.data["units"]
    done = sum(1 for u in units.values() if u.get("status") == "done")
    failed = [name for name, u in units.items() if u.get("status") == "failed"]
    running = [name for name, u in units.items() if u.get("status") == "running"]

    print(f"config:  {cfg.path}")
    print(f"book:    {cfg.build.book}")
    print(f"image:   {cfg.image.path} "
          f"({'exists' if cfg.image.path.exists() else 'missing'})")
    if cfg.image.path.exists():
        print(f"size:    {cfg.image.path.stat().st_size / 1024**3:.1f} GiB")
    mounted = os.path.ismount(cfg.build.lfs)
    print(f"$LFS:    {cfg.build.lfs} ({'mounted' if mounted else 'not mounted'})")
    print(f"state:   {cfg.build.state}")
    print(f"units:   {done} done, {len(units)} recorded")
    if running:
        print(f"running: {', '.join(running)}")
    if failed:
        print(f"failed:  {', '.join(failed)}")
        for name in failed:
            print(f"  {name}: {units[name].get('error', '')}")
    last = state.get("last_unit")
    if last:
        print(f"last:    {last}")
    return 0


def cmd_plan(args: argparse.Namespace) -> int:
    cfg = _config(args)
    state = _state(cfg)
    builder = _builder(cfg, Logger())
    print(f"{'unit':<40} status")
    for unit in builder._ordered_units():
        print(f"{unit:<40} {state.status(unit) or '-'}")
    return 0


def cmd_mount(args: argparse.Namespace) -> int:
    cfg = _config(args)
    logger = Logger()
    builder = _builder(cfg, logger)
    builder.preflight()
    builder.ensure_image()
    mounts.ensure_virtual(cfg, logger)
    return 0


def cmd_umount(args: argparse.Namespace) -> int:
    cfg = _config(args)
    logger = Logger()
    mounts.unmount_virtual(cfg, logger)
    image.unmount(cfg, logger)
    return 0


def cmd_shell(args: argparse.Namespace) -> int:
    cfg = _config(args)
    logger = Logger()
    if os.geteuid() != 0:
        raise LinbuError("shell requires root (use sudo)")
    if not os.path.ismount(cfg.build.lfs):
        raise LinbuError(f"{cfg.build.lfs} is not mounted; run `linbu mount` first")
    mounts.ensure_virtual(cfg, logger)
    env = chroot_env(cfg, tests=cfg.build.tests)
    env_args = [f"{k}={v}" for k, v in env.items()]
    print(f"entering {cfg.build.lfs} (exit to return)")
    os.execvp("chroot", [
        "chroot", str(cfg.build.lfs), "/usr/bin/env", "-i", *env_args,
        "/bin/bash", "--login",
    ])
    return 0


def cmd_qemu(args: argparse.Namespace) -> int:
    cfg = _config(args)
    logger = Logger()
    if os.path.ismount(cfg.build.lfs):
        raise LinbuError("image is mounted; run `linbu umount` first")
    if not shutil.which("qemu-system-x86_64"):
        raise LinbuError("qemu-system-x86_64 is not installed")

    argv = ["qemu-system-x86_64", "-m", str(cfg.qemu.memory),
            "-smp", str(cfg.qemu.cpus),
            "-drive", f"file={cfg.image.path},format=raw,if=virtio",
            "-netdev", "user,id=net0",
            "-device", "virtio-net-pci,netdev=net0"]
    if cfg.qemu.kvm and os.path.exists("/dev/kvm"):
        argv += ["-enable-kvm", "-cpu", "host"]
    if cfg.image.boot == "uefi":
        ovmf = next((p for p in (
            "/usr/share/OVMF/OVMF_CODE.fd",
            "/usr/share/edk2/x64/OVMF_CODE.fd",
            "/usr/share/edk2-ovmf/x64/OVMF_CODE.fd",
        ) if os.path.exists(p)), None)
        if not ovmf:
            raise LinbuError("UEFI image requires OVMF firmware (install ovmf)")
        argv += ["-bios", ovmf]
    if not cfg.qemu.display:
        argv += ["-nographic"]
    argv += cfg.qemu.extra_args
    logger.info(" ".join(argv))
    return run(argv, echo=False, check=False)


def cmd_image_create(args: argparse.Namespace) -> int:
    cfg = _config(args)
    logger = Logger()
    builder = _builder(cfg, logger)
    builder.preflight()
    if args.force:
        mounts.unmount_virtual(cfg, logger)
        image.unmount(cfg, logger)
        state = _state(cfg)
        state.clear("recipe:")
        state.clear("stage:")
        state.save()
    image.create(cfg, logger, force=args.force)
    return 0


def cmd_image_grow(args: argparse.Namespace) -> int:
    cfg = _config(args)
    logger = Logger()
    builder = _builder(cfg, logger)
    builder.preflight()
    mounts.unmount_virtual(cfg, logger)
    image.unmount(cfg, logger)
    image.grow(cfg, logger, args.size)
    return 0


def cmd_clean(args: argparse.Namespace) -> int:
    cfg = _config(args)
    if not args.yes:
        raise LinbuError("pass --yes to confirm")
    if args.all:
        path = cfg.build.workdir
        if path.exists():
            shutil.rmtree(path)
            print(f"removed {path}")
        return 0
    if args.state:
        cfg.build.state.unlink(missing_ok=True)
        print(f"removed {cfg.build.state}")
    if args.logs and cfg.build.logs.exists():
        shutil.rmtree(cfg.build.logs)
        print(f"removed {cfg.build.logs}")
    return 0


def cmd_hash_password(args: argparse.Namespace) -> int:
    password = getpass.getpass("password: ")
    confirm = getpass.getpass("repeat: ")
    if password != confirm:
        print("passwords do not match", file=sys.stderr)
        return 1
    result = output(["openssl", "passwd", "-6", "-stdin"], input_text=password + "\n")
    print("\nAdd this to linbu.toml:\n")
    print(f'root_password_hash = "{result.strip()}"')
    return 0


def cmd_sources(args: argparse.Namespace) -> int:
    cfg = _config(args)
    present = all_sources(cfg)
    absent = missing(cfg)
    print(f"sources dir: {cfg.sources_dir}")
    print(f"missing:     {len(absent)} of {len(present)}")
    for source in absent[:20]:
        print(f"  {source.filename}")
    if len(absent) > 20:
        print(f"  ... {len(absent) - 20} more")
    return 0 if not absent else 1


def _normalize_from(value: str | None) -> str | None:
    if not value:
        return None
    aliases = {
        "chapter5": "05-", "chapter05": "05-", "ch5": "05-",
        "chapter6": "06-", "chapter06": "06-", "ch6": "06-",
        "chapter7": "07-", "chapter07": "07-", "ch7": "07-",
        "chapter8": "08-", "chapter08": "08-", "ch8": "08-",
        "extras": "stage:extras", "system": "stage:system",
        "kernel": "stage:kernel", "boot": "stage:boot",
        "finalize": "stage:finalize", "host": "stage:host",
        "chroot": "stage:chroot", "image": "stage:image",
    }
    return aliases.get(value, value)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="linbu",
        description="Declarative Linux From Scratch build automation",
    )
    parser.add_argument("--version", action="version", version=f"linbu {__version__}")
    parser.add_argument("-c", "--config", default=DEFAULT_CONFIG,
                        help=f"config file (default: {DEFAULT_CONFIG})")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("init", help="create a config file from the example")
    p.add_argument("path", nargs="?", default=DEFAULT_CONFIG)
    p.add_argument("--force", action="store_true")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("doctor", help="check the host for LFS prerequisites")
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser("fetch", help="download all sources")
    p.set_defaults(func=cmd_fetch)

    p = sub.add_parser("build", help="build the image")
    p.add_argument("--from", dest="from_unit", help="reset state and continue from a unit")
    p.add_argument("--only", help="build only recipes matching this string")
    p.add_argument("--force", action="store_true", help="with --only: rerun even if done")
    p.add_argument("--keep-going", action="store_true")
    p.add_argument("--keep-mounted", action="store_true",
                   help="do not unmount the image after a successful build")
    p.add_argument("--no-fetch", action="store_true")
    p.add_argument("-j", "--jobs", type=int)
    group = p.add_mutually_exclusive_group()
    group.add_argument("--tests", dest="tests", action="store_true", default=None)
    group.add_argument("--no-tests", dest="tests", action="store_false")
    p.set_defaults(func=cmd_build)

    p = sub.add_parser("status", help="show build state")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("plan", help="show the build plan and unit state")
    p.set_defaults(func=cmd_plan)

    p = sub.add_parser("mount", help="mount the image and virtual filesystems")
    p.set_defaults(func=cmd_mount)

    p = sub.add_parser("umount", help="unmount the image")
    p.set_defaults(func=cmd_umount)

    p = sub.add_parser("shell", help="chroot into the image")
    p.set_defaults(func=cmd_shell)

    p = sub.add_parser("qemu", help="boot the image in QEMU")
    p.set_defaults(func=cmd_qemu)

    p = sub.add_parser("sources", help="show missing sources")
    p.set_defaults(func=cmd_sources)

    p = sub.add_parser("clean", help="remove state/logs")
    p.add_argument("--state", action="store_true")
    p.add_argument("--logs", action="store_true")
    p.add_argument("--all", action="store_true", help="remove the whole workdir")
    p.add_argument("--yes", action="store_true")
    p.set_defaults(func=cmd_clean)

    p = sub.add_parser("hash-password", help="print a crypt(3) hash for the config")
    p.set_defaults(func=cmd_hash_password)

    p = sub.add_parser("image", help="image management")
    isub = p.add_subparsers(dest="image_command", required=True)
    q = isub.add_parser("create", help="create and format the disk image")
    q.add_argument("--force", action="store_true")
    q.set_defaults(func=cmd_image_create)
    q = isub.add_parser("grow", help="grow the image and its filesystem in place")
    q.add_argument("size", nargs="?", help="new size (default: image.size)")
    q.set_defaults(func=cmd_image_grow)

    # Accept -c/--config after the subcommand as well as before it.
    for child in sub.choices.values():
        child.add_argument("-c", "--config", default=argparse.SUPPRESS,
                           help=f"config file (default: {DEFAULT_CONFIG})")
    for child in isub.choices.values():
        child.add_argument("-c", "--config", default=argparse.SUPPRESS,
                           help=f"config file (default: {DEFAULT_CONFIG})")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not hasattr(args, "config") or args.config is None:
        args.config = DEFAULT_CONFIG
    try:
        return args.func(args)
    except LinbuError as exc:
        print(f"linbu: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
