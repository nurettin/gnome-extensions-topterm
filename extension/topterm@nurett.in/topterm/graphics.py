"""Direct Kitty PNG transfers and placements used by Codex."""
import base64
import struct

from gi.repository import Gdk, GLib, Graphene, Gtk

START = b"\x1b_G"
END = b"\x1b\\"
MAX_PACKET = 8192
MAX_TRANSFER = 32 * 1024 * 1024
MAX_PIXELS = 16 * 1024 * 1024
MAX_IMAGES = 8


class Graphics(Gtk.Widget):
    def __init__(self, terminal):
        super().__init__(can_target=False, overflow=Gtk.Overflow.HIDDEN)
        self.terminal = terminal
        self.cursor = (0, 0)
        self.images = {}
        self.placements = {}
        self.transfer = None
        self.pending = b""
        self.in_packet = False
        self.discard = False
        terminal.get_vadjustment().connect("value-changed", lambda *_: self.queue_draw())
        terminal.connect("char-size-changed", lambda *_: self.queue_draw())

    def split(self, data):
        """Yield (is_graphics, bytes), keeping partial delimiters across reads."""
        data = self.pending + data
        self.pending = b""
        while data:
            marker = END if self.in_packet else START
            index = data.find(marker)
            if index < 0:
                if self.in_packet and len(data) > MAX_PACKET:
                    self.discard = True
                    data = data[-1:] if data.endswith(END[:1]) else b""
                if self.in_packet:
                    self.pending = data
                else:
                    tail = next((n for n in (2, 1) if data.endswith(START[:n])), 0)
                    self.pending = data[-tail:] if tail else b""
                    yield False, data[:len(data) - tail]
                return
            if not self.in_packet or (not self.discard and index <= MAX_PACKET):
                yield self.in_packet, data[:index]
            self.discard = False
            self.in_packet = not self.in_packet
            data = data[index + len(marker):]

    def command(self, packet):
        header, _, payload = packet.partition(b";")
        try:
            fields = dict(pair.split(b"=", 1) for pair in header.split(b","))
            self._command(fields, payload)
        except (ValueError, GLib.Error):
            self.transfer = None

    def _command(self, fields, payload):
        action = fields.get(b"a", b"t")
        image_id = int(fields.get(b"i", b"0"))
        if action == b"d":
            mode = fields.get(b"d", b"a")
            if mode in (b"a", b"A"):
                self.placements.clear()
                if mode == b"A":
                    self.images.clear()
            elif mode in (b"i", b"I"):
                self.placements.pop(image_id, None)
                if mode == b"I":
                    self.images.pop(image_id, None)
            self.queue_draw()
            return
        if action == b"p":
            self.place(image_id, fields)
            return
        if self.transfer is None:
            self.transfer = fields, bytearray()
        initial, buffer = self.transfer
        buffer.extend(payload)
        if len(buffer) > MAX_TRANSFER:
            self.transfer = None
            return
        if fields.get(b"m") == b"1":
            return
        self.transfer = None
        if (initial.get(b"f"), initial.get(b"t", b"d"), initial.get(b"a", b"t")) not in (
            (b"100", b"d", b"t"), (b"100", b"d", b"T"),
        ):
            return
        png = base64.b64decode(buffer, validate=True)
        if len(png) < 24 or png[:16] != b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR":
            return
        width, height = struct.unpack_from(">II", png, 16)
        if not (0 < width <= MAX_PIXELS and 0 < height <= MAX_PIXELS // width):
            return
        image_id = int(initial.get(b"i", b"0"))
        texture = Gdk.Texture.new_from_bytes(GLib.Bytes.new(png))
        if image_id not in self.images and len(self.images) >= MAX_IMAGES:
            oldest = next(iter(self.images))
            del self.images[oldest]
            self.placements.pop(oldest, None)
            self.queue_draw()
        self.images[image_id] = texture
        if initial.get(b"a") == b"T":
            self.place(image_id, initial)

    def place(self, image_id, fields):
        texture = self.images.get(image_id)
        if texture is None:
            return
        cw, ch = self.terminal.get_char_width(), self.terminal.get_char_height()
        cols = int(fields.get(b"c", b"0")) or (texture.get_width() + cw - 1) // cw
        rows = int(fields.get(b"r", b"0")) or (texture.get_height() + ch - 1) // ch
        if not (0 < cols <= 4096 and 0 < rows <= 4096):
            return
        # The cursor report is relative to the screen. VTE's cursor API
        # includes an internal row offset even on the alternate screen.
        col, row = self.cursor
        adjustment = self.terminal.get_vadjustment()
        row += adjustment.get_upper() - adjustment.get_page_size()
        self.placements[image_id] = texture, col, row, cols, rows
        self.queue_draw()

    def do_snapshot(self, snapshot):
        terminal = self.terminal
        cw, ch = terminal.get_char_width(), terminal.get_char_height()
        scroll = terminal.get_vadjustment().get_value()
        padding = terminal.get_style_context().get_padding()
        for texture, col, row, cols, rows in self.placements.values():
            rect = Graphene.Rect().init(
                padding.left + col * cw, padding.top + (row - scroll) * ch,
                cols * cw, rows * ch,
            )
            snapshot.append_texture(texture, rect)
