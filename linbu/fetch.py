from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

from .config import Config
from .errors import LinbuError
from .log import Logger
from .proc import run


@dataclass
class Source:
    digest: str
    url: str

    @property
    def filename(self) -> str:
        return self.url.rsplit("/", 1)[-1]

    @property
    def algorithm(self) -> str:
        return "sha256" if len(self.digest) == 64 else "md5"


def parse_manifest(path: Path) -> list[Source]:
    sources: list[Source] = []
    if not path.exists():
        raise LinbuError(f"source manifest not found: {path}")
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) != 2:
            raise LinbuError(f"bad source manifest line in {path}: {line!r}")
        sources.append(Source(parts[0].lower(), parts[1]))
    return sources


def digest_file(path: Path, algorithm: str) -> str:
    h = hashlib.new(algorithm)
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def verify(path: Path, source: Source) -> bool:
    return path.exists() and digest_file(path, source.algorithm) == source.digest


GNU_MIRROR = "https://ftpmirror.gnu.org/"
LFS_MIRROR = "https://ftp.osuosl.org/pub/lfs/lfs-packages/{version}/"


def book_version(book: str) -> str:
    """'13.1-systemd' -> '13.1'."""
    return book.split("-", 1)[0]


def candidates(url: str, book: str = "") -> list[str]:
    """Return fallback URLs for mirrors that redirect to unreachable hosts."""
    mirrors = []
    if book:
        version = book_version(book)
        if version:
            mirrors.append(LFS_MIRROR.format(version=version) + url.rsplit("/", 1)[-1])
    urls = [url]
    if url.startswith(GNU_MIRROR):
        rest = url[len(GNU_MIRROR):]
        urls += [
            "https://ftp.gnu.org/gnu/" + rest,
            "https://mirrors.kernel.org/gnu/" + rest,
        ]
    if url.startswith("https://sourceware.org/pub/binutils/"):
        name = url.rsplit("/", 1)[-1]
        urls.append("https://ftp.gnu.org/gnu/binutils/" + name)
    if url.startswith("https://sourceware.org/ftp/elfutils/"):
        urls.append(url.replace("https://sourceware.org/ftp/elfutils/",
                                "https://sourceware.org/pub/elfutils/", 1))
    if url.startswith("https://www.sourceware.org/pub/"):
        urls.append(url.replace("https://www.sourceware.org/pub/",
                                "https://sourceware.org/pub/", 1))
    if url.startswith("https://www.greenwoodsoftware.com/less/"):
        urls.append(url.replace("https://www.greenwoodsoftware.com/less/",
                                "https://ftp.gnu.org/gnu/less/", 1))
    if url.startswith("https://sqlite.org/"):
        urls.append(url.replace("https://sqlite.org/",
                                "https://www.sqlite.org/", 1))
        name = url.rsplit("/", 1)[-1]
        urls.append("https://sources.buildroot.net/sqlite/" + name)
    if url.startswith("https://ftp.openbsd.org/"):
        urls.append(url.replace("https://ftp.openbsd.org/",
                                "https://cdn.openbsd.org/", 1))
    if url.startswith("https://www.kernel.org/"):
        urls.append(url.replace("https://www.kernel.org/",
                                "https://mirrors.edge.kernel.org/", 1))
    if "sourceforge.net/projects/" in url:
        # .../projects/<name>/files/<path> -> downloads.sourceforge.net/project/<name>/<path>
        rest = url.split("/projects/", 1)[1]
        project, _, path = rest.partition("/files/")
        if path:
            urls.append("https://downloads.sourceforge.net/project/"
                        + project + "/" + path.removesuffix("/download"))
    if url.startswith("https://downloads.sourceforge.net/"):
        urls.append(url.replace("https://downloads.sourceforge.net/",
                                "https://prdownloads.sourceforge.net/", 1))
    # Try the mirrors first: the canonical host is often the one that
    # redirects to an unreachable or rate-limited mirror.
    return list(dict.fromkeys(mirrors + urls[1:] + urls[:1]))


def download(source: Source, dest_dir: Path, logger: Logger, book: str = "") -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / source.filename
    tmp = dest.with_suffix(dest.suffix + ".part")
    if verify(dest, source):
        logger.detail(f"cached {dest.name}")
        return dest

    logger.step(f"download {source.filename}")
    failures: list[str] = []
    for url in candidates(source.url, book):
        argv = [
            "curl", "-fL", "--retry", "2", "--retry-delay", "2",
            "--retry-all-errors", "--connect-timeout", "20",
            "--speed-limit", "1024", "--speed-time", "30",
            "--max-time", "1800", "--progress-bar",
            "-o", str(tmp), url,
        ]
        code = run(argv, log=None, echo=False, check=False)
        if code == 0 and verify(tmp, source):
            tmp.replace(dest)
            return dest
        tmp.unlink(missing_ok=True)
        if code != 0:
            failures.append(f"{url}: curl exit {code}")
        else:
            failures.append(f"{url}: checksum mismatch")
        logger.detail(f"failed: {url}")

    raise LinbuError(
        f"cannot download {source.filename}\n  " + "\n  ".join(failures)
    )


def all_sources(cfg: Config) -> list[Source]:
    sources = parse_manifest(cfg.sources_manifest)
    if cfg.extras_manifest.exists():
        sources += parse_manifest(cfg.extras_manifest)
    return sources


def missing(cfg: Config) -> list[Source]:
    return [s for s in all_sources(cfg) if not verify(cfg.sources_dir / s.filename, s)]


def fetch(cfg: Config, logger: Logger) -> int:
    sources = all_sources(cfg)
    pending = [s for s in sources if not verify(cfg.sources_dir / s.filename, s)]
    logger.stage(f"Sources: {len(sources) - len(pending)} cached, {len(pending)} to download")
    failures: list[str] = []
    for source in pending:
        try:
            download(source, cfg.sources_dir, logger, cfg.build.book)
        except LinbuError as exc:
            logger.error(str(exc))
            failures.append(source.filename)
    if cfg.extras.ca_bundle_url:
        try:
            fetch_ca_bundle(cfg, logger)
        except LinbuError as exc:
            logger.error(str(exc))
            failures.append("cacert.pem")
    if failures:
        raise LinbuError(
            f"{len(failures)} source(s) could not be downloaded: "
            + ", ".join(failures[:10])
            + (" ..." if len(failures) > 10 else "")
        )
    logger.success(f"Sources ready in {cfg.sources_dir}")
    return len(pending)


def fetch_ca_bundle(cfg: Config, logger: Logger) -> Path | None:
    if not (cfg.extras.curl or cfg.extras.wget):
        return None
    url = cfg.extras.ca_bundle_url
    if not url:
        return None
    dest = cfg.sources_dir / "cacert.pem"
    if dest.exists():
        if cfg.extras.ca_bundle_sha256:
            if digest_file(dest, "sha256") == cfg.extras.ca_bundle_sha256.lower():
                return dest
        else:
            # Without a pin, keep the cached bundle: the file changes over time.
            return dest
    logger.detail("download CA bundle")
    tmp = dest.with_suffix(".pem.part")
    run(["curl", "-fL", "--retry", "3", "--retry-all-errors",
         "--connect-timeout", "20", "--max-time", "120",
         "-o", str(tmp), url], echo=False)
    actual = digest_file(tmp, "sha256")
    if cfg.extras.ca_bundle_sha256 and actual != cfg.extras.ca_bundle_sha256.lower():
        tmp.unlink(missing_ok=True)
        raise LinbuError(
            f"CA bundle checksum mismatch\n  expected {cfg.extras.ca_bundle_sha256}\n  actual   {actual}"
        )
    if not cfg.extras.ca_bundle_sha256:
        logger.detail(f"CA bundle sha256: {actual} (pin it in [extras])")
    tmp.replace(dest)
    return dest


def extract_hint(url: str) -> str:
    return re.sub(r"\.(tar\.(xz|gz|bz2|zst)|tgz|tbz2)$", "", url.rsplit("/", 1)[-1])
