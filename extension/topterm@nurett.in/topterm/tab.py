import os
from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Vte", "3.91")

from gi.repository import Gdk, Gio, GLib, Gtk, Pango, Vte

from topterm.config import Sound
from topterm.csv_viewer import CsvViewer, local_csv
from topterm.graphics import Graphics
from topterm.terminal_io import TerminalIO
from topterm.image import render_texture
from topterm.sound import Speaker

ZOOM_STEP = 1.1
ZOOM_MIN = 0.5
ZOOM_MAX = 4.0

# PCRE2 flags for vte_regex_new_for_search; matching what gnome-terminal /
# Ptyxis pass so multi-line scrollback content is searchable case-insensitively.
PCRE2_CASELESS = 0x00000008
PCRE2_MULTILINE = 0x00000400
SEARCH_FLAGS = PCRE2_CASELESS | PCRE2_MULTILINE

CSV_REGEX = r"(?i)(?:[~./\w-]+)\.csv\b"
URL_REGEX = (
    r"(?:https?|ftp|file)://"
    r"[^\s<>\"'`{}|\\^\[\]]+"
)


class TerminalTab(Gtk.Box):
    def __init__(
        self,
        shell: str,
        cwd: str,
        bg_rgba: Gdk.RGBA,
        fg_rgba: Gdk.RGBA,
        palette: list[Gdk.RGBA],
        font: str,
        zoom: float,
        on_zoom_change: Callable[[float], None],
        on_exit: Callable[["TerminalTab"], None],
        speaker: Speaker,
        typed: str | None,
        banner: str | None = None,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.on_zoom_change = on_zoom_change
        self.on_exit = on_exit
        self.speaker = speaker
        self.shell_pid: int | None = None
        self.cursor_row = 0
        self.terminal = Vte.Terminal()
        self.terminal.set_hexpand(True)
        self.terminal.set_vexpand(True)
        self.terminal.set_scrollback_lines(10000)
        self.terminal.set_mouse_autohide(True)
        # Default is False; without it a paste while scrolled up in the
        # scrollback lands out of view at the bottom.
        self.terminal.set_scroll_on_insert(True)
        self.terminal.set_allow_hyperlink(True)
        self._add_matcher(URL_REGEX)
        self._add_matcher(CSV_REGEX)
        self.set_appearance(
            bg_rgba=bg_rgba, fg_rgba=fg_rgba, palette=palette, font=font
        )
        self.terminal.set_font_scale(zoom)

        self.search_entry = Gtk.SearchEntry(hexpand=True)
        self.search_entry.connect("search-changed", self._on_search_changed)
        self.search_entry.connect("next-match", lambda *_: self.terminal.search_find_next())
        self.search_entry.connect("previous-match", lambda *_: self.terminal.search_find_previous())
        self.search_entry.connect("activate", lambda *_: self.terminal.search_find_previous())
        self.search_entry.connect("stop-search", lambda *_: self.stop_search())

        self.search_bar = Gtk.SearchBar()
        self.search_bar.set_show_close_button(True)
        self.search_bar.set_child(self.search_entry)
        self.search_bar.connect_entry(self.search_entry)
        self.search_bar.connect("notify::search-mode-enabled", self._on_search_mode_changed)
        self.terminal.search_set_wrap_around(True)

        self.append(self.search_bar)
        overlay = Gtk.Overlay(child=self.terminal)
        graphics = Graphics(self.terminal)
        overlay.add_overlay(graphics)
        overlay.set_clip_overlay(graphics, True)
        self.append(overlay)

        scroll = Gtk.EventControllerScroll.new(
            Gtk.EventControllerScrollFlags.VERTICAL
        )
        scroll.connect("scroll", self._on_scroll)
        self.terminal.add_controller(scroll)

        # CAPTURE phase so a Ctrl+click on a URL is intercepted before VTE
        # starts a selection drag; the handler claims the gesture only when
        # a URL is actually under the pointer, otherwise the click falls
        # through to VTE's normal selection handling.
        link_click = Gtk.GestureClick.new()
        link_click.set_button(Gdk.BUTTON_PRIMARY)
        link_click.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        link_click.connect("pressed", self._on_link_click)
        self.terminal.add_controller(link_click)

        self.terminal.connect("contents-changed", self._on_contents_changed)

        # CAPTURE so the key is seen before VTE takes it; the handler always lets it through.
        keys = Gtk.EventControllerKey()
        keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self._on_key_pressed)
        self.terminal.add_controller(keys)

        self.io = TerminalIO(self.terminal, graphics)
        self.io.child.spawn_async(
            cwd, [shell], ["TERM_PROGRAM=topterm-kitty"],
            GLib.SpawnFlags.SEARCH_PATH, None, None, -1,
            self.io.cancellable, self._on_spawned, None,
        )

        if typed is not None:
            self._type_at_first_prompt(typed)
        if banner is not None:
            self.terminal.feed(banner.encode("utf-8"))

    def _on_spawned(self, pty: Vte.Pty, result: Gio.AsyncResult, _data: object) -> None:
        try:
            _, pid = pty.spawn_finish(result)
        except GLib.Error as error:
            if self.io.closed and error.matches(Gio.io_error_quark(), Gio.IOErrorEnum.CANCELLED):
                return
            raise
        self.shell_pid = pid
        GLib.child_watch_add(GLib.PRIORITY_DEFAULT, pid, self._on_shell_exit)

    def _on_shell_exit(self, _pid: int, _status: int) -> None:
        self.shell_pid = None
        if not self.io.closed:
            self.io.close()
            self.on_exit(self)

    def _type_at_first_prompt(self, typed: str) -> None:
        # Waiting for the prompt means readline already owns the tty, so the text is echoed once.
        def on_contents_changed(terminal: Vte.Terminal) -> None:
            terminal.disconnect(handler)
            terminal.feed_child(typed.encode("utf-8"))

        handler = self.terminal.connect("contents-changed", on_contents_changed)

    def _on_key_pressed(
        self, _controller: Gtk.EventControllerKey, keyval: int, _keycode: int, _state: Gdk.ModifierType
    ) -> bool:
        if keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            self.speaker.play(Sound.ENTER)
        return False

    def _on_contents_changed(self, terminal: Vte.Terminal) -> None:
        # The cursor row counts from the top of the scrollback, so it only grows when a line is
        # added; in-place redraws such as a spinner leave it where it was. Only the tab on screen
        # makes a sound: it is mapped while selected and the dropdown is down.
        _column, row = terminal.get_cursor_position()
        if row > self.cursor_row and terminal.get_mapped():
            self.speaker.play(Sound.LINE)
        self.cursor_row = row

    def set_appearance(
        self,
        bg_rgba: Gdk.RGBA,
        fg_rgba: Gdk.RGBA,
        palette: list[Gdk.RGBA],
        font: str,
    ) -> None:
        self.bg_rgba = bg_rgba
        self.terminal.set_colors(fg_rgba, bg_rgba, palette)
        self.terminal.set_font(Pango.FontDescription.from_string(font))

    def set_zoom(self, zoom: float) -> None:
        self.terminal.set_font_scale(zoom)

    def paste(self) -> None:
        clipboard = self.terminal.get_clipboard()
        mimes = clipboard.get_formats().get_mime_types() or ()
        has_text = any(
            m.startswith("text/plain") or m in ("UTF8_STRING", "STRING", "TEXT")
            for m in mimes
        )
        has_image = any(m.startswith("image/") for m in mimes)
        if has_image and not has_text:
            clipboard.read_texture_async(None, self._on_paste_texture)
        else:
            self.terminal.paste_clipboard()

    def _on_paste_texture(
        self, clipboard: Gdk.Clipboard, result: Gio.AsyncResult
    ) -> None:
        texture = clipboard.read_texture_finish(result)
        data = render_texture(
            texture=texture,
            cols=self.terminal.get_column_count(),
            rows=self.terminal.get_row_count(),
            char_width=self.terminal.get_char_width(),
            char_height=self.terminal.get_char_height(),
            bg_rgba=self.bg_rgba,
        )
        self.terminal.feed(b"\r\n" + data)

    def _add_matcher(self, pattern: str) -> None:
        try:
            regex = Vte.Regex.new_for_match(pattern, -1, SEARCH_FLAGS)
        except GLib.Error:
            return
        tag = self.terminal.match_add_regex(regex, 0)
        self.terminal.match_set_cursor_name(tag, "pointer")

    def _on_link_click(
        self, gesture: Gtk.GestureClick, n_press: int, x: float, y: float
    ) -> None:
        event = gesture.get_current_event()
        if event is None:
            return
        if not (event.get_modifier_state() & Gdk.ModifierType.CONTROL_MASK):
            return
        # OSC 8 hyperlinks first; they carry an explicit URI even when the
        # visible text doesn't look like a URL.
        uri = self.terminal.check_hyperlink_at(x, y)
        if uri is None:
            match, _tag = self.terminal.check_match_at(x, y)
            uri = match
        if uri is None:
            return
        gesture.set_state(Gtk.EventSequenceState.CLAIMED)
        path = local_csv(uri)
        if path is None:
            Gio.AppInfo.launch_default_for_uri(uri, None)
            return
        title, _ = self.terminal.get_termprop_string(Vte.TERMPROP_XTERM_TITLE)
        viewer = CsvViewer(path, os.tcgetpgrp(self.io.child_fd), title or "")
        viewer.connect("closed", lambda *_: self.terminal.grab_focus())
        viewer.present(self)

    def _on_scroll(self, controller: Gtk.EventControllerScroll, dx: float, dy: float) -> bool:
        event = controller.get_current_event()
        if event is None:
            return False
        if not (event.get_modifier_state() & Gdk.ModifierType.CONTROL_MASK):
            return False
        zoom = self.terminal.get_font_scale()
        zoom = zoom / ZOOM_STEP if dy > 0 else zoom * ZOOM_STEP
        self.on_zoom_change(max(ZOOM_MIN, min(ZOOM_MAX, zoom)))
        return True

    def start_search(self) -> None:
        self.search_bar.set_search_mode(True)
        self.search_entry.grab_focus()

    def stop_search(self) -> None:
        self.search_bar.set_search_mode(False)

    def _on_search_mode_changed(self, *_: object) -> None:
        if self.search_bar.get_search_mode():
            return
        # Closing path (Esc, close button, or programmatic): wipe highlights
        # and selection, hand focus back so typing goes to the shell again.
        self.terminal.search_set_regex(None, 0)
        self.terminal.unselect_all()
        self.terminal.grab_focus()

    def _on_search_changed(self, entry: Gtk.SearchEntry) -> None:
        text = entry.get_text()
        if not text:
            self.terminal.search_set_regex(None, 0)
            return
        pattern = GLib.Regex.escape_string(text, -1)
        try:
            regex = Vte.Regex.new_for_search(pattern, -1, SEARCH_FLAGS)
        except GLib.Error:
            return
        self.terminal.search_set_regex(regex, 0)
        # Search backwards first so the most recent match (likely on-screen)
        # gets highlighted instead of jumping to the oldest scrollback hit.
        self.terminal.search_find_previous()
