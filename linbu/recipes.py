from __future__ import annotations

import shutil
from dataclasses import dataclass, field
from pathlib import Path

from .config import Config
from .errors import LinbuError
from .log import Logger
from .proc import output, run


@dataclass
class Step:
    run: str
    test: bool = False


@dataclass
class Recipe:
    name: str
    title: str
    chapter: int
    kind: str = "package"
    version: str = ""
    tarball: str = ""
    source_dir: str = ""
    steps: list[Step] = field(default_factory=list)

    @property
    def unit(self) -> str:
        return f"recipe:{self.chapter:02d}:{self.name}"

    @property
    def id(self) -> str:
        return f"{self.chapter:02d}-{self.name}"

    def script(self, tests: bool) -> str:
        parts = []
        for step in self.steps:
            if step.test and not tests:
                continue
            parts.append(step.run.strip())
        return "\n\n".join(parts) + "\n"


def _load_recipe(path: Path) -> Recipe:
    import tomllib

    with path.open("rb") as fh:
        data = tomllib.load(fh)
    steps = [
        Step(run=s["run"], test=bool(s.get("test", False)))
        for s in data.get("steps", [])
    ]
    return Recipe(
        name=data["name"],
        title=data.get("title", data["name"]),
        chapter=int(data["chapter"]),
        kind=data.get("kind", "package"),
        version=data.get("version", ""),
        tarball=data.get("tarball", ""),
        source_dir=data.get("source_dir", ""),
        steps=steps,
    )


def load_all(cfg: Config) -> list[Recipe]:
    base = cfg.build.recipes
    if not base.exists():
        raise LinbuError(f"recipe directory not found: {base}")
    recipes: list[Recipe] = []
    for path in sorted(base.rglob("*.toml")):
        if path.parent.name.startswith("."):
            continue
        recipes.append(_load_recipe(path))
    return recipes


def by_chapter(recipes: list[Recipe], chapter: int) -> list[Recipe]:
    return [r for r in recipes if r.chapter == chapter]


def top_dir_of(tarball: Path) -> str:
    names = output(["tar", "-tf", str(tarball)]).splitlines()
    tops = {n.split("/", 1)[0] for n in names if n and not n.startswith("./")}
    tops.discard("")
    if len(tops) == 1:
        return tops.pop()
    return ""


def prepare_source(cfg: Config, recipe: Recipe, logger: Logger) -> Path:
    """Extract the recipe tarball into $LFS/sources and return the source dir."""
    if not recipe.tarball:
        return Path("/")
    sources = cfg.build.lfs / "sources"
    archive = sources / recipe.tarball
    if not archive.exists():
        raise LinbuError(f"source archive missing: {archive} (run `linbu fetch`)")

    top = top_dir_of(archive) or recipe.source_dir
    target = sources / top
    if target.exists():
        shutil.rmtree(target)
    logger.detail(f"extract {recipe.tarball}")
    if recipe.chapter in (5, 6):
        run(["runuser", "-u", "lfs", "--", "tar", "-xf", str(archive), "-C", str(sources)],
            log=cfg.logs_dir / f"{recipe.id}-extract.log", echo=False)
    else:
        run(["tar", "-xf", str(archive), "-C", str(sources)], echo=False)
    if not target.exists():
        # Archive layout differs from the conventional top-level directory.
        candidates = [p for p in sources.iterdir() if p.is_dir()]
        raise LinbuError(
            f"expected source directory {target} after extracting {recipe.tarball} "
            f"(top-level dirs: {[p.name for p in candidates][:10]})"
        )
    return target


def source_cwd_in_chroot(recipe: Recipe) -> str:
    if not recipe.tarball:
        return "/"
    return f"/sources/{recipe.source_dir}"


def source_cwd_on_host(cfg: Config, recipe: Recipe) -> Path:
    return cfg.build.lfs / "sources" / recipe.source_dir


def package_dirs(cfg: Config) -> None:
    for p in (cfg.build.workdir, cfg.build.sources, cfg.build.logs):
        p.mkdir(parents=True, exist_ok=True)
