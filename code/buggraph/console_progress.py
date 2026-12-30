"""Terminal progress with elapsed time and estimates from completed work."""

import shutil
import sys
from threading import Event, Lock, Thread
from time import monotonic
from unicodedata import east_asian_width


def duration(seconds):
    """Format elapsed seconds for the console progress display."""
    minutes, seconds = divmod(max(0, int(seconds + .5)), 60)
    hours, minutes = divmod(minutes, 60)
    return f'{hours}:{minutes:02}:{seconds:02}' if hours else f'{minutes:02}:{seconds:02}'


def fit(text, columns):
    """Trim text to the display width available in the terminal."""
    for i, char in enumerate(text):
        columns -= 2 if east_asian_width(char) in {'W', 'F'} else 1
        if columns < 0:
            return text[:i]
    return text


class Progress:
    """Render and log stage progress for terminals and redirected streams."""
    def __init__(self, stream=None, *, clock=monotonic):
        self.stream = sys.stderr if stream is None else stream
        self.clock = clock
        self.interactive = self.stream.isatty()
        self.lock = Lock()
        self.stopped = Event()
        self.label = ''
        self.detail_drawn = False
        self.last_draw = float('-inf')

    def __enter__(self):
        self.thread = Thread(target=self._refresh, name='graph-progress', daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.stopped.set()
        self.thread.join()
        self.end()

    def end(self):
        """Finish the current stage and clear its progress state."""
        with self.lock:
            if self.interactive and self.label:
                print(file=self.stream, flush=True)
            self.label = ''
            self.detail_drawn = False

    def _refresh(self):
        while not self.stopped.wait(1 if self.interactive else 30):
            with self.lock:
                self._draw()

    def begin(self, label, total=None, *, completed=0, detail=''):
        """Start displaying a progress stage.

        Args:
            label: Stage name to show.
            total: Expected number of work items, if known.
            completed: Initial number of completed work items.
            detail: Supplemental text to show with the stage.
        """
        with self.lock:
            if self.interactive and self.label:
                print(file=self.stream, flush=True)
                self.detail_drawn = False
            self.label, self.total, self.detail = label, total, detail
            self.initial = self.done = completed
            self.started = self.last_completed = self.clock()
            self._draw(force=True)

    def update(self, *, completed=None, detail=None, announce=False):
        """Refresh the current stage display.

        Args:
            completed: Updated number of completed work items.
            detail: Replacement detail text for the stage.
            announce: Whether to force an immediate redraw.
        """
        with self.lock:
            advance = completed is not None and completed > self.done
            if advance:
                self.done, self.last_completed = completed, self.clock()
            if detail is not None:
                self.detail = detail
            self._draw(force=announce or (advance and self.done == self.total))

    def _line(self, now):
        if self.total is None:
            bar, eta = '', '待估算'
        else:
            width = 14
            filled = width * self.done // self.total if self.total else width
            bar = f' [{"=" * filled}{"-" * (width - filled)}] {self.done}/{self.total}'
            if self.done == self.total:
                eta = '00:00'
            elif self.done > self.initial:
                rate = (self.last_completed - self.started) / (self.done - self.initial)
                remaining = (self.total - self.done) * rate - (now - self.last_completed)
                eta = f'约 {duration(remaining)}' if remaining >= 1 else '重新估算中'
            else:
                eta = '待估算'
        return f'{self.label}{bar} | 已用 {duration(now - self.started)} | 剩余 {eta}'

    def _clear(self):
        clear = '\r\x1b[2K'
        return clear + ('\x1b[1A' + clear if self.detail_drawn else '')

    def _draw(self, *, force=False):
        now = self.clock()
        if not self.label or (not force and now - self.last_draw < (1 if self.interactive else 30)):
            return
        self.last_draw = now
        line = self._line(now)
        if self.interactive:
            columns = shutil.get_terminal_size().columns - 1
            lines = fit(line, columns)
            if self.detail:
                lines += '\n' + fit('  ' + self.detail, columns)
            print(self._clear() + lines, end='', file=self.stream, flush=True)
            self.detail_drawn = bool(self.detail)
        else:
            print(f'{line} {self.detail}'.rstrip(), file=self.stream, flush=True)

    def log(self, message):
        """Write a message and restore any active progress display."""
        with self.lock:
            prefix = self._clear() if self.interactive and self.label else ''
            print(prefix + message, file=self.stream, flush=True)
            if self.interactive:
                self.detail_drawn = False
                self._draw(force=True)
