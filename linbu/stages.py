from __future__ import annotations

import os
import shutil
import time
from pathlib import Path

from . import boot, image, kernel, mounts, system
from .chroot import ensure_lfs_user, run_as_lfs, run_in_chroot
from .config import Config
from .errors import CommandFailed, LinbuError
from .fetch import fetch, missing
from .host import doctor
from .log import Logger
from .proc import is_root, run
from .recipes import (
    Recipe,
    by_chapter,
    load_all,
    package_dirs,
    prepare_source,
    source_cwd_in_chroot,
    source_cwd_on_host,
)
from .recorder import Recorder
from .state import State

# Rough free-space needs, in GiB, measured before a stage starts. The LFS book
# budgets about 10 GB for the whole build; linbu keeps every extracted source
# tree and build directory in the image, so it needs considerably more.
CHAPTER_SPACE_GB = {5: 8, 6: 8, 7: 4, 8: 14}
STAGE_SPACE_GB = 2


def check_space(path: Path, needed_gb: float, what: str) -> None:
    """Fail early with an actionable message instead of a tar write error."""
    try:
        free = shutil.disk_usage(path).free
    except OSError:
        return
    if free >= needed_gb * 1024**3:
        return
    raise LinbuError(
        f"not enough free space in {path} for {what}: "
        f"{free / 1024**3:.1f} GiB free, about {needed_gb:.0f} GiB needed.\n"
        "Increase image.size in the config (30G is recommended) and recreate "
        "the image with `linbu image create --force`."
    )


class Builder:
    def __init__(self, cfg: Config, logger: Logger, state: State):
        self.cfg = cfg
        self.logger = logger
        self.state = state
        self.recipes = load_all(cfg)
        self.recorder = Recorder(cfg, logger)
        self.loop: str | None = None
        self.allow_fetch = True

    # ------------------------------------------------------------------ setup
    def preflight(self, need_root: bool = True) -> None:
        if need_root and not is_root():
            raise LinbuError("this command must run as root (use sudo)")
        package_dirs(self.cfg)
        if not doctor(self.cfg, self.logger, include_build=need_root):
            raise LinbuError("host check failed")
        if not self.state.get("image.path"):
            self.state.set("image.path", str(self.cfg.image.path))

    def ensure_image(self) -> None:
        if not self.cfg.image.path.exists():
            self.logger.warning(f"image not found, creating {self.cfg.image.path}")
            image.create(self.cfg, self.logger)
            self.state.set("image.created", int(time.time()))
        self.loop = image.mount(self.cfg, self.logger)
        self.state.set("image.loop", self.loop)
        if not self.state.is_done("stage:image"):
            self.state.finish("stage:image")

    def ensure_sources(self) -> None:
        if self.state.is_done("stage:sources"):
            return
        self.logger.stage("download sources")
        if self.allow_fetch:
            fetch(self.cfg, self.logger)
        else:
            absent = missing(self.cfg)
            if absent:
                raise LinbuError(
                    f"{len(absent)} sources are missing (for example "
                    f"{absent[0].filename}); run `linbu fetch` first"
                )
        self.state.finish("stage:sources")

    def host_setup(self) -> None:
        unit = "stage:host"
        if self.state.is_done(unit):
            return
        self.logger.stage("prepare $LFS directory layout, lfs user and sources")
        lfs = self.cfg.build.lfs
        for path in ("etc", "var", "usr/bin", "usr/lib", "usr/sbin", "lib64", "tools"):
            (lfs / path).mkdir(parents=True, exist_ok=True)
        for name in ("bin", "lib", "sbin"):
            link = lfs / name
            if not link.is_symlink():
                if link.exists():
                    raise LinbuError(f"{link} exists but is not a symlink")
                link.symlink_to(f"usr/{name}")
        ensure_lfs_user(self.cfg, self.logger)

        run(["chown", "-R", "lfs:lfs", str(lfs / "usr"), str(lfs / "etc"),
             str(lfs / "var"), str(lfs / "lib64"), str(lfs / "tools")])

        sources = lfs / "sources"
        sources.mkdir(parents=True, exist_ok=True)
        sources.chmod(0o1777)
        for src in sorted(self.cfg.sources_dir.iterdir()):
            if not src.is_file():
                continue
            dest = sources / src.name
            if dest.exists() and dest.stat().st_size == src.stat().st_size:
                continue
            shutil.copy2(src, dest)
        for src in sources.iterdir():
            try:
                os.chown(src, _uid("lfs"), _gid("lfs"))
            except OSError:
                pass
        self.state.finish(unit)

    # --------------------------------------------------------------- recipes
    def skip_recipe(self, recipe: Recipe) -> bool:
        if recipe.name == "stripping" and not self.cfg.build.strip:
            return True
        if recipe.name == "cleanup" and not self.cfg.build.cleanup:
            return True
        if recipe.chapter == 90:
            if recipe.name == "openssh" and not self.cfg.extras.ssh:
                return True
            if recipe.name == "curl" and not self.cfg.extras.curl:
                return True
            if recipe.name == "wget" and not self.cfg.extras.wget:
                return True
        return recipe.name == "grub-efi" and self.cfg.image.boot != "uefi"

    def run_recipe(self, recipe: Recipe, force: bool = False) -> None:
        unit = recipe.unit
        if self.state.is_done(unit) and not force:
            self.logger.detail(f"skip {unit} (done)")
            return
        if self.skip_recipe(recipe):
            self.logger.detail(f"skip {unit} (disabled in config)")
            self.state.finish(unit, skipped=True)
            return

        self.logger.stage(f"[{recipe.chapter:02d}] {recipe.title}")
        log = self.cfg.logs_dir / f"{recipe.id}.log"
        self.state.start(unit)
        try:
            check_space(self.cfg.build.lfs, 2, recipe.title)
            source = prepare_source(self.cfg, recipe, self.logger)
            if recipe.tarball:
                recipe.source_dir = source.name
            self.recorder.begin(recipe)
            script = recipe.script(self.cfg.build.tests)
            if recipe.chapter in (5, 6):
                run_as_lfs(
                    self.cfg, script,
                    name=recipe.id,
                    log=log,
                    logger=self.logger,
                    cwd=source_cwd_on_host(self.cfg, recipe),
                )
            else:
                run_in_chroot(
                    self.cfg, script,
                    name=recipe.id,
                    log=log,
                    logger=self.logger,
                    cwd=source_cwd_in_chroot(recipe),
                )
            self.recorder.finish(recipe)
        except CommandFailed as exc:
            self.state.fail(unit, str(exc))
            if not self.cfg.build.keep_going:
                raise
            self.logger.error(str(exc))
            return
        self.state.finish(unit)

    def run_chapter(self, chapter: int) -> None:
        for recipe in by_chapter(self.recipes, chapter):
            self.run_recipe(recipe)

    def chroot_setup(self) -> None:
        unit = "stage:chroot"
        mounts.ensure_virtual(self.cfg, self.logger)
        lfs = self.cfg.build.lfs
        run(["mkdir", "-p", str(lfs / "dev"), str(lfs / "proc"),
             str(lfs / "sys"), str(lfs / "run")])
        if self.state.is_done(unit):
            return
        self.logger.stage("change ownership and prepare chroot")
        run(["chown", "--from", "lfs", "-R", "root:root",
             str(lfs / "usr"), str(lfs / "var"), str(lfs / "etc"),
             str(lfs / "tools"), str(lfs / "lib64")])
        run_in_chroot(
            self.cfg,
            "mkdir -p /var/lib/linbu/packages /var/lib/linbu/tmp\n",
            name="prepare-records",
            log=self.cfg.logs_dir / "prepare-records.log",
            logger=self.logger,
        )
        self.state.finish(unit)

    # ---------------------------------------------------------------- system
    def extras(self) -> None:
        unit = "stage:extras"
        recipes = by_chapter(self.recipes, 90)
        if not recipes:
            self.state.finish(unit)
            return
        if self.state.is_done(unit) and not any(
            not self.state.is_done(r.unit) for r in recipes
        ):
            return
        check_space(self.cfg.build.lfs, STAGE_SPACE_GB, "the extras stage")
        self.logger.stage("extras: network tools and SSH")
        for recipe in recipes:
            self.run_recipe(recipe)
        self.state.finish(unit)

    def system_config(self) -> None:
        unit = "stage:system"
        if self.state.is_done(unit):
            return
        system.configure(self.cfg, self.logger)
        self._install_ca_bundle()
        system.write_fstab(self.cfg, self.logger)
        self.state.finish(unit)

    def _install_ca_bundle(self) -> None:
        if not (self.cfg.extras.curl or self.cfg.extras.wget):
            return
        src = self.cfg.sources_dir / "cacert.pem"
        if not src.exists():
            self.logger.warning("CA bundle not found; HTTPS certificates may not verify")
            return
        dest = self.cfg.build.lfs / "etc/ssl/certs/ca-certificates.crt"
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dest)
        dest.chmod(0o644)
        self.logger.detail("installed CA bundle")

    def build_kernel(self) -> None:
        if self.state.is_done("stage:kernel"):
            return
        check_space(self.cfg.build.lfs, STAGE_SPACE_GB, "the kernel")
        kernel.build(self.cfg, self.logger)
        self.state.finish("stage:kernel")

    def install_bootloader(self) -> None:
        if self.state.is_done("stage:boot"):
            return
        boot.grub_config(self.cfg, self.logger)
        boot.install(self.cfg, self.logger)
        self.state.finish("stage:boot")

    def finalize(self) -> None:
        unit = "stage:finalize"
        if self.state.is_done(unit):
            return
        self.logger.stage("clean up")
        lfs = self.cfg.build.lfs
        if self.cfg.build.cleanup:
            run(["rm", "-rf", str(lfs / "tools")])
            if not self.cfg.build.keep_sources:
                run(["rm", "-rf", str(lfs / "sources")])
        self.state.finish(unit)
        self.logger.success("build finished")
        self.logger.note(
            f"""
            Image:  {self.cfg.image.path}
            Run it: linbu qemu
            """
        )

    # ------------------------------------------------------------------ plan
    def plan(self) -> list[Recipe]:
        return list(self.recipes)

    def build(self, from_unit: str | None = None, only: str | None = None,
              force: bool = False, keep_mounted: bool = False) -> None:
        self.preflight()
        self._reset_from(from_unit)
        self.ensure_sources()
        self.ensure_image()
        try:
            self.host_setup()
            if only:
                self._run_only(only, force)
            else:
                for chapter in (5, 6):
                    self._chapter_stage(chapter)
                self.chroot_setup()
                for chapter in (7, 8):
                    self._chapter_stage(chapter)
                self.extras()
                self.system_config()
                self.build_kernel()
                self.install_bootloader()
                self.finalize()
        except Exception:
            self.logger.error("build stopped; the image is still mounted for debugging")
            self.logger.note("  inspect logs under " + str(self.cfg.logs_dir) +
                             "\n  resume with `linbu build`\n  unmount with `linbu umount`")
            raise
        finally:
            if self.state.is_done("stage:finalize") and not keep_mounted:
                mounts.unmount_virtual(self.cfg, self.logger)
                image.unmount(self.cfg, self.logger)

    def _chapter_stage(self, chapter: int) -> None:
        recipes = by_chapter(self.recipes, chapter)
        if any(not self.state.is_done(r.unit) for r in recipes):
            check_space(self.cfg.build.lfs, CHAPTER_SPACE_GB.get(chapter, STAGE_SPACE_GB),
                        f"chapter {chapter}")
        for recipe in recipes:
            self.run_recipe(recipe)

    def _run_only(self, pattern: str, force: bool) -> None:
        matches = [
            r for r in self.recipes
            if pattern in r.unit or pattern in r.name or pattern == r.id
        ]
        if not matches:
            raise LinbuError(f"no recipe matches {pattern!r}")
        needs_chroot = any(r.chapter >= 7 for r in matches)
        needs_host = any(r.chapter <= 6 for r in matches)
        if needs_host:
            self.host_setup()
        if needs_chroot:
            self.host_setup()
            self.chroot_setup()
        for recipe in matches:
            self.run_recipe(recipe, force=force)

    def _reset_from(self, from_unit: str | None) -> None:
        if not from_unit:
            return
        ordered = self._ordered_units()
        index = None
        for i, unit in enumerate(ordered):
            if from_unit in unit:
                index = i
                break
        if index is None:
            raise LinbuError(f"--from does not match any unit: {from_unit}")
        for unit in ordered[index:]:
            if unit not in {"stage:mount", "stage:sources"}:
                self.state.data["units"].pop(unit, None)
        self.state.save()
        self.logger.info(f"reset {len(ordered) - index} units from {from_unit}")

    def _ordered_units(self) -> list[str]:
        units = ["stage:sources", "stage:image", "stage:host"]
        units += [r.unit for r in self.recipes if r.chapter in (5, 6)]
        units.append("stage:chroot")
        units += [r.unit for r in self.recipes if r.chapter in (7, 8)]
        units.append("stage:extras")
        units += [r.unit for r in self.recipes if r.chapter == 90]
        units += ["stage:system", "stage:kernel", "stage:boot", "stage:finalize"]
        return units


def _uid(name: str) -> int:
    import pwd

    return pwd.getpwnam(name).pw_uid


def _gid(name: str) -> int:
    import grp

    return grp.getgrnam(name).gr_gid
