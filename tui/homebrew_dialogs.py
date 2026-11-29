"""Details for one Homebrew package: what it is, what it needs, what needs it, and what you can do."""
import asyncio

from rich.text import Text
from textual import on
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Label, Static

import homebrew
from system_steward import clean, pretty_path, size_label


class PackageDialog(ModalScreen[str | None]):
    """Dismisses with "upgrade", "uninstall" or None. The caller confirms before running anything."""
    BINDINGS = [("escape", "close", "Close"), ("u", "upgrade", "Upgrade"), ("x", "uninstall", "Uninstall")]

    def __init__(self, layout, package, size, facts, timeout=120):
        super().__init__()
        self.brew_layout, self.package, self.package_size, self.facts, self.timeout = layout, package, size, facts, timeout
        self.info = None

    @property
    def latest(self):
        return self.facts.outdated.get(self.package.key) if self.facts else None

    @property
    def pinned(self):
        return bool(self.facts) and self.package.kind == "formula" and self.package.name in self.facts.pinned

    def compose(self):
        package = self.package
        with Vertical(id="package-dialog", classes="dialog"):
            yield Label(package.kind.upper(), classes="eyebrow")
            yield Label(clean(package.name), classes="dialog-title")
            yield Static("Asking Homebrew…", id="package-description")
            with VerticalScroll(id="package-facts"):
                yield Static(self.summary(), id="package-summary")
                yield Static("", id="package-relations")
                yield Static("", id="package-caveats")
            yield Static("", id="package-status")
            yield Static("U upgrades · X uninstalls · Esc closes (both ask before changing anything)",
                         classes="confirmation-hint")
            with Horizontal(classes="dialog-actions"):
                yield Button("Close", id="package-close")
                yield Button("Uninstall", id="package-uninstall", variant="error", disabled=True)
                yield Button("Upgrade", id="package-upgrade", variant="primary", disabled=True)

    def summary(self):
        package, muted = self.package, "dim"
        text = Text()
        text.append("Installed  ", style=muted).append(", ".join(package.versions) or "—")
        if self.latest:
            text.append(f"   ↑ {self.latest} available", style="bold")
        text.append("\nSize       ", style=muted).append(size_label(self.package_size))
        text.append("\nLocation   ", style=muted).append(pretty_path(package.path))
        if self.pinned:
            text.append("\nPinned     ", style=muted).append("yes · brew upgrade skips it until brew unpin " + package.name)
        if len(package.versions) > 1:
            text.append("\nOld kegs   ", style=muted).append(f"{len(package.versions) - 1} older version(s) · brew cleanup removes them")
        return text

    def on_mount(self):
        self.query_one("#package-close", Button).focus()
        self.run_worker(self.load(), exclusive=True)

    async def load(self):
        try:
            self.info = await asyncio.to_thread(homebrew.package_info, self.brew_layout, self.package, self.timeout)
        except (OSError, TimeoutError) as exc:
            self.query_one("#package-description", Static).update(Text(f"Homebrew didn't answer: {exc}"))
            self.update_buttons()
            return
        info = self.info
        self.query_one("#package-description", Static).update(Text(info.description or "No description."))
        relations = Text()
        if info.homepage:
            relations.append("Homepage   ", style="dim").append(info.homepage)
        if info.on_request is not None:
            relations.append("\nInstalled  ", style="dim").append("by you" if info.on_request else "as a dependency")
        if self.package.kind == "formula":
            relations.append("\nNeeds      ", style="dim").append(", ".join(info.dependencies) or "nothing")
            used = "unknown" if info.used_by is None else ", ".join(info.used_by) or "nothing installed"
            relations.append("\nUsed by    ", style="dim").append(used)
        self.query_one("#package-relations", Static).update(relations)
        if info.caveats:
            self.query_one("#package-caveats", Static).update(Text("\n" + info.caveats, style="dim"))
        self.update_buttons()

    def update_buttons(self):
        upgrade = self.query_one("#package-upgrade", Button)
        upgrade.disabled = not self.latest or self.pinned
        upgrade.label = f"Upgrade to {self.latest}" if self.latest else "Up to date"
        remove = self.query_one("#package-uninstall", Button)
        needed = self.info.used_by if self.info else None
        remove.disabled = self.info is None or bool(needed)
        status = self.query_one("#package-status", Static)
        if needed:
            status.update(Text(f"Uninstall is off: {', '.join(needed[:4])} still need{'s' * (len(needed) == 1)} it.", style="dim"))
        elif self.pinned and self.latest:
            status.update(Text(f"Pinned: run brew unpin {self.package.name} to allow the upgrade.", style="dim"))

    @on(Button.Pressed, "#package-close")
    def action_close(self):
        self.dismiss(None)

    @on(Button.Pressed, "#package-upgrade")
    def action_upgrade(self):
        if not self.query_one("#package-upgrade", Button).disabled:
            self.dismiss("upgrade")

    @on(Button.Pressed, "#package-uninstall")
    def action_uninstall(self):
        if not self.query_one("#package-uninstall", Button).disabled:
            self.dismiss("uninstall")
