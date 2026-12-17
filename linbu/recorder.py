from __future__ import annotations

import json
import stat
import time
from pathlib import Path

from .chroot import run_in_chroot
from .config import Config
from .log import Logger
from .proc import run
from .recipes import Recipe

RECORD_ROOT = "/var/lib/linbu"
EXCLUDES = [
    "/proc", "/sys", "/dev", "/run", "/tmp", "/sources",
    "/var/log", "/var/cache", "/var/lib/linbu",
    "/root/.cache", "/var/tmp", "/.linbu",
]


def archive_argv(lfs: Path, archive: Path, listing: Path,
                 compression: str) -> list[str]:
    """Build the tar command for a recorded package.

    ``--no-recursion`` is essential: the file list contains parent directories
    (/var/lib, /usr, ...) whose ctime changed because a child was installed.
    Without it tar would archive those directories recursively and end up
    storing the whole filesystem, including the package database itself.
    """
    argv = ["tar", "--no-recursion", "-C", str(lfs)]
    if compression == "xz":
        argv.append("-cJf")
    elif compression == "zstd":
        argv += ["--zstd", "-cf"]
    else:
        argv.append("-czf")
    argv += [str(archive), "-T", str(listing)]
    return argv


class Recorder:
    """Record files installed by a recipe into a manifest and tarball.

    GNU find's -cnewer is used: installing a file (even with a preserved
    mtime) changes its ctime, so new and replaced files are both captured.
    """

    def __init__(self, cfg: Config, logger: Logger):
        self.cfg = cfg
        self.logger = logger

    def enabled(self, recipe: Recipe) -> bool:
        return (
            self.cfg.packages.record
            and recipe.kind == "package"
            and recipe.chapter in (8, 9, 90)
        )

    def _prepare_dirs(self) -> None:
        path = self.cfg.build.lfs / RECORD_ROOT.lstrip("/")
        (path / "packages").mkdir(parents=True, exist_ok=True)
        (path / "tmp").mkdir(parents=True, exist_ok=True)

    def begin(self, recipe: Recipe) -> None:
        if not self.enabled(recipe):
            return
        self._prepare_dirs()
        script = (
            f"mkdir -p {RECORD_ROOT}/packages {RECORD_ROOT}/tmp\n"
            f"rm -f {RECORD_ROOT}/.files\n"
            f"touch {RECORD_ROOT}/.marker\n"
        )
        run_in_chroot(
            self.cfg, script,
            name="recorder-begin",
            log=self.cfg.logs_dir / "recorder.log",
            logger=self.logger,
        )

    def finish(self, recipe: Recipe) -> None:
        if not self.enabled(recipe):
            return
        excludes = " -o ".join(f"-path {p}" for p in EXCLUDES)
        script = (
            f"find / -xdev \\( {excludes} \\) -prune -o "
            f"-cnewer {RECORD_ROOT}/.marker -print > {RECORD_ROOT}/.files\n"
        )
        run_in_chroot(
            self.cfg, script,
            name="recorder-find",
            log=self.cfg.logs_dir / "recorder.log",
            logger=self.logger,
        )
        self._archive(recipe)

    def _archive(self, recipe: Recipe) -> None:
        lfs = self.cfg.build.lfs
        files_file = lfs / RECORD_ROOT.lstrip("/") / ".files"
        paths = []
        for line in files_file.read_text(errors="replace").splitlines():
            line = line.strip()
            if not line.startswith("/"):
                continue
            rel = line.lstrip("/")
            if (lfs / rel).exists() or (lfs / rel).is_symlink():
                paths.append((line, rel))
        if not paths:
            self.logger.detail(f"package {recipe.name}: no files recorded")
            return

        pkg_dir = lfs / RECORD_ROOT.lstrip("/") / "packages" / recipe.name
        pkg_dir.mkdir(parents=True, exist_ok=True)

        entries = []
        for absolute, rel in paths:
            full = lfs / rel
            try:
                st = full.lstat()
            except OSError:
                continue
            kind = "d" if stat.S_ISDIR(st.st_mode) else "l" if stat.S_ISLNK(st.st_mode) else "f"
            entry = {
                "path": absolute,
                "type": kind,
                "mode": oct(stat.S_IMODE(st.st_mode)),
                "mtime": int(st.st_mtime),
            }
            if kind == "f":
                entry["size"] = st.st_size
            if kind == "l":
                entry["target"] = str(full.readlink())
            entries.append(entry)

        manifest = {
            "name": recipe.name,
            "version": recipe.version,
            "title": recipe.title,
            "chapter": recipe.chapter,
            "installed_at": int(time.time()),
            "files": entries,
        }
        (pkg_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")

        rel_list = pkg_dir / ".files"
        rel_list.write_text("\n".join(rel for _, rel in paths) + "\n")
        archive = pkg_dir / self._archive_name()
        run(archive_argv(lfs, archive, rel_list, self.cfg.packages.compression),
            echo=False)
        rel_list.unlink(missing_ok=True)
        self.logger.detail(f"recorded {len(entries)} files for {recipe.name}")

    def _archive_name(self) -> str:
        ext = {"gzip": "tar.gz", "xz": "tar.xz", "zstd": "tar.zst"}[self.cfg.packages.compression]
        return f"files.{ext}"
