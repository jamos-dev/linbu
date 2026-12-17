#!/usr/bin/env python3
"""Generate declarative linbu recipes from an unpacked LFS book.

The LFS book HTML is the source of truth for package versions and build
commands.  This importer converts the command blocks of chapters 5-8 into
TOML recipes.  It is meant to be run by a maintainer when a new LFS release
is imported, not during a normal build.

Usage:
    python3 tools/import_book.py /path/to/13.1 recipes/13.1-systemd \
        linbu/data/13.1-systemd

The unpacked book is available at
https://www.linuxfromscratch.org/lfs/downloads/stable-systemd/
"""

from __future__ import annotations

import argparse
import html
import re
import sys
from pathlib import Path

# Pages that are not packages or whose commands are implemented by linbu
# itself (mounting, chrooting, generating configuration).
SKIP_PAGES = {
    "chapter05/introduction.html",
    "chapter06/introduction.html",
    "chapter07/introduction.html",
    "chapter07/changingowner.html",
    "chapter07/kernfs.html",
    "chapter07/chroot.html",
    "chapter07/cleanup.html",  # "save temporary system" is done by linbu
    "chapter08/introduction.html",
    "chapter08/pkgmgt.html",
    "chapter08/aboutdebug.html",
}

# Package name used in the book -> prefix of the source tarball.
TARBALL_ALIASES = {
    "libstdc++": "gcc",
    "libelf": "elfutils",
    "flit-core": "flit_core",
    "sqlite": "sqlite-autoconf",
    "tcl": "tcl8.6.18-src",
    "linux-headers": "linux",
    "iproute2": "iproute2",
    "d-bus": "dbus",
}

# Commands that are part of a test suite (or test setup/cleanup).  These are
# kept in the recipe, but only executed when build.tests = true.
TEST_LINE = re.compile(
    r"(?:"
    r"\b(?:make|ninja)\b[^\n]*\b(?:check|check-root|check_local|test|tests|test_harness)\b"
    r"|\b(?:su|chown)\b[^\n]*\btester\b"
    r"|\bgroup(?:add|del)\b[^\n]*\bdummy\b"
    r"|\btest_summary\b"
    r"|ulimit -s -H unlimited"
    r"|unshare -m ninja test"
    r"|bash tests/run\.sh"
    r"|grep\b[^\n]*(?:'?\^FAIL|'?\^PASS|Timed out)"
    r")",
    re.MULTILINE,
)

UPGRADE_HINT = re.compile(r"\bupgrad|\bprior to\b", re.IGNORECASE)

# Blocks that only make sense during an interactive/manual session or that
# linbu generates itself (locale, timezone, network).
SKIP_BLOCK = re.compile(
    r"^\s*(?:"
    r"exec /usr/bin/bash --login"
    r"|tzselect"
    r"|passwd root"
    r"|vim -c ':options'"
    r"|ln -sfv /usr/share/zoneinfo/"
    r"|localedef -i "
    r"|make localedata/install-locales"
    r"|\./configure[^\n]*--enable-default-hash-style"
    r")"
)

PLACEHOLDER = re.compile(r"<\s*[A-Za-z][^>\n]*>")

# Standalone "..." used as a placeholder in book notes (for example the 32-bit
# "ABI=32 ./configure ..." hint) must not be imported as a command.
ELLIPSIS_PLACEHOLDER = re.compile(r"(?:^|\s)\.\.\.(?:\s|$)")


def text_of(fragment: str) -> str:
    fragment = re.sub(r"<[^>]+>", "", fragment)
    return html.unescape(fragment)


def clean_title(title: str) -> str:
    title = text_of(title)
    title = title.replace("\xa0", " ").replace("\n", " ")
    return re.sub(r"\s+", " ", title).strip()


def parse_package(title: str, page: Path) -> tuple[str, str | None, int | None]:
    """Return (name, version, pass)."""
    t = clean_title(title)
    t = re.sub(r"^\d+(?:\.\d+)*\.\s*", "", t)  # leading "8.32."
    pass_no = None
    m = re.search(r"-\s*Pass\s+(\d+)$", t, re.IGNORECASE)
    if m:
        pass_no = int(m.group(1))
        t = t[: m.start()].strip()
    if t.startswith("Libstdc++ from "):
        t = t[len("Libstdc++ from "):]
        name = "libstdc++"
    elif t.startswith("Libelf from "):
        t = t[len("Libelf from "):]
        name = "libelf"
    elif t.endswith(" API Headers"):
        t = t[: -len(" API Headers")]
        name = "linux-headers"
    else:
        name = None

    # "Sqlite-3530400", "Bc-7.0.3", "Iana-Etc-20260805"
    m = re.match(r"^(.+?)-(\d[\w.~+-]*)$", t)
    if not m:
        raise SystemExit(f"cannot parse package title {title!r} ({page})")
    if name is None:
        name = m.group(1).lower()
    version = m.group(2)
    name = name.lower()
    if name == "man-pages":
        name = "man-pages"
    return name, version, pass_no


def slug(name: str, pass_no: int | None) -> str:
    s = re.sub(r"[^a-z0-9.+_-]+", "-", name.lower()).strip("-")
    if pass_no:
        s += f"-pass{pass_no}"
    return s


def load_sources(book: Path) -> tuple[dict[str, str], dict[str, str]]:
    """Return (filename -> url, filename -> md5)."""
    urls: dict[str, str] = {}
    for line in (book / "wget-list-systemd").read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        urls[line.rsplit("/", 1)[-1]] = line
    md5: dict[str, str] = {}
    for line in (book / "md5sums").read_text().splitlines():
        parts = line.split()
        if len(parts) == 2:
            md5[parts[1]] = parts[0]
    return urls, md5


def pick_tarball(name: str, version: str | None, filenames: list[str]) -> str:
    prefix = TARBALL_ALIASES.get(name, name).lower()
    candidates = [
        f for f in filenames
        if f.lower().startswith(prefix + "-")
        or f.lower().startswith(prefix)
    ]
    candidates = [f for f in candidates if not f.endswith((".patch", ".zip"))]
    # Prefer the exact version, then the shortest name (avoids docs/html).
    if version:
        exact = [f for f in candidates if version in f]
        if exact:
            candidates = exact
    if not candidates:
        raise SystemExit(f"no tarball for {name!r} (alias {prefix!r})")
    candidates.sort(key=lambda f: (len(f), f))
    return candidates[0]


def source_dir_for(tarball: str) -> str:
    base = re.sub(r"\.(?:tar\.(?:xz|gz|bz2|zst)|tgz|tbz2)$", "", tarball)
    base = re.sub(r"-src$", "", base)
    return base


def blocks(page: Path) -> list[tuple[str, str]]:
    """Return [(command_text, preceding_paragraph_text)]."""
    h = page.read_text()
    out = []
    for m in re.finditer(r'<pre class="userinput">(.*?)</pre>', h, re.DOTALL):
        cmd = text_of(m.group(1)).strip("\n")
        pre = h[: m.start()]
        paras = re.findall(r"<p>(.*?)</p>", pre, re.DOTALL)
        pre_text = clean_title(paras[-1]) if paras else ""
        out.append((cmd, pre_text))
    return out


def classify(cmd: str, pre: str) -> str:
    """Return 'main', 'test' or 'skip'."""
    if not cmd.strip():
        return "skip"
    if SKIP_BLOCK.search(cmd):
        return "skip"
    if PLACEHOLDER.search(cmd):
        return "skip"
    if ELLIPSIS_PLACEHOLDER.search(cmd):
        return "skip"
    if UPGRADE_HINT.search(pre):
        return "skip"
    if TEST_LINE.search(cmd):
        return "test"
    return "main"


def transform(cmd: str) -> str:
    """Apply small fixes that make book commands safe in non-interactive builds."""
    # Brace expansion includes '.' and '..', which rm refuses under bash -e.
    if cmd.strip() == "rm -rf /tmp/{*,.*}":
        return "find /tmp -mindepth 1 -maxdepth 1 -exec rm -rf {} +"
    # $(hostname) is the live host name; linbu writes /etc/hosts again anyway.
    cmd = cmd.replace(
        "127.0.0.1  localhost $(hostname)",
        "127.0.0.1  localhost linbu",
    )
    # The book says "file format not recognized" errors from the final strip
    # loop (scripts, unit files, ...) can be ignored.  Under `set -e` the first
    # one would abort the build, so tolerate failures in that loop.
    cmd = cmd.replace(
        "strip --strip-unneeded $i",
        "strip --strip-unneeded $i || true",
    )
    # Keep existing .dbg files when the stripping recipe is resumed: objcopy on
    # an already stripped library would overwrite full debug info with nothing.
    cmd = re.sub(
        r"(?m)^(\s*)(objcopy --only-keep-debug .*)$",
        r"\1[ -f $LIB.dbg ] || \2",
        cmd,
    )
    return cmd


def toml_escape_multiline(s: str) -> str:
    # Literal multi-line strings keep backslashes (line continuations and
    # regexes) intact.  Three consecutive single quotes would end the string.
    if "'''" in s:
        raise SystemExit("command contains a triple single quote; cannot emit TOML")
    return s


def emit_recipe(
    out: Path,
    index: int,
    chapter: int,
    name: str,
    title: str,
    version: str | None,
    pass_no: int | None,
    tarball: str | None,
    steps: list[tuple[str, bool]],
    kind: str = "package",
) -> Path:
    fname = f"{chapter:02d}-{index:02d}-{slug(name, pass_no)}.toml"
    lines = [
        "# Generated from the LFS 13.1-systemd book by tools/import_book.py.",
        "# Do not edit by hand: changes are overwritten when the book is reimported.",
        f'name = "{slug(name, pass_no)}"',
        f'title = "{clean_title(title)}"',
        f"chapter = {chapter}",
        f'kind = "{kind}"',
    ]
    if version:
        lines.append(f'version = "{version}"')
    if pass_no:
        lines.append(f"pass = {pass_no}")
    if tarball:
        lines.append(f'tarball = "{tarball}"')
        lines.append(f'source_dir = "{source_dir_for(tarball)}"')
    lines.append("")
    if not steps:
        lines.append("# (no commands)")
    for i, (cmd, is_test) in enumerate(steps, 1):
        lines.append("[[steps]]")
        if is_test:
            lines.append("test = true")
        lines.append("run = '''")
        lines.append(toml_escape_multiline(cmd))
        lines.append("'''")
        lines.append("")
    path = out / fname
    path.write_text("\n".join(lines))
    return path


def chapter_page_order(chapter_html: Path) -> list[str]:
    h = chapter_html.read_text()
    links = re.findall(r'<li class="sect1">\s*<a href="([^"]+)"', h, re.DOTALL)
    return links


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("book", type=Path)
    ap.add_argument("recipes", type=Path)
    ap.add_argument("data", type=Path)
    args = ap.parse_args()

    book: Path = args.book
    if not (book / "wget-list-systemd").exists():
        raise SystemExit(f"{book} does not look like an unpacked LFS book")

    urls, md5 = load_sources(book)
    args.data.mkdir(parents=True, exist_ok=True)
    args.recipes.mkdir(parents=True, exist_ok=True)

    # Source manifest consumed by `linbu fetch`.
    src_lines = []
    for fname in sorted(urls):
        digest = md5.get(fname)
        if not digest:
            print(f"warning: no md5 for {fname}", file=sys.stderr)
            digest = "-"
        src_lines.append(f"{digest}  {urls[fname]}")
    (args.data / "sources.txt").write_text("\n".join(src_lines) + "\n")

    for chapter in (5, 6, 7, 8):
        ch_dir = book / f"chapter{chapter:02d}"
        out_dir = args.recipes / f"chapter{chapter:02d}"
        out_dir.mkdir(parents=True, exist_ok=True)
        for stale in out_dir.glob("*.toml"):
            stale.unlink()
        order = chapter_page_order(ch_dir / f"chapter{chapter:02d}.html")
        index = 0
        for href in order:
            if not href.endswith(".html"):
                continue
            rel = f"chapter{chapter:02d}/{href}"
            if rel in SKIP_PAGES:
                continue
            page = ch_dir / href
            h = page.read_text()
            m = re.search(r"<title>(.*?)</title>", h, re.DOTALL)
            if not m:
                continue
            raw_title = m.group(1)
            phase_pages = {"chapter07/creatingdirs.html", "chapter07/createfiles.html",
                           "chapter08/stripping.html", "chapter08/cleanup.html"}
            if rel in phase_pages:
                name, version, pass_no = page.stem.replace("_", "-"), None, None
                tarball = None
                kind = "phase"
            else:
                name, version, pass_no = parse_package(raw_title, page)
                tarball = pick_tarball(name, version, list(urls))
                kind = "package"

            steps = []
            for cmd, pre in blocks(page):
                cmd = transform(cmd.replace("<paper_size>", "A4"))
                cls = classify(cmd, pre)
                if cls == "skip":
                    if cmd.strip():
                        print(f"skip {rel}: {cmd.splitlines()[0][:80]}")
                    continue
                steps.append((cmd, cls == "test"))

            # GRUB builds i386-pc and EFI modules.  Only install EFI modules
            # for UEFI images; keep them in a separate recipe so a BIOS build
            # does not spend time compiling them.
            efi_steps: list[tuple[str, bool]] = []
            if name == "grub":
                split = next(
                    (i for i, (cmd, _) in enumerate(steps) if "--with-platform=efi" in cmd),
                    None,
                )
                if split is not None:
                    steps, efi_steps = steps[:split], steps[split:]

            if not steps:
                print(f"warning: {rel} produced no commands", file=sys.stderr)
                continue
            index += 1
            path = emit_recipe(out_dir, index, chapter, name, raw_title,
                               version, pass_no, tarball, steps, kind)
            print(f"wrote {path.relative_to(args.recipes.parent)} "
                  f"({len(steps)} steps)")
            if efi_steps:
                index += 1
                path = emit_recipe(
                    out_dir, index, chapter, "grub-efi",
                    f"{clean_title(raw_title)} (EFI modules)",
                    version, None, tarball, efi_steps, kind,
                )
                print(f"wrote {path.relative_to(args.recipes.parent)} "
                      f"({len(efi_steps)} steps)")

    print("done")


if __name__ == "__main__":
    main()
