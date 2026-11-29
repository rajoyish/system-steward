"""Homebrew disk usage: what formulae, casks and downloads take, and what could be reclaimed.

Business logic only. Finding and running ``brew`` lives in ``platforms``; sizes come from the same
``Scan`` the Storage view uses, so ``--timeout`` limits each location the same way.
"""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
import datetime
import json
import os
from pathlib import Path
import re
from typing import Any

from platforms import IS_WINDOWS
from system_steward import Entry, Scan, pretty_path, size_label

if IS_WINDOWS:
    from platforms.windows import brew_executable, run_brew
else:
    from platforms.darwin import brew_executable, run_brew

FORMULAE, CASKS, CACHE = "Formulae", "Casks", "Cache"
KINDS = {FORMULAE: "formula", CASKS: "cask"}
# (key, card title, description) for the summary cards, total first.
PARTS = (("total", "HOMEBREW", "Formulae, casks and downloads"),
         ("formulae", "FORMULAE", "Command-line packages"),
         ("casks", "CASKS", "GUI apps"),
         ("cache", "DOWNLOAD CACHE", "Downloaded installers"))
GROUP_OF = {"formulae": FORMULAE, "casks": CASKS, "cache": CACHE}
TOP = 15
GIB, LARGE, MEDIUM = 1024 ** 3, 1024 ** 3, 500 * 1024 ** 2
PENDING = ("queued", "scanning")
# python@3.13, node@22, openssl@3, postgresql@17 … (the base name may itself be installed too).
FAMILY = re.compile(r"^(?P<base>[A-Za-z0-9][\w+.-]*?)@(?P<version>\d[\w.]*)$")
SIZE = r"[\d.]+\s*[KMGTP]?B"
CLEANUP_LINE = re.compile(rf"^Would remove: (?P<path>.+?) \((?:[^()]*, )?(?P<size>{SIZE})\)\s*$")
CLEANUP_TOTAL = re.compile(rf"would free approximately (?P<size>{SIZE})", re.IGNORECASE)
UNITS = {"B": 1, "KB": 1024, "MB": 1024 ** 2, "GB": 1024 ** 3, "TB": 1024 ** 4, "PB": 1024 ** 5}


class Unavailable(Exception):
    """Homebrew cannot be shown. ``reason`` is "windows", "missing" or "error"."""
    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


@dataclass
class Layout:
    brew: str
    prefix: Path
    cache: Path

    @property
    def cellar(self) -> Path:
        return self.prefix / "Cellar"

    @property
    def caskroom(self) -> Path:
        return self.prefix / "Caskroom"


@dataclass
class Package:
    name: str
    kind: str              # "formula" or "cask"
    versions: list[str]    # installed versions, oldest first
    path: str

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.name}"

    @property
    def version(self) -> str:
        if not self.versions:
            return "—"
        return self.versions[-1] + (f" +{len(self.versions) - 1}" if len(self.versions) > 1 else "")


@dataclass
class Member:
    name: str
    used_by: list[str] | None  # None when `brew uses` could not answer


@dataclass
class Facts:
    """What brew itself says could go (gathered once per refresh, independent of sizes)."""
    cleanup: list[tuple[str, int]] = field(default_factory=list)
    cleanup_total: int | None = None
    autoremove: list[str] = field(default_factory=list)
    families: dict[str, list[Member]] = field(default_factory=dict)
    outdated: dict[str, str] = field(default_factory=dict)  # package key ("formula:wget") → newest version
    leaves: set[str] | None = None   # formulae no other installed formula needs (None: brew didn't say)
    pinned: set[str] = field(default_factory=set)
    services: list["Service"] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def is_dependency(self, package: "Package") -> bool:
        """Another installed formula needs this one (from `brew leaves`)."""
        return package.kind == "formula" and self.leaves is not None and package.name not in self.leaves

    def upgradable(self) -> list[str]:
        """Outdated package keys `brew upgrade` will act on (pinned formulae are skipped)."""
        return [key for key in sorted(self.outdated) if key.partition(":")[2] not in self.pinned or key.startswith("cask:")]


@dataclass
class Service:
    name: str
    status: str        # started, stopped, none, error, scheduled, unknown
    user: str | None = None


@dataclass
class PackageInfo:
    """`brew info` details for one package, shown when a table row is opened."""
    description: str = ""
    homepage: str = ""
    dependencies: list[str] = field(default_factory=list)
    used_by: list[str] | None = None   # None when `brew uses` could not answer (or for casks)
    on_request: bool | None = None     # installed by you (True) or as a dependency (False)
    caveats: str = ""


@dataclass
class Hint:
    key: str
    title: str
    detail: str
    size: int | None = None
    command: str | None = None


@dataclass
class Target:
    """One line in the confirmation dialog (the shape ConfirmDialog lists)."""
    label: str
    path: str
    effect: str


def brew(layout_or_path: "Layout | str", args: list[str], timeout: float | None) -> str:
    """stdout of a brew command that must succeed; raises OSError or TimeoutError otherwise."""
    executable = layout_or_path.brew if isinstance(layout_or_path, Layout) else layout_or_path
    code, output = run_brew(executable, args, timeout)
    if code:
        raise OSError(f"brew {' '.join(args)} exited with status {code}")
    return output


def locate(timeout: float = 120, executable: str | None = None) -> Layout:
    """Where this Homebrew lives. Raises ``Unavailable`` on Windows or when brew is missing or broken."""
    if IS_WINDOWS:
        raise Unavailable("windows", "Homebrew is a package manager for macOS and Linux, so there is nothing to show on Windows.")
    executable = executable or brew_executable()
    if not executable:
        raise Unavailable("missing", "Homebrew isn't installed. Get it from https://brew.sh, then press r to look again.")
    try:
        prefix = brew(executable, ["--prefix"], timeout).strip()
        cache = brew(executable, ["--cache"], timeout).strip()
    except (OSError, TimeoutError) as exc:
        raise Unavailable("error", f"Homebrew didn't answer: {exc}. Press r to try again.") from exc
    if not prefix or not cache:
        raise Unavailable("error", "Homebrew didn't report its prefix or cache. Press r to try again.")
    return Layout(executable, Path(prefix), Path(cache))


def version_key(text: str) -> tuple:
    return tuple((0, int(part)) if part.isdigit() else (1, part) for part in re.split(r"(\d+)", text) if part)


def listing(folder: Path) -> list[os.DirEntry]:
    try:
        with os.scandir(folder) as items:
            return sorted((item for item in items if not item.name.startswith(".") and item.is_dir(follow_symlinks=False)),
                          key=lambda item: item.name.casefold())
    except OSError:
        return []


def installed(layout: Layout) -> list[Package]:
    """Formulae (kegs in Cellar) and casks (Caskroom), with versions read from their folders."""
    packages = []
    for folder, group in ((layout.cellar, FORMULAE), (layout.caskroom, CASKS)):
        for item in listing(folder):
            versions = sorted((version.name for version in listing(Path(item.path))), key=version_key)
            packages.append(Package(item.name, KINDS[group], versions, item.path))
    return packages


def entries(layout: Layout, packages: list[Package]) -> list[Entry]:
    """Scan entries: one per package (so the table and cards fill as each is measured) and the cache."""
    groups = {kind: group for group, kind in KINDS.items()}
    result = [Entry(package.name, package.path, groups[package.kind]) for package in packages]
    result.append(Entry("Download cache", str(layout.cache), CACHE))
    return result


def short(name: str) -> str:
    """Tap formulae print as "user/tap/name"; folders in Cellar use just "name"."""
    return name.strip().rsplit("/", 1)[-1]


def package_names(output: str) -> list[str]:
    """Package names from brew's one-per-line output, without tap prefixes."""
    return [short(name) for name in output.split()]


def parse_size(text: str) -> int:
    match = re.fullmatch(r"([\d.]+)\s*([KMGTP]?B)", text.strip(), re.IGNORECASE)
    if not match:
        return 0
    return round(float(match.group(1)) * UNITS[match.group(2).upper()])


def parse_cleanup(output: str) -> tuple[list[tuple[str, int]], int | None]:
    """`brew cleanup -n` → ([(path, bytes)], total bytes or None)."""
    items = [(match["path"], parse_size(match["size"])) for match in map(CLEANUP_LINE.match, output.splitlines()) if match]
    total = CLEANUP_TOTAL.search(output)
    return items, parse_size(total["size"]) if total else None


def parse_autoremove(output: str) -> list[str]:
    """`brew autoremove -n` → formula names listed under its "Would autoremove" heading."""
    found, listed = [], False
    for line in output.splitlines():
        line = line.strip()
        if line.startswith("==>"):
            listed = "autoremove" in line.lower()
        elif listed and line and " " not in line:
            found.append(short(line))
    return found


def parse_outdated(output: str) -> dict[str, str]:
    """`brew outdated --json=v2` → {"formula:wget": "1.25.0", "cask:firefox": "131.0"}."""
    try:
        data = json.loads(output or "{}")
    except ValueError:
        return {}
    result = {}
    for group, kind in (("formulae", "formula"), ("casks", "cask")):
        for item in data.get(group) or []:
            if isinstance(item, dict) and item.get("name") and item.get("current_version"):
                result[f"{kind}:{short(item['name'])}"] = str(item["current_version"])
    return result


def parse_services(output: str) -> list[Service]:
    """`brew services list --json` → services, in brew's order."""
    try:
        data = json.loads(output or "[]")
    except ValueError:
        return []
    return [Service(str(item["name"]), str(item.get("status") or "unknown"), item.get("user"))
            for item in data if isinstance(item, dict) and item.get("name")] if isinstance(data, list) else []


def parse_info(output: str, kind: str) -> PackageInfo:
    """`brew info --json=v2` for one formula or cask."""
    try:
        data = json.loads(output or "{}")
    except ValueError:
        return PackageInfo()
    items = data.get("formulae" if kind == "formula" else "casks") or []
    if not items or not isinstance(items[0], dict):
        return PackageInfo()
    item = items[0]
    installed = [entry for entry in item.get("installed") or [] if isinstance(entry, dict)]
    on_request = installed[-1].get("installed_on_request") if installed else None
    return PackageInfo(description=str(item.get("desc") or ""), homepage=str(item.get("homepage") or ""),
                       dependencies=[str(name) for name in item.get("dependencies") or []] if kind == "formula" else [],
                       on_request=on_request if isinstance(on_request, bool) else None,
                       caveats=str(item.get("caveats") or "").strip())


def version_families(names: list[str]) -> dict[str, list[str]]:
    """{base: [members]} for formula families with two or more versions installed side by side."""
    installed_names = set(names)
    families: dict[str, list[str]] = {}
    for name in names:
        match = FAMILY.match(name)
        if match:
            families.setdefault(match["base"], []).append(name)
    result = {}
    for base, members in sorted(families.items()):
        if base in installed_names:
            members.append(base)
        if len(members) >= 2:
            result[base] = sorted(members, key=lambda name: version_key(name.partition("@")[2] or "~"))
    return result


def gather_facts(layout: Layout, packages: list[Package], timeout: float = 120) -> Facts:
    """Ask brew what cleanup and autoremove would do and who uses each duplicate version (in parallel)."""
    facts = Facts()
    formulae = [package.name for package in packages if package.kind == "formula"]
    families = version_families(formulae)

    def ask(args: list[str]) -> tuple[str | None, str | None]:
        try:
            return brew(layout, args, timeout), None
        except (OSError, TimeoutError) as exc:
            return None, str(exc)

    members = [name for names in families.values() for name in names]
    with ThreadPoolExecutor(max_workers=4) as pool:
        cleanup = pool.submit(ask, ["cleanup", "-n"])
        autoremove = pool.submit(ask, ["autoremove", "-n"])
        outdated = pool.submit(ask, ["outdated", "--json=v2"])
        leaves = pool.submit(ask, ["leaves"])
        pinned = pool.submit(ask, ["list", "--pinned"])
        services = pool.submit(ask, ["services", "list", "--json"])
        uses = dict(zip(members, pool.map(lambda name: ask(["uses", "--installed", name]), members), strict=True))
        for future, parse in ((cleanup, parse_cleanup), (autoremove, parse_autoremove), (outdated, parse_outdated)):
            output, error = future.result()
            if error:
                facts.warnings.append(error)
            elif parse is parse_cleanup:
                facts.cleanup, facts.cleanup_total = parse_cleanup(output)
            elif parse is parse_autoremove:
                facts.autoremove = parse_autoremove(output)
            else:
                facts.outdated = parse_outdated(output)
        output, error = leaves.result()
        facts.leaves = set(package_names(output)) if output is not None else None
        output, _error = pinned.result()
        facts.pinned = set(package_names(output or ""))
        output, _error = services.result()  # missing on some setups: no services is the honest answer
        facts.services = parse_services(output or "")
        if error:
            facts.warnings.append(error)
    for base, names in families.items():
        facts.families[base] = []
        for name in names:
            output, error = uses[name]
            if error:
                facts.warnings.append(error)
            facts.families[base].append(Member(name, None if error else package_names(output)))
    return facts


def finished(entry: Entry) -> bool:
    return entry.status not in PENDING


def totals(scan_entries: list[Entry]) -> dict[str, tuple[int, bool]]:
    """{card key: (bytes, measured)}; a card is measured once every location it covers is."""
    result = {}
    for key, group in GROUP_OF.items():
        members = [entry for entry in scan_entries if entry.group == group]
        result[key] = (sum(entry.size for entry in members), all(map(finished, members)))
    result["total"] = (sum(size for size, _ in result.values()), all(done for _, done in result.values()))
    return result


def card_path(layout: Layout, key: str) -> str:
    return pretty_path({"total": layout.prefix, "formulae": layout.cellar, "casks": layout.caskroom,
                        "cache": layout.cache}[key])


def severity(size: int) -> str:
    """"large" (≥ 1 GiB), "medium" (≥ 500 MiB) or "" for a size."""
    return "large" if size >= LARGE else "medium" if size >= MEDIUM else ""


def largest(packages: list[Package], sizes: dict[str, int], needle: str = "", limit: int = TOP) -> list[Package]:
    """The ``limit`` largest packages whose name contains ``needle``."""
    needle = needle.casefold().strip()
    matches = [package for package in packages if needle in package.name.casefold()]
    return sorted(matches, key=lambda package: (-sizes.get(package.path, 0), package.name.casefold()))[:limit]


def under(path: str, folder: Path) -> bool:
    return Path(path) == folder or Path(path).is_relative_to(folder)


def old_kegs(layout: Layout, facts: Facts) -> list[tuple[str, int]]:
    """Cleanup items that are outdated kegs or casks (everything else it lists is cache or logs)."""
    return [(path, size) for path, size in facts.cleanup if under(path, layout.cellar) or under(path, layout.caskroom)]


def unused_members(facts: Facts) -> dict[str, list[str]]:
    """{family: [members nothing installed depends on]}."""
    return {base: [member.name for member in members if member.used_by == []]
            for base, members in facts.families.items()}


def keg_label(layout: Layout, path: str) -> str:
    """"python@3.13 3.13.0" for a Cellar path, the plain name otherwise."""
    for folder in (layout.cellar, layout.caskroom):
        if under(path, folder):
            return " ".join(Path(path).relative_to(folder).parts[:2])
    return Path(path).name


def listed(names: list[str], limit: int = 4) -> str:
    return ", ".join(names[:limit]) + (f" +{len(names) - limit} more" if len(names) > limit else "")


def clean_cache_amount(layout: Layout, facts: Facts | None, cache_size: int) -> int:
    """Space `brew cleanup --prune=all` frees: the whole download cache plus old kegs."""
    return cache_size + (sum(size for _, size in old_kegs(layout, facts)) if facts else 0)


def autoremove_amount(layout: Layout, facts: Facts | None, sizes: dict[str, int]) -> int:
    if not facts:
        return 0
    return sum(sizes.get(str(layout.cellar / name), 0) for name in facts.autoremove)


def insights(layout: Layout, facts: Facts | None, sizes: dict[str, int], cache_size: int) -> list[Hint]:
    """Reclaimable space worth a look, largest first."""
    hints = []
    if cache_size:
        hints.append(Hint("cache", "Download cache",
                          f"brew cleanup --prune=all frees ~{size_label(cache_size)}", cache_size,
                          "brew cleanup --prune=all"))
    if facts is None:
        return hints
    kegs = old_kegs(layout, facts)
    if kegs:
        count = len(kegs)
        hints.append(Hint("old-kegs", f"{count} old version{'s' * (count != 1)} kept after upgrades",
                          listed([keg_label(layout, path) for path, _ in kegs]) + " · brew cleanup removes them",
                          sum(size for _, size in kegs), "brew cleanup"))
    unused = unused_members(facts)
    for base, members in facts.families.items():
        names = [member.name for member in members]
        spare = unused[base]
        if spare:
            detail = f"{listed(names)} · nothing depends on {listed(spare, 3)}"
            command = "brew uninstall " + " ".join(spare)
        else:
            detail = f"{listed(names)} · each one is used by another formula"
            command = None
        hints.append(Hint(f"family-{base}", f"{len(names)} {base} versions side by side", detail,
                          sum(sizes.get(str(layout.cellar / name), 0) for name in spare) or None, command))
    if facts.autoremove:
        count = len(facts.autoremove)
        hints.append(Hint("autoremove", f"{count} dependenc{'ies' if count != 1 else 'y'} nothing needs any more",
                          listed(facts.autoremove) + " · brew autoremove removes them",
                          autoremove_amount(layout, facts, sizes), "brew autoremove"))
    hints.sort(key=lambda hint: -(hint.size or 0))
    running = [service.name for service in facts.services if service.status in ("started", "scheduled")]
    failed = [service.name for service in facts.services if service.status == "error"]
    if running:
        count = len(running)
        hints.append(Hint("services", f"{count} background service{'s' * (count != 1)} running",
                          listed(running) + " · brew services stop <name> stops one", None, "brew services stop"))
    if failed:
        hints.append(Hint("services-failed", f"{len(failed)} service{'s' * (len(failed) != 1)} failed to start",
                          listed(failed) + " · brew services info <name> shows why", None, "brew services info"))
    if facts.outdated:
        count = len(facts.outdated)
        names = [f"{key.partition(':')[2]} → {version}" for key, version in sorted(facts.outdated.items())]
        hints.append(Hint("updates", f"{count} newer version{'s' * (count != 1)} available", listed(names, 3) +
                          " · brew upgrade installs them", None, "brew upgrade"))
    return hints


def reclaimable(hints: list[Hint]) -> int:
    """Space the hints could free together (a formula can appear in two hints, so this is an estimate)."""
    return sum(hint.size or 0 for hint in hints)


def clean_cache_targets(layout: Layout, facts: Facts | None, cache_size: int) -> list[Target]:
    targets = [Target(f"Download cache · {size_label(cache_size)}", str(layout.cache),
                      "Downloaded bottles and installers. Homebrew downloads them again if it needs them.")]
    for path, size in old_kegs(layout, facts) if facts else []:
        targets.append(Target(f"{keg_label(layout, path)} · {size_label(size)}", path,
                              "An older version kept after an upgrade; the current version stays installed."))
    return targets


def autoremove_targets(layout: Layout, facts: Facts | None, sizes: dict[str, int]) -> list[Target]:
    return [Target(f"{name} · {size_label(sizes.get(str(layout.cellar / name), 0))}", str(layout.cellar / name),
                   "Installed as a dependency; no installed formula needs it now.")
            for name in (facts.autoremove if facts else [])]


def package_info(layout: Layout, package: Package, timeout: float = 120) -> PackageInfo:
    """Description, homepage, dependencies and dependants of one installed package."""
    info = parse_info(brew(layout, ["info", "--json=v2", f"--{package.kind}", package.name], timeout), package.kind)
    if package.kind == "formula":
        try:
            info.used_by = package_names(brew(layout, ["uses", "--installed", package.name], timeout))
        except (OSError, TimeoutError):
            info.used_by = None
    else:
        info.used_by = []
    return info


def upgrade_args(package: Package | None = None) -> list[str]:
    """`brew upgrade` for one package, or every outdated one."""
    return ["upgrade", f"--{package.kind}", package.name] if package else ["upgrade"]


def uninstall_args(package: Package) -> list[str]:
    return ["uninstall", f"--{package.kind}", package.name]


def upgrade_targets(facts: Facts | None, packages: list[Package]) -> list[Target]:
    by_key = {package.key: package for package in packages}
    targets = []
    for key in facts.upgradable() if facts else []:
        package = by_key.get(key)
        current = package.versions[-1] if package and package.versions else "?"
        targets.append(Target(f"{key.partition(':')[2]} {current} → {facts.outdated[key]}", package.path if package else key,
                              "Downloads and installs the new version. Homebrew may remove the old one afterwards."))
    return targets


def run_action(layout: Layout, args: list[str], timeout: float | None = None) -> str:
    """Run a command that changes packages (cleanup, autoremove, upgrade, uninstall, update).

    No timeout by default: killing brew half-way through an upgrade can leave a package broken.
    """
    return brew(layout, args, timeout)


def doctor(layout: Layout, timeout: float | None = None) -> str:
    """`brew doctor` output; it exits 1 when it has warnings, which is still a result."""
    _code, output = run_brew(layout.brew, ["doctor"], timeout, merge_stderr=True)
    return output.strip() or "Your system is ready to brew."


def report(timeout: float = 120, executable: str | None = None) -> dict[str, Any]:
    """Everything the Homebrew view shows, as a JSON-ready dict (used by ``--homebrew --json``)."""
    created = datetime.datetime.now().astimezone().isoformat()
    try:
        layout = locate(timeout, executable)
    except Unavailable as exc:
        return {"created_at": created, "scope": "Homebrew", "available": False, "reason": exc.reason, "message": str(exc)}
    packages = installed(layout)
    scan = Scan(entries(layout, packages), timeout)
    try:
        facts = gather_facts(layout, packages, timeout)
        scan.finished.wait()
    finally:
        scan.close()
    sizes = {entry.path: entry.size for entry in scan.entries}
    status = {entry.path: entry.status for entry in scan.entries}
    sums = totals(scan.entries)
    cache_size = sums["cache"][0]
    ordered = largest(packages, sizes, limit=len(packages))
    return {
        "created_at": created,
        "scope": "Homebrew",
        "measurement": "allocated bytes; partial scans may undercount",
        "available": True,
        "prefix": str(layout.prefix), "cellar": str(layout.cellar), "caskroom": str(layout.caskroom),
        "cache": str(layout.cache),
        "totals": {key: size for key, (size, _) in sums.items()},
        "packages": [{"name": package.name, "kind": package.kind, "versions": package.versions,
                      "latest": facts.outdated.get(package.key), "path": package.path,
                      "size": sizes.get(package.path, 0), "status": status.get(package.path)}
                     for package in ordered],
        "outdated": len(facts.outdated),
        "pinned": sorted(facts.pinned),
        "dependencies": sorted(package.name for package in packages if facts.is_dependency(package)),
        "services": [asdict(service) for service in facts.services],
        "cache_status": status.get(str(layout.cache)),
        "reclaimable": [asdict(hint) for hint in insights(layout, facts, sizes, cache_size)],
        "warnings": facts.warnings,
    }
