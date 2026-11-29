"""Homebrew view: what formulae, casks and downloads take, what could go, and what has updates."""
import asyncio
import datetime

from rich.text import Text
from textual import on
from textual.color import Color
from textual.containers import Grid, Horizontal, Vertical, VerticalScroll
from textual.widgets import Button, DataTable, Input, Label, ProgressBar, Static

import homebrew
from homebrew import PARTS, Unavailable
from system_steward import Scan, clean, pretty_path, size_label
from tui.charts import bar, stacked_bar
from tui.dialogs import ConfirmDialog, InfoDialog
from tui.homebrew_dialogs import PackageDialog

# Column key → (header, width, right-aligned). Widths keep the table inside an 80-column terminal.
COLUMNS = {"name": ("NAME", 19, False), "kind": ("KIND", 7, False), "version": ("VERSION", 16, False),
           "size": ("SIZE", 10, True), "share": ("", 9, False)}
BAR_WIDTH = 8
# Segments of the chart, card meters and legend: (card key, label, theme variable).
SPLIT = (("formulae", "Formulae", "primary"), ("casks", "Casks", "accent"), ("cache", "Cache", "warning"))
SEGMENT_COLOR = {key: color for key, _label, color in SPLIT}
EMPTY_TITLES = {"windows": "Homebrew isn't available on Windows",
                "missing": "Homebrew isn't installed",
                "error": "Homebrew didn't respond"}
ROW_HINT = "↵ details · s sort · / search"


class HomebrewCard(Vertical):
    """Summary card: title and size (a loading placeholder until measured), a meter, path and description."""

    def __init__(self, key, title, description):
        super().__init__(id=f"hb-card-{key}", classes="hb-card")
        self.key, self.title, self.description = key, title, description

    def compose(self):
        with Horizontal(classes="hb-card-top"):
            yield Label(self.title, classes="hb-card-title")
            yield Static("", classes="hb-card-size")
        yield Static("", classes="hb-card-meter")
        yield Static("", classes="hb-card-path")
        yield Static(self.description, classes="hb-card-description")

    @property
    def value(self):
        return self.query_one(".hb-card-size", Static)

    @property
    def meter_width(self):
        """Cells available on the meter line (measured, so borders and padding never wrap it)."""
        return max(8, self.query_one(".hb-card-meter", Static).content_region.width or 30)

    def show(self, size, measured, path="", meter=None):
        """``size`` None means "not known yet": show the loading placeholder."""
        value = self.value
        value.loading = size is None or not measured
        value.update(size_label(size) if size is not None else "")
        for level in ("large", "medium"):
            value.set_class(size is not None and homebrew.severity(size) == level, f"-{level}")
        self.query_one(".hb-card-meter", Static).update(meter or "")
        self.query_one(".hb-card-path", Static).update(Text(path))
        self.tooltip = f"{size:,} bytes" if size is not None and measured else None


class HomebrewView(VerticalScroll):
    """The third main view. Loads on first open; ``load()`` refreshes it."""

    def __init__(self, timeout=120, **kwargs):
        super().__init__(**kwargs)
        self.timeout = timeout
        self.layout_info = None    # homebrew.Layout once brew answered
        self.packages = []
        self.scan = None
        self.facts = None
        self.updated = ""          # when the last measurement finished (HH:MM:SS)
        self.unavailable = None    # homebrew.Unavailable when there is nothing to show
        self.loaded = False        # a load has been started at least once
        self.busy = False          # a brew command that changes something is running
        self.sort_key, self.reverse = "size", False
        self.search_text = ""
        self.signature = None      # what the widgets currently show; None forces a repaint
        self.rows = []             # package keys in table order
        self.theme_colors = {}

    # ── Layout ─────────────────────────────────────────────────────────────

    def compose(self):
        with Horizontal(classes="section-heading", id="hb-heading"):
            yield Label("HOMEBREW", classes="eyebrow")
            yield Static("Press 3 or r to measure Homebrew.", id="hb-status")
            yield Button("⇡ Check updates", id="hb-update", compact=True,
                         tooltip="brew update: fetch the newest package versions, then measure again")
            yield Button("Doctor", id="hb-doctor", compact=True, tooltip="brew doctor: check for problems")
            yield Button("↻ Refresh", id="hb-refresh", compact=True, tooltip="Measure Homebrew again (r)")
        yield ProgressBar(total=None, show_eta=False, id="hb-progress")
        with Vertical(id="hb-empty", classes="panel"):
            yield Label("", id="hb-empty-title")
            yield Static("", id="hb-empty-message")
        with Vertical(id="hb-content"):
            with Grid(id="hb-cards", classes="card-grid"):
                for key, title, description in PARTS:
                    yield HomebrewCard(key, title, description)
            with Vertical(id="hb-split-panel"):
                yield Label("WHERE IT GOES", classes="eyebrow")
                yield Static("", id="hb-split")
                yield Static("", id="hb-legend")
            with Horizontal(id="hb-panels"):
                with Vertical(id="hb-packages-panel"):
                    with Horizontal(classes="section-heading"):
                        yield Label(f"LARGEST {homebrew.TOP}", classes="eyebrow", id="hb-table-title")
                        yield Input(placeholder="Search  /", id="hb-search")
                    yield DataTable(id="hb-table", cursor_type="row", zebra_stripes=True)
                    with Horizontal(id="hb-table-actions"):
                        yield Button("Sort: size", id="hb-sort", compact=True,
                                     tooltip="Sort by size or name (s); click a header to sort by it")
                        yield Button("Upgrade all", id="hb-upgrade", compact=True, disabled=True,
                                     tooltip="brew upgrade: install every available update (pinned formulae are skipped)")
                        yield Static(ROW_HINT, id="hb-row-hint", classes="hb-hint")
                with Vertical(id="hb-hints-panel"):
                    yield Label("WORTH A LOOK", classes="eyebrow")
                    yield Static("", id="hb-reclaim")
                    yield Static("", id="hb-hints")
                    with Horizontal(id="hb-actions"):
                        yield Button("Clean cache", id="hb-clean", compact=True, disabled=True,
                                     tooltip="brew cleanup --prune=all: remove the download cache and old versions")
                        yield Button("Remove unused", id="hb-autoremove", compact=True, disabled=True,
                                     tooltip="brew autoremove: uninstall dependencies nothing needs")

    def on_mount(self):
        table = self.query_one("#hb-table", DataTable)
        for key, (_header, width, _right) in COLUMNS.items():
            table.add_column(self.header(key), key=key, width=width)
        self.query_one("#hb-empty").display = False
        self.query_one("#hb-progress").display = False
        self.set_interval(.25, self.tick)

    def on_resize(self):
        self.signature = None

    def theme_color(self, name):
        """A theme variable's colour (cached per theme) for Rich text the stylesheet can't reach.

        "text-muted" is "auto 60%" in Textual; Rich needs a solid colour, so blend it the same way.
        """
        theme = self.app.theme
        if self.theme_colors.get("_theme") != theme:
            variables = self.app.get_css_variables()
            background = Color.parse(variables["background"])
            muted = background.blend(Color.parse(variables["foreground"]), .6).hex
            self.theme_colors = {"_theme": theme, **variables, "text-muted": muted}
        return self.theme_colors.get(name, "")

    def size_style(self, size):
        level = homebrew.severity(size)
        return self.theme_color({"large": "warning", "medium": "accent"}.get(level, "foreground"))

    def header(self, key):
        title, _width, right = COLUMNS[key]
        if key == self.sort_key:
            title += " ▲" if self.reverse == (key == "size") else " ▼"
        return Text(title, justify="right" if right else "left")

    # ── Loading ────────────────────────────────────────────────────────────

    def load(self):
        """(Re)measure everything in a worker; cards show placeholders until their size is known."""
        if self.busy:
            return
        self.loaded = True
        self.facts = None
        self.signature = None
        for card in self.query(HomebrewCard):
            card.show(None, False, homebrew.card_path(self.layout_info, card.key) if self.layout_info else "")
        self.paint_status(Text("Asking Homebrew where it lives…", style=self.theme_color("text-muted")))
        self.run_worker(self.collect(), exclusive=True, group="homebrew")

    async def collect(self):
        await self.close()
        try:
            layout = await asyncio.to_thread(homebrew.locate, self.timeout)
        except Unavailable as exc:
            self.layout_info, self.packages, self.unavailable = None, [], exc
            self.show_empty(exc)
            return
        self.layout_info, self.unavailable = layout, None
        self.show_empty(None)
        self.packages = await asyncio.to_thread(homebrew.installed, layout)
        self.scan = Scan(homebrew.entries(layout, self.packages), self.timeout)
        self.signature = None
        self.tick()
        facts = await asyncio.to_thread(homebrew.gather_facts, layout, self.packages, self.timeout)
        self.facts = facts
        self.updated = datetime.datetime.now().strftime("%H:%M:%S")
        self.signature = None
        self.tick()

    async def close(self):
        if self.scan:
            scan, self.scan = self.scan, None
            await asyncio.to_thread(scan.close)

    def show_empty(self, problem):
        self.query_one("#hb-empty").display = problem is not None
        self.query_one("#hb-content").display = problem is None
        self.query_one("#hb-progress").display = False
        if problem is not None:
            self.query_one("#hb-empty-title", Label).update(EMPTY_TITLES.get(problem.reason, EMPTY_TITLES["error"]))
            self.query_one("#hb-empty-message", Static).update(Text(str(problem)))
            self.paint_status(Text("Nothing to measure.", style=self.theme_color("text-muted")))

    # ── Painting ───────────────────────────────────────────────────────────

    def sizes(self):
        return {entry.path: entry.size for entry in self.scan.entries} if self.scan else {}

    def tick(self):
        if not self.is_mounted or not self.loaded or self.app.view != "homebrew" or not self.scan:
            return
        entries = self.scan.entries
        signature = (id(self.scan), id(self.facts), self.busy, self.sort_key, self.reverse, self.search_text,
                     self.size.width, tuple((entry.size, entry.status) for entry in entries))
        if signature == self.signature:
            return
        self.signature = signature
        sums = homebrew.totals(entries)
        sizes = self.sizes()
        done = sum(map(homebrew.finished, entries))
        finished = done == len(entries)
        progress = self.query_one("#hb-progress", ProgressBar)
        progress.display = not finished
        if not finished:
            progress.update(total=max(1, len(entries)), progress=done)
        self.paint_cards(sums)
        self.paint_chart(sums)
        self.paint_table(sizes, {entry.path: entry.status for entry in entries})
        self.paint_hints(sums, sizes, finished)
        self.paint_progress_status(done, len(entries), finished)

    def paint_status(self, text, tooltip=None):
        status = self.query_one("#hb-status", Static)
        status.update(text)
        status.tooltip = tooltip

    def paint_progress_status(self, done, count, finished):
        muted = self.theme_color("text-muted")
        if self.busy:
            return
        if not finished:
            self.paint_status(Text(f"◐ Measuring {done}/{count} locations…", style=self.theme_color("warning")))
        elif self.facts is None:
            self.paint_status(Text("Asking Homebrew what could be cleaned up…", style=muted))
        elif self.facts.warnings:
            self.paint_status(Text("△ Some brew commands didn't answer · r retries", style=self.theme_color("warning")),
                              "\n".join(self.facts.warnings))
        else:
            self.paint_status(Text(f"Updated {self.updated} · {pretty_path(self.layout_info.brew)} · r refreshes", style=muted))

    def segments(self, sums):
        return [(sums[key][0], self.theme_color(color)) for key, _label, color in SPLIT]

    def paint_cards(self, sums):
        total = sums["total"][0]
        track = self.theme_color("panel-lighten-1")
        muted = self.theme_color("text-muted")
        for key, _title, _description in PARTS:
            card = self.query_one(f"#hb-card-{key}", HomebrewCard)
            size, measured = sums[key]
            width = card.meter_width - 7
            if key == "total":
                meter = stacked_bar(self.segments(sums), width + 7, track) if measured else None
                share = ""
            else:
                meter = bar(size / total if total else 0, width, self.theme_color(SEGMENT_COLOR[key]), track) if measured else None
                share = f"{size / total * 100:>4.0f}%" if total else "   —"
            if meter is not None and share:
                meter.append(" " + share, style=muted)
            card.show(size if measured else None, measured, homebrew.card_path(self.layout_info, key), meter)

    def paint_chart(self, sums):
        """One full-width bar split between formulae, casks and cache, with a legend underneath."""
        total = sums["total"][0]
        muted, track = self.theme_color("text-muted"), self.theme_color("panel-lighten-1")
        split = self.query_one("#hb-split", Static)
        split.update(stacked_bar(self.segments(sums), max(10, split.size.width or 60), track))
        legend = Text()
        for index, (key, label, color) in enumerate(SPLIT):
            size, done = sums[key]
            share = f"{size / total * 100:.0f}%" if total else "—"
            legend.append("   " if index else "").append("━ ", style=self.theme_color(color)).append(label + " ", style="bold")
            legend.append(f"{size_label(size) if done else '…'} {share}", style=muted)
        formulae = sum(package.kind == "formula" for package in self.packages)
        counts = f"{formulae} formulae · {len(self.packages) - formulae} casks"
        if self.facts is not None:
            counts += f" · {sum(map(self.facts.is_dependency, self.packages))} needed by others"
        legend.append("\n" + counts, style=muted)
        self.query_one("#hb-legend", Static).update(legend)

    def ordered(self, sizes):
        packages = homebrew.largest(self.packages, sizes, self.search_text)
        keys = {"size": lambda p: (sizes.get(p.path, 0), p.name.casefold()),
                "name": lambda p: p.name.casefold(), "kind": lambda p: (self.kind_label(p), p.name.casefold()),
                "version": lambda p: homebrew.version_key(p.version)}
        descending = (self.sort_key == "size") != self.reverse
        return sorted(packages, key=keys.get(self.sort_key, keys["size"]), reverse=descending)

    def kind_label(self, package):
        return "dep" if self.facts and self.facts.is_dependency(package) else package.kind

    def version_cell(self, package):
        """Installed version, with a "↑ newer" badge when an update is available."""
        muted = self.theme_color("text-muted")
        latest = self.facts.outdated.get(package.key) if self.facts else None
        installed = package.version
        if not latest:
            return Text(clean(installed), style=muted)
        badge = f" ↑ {latest} "
        width = COLUMNS["version"][1]
        text = Text(clean(installed[:max(1, width - len(badge) - 1)]) + " ", style=muted)
        text.append(badge if len(installed) + len(badge) + 1 <= width else " ↑ ",
                    style=f"bold {self.theme_color('background')} on {self.theme_color('primary')}")
        return text

    def name_cell(self, package):
        text = Text(clean(package.name))
        if self.facts and package.kind == "formula" and package.name in self.facts.pinned:
            text.append(" ⚑", style=self.theme_color("warning"))
        return text

    def paint_table(self, sizes, status):
        table = self.query_one("#hb-table", DataTable)
        selected = self.rows[table.cursor_row] if self.rows and 0 <= table.cursor_row < len(self.rows) else None
        packages = self.ordered(sizes)
        peak = max((sizes.get(package.path, 0) for package in packages), default=0) or 1
        table.clear()
        self.rows = []
        for key in COLUMNS:
            table.columns[key].label = self.header(key)
        muted, accent = self.theme_color("text-muted"), self.theme_color("accent")
        track = self.theme_color("panel-lighten-1")
        for package in packages:
            size = sizes.get(package.path, 0)
            measured = status.get(package.path) not in homebrew.PENDING
            size_text = (Text(size_label(size) + (" *" if status.get(package.path) == "partial" else ""),
                              style=f"bold {self.size_style(size)}" if homebrew.severity(size) else self.size_style(size),
                              justify="right") if measured else Text("◐", style=muted, justify="right"))
            kind = self.kind_label(package)
            table.add_row(self.name_cell(package), Text(kind, style=accent if kind == "cask" else muted),
                          self.version_cell(package), size_text, bar(size / peak, BAR_WIDTH, accent, track),
                          key=package.key)
            self.rows.append(package.key)
        if not packages:
            message = "No matches. Esc clears the search." if self.search_text else "No formulae or casks installed."
            table.add_row(Text(message, style=muted), "", "", "", "")
        elif selected in self.rows:
            table.move_cursor(row=self.rows.index(selected))
        updates = len(self.facts.outdated) if self.facts else 0
        title = f"LARGEST {homebrew.TOP}" + (f" · {updates} UPDATE{'S' * (updates != 1)}" if updates else "")
        self.query_one("#hb-table-title", Label).update(title)

    def paint_hints(self, sums, sizes, finished):
        layout = self.layout_info
        cache_size, cache_measured = sums["cache"]
        hints = homebrew.insights(layout, self.facts, sizes, cache_size if cache_measured else 0)
        muted, good = self.theme_color("text-muted"), self.theme_color("success")
        track = self.theme_color("panel-lighten-1")
        total = sums["total"][0]
        reclaim = min(homebrew.reclaimable(hints), total)  # estimates can overlap; never show more than all of it
        gauge = self.query_one("#hb-reclaim", Static)
        width = max(10, gauge.size.width or 40)
        heading = Text("Reclaimable ", style=muted).append(f"~{size_label(reclaim)}", style=f"bold {self.size_style(reclaim)}")
        heading.append(f" · {reclaim / total * 100:.0f}% of Homebrew" if total else "", style=muted)
        gauge.update(heading.append("\n").append_text(bar(reclaim / total if total else 0, width, self.theme_color("warning"), track)))
        text = Text()
        for hint in hints:
            if text:
                text.append("\n")
            marker = "↑ " if hint.key == "updates" else "● " if hint.key.startswith("services") else "◆ "
            text.append(marker, style=self.size_style(hint.size) if hint.size else self.theme_color("primary"))
            text.append(clean(hint.title), style="bold")
            if hint.size:
                text.append(f"  {size_label(hint.size)}", style=self.size_style(hint.size))
            text.append("\n  " + clean(hint.detail), style=muted)
        if self.facts is None:
            text.append(("\n" if text else "") + "◐ Asking Homebrew about old versions, updates and services…", style=muted)
        elif not hints and finished:
            text.append("✓ Nothing obvious to reclaim. Homebrew is tidy.", style=good)
        self.query_one("#hb-hints", Static).update(text)
        ready = finished and self.facts is not None and not self.busy
        clean_amount = homebrew.clean_cache_amount(layout, self.facts, cache_size)
        unused = homebrew.autoremove_amount(layout, self.facts, sizes)
        clean_button = self.query_one("#hb-clean", Button)
        clean_button.label = f"Clean cache · {size_label(clean_amount)}" if ready and clean_amount else "Clean cache"
        clean_button.disabled = not (ready and clean_amount)
        remove = self.query_one("#hb-autoremove", Button)
        remove.label = f"Remove unused · {size_label(unused)}" if ready and self.facts.autoremove else "Remove unused"
        remove.disabled = not (ready and self.facts.autoremove)
        upgradable = self.facts.upgradable() if self.facts else []
        upgrade = self.query_one("#hb-upgrade", Button)
        upgrade.label = f"Upgrade all · {len(upgradable)}" if ready and upgradable else "Upgrade all"
        upgrade.disabled = not (ready and upgradable)
        for name in ("#hb-refresh", "#hb-update", "#hb-doctor"):
            self.query_one(name, Button).disabled = self.busy

    # ── Table: sort, search and details (same keys as the Storage view) ────

    def toggle_sort(self):
        self.sort_key = "name" if self.sort_key == "size" else "size"
        self.reverse = False
        self.query_one("#hb-sort", Button).label = f"Sort: {self.sort_key}"
        self.signature = None
        self.tick()

    @on(Button.Pressed, "#hb-sort")
    def sort_pressed(self):
        self.toggle_sort()

    @on(DataTable.HeaderSelected, "#hb-table")
    def header_selected(self, event):
        key = event.column_key.value
        if key == "share":
            key = "size"
        if key == self.sort_key:
            self.reverse = not self.reverse
        else:
            self.sort_key, self.reverse = key, False
        self.query_one("#hb-sort", Button).label = f"Sort: {self.sort_key}"
        self.signature = None
        self.tick()

    @on(Input.Changed, "#hb-search")
    def search_changed(self, event):
        self.search_text = event.value
        self.tick()

    @on(Input.Submitted, "#hb-search")
    def search_submitted(self):
        self.focus_table()

    def focus_search(self):
        self.query_one("#hb-search", Input).focus()

    def focus_table(self, scroll_visible=True):
        self.query_one("#hb-table", DataTable).focus(scroll_visible=scroll_visible)

    def escape(self):
        search = self.query_one("#hb-search", Input)
        if self.app.focused is search or search.value:
            search.value = ""
            self.focus_table()

    def package(self, key):
        return next((package for package in self.packages if package.key == key), None)

    @on(DataTable.RowHighlighted, "#hb-table")
    def row_highlighted(self, event):
        package = self.package(event.row_key.value) if event.row_key else None
        hint = self.query_one("#hb-row-hint", Static)
        latest = self.facts.outdated.get(package.key) if package and self.facts else None
        if latest:
            hint.update(Text(f"{package.name} {package.versions[-1] if package.versions else ''} → {latest} · ↵ details",
                             style=self.theme_color("primary")))
        else:
            hint.update(ROW_HINT)

    @on(DataTable.RowSelected, "#hb-table")
    def row_selected(self, event):
        package = self.package(event.row_key.value) if event.row_key else None
        if package is None or self.busy or not self.layout_info:
            return
        size = self.sizes().get(package.path, 0)
        dialog = PackageDialog(self.layout_info, package, size, self.facts, self.timeout)
        self.app.push_screen(dialog, lambda choice: self.package_chosen(package, size, choice))

    def package_chosen(self, package, size, choice):
        if choice == "upgrade":
            latest = self.facts.outdated.get(package.key, "?") if self.facts else "?"
            current = package.versions[-1] if package.versions else "?"
            target = homebrew.Target(f"{package.name} {current} → {latest}", package.path,
                                     "Downloads and installs the new version. Homebrew may remove the old one afterwards.")
            self.confirm([target], 0, homebrew.upgrade_args(package), f"Upgrade {package.name} to {latest}?",
                         f"brew upgrade {package.name}", "Upgrade", "primary", f"{package.name} upgraded.")
        elif choice == "uninstall":
            target = homebrew.Target(f"{package.name} · {size_label(size)}", package.path,
                                     "Removes every installed version. brew install brings it back.")
            self.confirm([target], size, homebrew.uninstall_args(package), f"Uninstall {package.name}?",
                         f"Frees ~{size_label(size)} · brew uninstall", "Uninstall", "error",
                         f"Freed about {size_label(size)}.",
                         warning="Nothing installed depends on it. Its settings and data outside Homebrew stay.")

    # ── Actions (every change goes through ConfirmDialog) ──────────────────

    @on(Button.Pressed, "#hb-refresh")
    def refresh_pressed(self):
        self.load()

    def amounts(self):
        sums = homebrew.totals(self.scan.entries) if self.scan else {"cache": (0, False)}
        return sums["cache"][0], self.sizes()

    def confirm(self, targets, amount, args, title, summary, label, variant, done, warning=None, status=None):
        dialog = ConfirmDialog("Homebrew", targets, amount, lambda: False, title=title, summary=summary,
                               warning=warning or "Homebrew makes these changes itself and prints what it did.",
                               status=status or "Nothing else changes.", confirm_label=label, confirm_variant=variant)
        self.app.push_screen(dialog, lambda approved: self.start(args, done) if approved else None)

    @on(Button.Pressed, "#hb-clean")
    def clean_cache(self):
        if self.busy or not self.layout_info or self.facts is None:
            return
        cache_size, _sizes = self.amounts()
        amount = homebrew.clean_cache_amount(self.layout_info, self.facts, cache_size)
        self.confirm(homebrew.clean_cache_targets(self.layout_info, self.facts, cache_size), amount,
                     ["cleanup", "--prune=all"], "Run brew cleanup --prune=all?",
                     f"Frees ~{size_label(amount)} · Homebrew removes these itself", "Clean cache", "error",
                     f"Freed about {size_label(amount)}.",
                     warning="Installed formulae and casks keep working. Homebrew downloads installers again when it needs them.",
                     status="Homebrew also removes stale lock files and logs.")

    @on(Button.Pressed, "#hb-autoremove")
    def remove_unused(self):
        if self.busy or not self.layout_info or not self.facts or not self.facts.autoremove:
            return
        _cache, sizes = self.amounts()
        amount = homebrew.autoremove_amount(self.layout_info, self.facts, sizes)
        targets = homebrew.autoremove_targets(self.layout_info, self.facts, sizes)
        self.confirm(targets, amount, ["autoremove"], f"Uninstall {len(targets)} unused formula{'e' * (len(targets) != 1)}?",
                     f"Frees ~{size_label(amount)} · brew autoremove", "Remove unused", "error",
                     f"Freed about {size_label(amount)}.",
                     warning="These were installed only as dependencies and nothing installed needs them now. "
                             "Reinstall one with brew install if you use it directly.",
                     status="Only the formulae listed above are uninstalled.")

    @on(Button.Pressed, "#hb-upgrade")
    def upgrade_all(self):
        if self.busy or not self.layout_info or not self.facts or not self.facts.upgradable():
            return
        targets = homebrew.upgrade_targets(self.facts, self.packages)
        skipped = sorted(self.facts.pinned & {key.partition(":")[2] for key in self.facts.outdated})
        self.confirm(targets, 0, homebrew.upgrade_args(), f"Upgrade {len(targets)} package{'s' * (len(targets) != 1)}?",
                     "brew upgrade · downloads and installs the newest versions", "Upgrade all", "primary",
                     "Packages upgraded.", warning="Apps being upgraded may need restarting. This can take a while.",
                     status=f"Pinned and skipped: {', '.join(skipped)}." if skipped else "Pinned formulae would be skipped.")

    @on(Button.Pressed, "#hb-update")
    def check_updates(self):
        if not self.busy and self.layout_info:
            self.start(["update"], "Package list updated.")

    @on(Button.Pressed, "#hb-doctor")
    def run_doctor(self):
        if not self.busy and self.layout_info:
            self.run_worker(self.doctor(), exclusive=True, group="homebrew-action")

    async def doctor(self):
        self.busy = True
        self.signature = None
        self.paint_status(Text("◐ Running brew doctor…", style=self.theme_color("warning")))
        try:
            output = await asyncio.to_thread(homebrew.doctor, self.layout_info, self.timeout)
        except (OSError, TimeoutError) as exc:
            output = f"brew doctor didn't finish: {exc}"
        finally:
            self.busy = False
            self.signature = None
        self.tick()
        self.app.push_screen(InfoDialog("brew doctor", output))

    def start(self, args, done):
        self.run_worker(self.perform(args, done), exclusive=True, group="homebrew-action")

    async def perform(self, args, done):
        command = "brew " + " ".join(args)
        self.busy = True
        self.signature = None
        self.paint_status(Text(f"◐ Running {command}… (q waits for it to finish)", style=self.theme_color("warning")))
        for button in self.query("#hb-actions Button, #hb-update, #hb-upgrade, #hb-doctor, #hb-refresh"):
            button.disabled = True
        try:
            await asyncio.to_thread(homebrew.run_action, self.layout_info, args)
            self.notify(done, title=f"{command} finished")
        except (OSError, TimeoutError) as exc:
            self.notify(str(exc), title=f"{command} failed", severity="error")
        finally:
            self.busy = False
        self.load()
