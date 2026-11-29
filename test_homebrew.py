"""Homebrew data layer, tested against a fake `brew` script and a fake prefix in a temporary folder."""
import contextlib
import io
import json
from pathlib import Path
import shlex
import sys
import tempfile
import unittest
from unittest.mock import patch

import homebrew
import steward_test_env  # noqa: F401 - isolates the Keep Awake state folder
import system_steward

CLEANUP = """Would remove: {cellar}/wget/1.20 (52 files, 3.4MB)
Would remove: {cache}/downloads/abc--old.tar.gz (1.5MB)
Would remove: {prefix}/lib/python3.13/site-packages/pip/__pycache__/x.pyc (11.3KB)
==> This operation would free approximately 4.9MB of disk space.
"""


OUTDATED = {"formulae": [{"name": "wget", "installed_versions": ["1.21"], "current_version": "1.25.0", "pinned": False}],
            "casks": [{"name": "firefox", "installed_versions": ["120.0"], "current_version": "131.0"}]}
SERVICES = [{"name": "wget", "status": "started", "user": "me"}, {"name": "python@3.13", "status": "none", "user": None}]
WGET_INFO = {"formulae": [{"name": "wget", "desc": "Internet file retriever", "homepage": "https://www.gnu.org/software/wget/",
                           "dependencies": ["libidn2", "openssl@3"], "caveats": None,
                           "installed": [{"version": "1.21", "installed_on_request": True}]}]}


class FakeHomebrew:
    """A temporary Homebrew: prefix with Cellar and Caskroom, a download cache and a `brew` script.

    The script answers the commands the app runs and appends each call to ``calls.log``.
    """

    def __init__(self, folder, prefix="opt/homebrew", cache=True, cleanup=CLEANUP, autoremove="libunused",
                 uses=None, delays=None, fail=(), outdated=None, pinned="", services=None):
        self.root = Path(folder).resolve()
        self.prefix = self.root / prefix
        self.cellar, self.caskroom = self.prefix / "Cellar", self.prefix / "Caskroom"
        self.cache = self.root / "Library/Caches/Homebrew"
        self.log = self.root / "calls.log"
        self.cellar.mkdir(parents=True)
        self.caskroom.mkdir()
        self.put("Cellar/python@3.12/3.12.8/bin/python3", 64 * 1024)
        self.put("Cellar/python@3.13/3.13.1/bin/python3", 96 * 1024)
        self.put("Cellar/wget/1.20/bin/wget", 8 * 1024)
        self.put("Cellar/wget/1.21/bin/wget", 8 * 1024)
        self.put("Cellar/libunused/1.0/lib/libunused.dylib", 32 * 1024)
        self.put("Caskroom/firefox/120.0/Firefox.app/Contents/MacOS/firefox", 160 * 1024)
        (self.caskroom / "firefox/.metadata").mkdir()
        if cache:
            self.cache.mkdir(parents=True)
            if cache != "empty":
                (self.cache / "downloads").mkdir()
                (self.cache / "downloads/abc--wget.tar.gz").write_bytes(b"x" * 48 * 1024)
        uses = {"python@3.12": "", "python@3.13": "wget"} if uses is None else uses
        answers = {"--prefix": str(self.prefix), "--cache": str(self.cache),
                   "cleanup -n": cleanup.format(cellar=self.cellar, cache=self.cache, prefix=self.prefix),
                   "autoremove -n": f"==> Would autoremove 1 unneeded formula:\n{autoremove}" if autoremove else "",
                   "cleanup --prune=all": "Removing: downloads", "autoremove": "Uninstalling libunused",
                   "outdated --json=v2": json.dumps(OUTDATED if outdated is None else outdated),
                   "leaves": "python@3.12\npython@3.13\nwget\nlibunused",
                   "list --pinned": pinned,
                   "services list --json": json.dumps(SERVICES if services is None else services),
                   "info --json=v2 --formula wget": json.dumps(WGET_INFO),
                   "info --json=v2 --formula libunused": json.dumps({"formulae": [{"name": "libunused", "desc": "Unused lib"}]}),
                   "info --json=v2 --cask firefox": json.dumps({"casks": [{"token": "firefox", "desc": "Web browser"}]}),
                   "upgrade": "Upgrading wget", "upgrade --formula wget": "Upgrading wget",
                   "uninstall --formula libunused": "Uninstalling libunused", "update": "Already up-to-date.",
                   "doctor": "Your system is ready to brew."}
        answers.update({f"uses --installed {name}": text for name, text in uses.items()})
        answers.setdefault("uses --installed wget", "")
        answers.setdefault("uses --installed libunused", "")
        lines = ["#!/bin/sh", f'echo "$*" >> {shlex.quote(str(self.log))}', 'case "$*" in']
        for command, text in answers.items():
            delay = (delays or {}).get(command)
            body = f"sleep {delay}; " if delay else ""
            body += "exit 1" if command in fail else f"printf '%s\\n' {shlex.quote(text)}"
            lines.append(f"  {shlex.quote(command)}) {body} ;;")
        lines += ["  *) exit 1 ;;", "esac"]
        self.brew = self.root / "bin/brew"
        self.brew.parent.mkdir()
        self.brew.write_text("\n".join(lines) + "\n")
        self.brew.chmod(0o755)

    def put(self, relative, size):
        path = self.prefix / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * size)

    def calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def patch(self):
        """Make the app find this brew instead of the real one."""
        return patch("homebrew.brew_executable", return_value=str(self.brew))


@unittest.skipIf(sys.platform == "win32", "the fake brew is a POSIX shell script")
class HomebrewDataTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)

    def fake(self, **kwargs):
        return FakeHomebrew(self.temp.name, **kwargs)

    def test_no_homebrew_installed_and_windows_are_friendly(self):
        with patch("homebrew.brew_executable", return_value=None):
            with self.assertRaises(homebrew.Unavailable) as caught:
                homebrew.locate(5)
            self.assertEqual(caught.exception.reason, "missing")
            self.assertIn("brew.sh", str(caught.exception))
            data = homebrew.report(5)
        self.assertEqual((data["available"], data["reason"]), (False, "missing"))
        with patch("homebrew.IS_WINDOWS", True), patch("homebrew.brew_executable") as finder:
            with self.assertRaises(homebrew.Unavailable) as caught:
                homebrew.locate(5)
            finder.assert_not_called()
        self.assertEqual(caught.exception.reason, "windows")

    def test_broken_brew_is_reported_not_raised(self):
        fake = self.fake(fail=("--prefix",))
        with self.assertRaises(homebrew.Unavailable) as caught:
            homebrew.locate(5, str(fake.brew))
        self.assertEqual(caught.exception.reason, "error")

    def test_intel_prefix_comes_from_brew_not_a_hard_coded_path(self):
        fake = self.fake(prefix="usr/local")
        with fake.patch():
            layout = homebrew.locate(5)
            data = homebrew.report(10)
        self.assertEqual(layout.prefix, fake.prefix)
        self.assertEqual(layout.cellar, fake.root / "usr/local/Cellar")
        self.assertEqual(data["prefix"], str(fake.prefix))
        self.assertNotIn("/opt/homebrew", json.dumps(data))
        names = {(item["name"], item["kind"]) for item in data["packages"]}
        self.assertEqual(names, {("python@3.12", "formula"), ("python@3.13", "formula"), ("wget", "formula"),
                                 ("libunused", "formula"), ("firefox", "cask")})
        self.assertTrue(all(item["status"] == "done" for item in data["packages"]))
        totals = data["totals"]
        self.assertEqual(totals["total"], totals["formulae"] + totals["casks"] + totals["cache"])
        self.assertGreaterEqual(totals["casks"], 160 * 1024)
        self.assertEqual([item["name"] for item in data["packages"]][0], "firefox")  # largest first
        wget = next(item for item in data["packages"] if item["name"] == "wget")
        self.assertEqual(wget["versions"], ["1.20", "1.21"])
        # Commands run quietly: no auto-update before them.
        self.assertIn("--prefix", fake.calls())

    def test_home_is_abbreviated_on_card_paths(self):
        layout = homebrew.Layout("brew", Path("/usr/local"), Path.home() / "Library/Caches/Homebrew")
        self.assertEqual(homebrew.card_path(layout, "cache"), "~/Library/Caches/Homebrew")
        self.assertEqual(homebrew.card_path(layout, "formulae"), "/usr/local/Cellar")

    def test_empty_and_missing_cache_offer_nothing_to_clean(self):
        for cache in ("empty", False):
            with self.subTest(cache=cache), tempfile.TemporaryDirectory() as folder:
                fake = FakeHomebrew(folder, cache=cache, cleanup="", autoremove="")
                with fake.patch():
                    data = homebrew.report(10)
                self.assertTrue(data["available"])
                self.assertEqual(data["totals"]["cache"], 0)
                self.assertEqual(data["cache_status"], "done" if cache else "missing")
                self.assertNotIn("cache", [hint["key"] for hint in data["reclaimable"]])
                layout = homebrew.Layout(str(fake.brew), fake.prefix, fake.cache)
                self.assertEqual(homebrew.clean_cache_amount(layout, homebrew.Facts(), 0), 0)

    def test_duplicate_version_families_and_who_uses_them(self):
        names = ["python@3.12", "python@3.13", "node", "node@20", "openssl@3", "wget", "postgresql@16", "postgresql@17"]
        self.assertEqual(homebrew.version_families(names), {
            "node": ["node@20", "node"],
            "postgresql": ["postgresql@16", "postgresql@17"],
            "python": ["python@3.12", "python@3.13"],
        })
        self.assertEqual(homebrew.version_families(["openssl@3", "wget", "python@3.13"]), {})
        self.assertEqual(homebrew.version_families(["python@3.9", "python@3.13"])["python"], ["python@3.9", "python@3.13"])
        fake = self.fake()
        layout = homebrew.locate(5, str(fake.brew))
        packages = homebrew.installed(layout)
        facts = homebrew.gather_facts(layout, packages, 5)
        self.assertEqual(facts.warnings, [])
        self.assertEqual([(member.name, member.used_by) for member in facts.families["python"]],
                         [("python@3.12", []), ("python@3.13", ["wget"])])
        self.assertEqual(homebrew.unused_members(facts), {"python": ["python@3.12"]})
        self.assertIn("uses --installed python@3.12", fake.calls())
        sizes = {str(layout.cellar / "python@3.12"): 70_000}
        hint = next(hint for hint in homebrew.insights(layout, facts, sizes, 0) if hint.key == "family-python")
        self.assertEqual(hint.title, "2 python versions side by side")
        self.assertIn("nothing depends on python@3.12", hint.detail)
        self.assertEqual((hint.size, hint.command), (70_000, "brew uninstall python@3.12"))
        # A failed `brew uses` is a warning, never "nothing depends on it".
        facts.families["python"][0].used_by = None
        self.assertEqual(homebrew.unused_members(facts), {"python": []})

    def test_cleanup_and_autoremove_parsing_and_insights(self):
        fake = self.fake()
        layout = homebrew.locate(5, str(fake.brew))
        facts = homebrew.gather_facts(layout, homebrew.installed(layout), 5)
        self.assertEqual(facts.cleanup_total, round(4.9 * 1024 ** 2))
        self.assertEqual(homebrew.old_kegs(layout, facts), [(str(layout.cellar / "wget/1.20"), round(3.4 * 1024 ** 2))])
        self.assertEqual(facts.autoremove, ["libunused"])
        sizes = {str(layout.cellar / "libunused"): 40_000}
        hints = {hint.key: hint for hint in homebrew.insights(layout, facts, sizes, 50_000)}
        self.assertEqual(set(hints), {"cache", "old-kegs", "family-python", "autoremove", "updates", "services"})
        self.assertEqual(hints["cache"].detail, "brew cleanup --prune=all frees ~48.8 KiB")
        self.assertIn("wget 1.20", hints["old-kegs"].detail)
        self.assertEqual(hints["autoremove"].size, 40_000)
        self.assertEqual(homebrew.clean_cache_amount(layout, facts, 50_000), 50_000 + round(3.4 * 1024 ** 2))
        self.assertEqual([target.path for target in homebrew.autoremove_targets(layout, facts, sizes)],
                         [str(layout.cellar / "libunused")])
        self.assertEqual(homebrew.parse_size("1.2GB"), round(1.2 * 1024 ** 3))
        self.assertEqual(homebrew.parse_size("12B"), 12)
        self.assertEqual(homebrew.parse_size("nonsense"), 0)
        self.assertEqual(homebrew.parse_autoremove(""), [])
        self.assertEqual(homebrew.parse_cleanup(""), ([], None))

    def test_updates_leaves_pinned_and_services(self):
        fake = self.fake(pinned="wget")
        layout = homebrew.locate(5, str(fake.brew))
        packages = homebrew.installed(layout)
        facts = homebrew.gather_facts(layout, packages, 5)
        self.assertEqual(facts.warnings, [])
        self.assertEqual(facts.outdated, {"formula:wget": "1.25.0", "cask:firefox": "131.0"})
        self.assertEqual(facts.pinned, {"wget"})
        self.assertEqual(facts.upgradable(), ["cask:firefox"])  # pinned wget is skipped by brew upgrade
        by_name = {package.name: package for package in packages}
        self.assertFalse(facts.is_dependency(by_name["wget"]))
        self.assertFalse(facts.is_dependency(by_name["firefox"]))  # casks are never "dependencies"
        facts.leaves = {"wget"}
        self.assertTrue(facts.is_dependency(by_name["python@3.13"]))
        hints = {hint.key: hint for hint in homebrew.insights(layout, facts, {}, 0)}
        self.assertEqual(hints["updates"].title, "2 newer versions available")
        self.assertIn("wget → 1.25.0", hints["updates"].detail)
        self.assertEqual(hints["services"].title, "1 background service running")
        self.assertEqual(homebrew.reclaimable(list(hints.values())), sum(hint.size or 0 for hint in hints.values()))
        self.assertEqual([target.label for target in homebrew.upgrade_targets(facts, packages)], ["firefox 120.0 → 131.0"])
        self.assertEqual(homebrew.parse_outdated("not json"), {})
        # Tap formulae come back as user/tap/name; the Cellar folder is just name.
        self.assertEqual(homebrew.package_names("anomalyco/tap/opencode-v2\nwget\n"), ["opencode-v2", "wget"])
        self.assertEqual(homebrew.parse_autoremove("==> Would autoremove 1 unneeded formula:\nuser/tap/libx"), ["libx"])
        self.assertEqual(homebrew.parse_outdated('{"formulae": [{"name": "me/tap/tool", "current_version": "2"}]}'),
                         {"formula:tool": "2"})
        self.assertEqual(homebrew.parse_services("[]"), [])
        failed = homebrew.parse_services('[{"name": "redis", "status": "error"}]')
        facts.services = failed
        self.assertIn("services-failed", [hint.key for hint in homebrew.insights(layout, facts, {}, 0)])

    def test_package_info_commands_and_doctor(self):
        fake = self.fake()
        layout = homebrew.locate(5, str(fake.brew))
        packages = {package.name: package for package in homebrew.installed(layout)}
        info = homebrew.package_info(layout, packages["wget"], 5)
        self.assertEqual((info.description, info.on_request, info.used_by), ("Internet file retriever", True, []))
        self.assertEqual(info.dependencies, ["libidn2", "openssl@3"])
        with self.assertRaises(OSError):  # brew info failed; the details dialog reports it
            homebrew.package_info(layout, packages["python@3.13"], 5)
        cask = homebrew.package_info(layout, packages["firefox"], 5)
        self.assertEqual((cask.description, cask.used_by, cask.dependencies), ("Web browser", [], []))
        self.assertEqual(homebrew.upgrade_args(packages["wget"]), ["upgrade", "--formula", "wget"])
        self.assertEqual(homebrew.upgrade_args(), ["upgrade"])
        self.assertEqual(homebrew.uninstall_args(packages["firefox"]), ["uninstall", "--cask", "firefox"])
        self.assertEqual(homebrew.doctor(layout), "Your system is ready to brew.")
        homebrew.run_action(layout, ["update"])
        self.assertIn("update", fake.calls())

    def test_severity_thresholds(self):
        self.assertEqual(homebrew.severity(homebrew.GIB), "large")
        self.assertEqual(homebrew.severity(500 * 1024 ** 2), "medium")
        self.assertEqual(homebrew.severity(500 * 1024 ** 2 - 1), "")

    def test_slow_brew_times_out_and_is_killed(self):
        fake = self.fake(delays={"cleanup -n": 30})
        layout = homebrew.locate(5, str(fake.brew))
        facts = homebrew.gather_facts(layout, homebrew.installed(layout), .5)
        self.assertTrue(any("took longer than 0.5s" in warning for warning in facts.warnings))
        self.assertEqual(facts.autoremove, ["libunused"])  # the other commands still answered

    def test_brew_found_off_path_at_standard_locations(self):
        from platforms import darwin
        with patch("shutil.which", return_value=None), \
                patch("platforms.darwin.os.access", side_effect=lambda path, mode: path == "/usr/local/bin/brew"):
            self.assertEqual(darwin.brew_executable(), "/usr/local/bin/brew")
        with patch("shutil.which", return_value=None), patch("platforms.darwin.os.access", return_value=False):
            self.assertIsNone(darwin.brew_executable())

    def test_cli_json_report(self):
        fake = self.fake()
        output = io.StringIO()
        with fake.patch(), patch.object(sys, "argv", ["system-steward", "--homebrew", "--json", "--timeout", "10"]), \
                contextlib.redirect_stdout(output):
            self.assertEqual(system_steward.main(), 0)
        data = json.loads(output.getvalue())
        self.assertEqual(data["scope"], "Homebrew")
        self.assertIn("created_at", data)
        self.assertEqual(data["cache"], str(fake.cache))
        self.assertEqual({hint["key"] for hint in data["reclaimable"]},
                         {"cache", "old-kegs", "family-python", "autoremove", "updates", "services"})
        self.assertEqual(data["outdated"], 2)
        self.assertEqual(next(item for item in data["packages"] if item["name"] == "wget")["latest"], "1.25.0")
        with patch("homebrew.brew_executable", return_value=None), \
                patch.object(sys, "argv", ["system-steward", "--homebrew", "--json"]), \
                contextlib.redirect_stdout(output := io.StringIO()):
            self.assertEqual(system_steward.main(), 0)
        self.assertFalse(json.loads(output.getvalue())["available"])


if __name__ == "__main__":
    unittest.main()
