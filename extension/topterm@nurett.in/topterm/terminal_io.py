"""Bridge the shell PTY to VTE while intercepting graphics packets."""
import errno
import fcntl
import os
import pty
import re
import struct
import termios
import tty

from gi.repository import Gio, GLib, Vte

CURSOR_REPORT = re.compile(rb"\x1b\[\?([0-9]+);([0-9]+);1R")
READ = GLib.IOCondition.IN | GLib.IOCondition.HUP | GLib.IOCondition.ERR


class TerminalIO:
    def __init__(self, terminal, graphics):
        self.terminal = terminal
        self.graphics = graphics
        self.child = Vte.Pty.new_sync(Vte.PtyFlags.DEFAULT)
        master, self.peer = pty.openpty()
        tty.setraw(self.peer)
        terminal.set_pty(Vte.Pty.new_foreign_sync(master))
        self.child_fd = self.child.get_fd()
        # VTE normally consumes the TIOCPKT status byte on each master read.
        fcntl.ioctl(self.child_fd, termios.TIOCPKT, struct.pack("i", 0))
        self.reads = {}
        self.writes = {}
        self.pending = {}
        self.barrier = None
        self.barrier_timeout = 0
        self.input_tail = b""
        self.after_text = False
        self.size = None
        self.closed = False
        self.cancellable = Gio.Cancellable()
        for fd in (self.child_fd, self.peer):
            os.set_blocking(fd, False)
        self.watch(self.peer, self.read_input)
        self.watch(self.child_fd, self.read_output)
        self.tick = terminal.add_tick_callback(self.resize)
        self.resize()

    def resize(self, *_):
        if not self.closed:
            rows = self.terminal.get_row_count()
            columns = self.terminal.get_column_count()
            scale = self.terminal.get_scale_factor()
            size = struct.pack(
                "HHHH", rows, columns,
                columns * self.terminal.get_char_width() * scale,
                rows * self.terminal.get_char_height() * scale,
            )
            if size != self.size:
                fcntl.ioctl(self.child_fd, termios.TIOCSWINSZ, size)
                self.size = size
        return True

    def watch(self, fd, callback):
        self.reads[fd] = GLib.unix_fd_add_full(GLib.PRIORITY_DEFAULT, fd, READ, callback)

    def send_input(self, data):
        buffer = self.pending.setdefault(self.child_fd, bytearray())
        buffer.extend(data)
        if self.child_fd not in self.writes:
            self.writes[self.child_fd] = GLib.unix_fd_add_full(
                GLib.PRIORITY_DEFAULT, self.child_fd, GLib.IOCondition.OUT, self.flush
            )

    def flush(self, fd, _condition):
        buffer = self.pending[fd]
        try:
            del buffer[:os.write(fd, buffer)]
        except BlockingIOError:
            return True
        except OSError as error:
            if error.errno != errno.EIO:
                raise
            buffer.clear()
        if buffer:
            return True
        del self.writes[fd]
        if not self.closed and self.peer not in self.reads:
            self.watch(self.peer, self.read_input)
        return False

    def read_input(self, fd, _condition):
        try:
            data = os.read(fd, 65536)
        except BlockingIOError:
            return True
        if self.barrier is not None:
            data = self.input_tail + data
            match = CURSOR_REPORT.search(data)
            if match is None:
                self.input_tail = data[-32:]
                data = data[:-32]
            else:
                packet, packets = self.barrier
                self.barrier = None
                GLib.source_remove(self.barrier_timeout)
                self.barrier_timeout = 0
                self.input_tail = b""
                data = data[:match.start()] + data[match.end():]
                row, column = map(int, match.groups())
                self.graphics.cursor = column - 1, row - 1
                self.graphics.command(packet)
                self.after_text = False
                self.process(packets)
        if not data:
            return True
        self.send_input(data)
        # Pause until the shell has accepted these bytes.
        del self.reads[fd]
        return False

    def read_output(self, fd, _condition):
        try:
            data = os.read(fd, 65536)
        except BlockingIOError:
            return True
        except OSError as error:
            if error.errno != errno.EIO:
                raise
            data = b""
        del self.reads[fd]
        if data:
            self.process(iter(self.graphics.split(data)))
        return False

    def process(self, packets):
        for is_graphics, data in packets:
            if is_graphics and self.after_text and b";" in data and (b"a=T" in data or b"a=p" in data or self.graphics.transfer is not None):
                # VTE queues feed() for its next processing cycle. Ask VTE for
                # the cursor as an ordering barrier before placing the image.
                self.barrier = (data, packets)
                self.barrier_timeout = GLib.timeout_add(500, self.skip_placement)
                self.terminal.feed(b"\x1b[?6n")
                return
            if is_graphics:
                self.graphics.command(data)
            elif data:
                self.terminal.feed(data)
                self.after_text = True
        self.watch(self.child_fd, self.read_output)

    def skip_placement(self):
        # A malformed surrounding escape sequence can swallow the query.
        _, packets = self.barrier
        self.barrier = None
        self.barrier_timeout = 0
        if self.input_tail:
            self.send_input(self.input_tail)
            self.input_tail = b""
        self.process(packets)
        return GLib.SOURCE_REMOVE

    def close(self):
        if self.closed:
            return
        self.closed = True
        self.cancellable.cancel()
        self.terminal.remove_tick_callback(self.tick)
        if self.barrier_timeout:
            GLib.source_remove(self.barrier_timeout)
        for source in (*self.reads.values(), *self.writes.values()):
            GLib.source_remove(source)
        os.close(self.peer)
        self.child = None
