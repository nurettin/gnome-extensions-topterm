"""Read-only, sortable CSV preview for a local file."""
import csv
from decimal import Decimal, InvalidOperation
from pathlib import Path
from threading import Thread
from urllib.parse import unquote, urlsplit

import gi

gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib, GObject, Gtk, Pango

from topterm.ai.codex.links import csv_links

MAX_ROWS = 50_000
MAX_CELLS = 500_000
MAX_COLUMNS = 256


def local_csv(target: str) -> Path | None:
    if target.startswith("file://"):
        url = urlsplit(target)
        if url.netloc not in ("", "localhost"):
            return None
        target = unquote(url.path)
    elif "://" in target:
        return None
    path = Path(target).expanduser()
    return path if path.suffix.lower() == ".csv" else None


def resolve(path: Path, pid: int, title: str) -> list[Path]:
    if path.is_absolute():
        return [path]
    local = Path(f"/proc/{pid}/cwd").readlink() / path
    if path.parent != Path("."):
        return [local]
    paths = csv_links(pid, title, path.name)
    if local.is_file():
        paths.add(local)
    return sorted(paths) or [local]


def sort_key(value: str) -> tuple:
    if not value:
        return (2, "")
    try:
        number = Decimal(value)
        if number.is_finite():
            return (0, number)
    except InvalidOperation:
        pass
    return (1, value.casefold())


class Row(GObject.Object):
    def __init__(self, cells: list[str]):
        super().__init__()
        self.cells = cells
        self.keys = [sort_key(value) for value in cells]
        self.search = "\n".join(cells).casefold()


def read_csv(path: Path):
    if not path.is_file():
        raise ValueError(f"Cannot open {path}")
    rows = []
    with path.open(encoding="utf-8-sig", newline="") as file:
        reader = csv.reader(file, strict=True)
        headers = next((row for row in reader if row), None)
        if not headers:
            raise ValueError("This CSV file is empty.")
        if len(headers) > MAX_COLUMNS:
            raise ValueError(f"The preview supports up to {MAX_COLUMNS} columns.")
        limit = min(MAX_ROWS, MAX_CELLS // len(headers))
        for cells in reader:
            if not cells:
                continue
            if len(rows) == limit:
                return headers, rows, True
            if len(cells) > len(headers):
                raise ValueError(f"Line {reader.line_num} has more fields than the header.")
            cells.extend([""] * (len(headers) - len(cells)))
            rows.append(Row(cells))
    return headers, rows, False


class CsvViewer(Adw.Dialog):
    def __init__(self, path: Path, pid: int, terminal_title: str):
        super().__init__(title=path.name, content_width=1000, content_height=640)
        self.heading = Adw.WindowTitle(title=path.name)
        self.bar = Adw.HeaderBar(title_widget=self.heading)
        self.toolbar = Adw.ToolbarView()
        self.toolbar.add_top_bar(self.bar)
        self.toasts = Adw.ToastOverlay(child=self.toolbar)
        self.set_child(self.toasts)
        self.closed = False
        self.connect("closed", self._on_closed)
        self._open_path(path, pid, terminal_title)

    def _open_path(self, path, pid, title):
        self.toolbar.set_content(Adw.Spinner())
        Thread(target=self._load, args=(path, pid, title), daemon=True).start()

    def _on_closed(self, *_):
        self.closed = True

    def _load(self, path: Path, pid: int, title: str):
        try:
            paths = resolve(path, pid, title)
            if len(paths) > 1:
                GLib.idle_add(self._choose, paths)
                return
            GLib.idle_add(self._show_table, paths[0], *read_csv(paths[0]))
        except (OSError, ValueError, csv.Error) as error:
            GLib.idle_add(self._error, str(error))

    def _error(self, message):
        if not self.closed:
            self.toolbar.set_content(Adw.StatusPage(
                title="Couldn’t open CSV", description=GLib.markup_escape_text(message),
                icon_name="dialog-error-symbolic",
            ))

    def _choose(self, paths):
        if self.closed:
            return
        self.heading.set_subtitle("Choose a file")
        choices = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE, css_classes=["boxed-list"])
        for path in paths:
            choices.append(Adw.ActionRow(title=GLib.markup_escape_text(str(path)), activatable=True))
        choices.connect("row-activated", lambda _, row: self._open_path(paths[row.get_index()], 0, ""))
        self.toolbar.set_content(Gtk.ScrolledWindow(child=Adw.Clamp(child=choices)))

    def _show_table(self, path, headers, rows, truncated):
        if self.closed:
            return
        self.heading.set_title(path.name)
        self.heading.set_tooltip_text(str(path))
        self.search = Gtk.SearchEntry(placeholder_text="Filter rows", width_chars=13)
        self.bar.pack_start(self.search)
        self.rounded = Gtk.ToggleButton(label="0.00", active=True, tooltip_text="Round decimals for display")
        self.bar.pack_end(self.rounded)
        store = Gio.ListStore.new(Row)
        store.splice(0, 0, rows)
        self.filter = Gtk.CustomFilter.new(None)
        self.filtered = Gtk.FilterListModel.new(store, self.filter)
        self.table = Gtk.ColumnView(show_row_separators=True, show_column_separators=True)
        self.sorted = Gtk.SortListModel.new(self.filtered, self.table.get_sorter())
        self.table.set_model(Gtk.NoSelection.new(self.sorted))
        for index, header in enumerate(headers):
            self._column(index, header or f"Column {index + 1}")
        self.toolbar.set_content(Gtk.ScrolledWindow(child=self.table))
        self.search.connect("search-changed", self._filter_rows)
        self.rounded.connect("toggled", self._refresh)
        self.total = len(rows)
        self.truncated = truncated
        self._update_count()

    def _update_count(self):
        count = self.filtered.get_n_items()
        text = "1 row" if self.total == 1 else f"{self.total:,} rows"
        if self.truncated:
            text = f"First {text}"
        if count != self.total:
            text = f"{count:,} of {text.lower()}"
        self.heading.set_subtitle(text)

    def _filter_rows(self, entry):
        query = entry.get_text().casefold()
        self.filter.set_filter_func(lambda row: query in row.search)
        self._update_count()

    def _refresh(self, *_):
        model = self.table.get_model()
        self.table.set_model(None)
        self.table.set_model(model)

    def _column(self, index, header):
        def compare(a, b, *_):
            x, y = a.keys[index], b.keys[index]
            return (x > y) - (x < y)

        factory = Gtk.SignalListItemFactory()
        factory.connect("setup", self._setup_cell, index)
        factory.connect("bind", self._bind_cell, index)
        column = Gtk.ColumnViewColumn.new(header, factory)
        column.set_sorter(Gtk.CustomSorter.new(compare))
        column.set_resizable(True)
        column.set_expand(True)
        self.table.append_column(column)

    def _setup_cell(self, factory, item, index):
        label = Gtk.Label(ellipsize=Pango.EllipsizeMode.END, max_width_chars=42,
                          single_line_mode=True, css_classes=["numeric"])
        click = Gtk.GestureClick(button=1)
        click.connect("released", self._copy, item, index)
        label.add_controller(click)
        item.set_child(label)

    def _bind_cell(self, factory, item, index):
        row = item.get_item()
        value = row.cells[index]
        kind, key = row.keys[index]
        label = item.get_child()
        label.set_xalign(1 if kind == 0 else 0)
        label.remove_css_class("error")
        label.remove_css_class("success")
        label.set_tooltip_text(value + "\nClick to copy")
        if kind == 0:
            if key < 0:
                label.add_css_class("error")
            elif key > 0 and "." in value:
                label.add_css_class("success")
            if self.rounded.get_active() and "." in value and "e" not in value.lower():
                value = f"{key:.2f}"
        label.set_text(value)

    def _copy(self, gesture, count, x, y, item, index):
        self.get_clipboard().set(item.get_item().cells[index])
        self.toasts.add_toast(Adw.Toast(title="Cell copied", timeout=1))
