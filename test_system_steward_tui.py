"""Textual integration tests; all deletions use temporary fake Library folders."""
import asyncio
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from textual.widgets import Button, DataTable, Input, Select, SelectionList, Tabs

import chrome_cleanup
from cleanup_selection import cleanup_groups, selection_plan
import steward_test_env  # noqa: F401 - isolates the Keep Awake state folder
from system_steward import Entry
from system_steward_tui import CleanupScreen, ConfirmDialog, InfoDialog, SystemStewardApp
from test_homebrew import FakeHomebrew
from tui.homebrew_dialogs import PackageDialog
from tui.homebrew_view import HomebrewCard, HomebrewView


class SelectionTests(unittest.TestCase):
    def test_cache_scope_excludes_website_data_and_selected_plan_is_exact(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder).resolve()
            data = home / "Library/Application Support/Google/Chrome/Default"
            for name in ("Cookies", "Cookies-wal", "IndexedDB/data", "Cache/data"):
                path = data / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("fixture")
            plan = chrome_cleanup.build_plan(home)
            caches = cleanup_groups("Chrome", plan)
            self.assertEqual(len(caches), 1)
            self.assertTrue(all(path.name == "Cache" for group in caches for path in group.targets))
            groups = cleanup_groups("Chrome", plan, "sites")
            index = next(i for i, group in enumerate(groups) if "website data" in group.label)
            restricted = selection_plan(plan, groups, {index})
            self.assertEqual(set(restricted.targets), {data / "Cookies", data / "Cookies-wal", data / "IndexedDB"})
            self.assertNotIn(data / "Cache", restricted.targets)
            for invalid in (set(), {-1}, {999}):
                with self.assertRaises(ValueError):
                    selection_plan(plan, groups, invalid)


class UITests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name).resolve()
        self.root = self.home / "projects"
        self.root.mkdir()
        (self.root / "website").mkdir()
        (self.root / "website/index.html").write_text("hello")
        (self.root / "notes.md").write_text("notes")

    def put(self, relative):
        path = self.home / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("fixture")
        return path

    async def wait_for(self, pilot, condition, timeout=15):
        deadline = asyncio.get_running_loop().time() + timeout
        while not condition() and asyncio.get_running_loop().time() < deadline:
            await pilot.pause(.05)
        self.assertTrue(condition(), "Timed out waiting for UI state")
        await pilot.pause(.05)

    def app(self):
        return SystemStewardApp(root=self.root, home=self.home, timeout=3)

    async def test_explore_tabs_filter_above_table_and_follow_folder_navigation(self):
        entries = [Entry("Browser cache", str(self.root / "notes.md"), "Browsers"),
                   Entry("Project", str(self.root / "website"), "Projects")]
        app = SystemStewardApp(home=self.home, timeout=3)
        with patch("tui.app.audit_entries", return_value=entries):
            async with app.run_test(size=(140, 40)) as pilot:
                await self.wait_for(pilot, lambda: app.scan and app.scan.finished.is_set())
                self.assertEqual(app.view, "dashboard")  # no folder given: start on the dashboard
                await pilot.press("2")
                await pilot.pause()
                navigation = app.query_one("#navigation", Tabs)
                table = app.query_one("#files", DataTable)
                self.assertIs(navigation.parent.parent, app.query_one("#main-panel"))
                self.assertLessEqual(navigation.region.bottom, table.region.y)
                self.assertEqual(table.row_count, 2)
                await pilot.click("#Browsers")
                await self.wait_for(pilot, lambda: app.group == "Browsers" and table.row_count == 1)
                await pilot.press("right")
                await self.wait_for(pilot, lambda: app.group == "Creative" and table.row_count == 0)
                navigation.active = "Projects"
                await self.wait_for(pilot, lambda: app.group == "Projects" and table.row_count == 1)
                app.explore()
                await self.wait_for(pilot, lambda: app.root == self.root / "website" and app.scan.finished.is_set())
                self.assertEqual(navigation.active, "All")
                app.action_back()
                await self.wait_for(pilot, lambda: app.root is None and app.scan.finished.is_set())
                self.assertEqual(navigation.active, "Projects")
                await pilot.press("]")
                await self.wait_for(pilot, lambda: app.group == "Desktop")
                await pilot.press("[")
                await self.wait_for(pilot, lambda: app.group == "Projects")
                await pilot.resize_terminal(80, 24)
                await pilot.pause()
                self.assertFalse(app.query_one("#details").display)
                self.assertTrue(navigation.visible)
                self.assertEqual(navigation.region.height, 2)
                self.assertGreater(table.region.height, 0)
                navigation.focus()
                await pilot.press("right", "right")
                await self.wait_for(pilot, lambda: app.group == "Apps")

    async def test_scan_progress_updates_cells_without_rebuilding_the_table(self):
        entries = [Entry("Small", str(self.root / "notes.md"), "Projects"),
                   Entry("Large", str(self.root / "website"), "Projects")]
        app = SystemStewardApp(home=self.home, timeout=3)
        with patch("tui.app.audit_entries", return_value=entries):
            async with app.run_test(size=(140, 40)) as pilot:
                await self.wait_for(pilot, lambda: app.scan and app.scan.finished.is_set())
                table = app.query_one("#files", DataTable)
                await self.wait_for(pilot, lambda: table.row_count == 2)
                # Let the measured sizes reach the table before observing in-place updates.
                await self.wait_for(pilot, lambda: all(sig[1] == "done" for sig in app.rendered.values()))
                with patch.object(app, "populate_table", wraps=app.populate_table) as rebuild, \
                        patch.object(table, "update_cell", wraps=table.update_cell) as update:
                    # Same order, new value: one row's cells change in place.
                    order = list(app.visible_entries)
                    first = app.visible_entries[order[0]]
                    first.size += 1
                    app.tick()
                    rebuild.assert_not_called()
                    self.assertTrue(all(call.args[0] == first.path for call in update.call_args_list))
                    update.reset_mock()
                    app.tick()  # nothing changed: no work at all
                    update.assert_not_called()
                    # Order change mid-scan is deferred, then applied once the interval has passed.
                    app.scan.finished.clear()
                    app.visible_entries[order[1]].size = first.size + 10 ** 9
                    app.last_order = time.monotonic()
                    app.tick()
                    rebuild.assert_not_called()
                    self.assertTrue(app.order_stale)
                    app.last_order -= 5
                    app.tick()
                    rebuild.assert_called_once()
                    self.assertEqual(list(app.visible_entries)[0], order[1])
                    app.scan.finished.set()

    async def test_explorer_search_navigation_resize_and_export(self):
        app = self.app()
        async with app.run_test(size=(140, 44)) as pilot:
            await self.wait_for(pilot, lambda: app.scan and app.scan.finished.is_set())
            table = app.query_one("#files", DataTable)
            self.assertEqual(table.row_count, 2)
            table.move_cursor(row=table.get_row_index(str(self.root / "website")))
            await pilot.pause()
            await pilot.press("enter")
            await self.wait_for(pilot, lambda: app.root == self.root / "website" and app.scan.finished.is_set())
            await pilot.press("backspace")
            await self.wait_for(pilot, lambda: app.root == self.root and app.scan.finished.is_set())
            app.query_one("#search", Input).value = "no-match"
            await self.wait_for(pilot, lambda: table.row_count == 0)
            app.query_one("#search", Input).value = "notes"
            await self.wait_for(pilot, lambda: table.row_count == 1)
            self.assertEqual(app.active_path, str(self.root / "notes.md"))
            app.query_one("#search", Input).value = ""
            # Arrow keys navigate folders: → opens, ← goes back up.
            await self.wait_for(pilot, lambda: table.row_count == 2)
            table.focus()
            table.move_cursor(row=table.get_row_index(str(self.root / "website")))
            await pilot.pause()
            await pilot.press("right")
            await self.wait_for(pilot, lambda: app.root == self.root / "website" and app.scan.finished.is_set())
            await pilot.press("left")
            await self.wait_for(pilot, lambda: app.root == self.root and app.scan.finished.is_set())
            await pilot.resize_terminal(80, 24)
            await pilot.pause()
            self.assertFalse(app.query_one("#details").display)
            self.assertEqual(len(table.columns), 3)
            await pilot.resize_terminal(140, 44)
            await pilot.pause()
            self.assertEqual(len(table.columns), 4)
            with patch("tui.app.Path.cwd", return_value=self.root):
                await pilot.click("#export")
            self.assertEqual(len(list(self.root.glob("system-steward-report-*.json"))), 1)

    async def test_adobe_selection_cancel_confirmation_and_results(self):
        kept = self.put("Library/Application Support/Adobe/Common/Media Cache Files/clip.cfa")
        cleared = self.put("Library/Caches/Adobe InDesign/frames/cache")
        catalog = self.put("Library/Caches/Adobe InDesign/keep.lrcat")
        app = self.app()
        with patch("adobe_cleanup.adobe_running", return_value=False):
            async with app.run_test(size=(140, 44)) as pilot:
                await pilot.press("a")
                await self.wait_for(pilot, lambda: isinstance(app.screen, CleanupScreen) and app.screen.scan
                                    and app.screen.scan.finished.is_set() and not app.screen.query_one("#cleanup-list").disabled)
                screen = app.screen
                await pilot.press("c", "r")
                self.assertIs(app.screen, screen)
                selections = screen.query_one("#cleanup-list", SelectionList)
                self.assertEqual(selections.selected, [])
                self.assertTrue(screen.query_one("#review", Button).disabled)
                await pilot.click("#purge-guide")
                self.assertIsInstance(app.screen, InfoDialog)
                await pilot.press("escape")
                await pilot.click("#select-all")
                self.assertEqual(len(selections.selected), 2)
                await pilot.click("#select-none")
                index = next(i for i, group in enumerate(screen.groups) if group.label == "Adobe InDesign")
                selections.select(index)
                await pilot.pause()
                await pilot.click("#review")
                self.assertIsInstance(app.screen, ConfirmDialog)
                await pilot.click("#cancel-delete")
                self.assertTrue(cleared.exists())
                self.assertTrue(kept.exists())
                await pilot.click("#review")
                self.assertFalse(app.screen.query_one("#confirm-delete", Button).disabled)
                self.assertEqual(len(app.screen.query(Input)), 0)
                # Opening the dialog focuses Cancel; Enter must not delete.
                await pilot.press("enter")
                self.assertTrue(cleared.exists())
                await pilot.click("#review")
                await pilot.press("y")
                await self.wait_for(pilot, lambda: screen.completed)
                self.assertFalse(cleared.exists())
                self.assertTrue(cleared.parent.parent.is_dir())
                self.assertTrue(kept.exists())
                self.assertTrue(catalog.exists())
                self.assertFalse(screen.job.errors)
                self.assertFalse(screen.query_one("#review", Button).disabled)
                await pilot.click("#review")
                self.assertIsInstance(app.screen, InfoDialog)
                await pilot.press("escape")
                await pilot.click("#cleanup-back")
                self.assertNotIsInstance(app.screen, CleanupScreen)

    async def test_chrome_scope_running_app_block_and_small_confirmation(self):
        cookie = self.put("Library/Application Support/Google/Chrome/Default/Cookies")
        self.put("Library/Application Support/Google/Chrome/Default/Cookies-wal")
        self.put("Library/Caches/Google/Chrome/Default/Cache/data")
        app = self.app()
        with patch("chrome_cleanup.chrome_running", return_value=True):
            async with app.run_test(size=(80, 28)) as pilot:
                await pilot.press("c")
                await self.wait_for(pilot, lambda: app.screen.scan and app.screen.scan.finished.is_set()
                                    and not app.screen.query_one("#cleanup-list").disabled)
                screen = app.screen
                self.assertFalse(any("website data" in group.label for group in screen.groups))
                screen.query_one("#cleanup-scope", Select).value = "sites"
                await self.wait_for(pilot, lambda: any("website data" in group.label for group in screen.groups)
                                    and screen.scan.finished.is_set() and not screen.query_one("#cleanup-list").disabled)
                screen.query_one("#cleanup-list", SelectionList).select_all()
                await pilot.pause()
                await pilot.click("#review")
                self.assertIsInstance(app.screen, ConfirmDialog)
                await pilot.resize_terminal(64, 24)
                await pilot.pause()
                button = app.screen.query_one("#confirm-delete", Button)
                self.assertFalse(button.disabled)
                self.assertLessEqual(button.region.bottom, 24)
                await pilot.click("#confirm-delete")
                await self.wait_for(pilot, lambda: not app.screen.checking)
                self.assertIsInstance(app.screen, ConfirmDialog)
                self.assertIn("still running", str(app.screen.query_one("#confirm-status").render()))
                self.assertTrue(cookie.exists())
                self.assertIsNone(screen.job)
                await pilot.resize_terminal(60, 20)
                await pilot.pause()
                self.assertTrue(button.disabled)
                await pilot.press("escape")


class HomebrewUITests(unittest.IsolatedAsyncioTestCase):
    """The Homebrew view against a fake `brew` (see test_homebrew.FakeHomebrew)."""
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name).resolve() / "home"
        self.home.mkdir()

    async def wait_for(self, pilot, condition, timeout=15):
        deadline = asyncio.get_running_loop().time() + timeout
        while not condition() and asyncio.get_running_loop().time() < deadline:
            await pilot.pause(.05)
        self.assertTrue(condition(), "Timed out waiting for UI state")
        await pilot.pause(.05)

    def fake(self, **kwargs):
        return FakeHomebrew(Path(self.temp.name) / "brew", **kwargs)

    @staticmethod
    def ready(view):
        return view.facts is not None and view.scan is not None and view.scan.finished.is_set() and not view.busy

    def app(self, **kwargs):
        return SystemStewardApp(home=self.home, timeout=10, **kwargs)

    @unittest.skipIf(sys.platform == "win32", "the fake brew is a POSIX shell script")
    async def test_view_measures_sorts_searches_and_refreshes(self):
        fake = self.fake(delays={"--prefix": .4, "cleanup -n": 1})
        app = self.app()
        with fake.patch():
            async with app.run_test(size=(140, 48)) as pilot:
                view = app.query_one(HomebrewView)
                self.assertFalse(view.loaded)  # nothing runs brew until the view is opened
                await pilot.press("3")
                self.assertEqual(app.view, "homebrew")
                self.assertTrue(app.query_one("#homebrew").display)
                self.assertEqual(app.query_one("#views", Tabs).active, "view-homebrew")
                # Placeholders while brew answers, then each card fills before the slower facts arrive.
                self.assertTrue(all(card.value.loading for card in app.query(HomebrewCard)))
                await self.wait_for(pilot, lambda: view.scan is not None and view.scan.finished.is_set()
                                    and not any(card.value.loading for card in app.query(HomebrewCard)))
                self.assertIsNone(view.facts)
                self.assertIn("Asking Homebrew", str(app.query_one("#hb-hints").render()))
                await self.wait_for(pilot, lambda: self.ready(view))
                cache = app.query_one("#hb-card-cache", HomebrewCard)
                self.assertIn("KiB", str(cache.value.render()))
                self.assertIn(str(fake.cache.name), str(cache.query_one(".hb-card-path").render()))
                table = app.query_one("#hb-table", DataTable)
                self.assertEqual(table.row_count, 5)
                self.assertEqual(view.rows[0], "cask:firefox")  # largest first
                hints = str(app.query_one("#hb-hints").render())
                for text in ("Download cache", "old version", "2 python versions", "nothing depends on python@3.12",
                             "libunused"):
                    self.assertIn(text, hints)
                # s switches between size and name order, like the Storage view.
                await pilot.press("s")
                await pilot.pause()
                self.assertEqual(view.rows, ["cask:firefox", "formula:libunused", "formula:python@3.12",
                                             "formula:python@3.13", "formula:wget"])
                self.assertIn("name", str(app.query_one("#hb-sort", Button).label))
                await pilot.press("s")
                await pilot.pause()
                self.assertEqual(view.rows[:2], ["cask:firefox", "formula:python@3.13"])
                # / searches; Esc clears.
                await pilot.press("/")
                self.assertIs(app.focused, app.query_one("#hb-search", Input))
                await pilot.press(*"python")
                await self.wait_for(pilot, lambda: table.row_count == 2)
                await pilot.press("escape")
                await self.wait_for(pilot, lambda: table.row_count == 5)
                self.assertEqual(app.query_one("#hb-search", Input).value, "")
                # Header clicks sort by that column; a second click reverses it.
                view.post_message(DataTable.HeaderSelected(table, table.ordered_columns[1].key, 1, table.ordered_columns[1].label))
                await self.wait_for(pilot, lambda: view.sort_key == "kind" and view.rows[0] == "cask:firefox")
                # r measures again.
                calls = len(fake.calls())
                await pilot.press("r")
                await self.wait_for(pilot, lambda: len(fake.calls()) > calls and self.ready(view))
                await pilot.press("?")
                self.assertIn("HOMEBREW", app.screen.content)
                await pilot.press("escape")

    @unittest.skipIf(sys.platform == "win32", "the fake brew is a POSIX shell script")
    async def test_cleanup_actions_confirm_first_then_run_and_refresh(self):
        fake = self.fake()
        app = self.app(view="homebrew")
        with fake.patch():
            async with app.run_test(size=(140, 48)) as pilot:
                view = app.query_one(HomebrewView)
                await self.wait_for(pilot, lambda: self.ready(view))
                clean = app.query_one("#hb-clean", Button)
                remove = app.query_one("#hb-autoremove", Button)
                self.assertFalse(clean.disabled)
                self.assertFalse(remove.disabled)
                self.assertIn("Clean cache ·", str(clean.label))
                await pilot.click("#hb-clean")
                dialog = app.screen
                self.assertIsInstance(dialog, ConfirmDialog)
                self.assertIn("brew cleanup --prune=all", str(dialog.query_one(".dialog-title").render()))
                self.assertIn("Frees ~", str(dialog.query_one("#confirm-summary").render()))
                self.assertEqual(app.focused.id, "cancel-delete")
                await pilot.press("enter")  # Cancel is focused: Enter never runs anything
                self.assertNotIn("cleanup --prune=all", fake.calls())
                await pilot.click("#hb-autoremove")
                self.assertIn("Uninstall 1 unused formula", str(app.screen.query_one(".dialog-title").render()))
                self.assertIn("libunused", str(app.screen.query_one("#confirm-paths Static").render()))
                await pilot.press("y")
                await self.wait_for(pilot, lambda: "autoremove" in fake.calls() and self.ready(view))
                self.assertEqual(fake.calls().count("--prefix"), 2)  # refreshed afterwards
                await pilot.click("#hb-clean")
                await pilot.press("y")
                await self.wait_for(pilot, lambda: "cleanup --prune=all" in fake.calls() and self.ready(view))
                self.assertEqual(fake.calls().count("--prefix"), 3)

    @unittest.skipIf(sys.platform == "win32", "the fake brew is a POSIX shell script")
    async def test_empty_cache_and_small_terminal(self):
        fake = self.fake(cache="empty", cleanup="", autoremove="", uses={"python@3.12": "", "python@3.13": ""})
        app = self.app()
        with fake.patch():
            async with app.run_test(size=(80, 24)) as pilot:
                await pilot.press("1")
                app.query_one("#tool-homebrew").focus()  # the dashboard card opens the view, like the other tools
                await pilot.press("enter")
                view = app.query_one(HomebrewView)
                await self.wait_for(pilot, lambda: app.view == "homebrew" and self.ready(view))
                self.assertEqual(str(app.query_one("#hb-card-cache", HomebrewCard).value.render()), "0 B")
                self.assertTrue(app.query_one("#hb-clean", Button).disabled)
                self.assertTrue(app.query_one("#hb-autoremove", Button).disabled)
                self.assertNotIn("Download cache", str(app.query_one("#hb-hints").render()))
                # Two cards per row and nothing wider than the terminal.
                cards = list(app.query(HomebrewCard))
                self.assertEqual(cards[0].region.y, cards[1].region.y)
                self.assertGreater(cards[2].region.y, cards[0].region.y)
                for widget in [*cards, app.query_one("#hb-table"), app.query_one("#hb-split-panel")]:
                    self.assertLessEqual(widget.region.right, 80)
                self.assertLessEqual(sum(column.get_render_width(app.query_one("#hb-table", DataTable))
                                         for column in app.query_one("#hb-table", DataTable).ordered_columns), 76)

    @unittest.skipIf(sys.platform == "win32", "the fake brew is a POSIX shell script")
    async def test_updates_details_upgrade_uninstall_update_and_doctor(self):
        fake = self.fake(pinned="python@3.13")
        app = self.app(view="homebrew")
        with fake.patch():
            async with app.run_test(size=(140, 48)) as pilot:
                view = app.query_one(HomebrewView)
                await self.wait_for(pilot, lambda: self.ready(view))
                table = app.query_one("#hb-table", DataTable)
                cells = {key: table.get_row(key) for key in view.rows}
                self.assertIn("↑ 131.0", cells["cask:firefox"][2].plain)  # update badge
                self.assertIn("↑", cells["formula:wget"][2].plain)
                self.assertNotIn("↑", cells["formula:libunused"][2].plain)
                self.assertIn("⚑", cells["formula:python@3.13"][0].plain)  # pinned
                self.assertIn("2 UPDATES", str(app.query_one("#hb-table-title").render()))
                hints = str(app.query_one("#hb-hints").render())
                self.assertIn("2 newer versions available", hints)
                self.assertIn("1 background service running", hints)
                self.assertIn("Reclaimable", str(app.query_one("#hb-reclaim").render()))
                self.assertIn("Formulae", str(app.query_one("#hb-legend").render()))
                # Enter opens the details; uninstall asks first, then runs and refreshes.
                table.focus()
                table.move_cursor(row=view.rows.index("formula:libunused"))
                await pilot.press("enter")
                await self.wait_for(pilot, lambda: isinstance(app.screen, PackageDialog) and app.screen.info is not None)
                self.assertIn("Unused lib", str(app.screen.query_one("#package-description").render()))
                self.assertTrue(app.screen.query_one("#package-upgrade", Button).disabled)  # already current
                await pilot.press("x")
                self.assertIsInstance(app.screen, ConfirmDialog)
                self.assertIn("Uninstall libunused?", str(app.screen.query_one(".dialog-title").render()))
                await pilot.press("escape")
                self.assertNotIn("uninstall --formula libunused", fake.calls())
                await pilot.press("enter")
                await self.wait_for(pilot, lambda: isinstance(app.screen, PackageDialog) and app.screen.info is not None)
                await pilot.press("x")
                await pilot.press("y")
                await self.wait_for(pilot, lambda: "uninstall --formula libunused" in fake.calls() and self.ready(view))
                # Upgrading one package from its details.
                table.move_cursor(row=view.rows.index("formula:wget"))
                await pilot.press("enter")
                await self.wait_for(pilot, lambda: isinstance(app.screen, PackageDialog) and app.screen.info is not None)
                self.assertIn("1.25.0", str(app.screen.query_one("#package-upgrade", Button).label))
                self.assertIn("Internet file retriever", str(app.screen.query_one("#package-description").render()))
                await pilot.press("u")
                self.assertIn("Upgrade wget to 1.25.0?", str(app.screen.query_one(".dialog-title").render()))
                await pilot.press("y")
                await self.wait_for(pilot, lambda: "upgrade --formula wget" in fake.calls() and self.ready(view))
                # Upgrade all lists what changes and names the pinned formula it skips.
                await pilot.click("#hb-upgrade")
                self.assertIsInstance(app.screen, ConfirmDialog)
                paths = " ".join(str(item.render()) for item in app.screen.query("#confirm-paths Static"))
                self.assertIn("firefox 120.0 → 131.0", paths)
                await pilot.press("y")
                await self.wait_for(pilot, lambda: "upgrade" in fake.calls() and self.ready(view))
                # Check updates runs brew update straight away (it only refreshes package data).
                await pilot.click("#hb-update")
                await self.wait_for(pilot, lambda: "update" in fake.calls() and self.ready(view))
                await pilot.click("#hb-doctor")
                await self.wait_for(pilot, lambda: isinstance(app.screen, InfoDialog))
                self.assertIn("ready to brew", app.screen.content)
                await pilot.press("escape")

    @unittest.skipIf(sys.platform == "win32", "the fake brew is a POSIX shell script")
    async def test_quit_waits_for_a_running_brew_command(self):
        fake = self.fake(delays={"update": 2})
        app = self.app(view="homebrew")
        with fake.patch():
            async with app.run_test(size=(140, 48)) as pilot:
                view = app.query_one(HomebrewView)
                await self.wait_for(pilot, lambda: self.ready(view))
                await pilot.click("#hb-update")
                await self.wait_for(pilot, lambda: view.busy)
                await pilot.press("q")
                await pilot.pause()
                self.assertTrue(app.is_running)
                await self.wait_for(pilot, lambda: self.ready(view))

    async def test_missing_homebrew_and_windows_show_an_empty_state(self):
        for patcher, title in ((patch("homebrew.brew_executable", return_value=None), "isn't installed"),
                               (patch("homebrew.IS_WINDOWS", True), "isn't available on Windows")):
            with self.subTest(title=title), patcher:
                app = self.app(view="homebrew")
                async with app.run_test(size=(100, 30)) as pilot:
                    view = app.query_one(HomebrewView)
                    await self.wait_for(pilot, lambda view=view: view.unavailable is not None)
                    self.assertTrue(app.query_one("#hb-empty").display)
                    self.assertFalse(app.query_one("#hb-content").display)
                    self.assertIn(title, str(app.query_one("#hb-empty-title").render()))
                    await pilot.press("r", "s", "/")  # every key stays harmless
                    await self.wait_for(pilot, lambda view=view: view.unavailable is not None)
                    self.assertTrue(app.query_one("#hb-empty").display)


if __name__ == "__main__":
    unittest.main()
