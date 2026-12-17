from __future__ import annotations

import io
import json
import os
import re
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from linbu import cli
from linbu.config import ConfigError, load, parse_size
from linbu.errors import LinbuError, StateError
from linbu.fetch import candidates, digest_file, parse_manifest, verify
from linbu.image import extend_partition
from linbu.proc import which
from linbu.recipes import Recipe, load_all
from linbu.stages import check_space
from linbu.state import DONE, State

REPO = Path(__file__).resolve().parent.parent
RECIPES = REPO / "recipes" / "13.1-systemd"
SOURCES = REPO / "linbu" / "data" / "13.1-systemd" / "sources.txt"
EXTRAS = REPO / "linbu" / "data" / "13.1-systemd" / "extras.txt"


def write_config(root: Path, tmp: Path, extra: str = "") -> Path:
    path = root / "linbu.toml"
    path.write_text(
        f"""
[build]
recipes = "{RECIPES}"
lfs = "{tmp}/lfs"
workdir = "{tmp}/build"
jobs = 2

[image]
path = "{tmp}/build/linbu.img"

[system.users.alice]
password_hash = "$6$hash"
authorized_keys = ["ssh-ed25519 AAAA alice@host"]
{extra}
"""
    )
    return path


class ConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="linbu-test-"))
        self.root = self.tmp / "project"
        self.root.mkdir()

    def test_defaults_and_users(self) -> None:
        cfg = load(write_config(self.root, self.tmp))
        self.assertEqual(cfg.build.book, "13.1-systemd")
        self.assertEqual(cfg.build.jobs, 2)
        self.assertFalse(cfg.build.tests)
        self.assertEqual(cfg.build.state, (self.tmp / "build/state.json").resolve())
        self.assertEqual(cfg.system.hostname, "linbu")
        self.assertEqual(cfg.image.boot, "bios")
        self.assertEqual(cfg.image.size, "30G")
        self.assertEqual(cfg.root_device(), "/dev/vda1")
        self.assertEqual(len(cfg.system.extra_users), 1)
        alice = cfg.system.extra_users[0]
        self.assertEqual(alice.name, "alice")
        self.assertEqual(alice.groups, [])
        self.assertEqual(alice.authorized_keys, ["ssh-ed25519 AAAA alice@host"])

    def test_uefi_root_device(self) -> None:
        path = write_config(self.root, self.tmp, extra="")
        text = path.read_text().replace(
            '[image]\npath =',
            '[image]\nboot = "uefi"\npath =',
        )
        path.write_text(text)
        cfg = load(path)
        self.assertEqual(cfg.image.partition_table, "gpt")
        self.assertEqual(cfg.root_device(), "/dev/vda2")

    def test_invalid_network_mode(self) -> None:
        path = write_config(self.root, self.tmp)
        path.write_text(path.read_text() + '\n[network]\nmode = "magic"\n')
        with self.assertRaises(ConfigError):
            load(path)

    def test_only_ext4_is_supported(self) -> None:
        path = write_config(self.root, self.tmp)
        path.write_text(path.read_text().replace(
            '[image]\npath =', '[image]\nfilesystem = "xfs"\npath ='))
        with self.assertRaises(ConfigError):
            load(path)

    def test_bios_with_gpt_is_rejected(self) -> None:
        path = write_config(self.root, self.tmp)
        path.write_text(path.read_text().replace(
            '[image]\npath =', '[image]\npartition_table = "gpt"\npath ='))
        with self.assertRaises(ConfigError):
            load(path)

    def test_size_parsing(self) -> None:
        self.assertEqual(parse_size("30G"), 30 * 1024**3)
        self.assertEqual(parse_size("512M"), 512 * 1024**2)
        self.assertEqual(parse_size("1024"), 1024)
        self.assertIsNone(parse_size("huge"))

    def test_too_small_image_is_rejected(self) -> None:
        path = write_config(self.root, self.tmp)
        path.write_text(path.read_text().replace(
            '[image]\npath =', '[image]\nsize = "10G"\npath ='))
        with self.assertRaises(ConfigError):
            load(path)

    def test_space_check(self) -> None:
        check_space(self.tmp, 0, "a test")
        with self.assertRaises(LinbuError):
            check_space(self.tmp, 1024**6, "a huge build")

    def test_example_config_is_valid_toml(self) -> None:
        example = REPO / "linbu" / "data" / "linbu.toml.example"
        target = self.root / "linbu.toml"
        target.write_text(example.read_text())
        # Relative paths in the example are resolved next to the config, so use
        # a project root that has recipes/.
        cfg = load(target)
        self.assertEqual(cfg.build.recipes, (self.root / "recipes/13.1-systemd").resolve())
        self.assertEqual(cfg.extras.ca_bundle_url, "https://curl.se/ca/cacert.pem")


class RecipeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = Path(tempfile.mkdtemp(prefix="linbu-recipes-"))
        cls.cfg = load(write_config(cls.tmp, cls.tmp))
        cls.recipes = load_all(cls.cfg)

    def recipe(self, name: str) -> Recipe:
        for recipe in self.recipes:
            if recipe.name == name:
                return recipe
        raise AssertionError(f"recipe not found: {name}")

    def test_counts(self) -> None:
        chapters = {}
        for recipe in self.recipes:
            chapters[recipe.chapter] = chapters.get(recipe.chapter, 0) + 1
        self.assertEqual(chapters, {5: 5, 6: 17, 7: 10, 8: 83, 90: 3})

    def test_unique_units(self) -> None:
        units = [r.unit for r in self.recipes]
        self.assertEqual(len(units), len(set(units)))

    def test_interactive_commands_removed(self) -> None:
        for recipe in self.recipes:
            for step in recipe.steps:
                self.assertNotIn("vim -c ':options'", step.run)
                self.assertNotIn("passwd root", step.run)
                self.assertNotIn("tzselect", step.run)

    def test_cleanup_is_non_interactive(self) -> None:
        cleanup = self.recipe("cleanup")
        script = cleanup.script(tests=False)
        self.assertIn("find /tmp -mindepth 1 -maxdepth 1 -exec rm -rf {} +", script)
        self.assertNotIn("rm -rf /tmp/{*,.*}", script)

    def test_grub_is_split(self) -> None:
        grub = self.recipe("grub")
        efi = self.recipe("grub-efi")
        self.assertFalse(any("--with-platform=efi" in s.run for s in grub.steps))
        self.assertTrue(all("--with-platform=efi" in s.run for s in efi.steps
                            if s.run.lstrip().startswith("./configure")))

    def test_tests_are_optional(self) -> None:
        for recipe in self.recipes:
            with_tests = recipe.script(tests=True)
            without = recipe.script(tests=False)
            if any(step.test for step in recipe.steps):
                self.assertGreater(len(with_tests), len(without), recipe.name)
            else:
                self.assertEqual(with_tests, without, recipe.name)

    def test_no_placeholder_commands(self) -> None:
        placeholder = re.compile(r"(?:^|\s)\.\.\.(?:\s|$)")
        for recipe in self.recipes:
            for step in recipe.steps:
                self.assertIsNone(placeholder.search(step.run),
                                  f"{recipe.unit}: {step.run!r}")
        gmp = self.recipe("gmp")
        self.assertTrue(gmp.steps[0].run.lstrip().startswith("sed -i"))

    def test_stripping_tolerates_non_elf_and_keeps_dbg(self) -> None:
        script = self.recipe("stripping").script(tests=False)
        # The book says non-ELF "file format not recognized" errors from the
        # final loop are harmless; under bash -e they must not abort the build.
        self.assertIn("strip --strip-unneeded $i || true", script)
        # Resuming the recipe must not replace saved debug info with an empty
        # file generated from an already stripped library.
        self.assertIn("[ -f $LIB.dbg ] || objcopy --only-keep-debug", script)

    def test_glibc_disables_test_installation_without_tests(self) -> None:
        # The sed step before `make install` is part of the installation, not
        # a test: without it glibc's test-installation.pl fails in chroot.
        glibc = next(r for r in self.recipes
                     if r.name == "glibc" and r.chapter == 8)
        script = glibc.script(tests=False)
        sed = "sed '/test-installation/s@$(PERL)@echo not running@' -i ../Makefile"
        self.assertIn(sed, script)
        self.assertLess(script.index(sed), script.index("make install"))

    def test_tarballs_exist_in_manifests(self) -> None:
        available = {s.filename for s in parse_manifest(SOURCES)}
        available |= {s.filename for s in parse_manifest(EXTRAS)}
        for recipe in self.recipes:
            if not recipe.tarball:
                self.assertIn(recipe.kind, {"phase"}, recipe.name)
                continue
            self.assertIn(recipe.tarball, available, recipe.name)
            self.assertTrue(recipe.source_dir, recipe.name)

    def test_kernel_version_matches_source(self) -> None:
        sources = {s.filename for s in parse_manifest(SOURCES)}
        self.assertIn(f"linux-{self.cfg.kernel.version}.tar.xz", sources)

    def test_importer_keeps_glibc_install_sed_as_main_step(self) -> None:
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "import_book", REPO / "tools" / "import_book.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        cmd = ("sed '/test-installation/s@$(PERL)@echo not running@' "
               "-i ../Makefile")
        self.assertEqual(module.classify(cmd, "Install Glibc"), "main")
        self.assertEqual(module.classify("ABI=32 ./configure ...", "Note"), "skip")
        stripped = module.transform(
            "    objcopy --only-keep-debug --compress-debug-sections=zstd $LIB $LIB.dbg\n"
            "        * ) strip --strip-unneeded $i\n"
        )
        self.assertIn("[ -f $LIB.dbg ] || objcopy --only-keep-debug", stripped)
        self.assertIn("strip --strip-unneeded $i || true", stripped)


class SourceTests(unittest.TestCase):
    def test_parse_manifest_rejects_bad_lines(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sources.txt"
            path.write_text("garbage\n")
            with self.assertRaises(LinbuError):
                parse_manifest(path)

    def test_lfs_mirror_is_preferred(self) -> None:
        urls = candidates(
            "https://sourceware.org/pub/binutils/releases/binutils-2.47.tar.xz",
            "13.1-systemd",
        )
        self.assertEqual(
            urls[0],
            "https://ftp.osuosl.org/pub/lfs/lfs-packages/13.1/binutils-2.47.tar.xz",
        )
        self.assertEqual(
            urls[-1],
            "https://sourceware.org/pub/binutils/releases/binutils-2.47.tar.xz",
        )

    def test_fallback_mirrors(self) -> None:
        self.assertIn(
            "https://ftp.gnu.org/gnu/binutils/binutils-2.47.tar.xz",
            candidates(
                "https://sourceware.org/pub/binutils/releases/binutils-2.47.tar.xz"
            ),
        )
        self.assertIn(
            "https://sources.buildroot.net/sqlite/sqlite-autoconf-3530400.tar.gz",
            candidates("https://sqlite.org/2026/sqlite-autoconf-3530400.tar.gz"),
        )
        self.assertIn(
            "https://downloads.sourceforge.net/project/procps-ng/Production/"
            "procps-ng-4.0.7.tar.xz",
            candidates(
                "https://sourceforge.net/projects/procps-ng/files/Production/"
                "procps-ng-4.0.7.tar.xz"
            ),
        )
        self.assertIn(
            "https://ftp.gnu.org/gnu/less/less-704.tar.gz",
            candidates("https://www.greenwoodsoftware.com/less/less-704.tar.gz"),
        )

    def test_parse_and_verify(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sources.txt"
            payload = Path(tmp) / "file.tar.gz"
            payload.write_bytes(b"linbu")
            digest = digest_file(payload, "md5")
            path.write_text(f"{digest}  https://example.invalid/file.tar.gz\n")
            source = parse_manifest(path)[0]
            self.assertEqual(source.filename, "file.tar.gz")
            self.assertEqual(source.algorithm, "md5")
            self.assertTrue(verify(payload, source))
            payload.write_bytes(b"changed")
            self.assertFalse(verify(payload, source))


class ImageTests(unittest.TestCase):
    def test_extend_partition_fills_the_disk(self) -> None:
        sfdisk = which("sfdisk")
        if sfdisk is None:
            self.skipTest("sfdisk is not installed")
        with tempfile.TemporaryDirectory() as tmp:
            image = Path(tmp) / "disk.img"
            image.write_bytes(b"")
            os.truncate(image, 64 * 1024**2)
            subprocess.run(
                [sfdisk, "--quiet", str(image)],
                input="label: dos\n,,83,*\n", text=True,
                check=True, capture_output=True,
            )
            os.truncate(image, 128 * 1024**2)
            extend_partition(image, 1)
            dump = subprocess.run(
                [sfdisk, "-d", str(image)], text=True,
                check=True, capture_output=True,
            ).stdout
            m = re.search(r"start=\s*(\d+),\s*size=\s*(\d+)", dump)
            self.assertIsNotNone(m)
            end = int(m.group(1)) + int(m.group(2))
            self.assertEqual(end, (128 * 1024**2) // 512)

    def test_grow_requires_a_larger_size(self) -> None:
        from linbu.image import grow
        from linbu.log import Logger

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            root = tmp_path / "project"
            root.mkdir()
            cfg = load(write_config(root, tmp_path))
            cfg.image.path.parent.mkdir(parents=True, exist_ok=True)
            cfg.image.path.write_bytes(b"")
            os.truncate(cfg.image.path, 40 * 1024**3)
            with self.assertRaises(LinbuError):
                grow(cfg, Logger(), "30G")
            with self.assertRaises(LinbuError):
                grow(cfg, Logger(), "40G")


class RecorderTests(unittest.TestCase):
    def test_archive_does_not_recurse_into_directories(self) -> None:
        from linbu.recorder import archive_argv

        tar = which("tar")
        if tar is None:
            self.skipTest("tar is not installed")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "dir").mkdir()
            (root / "dir" / "big").write_bytes(b"x" * 4096)
            (root / "file").write_text("hello")
            listing = root / "list"
            listing.write_text("dir\nfile\n")
            archive = root / "files.tar.gz"
            subprocess.run(
                [tar, *archive_argv(root, archive, listing, "gzip")[1:]],
                check=True, capture_output=True,
            )
            names = subprocess.run(
                [tar, "-tzf", str(archive)],
                check=True, capture_output=True, text=True,
            ).stdout.split()
            # The nested "big" file must not be pulled in: only the directory
            # entry itself and the explicitly listed file are archived.
            self.assertEqual(sorted(n.rstrip("/") for n in names), ["dir", "file"])


class StateTests(unittest.TestCase):
    def test_state_file_is_user_readable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            State(path).save()
            self.assertEqual(path.stat().st_mode & 0o777, 0o644)

    def test_resume_cycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            state = State(path)
            state.start("recipe:08:zlib")
            self.assertEqual(state.status("recipe:08:zlib"), "running")
            state.finish("recipe:08:zlib", files=3)
            state.save()

            again = State(path)
            self.assertTrue(again.is_done("recipe:08:zlib"))
            self.assertEqual(again.unit("recipe:08:zlib")["files"], 3)
            self.assertEqual(again.clear("recipe:"), 1)
            self.assertFalse(again.is_done("recipe:08:zlib"))

    def test_corrupt_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            path.write_text("{not json")
            with self.assertRaises(StateError):
                State(path)

    def test_done_constant(self) -> None:
        self.assertEqual(DONE, "done")
        self.assertEqual(json.dumps(DONE), '"done"')


class CliTests(unittest.TestCase):
    def test_init_and_plan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = write_config(root, root)
            out = io.StringIO()
            with redirect_stdout(out):
                code = cli.main(["plan", "-c", str(cfg_path)])
            self.assertEqual(code, 0)
            text = out.getvalue()
            self.assertIn("stage:kernel", text)
            self.assertIn("recipe:08:grub-efi", text)

            target = root / "init.toml"
            with redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(["init", str(target)]), 0)
            self.assertIn("[build]", target.read_text())

    def test_missing_config(self) -> None:
        code = cli.main(["status", "-c", "/nonexistent/linbu.toml"])
        self.assertEqual(code, 1)


if __name__ == "__main__":
    unittest.main()
