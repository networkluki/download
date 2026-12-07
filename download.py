#!/usr/bin/env python3
"""download - fetch a single file over HTTP or HTTPS (Linux and Windows)."""

import argparse
import os
import stat
import sys
import tempfile
import threading
import time
import unicodedata
from collections import deque
from http.client import HTTPException
from pathlib import Path
from urllib.parse import unquote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

__version__ = '2.1.0'

TIMEOUT = 30
CHUNK_SIZE = 64 * 1024

DEFAULT_FILENAME = 'index.html'
MAX_FILENAME_BYTES = 255
# Characters invalid in Windows file names, plus bidirectional controls that
# can disguise a file extension. Replaced on every platform for portable names.
UNSAFE_FILENAME_CHARS = frozenset(
    '<>:"/\\|?*'
    '\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069'
)
RESERVED_FILENAMES = frozenset(
    ['CON', 'PRN', 'AUX', 'NUL', 'CONIN$', 'CONOUT$']
    + [f'{prefix}{n}' for prefix in ('COM', 'LPT') for n in range(1, 10)]
)


def status(message, color, stream=sys.stdout):
    use_color = stream.isatty() and os.name != "nt" and "NO_COLOR" not in os.environ
    print(f"\033[{color}m{message}\033[0m" if use_color else message, file=stream)


def validate_url(url):
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url) or '\\' in url:
        raise ValueError('URL contains invalid characters.')
    parts = urlsplit(url)
    if parts.scheme not in ('http', 'https') or not parts.hostname:
        raise ValueError('Only valid HTTP and HTTPS URLs are supported.')
    if parts.username is not None or parts.password is not None:
        raise ValueError('Credentials in URLs are not supported.')
    if parts.port is not None and not 1 <= parts.port <= 65535:
        raise ValueError('Invalid port.')
    return parts


def filename_from_url(url):
    """Return a safe local file name from the last path segment of url.

    Only the URL given by the user is used, never a redirect target or a
    server-supplied name, so the server cannot choose where the file goes.
    """
    segment = urlsplit(url).path.rsplit('/', 1)[-1]
    name = ''.join(
        '_' if ch in UNSAFE_FILENAME_CHARS or ord(ch) < 32 or 127 <= ord(ch) < 160 else ch
        for ch in unquote(segment, errors='replace')
    )
    name = name.strip().rstrip('. ')
    if not name:
        return DEFAULT_FILENAME
    if name.startswith('.'):
        # Never create or replace a hidden file such as .bashrc implicitly.
        name = '_' + name
    if name.split('.', 1)[0].rstrip(' ').upper() in RESERVED_FILENAMES:
        name = '_' + name
    if len(name.encode('utf-8')) > MAX_FILENAME_BYTES:
        raise ValueError('File name from URL is too long; choose one with -o.')
    return name


def file_mode(destination):
    """Permission bits for the saved file.

    An existing regular file keeps its bits (without setuid, setgid and
    sticky); a new file gets 0666 minus the umask, like other download tools.
    """
    try:
        current = os.lstat(destination)
    except FileNotFoundError:
        pass
    else:
        if stat.S_ISREG(current.st_mode):
            return stat.S_IMODE(current.st_mode) & 0o777
    umask = os.umask(0)
    os.umask(umask)
    return 0o666 & ~umask


def format_size(size):
    """Human-readable binary size: 512 B, 1.5 KiB, 3.2 MiB."""
    if size < 1024:
        return f'{size} B'
    value = float(size)
    for unit in ('KiB', 'MiB', 'GiB', 'TiB'):
        value /= 1024
        if value < 1024 or unit == 'TiB':
            return f'{value:.1f} {unit}'


def format_duration(seconds):
    """Duration as m:ss, or h:mm:ss from one hour."""
    minutes, secs = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f'{hours}:{minutes:02}:{secs:02}' if hours else f'{minutes}:{secs:02}'


def format_elapsed(seconds):
    """Elapsed time: 0.04 s, 2.5 s, or m:ss / h:mm:ss from one minute."""
    if seconds < 1:
        return f'{seconds:.2f} s'
    if seconds < 60:
        return f'{seconds:.1f} s'
    return format_duration(seconds)


def format_total(total):
    """File size announced before the transfer starts."""
    if total is None:
        return 'unknown (server sent no Content-Length)'
    if total < 1024:
        return f'{total:,} bytes'
    return f'{format_size(total)} ({total:,} bytes)'


def format_summary(received, elapsed, end_rate=None):
    """Completion details: size (readable and in bytes, as on the Size: line),
    elapsed time and average speed, plus the current speed at the end of the
    transfer if end_rate is given."""
    summary = format_total(received)
    if elapsed > 0:
        speed = format_size(int(received / elapsed))
        summary += f' in {format_elapsed(elapsed)}, {speed}/s'
        if end_rate is not None:
            summary += f' average, {format_size(int(end_rate))}/s at the end'
    return summary


def format_eta(received, total, rate, elapsed=None):
    """'in m:ss' for a finished download (elapsed given), 'ETA m:ss' when the
    remaining time can be estimated, otherwise None."""
    if elapsed is not None:
        return f'in {format_duration(round(elapsed))}'
    if total and rate > 0:
        return f'ETA {format_duration(max(total - received, 0) / rate)}'
    return None


NAME_COLUMNS_MAX = 30
NAME_COLUMNS_MIN = 8


def char_columns(ch):
    """Terminal columns of one character: 0 for combining and format
    characters, 2 for wide East Asian characters, otherwise 1."""
    if unicodedata.combining(ch) or unicodedata.category(ch) in ('Mn', 'Me', 'Cf'):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ('W', 'F') else 1


def text_columns(text):
    return sum(char_columns(ch) for ch in text)


def shorten_middle(text, columns):
    """text in at most columns terminal columns, with '...' in the middle
    when it is too long, so both the start and the extension stay visible."""
    if text_columns(text) <= columns:
        return text
    room = max(columns - 3, 0)
    head_room = (room + 1) // 2
    head, used = '', 0
    for ch in text:
        width = char_columns(ch)
        if used + width > head_room:
            break
        head, used = head + ch, used + width
    tail, used = '', 0
    for ch in reversed(text):
        width = char_columns(ch)
        if used + width > room - head_room:
            break
        tail, used = ch + tail, used + width
    return f'{head}...{tail}'


def line_name(name, encoding=None):
    """File name made safe for the progress line: control and format
    characters (escape sequences, bidirectional controls) removed, and
    characters the terminal encoding cannot show replaced with '?'."""
    text = ''.join(ch for ch in clean_title(name, limit=len(name))
                   if unicodedata.category(ch) != 'Cf')
    if encoding:
        try:
            text = text.encode(encoding, 'replace').decode(encoding)
        except LookupError:
            pass
    return text


def format_progress(received, total, rate, width, elapsed=None, eta_rate=None, end_rate=None,
                    name=''):
    """One progress line of exactly width terminal columns.

    The file name comes first, shortened in the middle to at most a quarter of
    the width (NAME_COLUMNS_MAX at most; left out below NAME_COLUMNS_MIN), so
    its length does not change while the numbers do. The rest is ASCII only.

    With a known total: percentage, bar, sizes, speed and ETA. When the line
    does not fit, the repeated total ('6.2 MiB / 18.0 MiB' becomes '6.2 MiB'),
    then the ETA and then the speed are left out before the bar. Without a
    total, only the received size and speed, since progress is unknown.
    With elapsed (a finished download), the total time replaces the ETA, and
    with end_rate as well, rate is shown as the average ('avg') followed by the
    speed at the end ('end'). A finished line that does not fit drops the bar
    and the repeated total before any number.
    rate is the speed shown; the ETA uses eta_rate if given, otherwise rate.
    """
    label = ''
    if name:
        columns = min(NAME_COLUMNS_MAX, width // 4)
        if columns >= NAME_COLUMNS_MIN:
            label = shorten_middle(name, columns)
    if label:
        body = progress_body(received, total, rate, width - text_columns(label) - 2,
                             elapsed, eta_rate, end_rate)
        return f'{label}  {body}'
    return progress_body(received, total, rate, width, elapsed, eta_rate, end_rate)


def progress_body(received, total, rate, width, elapsed, eta_rate, end_rate):
    """The part of the progress line after the file name (ASCII only)."""
    speed = f'{format_size(int(rate))}/s'
    took = format_eta(received, total, rate if eta_rate is None else eta_rate, elapsed)
    if elapsed is not None and end_rate is not None:
        speeds = [f'{speed} avg', f'{format_size(int(end_rate))}/s end']
    else:
        speeds = [speed]
    if not total:
        items = [format_size(received)] + speeds + ([took] if took else [])
        for count in range(len(items), 0, -1):
            line = '  '.join(items[:count])
            if len(line) <= width:
                return line.ljust(width)
        return items[0][:width].ljust(width)
    fraction = min(received / total, 1.0)
    prefix = f'{int(fraction * 100):3}% '
    sizes = f'{format_size(received)} / {format_size(total)}'
    # Placeholder until a speed is known, so the bar keeps its width.
    rest = speeds + [took or 'ETA --:--']
    short = [format_size(received)] + rest

    def with_bar(items):
        suffix = ' ' + '  '.join(items)
        bar_width = width - len(prefix) - len(suffix) - 2
        if bar_width < 10:
            return None
        filled = int(bar_width * fraction)
        bar = '=' * filled
        if 0 < filled < bar_width:
            bar = bar[:-1] + '>'
        return f'{prefix}[{bar.ljust(bar_width)}]{suffix}'.ljust(width)

    line = with_bar([sizes] + rest)
    if line:
        return line
    if elapsed is not None:
        # Finished: drop the full bar and the repeated total before any number.
        for count in range(len(short), 0, -1):
            line = '  '.join([prefix.rstrip()] + short[:count])
            if len(line) <= width:
                return line.ljust(width)
        return line[:width].ljust(width)
    for count in range(len(short), 0, -1):
        line = with_bar(short[:count])
        if line:
            return line
    return f'{prefix}{short[0]}'[:width].ljust(width)


def terminal_width(stream, default=80):
    try:
        columns = os.get_terminal_size(stream.fileno()).columns
    except (AttributeError, ValueError, OSError):
        return default
    return columns if columns > 0 else default


def clean_title(text, limit=200):
    """Remove C0/C1 control characters, which could end or inject an escape sequence."""
    return ''.join(ch for ch in text if not (ord(ch) < 32 or 127 <= ord(ch) < 160))[:limit]


class XtermTitle:
    """Window title via xterm escape sequences (most Linux and macOS terminals).

    The current title is pushed on the xterm title stack before the first change
    and popped afterwards. Terminals without a title stack ignore push/pop and
    keep the last title until the shell sets a new one.
    """

    PUSH = '\x1b[22;0t'
    POP = '\x1b[23;0t'

    def __init__(self, stream):
        self.stream = stream
        self.active = False

    def set(self, text):
        if not self.active:
            self.stream.write(self.PUSH)
            self.active = True
        self.stream.write(f'\x1b]0;{clean_title(text)}\x07')
        self.stream.flush()

    def restore(self):
        if self.active:
            self.stream.write(self.POP)
            self.stream.flush()
            self.active = False

    def keep(self, text):
        """End with text as the title instead of the old one.

        The pushed title is still popped, so the terminal's title stack does
        not grow with every download; text is set again right after it.
        """
        if self.active:
            self.stream.write(f'{self.POP}\x1b]0;{clean_title(text)}\x07')
            self.stream.flush()
            self.active = False


class WindowsConsoleTitle:
    """Window title via the Windows console API (conhost and Windows Terminal)."""

    def __init__(self, kernel32):
        self.kernel32 = kernel32
        self.original = None

    def set(self, text):
        if self.original is None:
            import ctypes
            buffer = ctypes.create_unicode_buffer(4096)
            if not self.kernel32.GetConsoleTitleW(buffer, len(buffer)):
                return  # Without the old title it could not be restored.
            self.original = buffer.value
        self.kernel32.SetConsoleTitleW(clean_title(text))

    def restore(self):
        if self.original is not None:
            self.kernel32.SetConsoleTitleW(self.original)
            self.original = None

    def keep(self, text):
        """End with text as the title instead of the old one (only if the
        title was changed at all)."""
        if self.original is not None:
            self.kernel32.SetConsoleTitleW(clean_title(text))
            self.original = None


def terminal_title(stream):
    """Title handler for the terminal behind stream, or None if unsupported."""
    if os.name == 'nt':
        try:
            import ctypes
            kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
            kernel32.GetConsoleTitleW.argtypes = (ctypes.c_wchar_p, ctypes.c_uint32)
            kernel32.GetConsoleTitleW.restype = ctypes.c_uint32
            kernel32.SetConsoleTitleW.argtypes = (ctypes.c_wchar_p,)
            kernel32.SetConsoleTitleW.restype = ctypes.c_int
        except (ImportError, OSError, AttributeError):
            return None
        return WindowsConsoleTitle(kernel32)
    # The Linux console and dumb terminals have no window title.
    if os.environ.get('TERM', '') in ('', 'dumb', 'linux'):
        return None
    return XtermTitle(stream)


class SpeedMeter:
    """Current speed: bytes per second over roughly the last window seconds.

    The measurement starts at the newest sample that is at least window
    seconds old, so it spans the window once that much time has passed (and
    the time since start before that). Samples closer together than
    resolution seconds are not kept, which bounds memory however often add()
    is called.
    """

    def __init__(self, start, window=2.0, resolution=0.05):
        self.window = window
        self.resolution = resolution
        self.samples = deque([(start, 0)])

    def add(self, now, received):
        """Record the bytes received so far at time now; return the current speed."""
        samples = self.samples
        if now - samples[-1][0] >= self.resolution:
            samples.append((now, received))
        while len(samples) > 1 and samples[1][0] <= now - self.window:
            samples.popleft()
        start_time, start_received = samples[0]
        if now <= start_time:
            return 0.0
        return max(received - start_received, 0) / (now - start_time)


class TransferMeter:
    """Progress receiver for download(): measures the current speed and passes
    every update on to progress (for example a ProgressBar), if given.

    rate is the current speed at the latest update, which after a completed
    download is the speed at the end of the transfer.
    """

    def __init__(self, progress=None, clock=time.monotonic, window=2.0):
        self.progress = progress
        self.clock = clock
        self.speed = SpeedMeter(clock(), window)
        self.rate = 0.0

    def update(self, received, total):
        self.rate = self.speed.add(self.clock(), received)
        if self.progress is not None:
            self.progress.update(received, total)


class ProgressBar:
    """Single progress line on a terminal, redrawn in place with carriage returns.

    The line itself uses no escape sequences, so it also works in the classic
    Windows console. Redraws at most every interval seconds. The speed on the
    line and in the window title is the current speed, measured over the last
    speed_window seconds; the ETA uses the average speed since the start,
    which is steadier. With refresh, a background thread also redraws when no data
    has arrived for refresh seconds, so a stalled download shows the speed
    dropping to 0 instead of a frozen value. With a title handler, the window
    title changes at most every title_interval seconds (plus the first and
    final state) so it stays readable, and is restored at the end.
    """

    def __init__(self, stream, interval=0.1, clock=time.monotonic, title=None, label='',
                 title_interval=1.0, speed_window=2.0, refresh=None):
        self.stream = stream
        self.interval = interval
        self.clock = clock
        self.started = clock()
        self.last_draw = None
        self.state = None
        self.title = title
        self.label = label
        self.name = line_name(label, getattr(stream, 'encoding', None))
        self.title_interval = title_interval
        self.last_title = None
        self.last_title_time = None
        self.speed = SpeedMeter(self.started, speed_window)
        self.refresh = refresh
        # Serializes drawing between the caller and the refresh thread.
        # Reentrant, so finish() cannot deadlock if an interrupt in update()
        # leaves the lock held by the calling thread.
        self.lock = threading.RLock()
        self.stopped = threading.Event()
        self.ticker = None

    def update(self, received, total):
        with self.lock:
            self.state = (received, total)
            now = self.clock()
            if self.last_draw is None or now - self.last_draw >= self.interval:
                self.draw(now)
            if self.refresh is not None and self.ticker is None and not self.stopped.is_set():
                self.ticker = threading.Thread(target=self.tick, name='progress', daemon=True)
                self.ticker.start()

    def tick(self):
        while not self.stopped.wait(self.refresh):
            with self.lock:
                if self.stopped.is_set() or self.state is None:
                    return
                now = self.clock()
                if now - self.last_draw >= self.refresh:
                    try:
                        self.draw(now)
                    except OSError:
                        # Terminal gone; the caller's next write reports it.
                        return

    def finish(self, completed=False, end_rate=None):
        """Draw the final state and end the line, if anything was shown.

        For a completed download the total time replaces the ETA; after a
        failure the last ETA stays, so it does not look like a success.
        end_rate, the speed at the end of a completed transfer, is added to
        the final line and window title, so they match the completion line.
        After a completed download the final window title stays, so the result
        remains visible; otherwise the old title is restored.
        """
        self.stopped.set()
        if self.ticker is not None and self.ticker is not threading.current_thread():
            self.ticker.join(timeout=1.0)
        with self.lock:
            if self.state is not None:
                self.draw(self.clock(), completed, final=True,
                          end_rate=end_rate if completed else None)
                self.stream.write('\n')
                self.stream.flush()
                self.state = None
            if self.title is not None:
                if completed and self.last_title is not None:
                    self.title.keep(self.last_title)
                else:
                    self.title.restore()
                self.last_title = None
                self.last_title_time = None

    def draw(self, now, completed=False, final=False, end_rate=None):
        received, total = self.state
        elapsed = now - self.started
        rate = received / elapsed if elapsed > 0 else 0.0
        current = self.speed.add(now, received)
        # One column less than the terminal so the cursor never wraps.
        width = max(terminal_width(self.stream) - 1, 20)
        # A completed download shows the average speed, like the completion line.
        speed = rate if completed else current
        line = format_progress(received, total, speed, width,
                               elapsed if completed else None, eta_rate=rate, end_rate=end_rate,
                               name=self.name)
        if self.title is not None:
            # Percentage and received/total size while the size is known,
            # otherwise the received size; the same speed as the line once data
            # has arrived (0 B/s during a stall); time since start and ETA
            # while running, total time when finished.
            if total:
                parts = [f'{int(min(received / total, 1.0) * 100)}%',
                         f'{format_size(received)} / {format_size(total)}']
            else:
                parts = [format_size(received)]
            if rate > 0:
                if end_rate is None:
                    parts.append(f'{format_size(int(speed))}/s')
                else:
                    parts += [f'{format_size(int(speed))}/s average',
                              f'{format_size(int(end_rate))}/s at the end']
            if not completed:
                # When completed, 'in m:ss' below already is the elapsed time.
                parts.append(f'elapsed {format_duration(elapsed)}')
            eta = format_eta(received, total, rate, elapsed if completed else None)
            if eta:
                parts.append(eta)
            # File name first, so it stays visible when tabs or the taskbar cut
            # the title; long names are shortened to keep the numbers visible.
            name = self.label if len(self.label) <= 80 else self.label[:77] + '...'
            text = f"{name} - {', '.join(parts)}"
            due = (self.last_title_time is None or final
                   or now - self.last_title_time >= self.title_interval)
            if due and text != self.last_title:
                self.title.set(text)
                self.last_title = text
                self.last_title_time = now
        self.stream.write('\r' + line)
        self.stream.flush()
        self.last_draw = now


class SafeRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = validate_url(newurl)
        if urlsplit(req.full_url).scheme == 'https' and target.scheme != 'https':
            raise ValueError('HTTPS-to-HTTP redirect blocked.')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def download(url, destination, progress=None, on_size=None):
    validate_url(url)
    # Used as given: a leading ~ is a literal character here. The caller
    # expands it only for paths the user typed (-o).
    destination = Path(destination)
    if destination.is_dir():
        raise IsADirectoryError('Destination is a directory.')

    opener = build_opener(SafeRedirectHandler())
    request = Request(url, headers={'User-Agent': 'NetworkLuki-Downloader'})
    temporary = None
    try:
        with opener.open(request, timeout=TIMEOUT) as response:
            if response.status != 200:
                raise ValueError(f'Unexpected HTTP status: {response.status}')
            length = response.headers.get('Content-Length')
            expected = int(length) if length is not None else None
            if expected is not None and expected < 0:
                raise ValueError('Invalid Content-Length.')
            if on_size is not None:
                on_size(expected)
            received = 0
            if progress is not None:
                progress.update(received, expected)
            with tempfile.NamedTemporaryFile(dir=destination.parent, prefix='.download-', delete=False) as output:
                temporary = Path(output.name)
                # read1 returns what has arrived instead of waiting for a full
                # chunk, so slow downloads still update the progress promptly.
                read = getattr(response, 'read1', None) or response.read
                while True:
                    chunk = read(CHUNK_SIZE)
                    if not chunk:
                        break
                    output.write(chunk)
                    received += len(chunk)
                    if progress is not None:
                        progress.update(received, expected)
                if expected is not None and received != expected:
                    raise IOError(f'Incomplete download: {received}/{expected} bytes.')
                output.flush()
                os.fsync(output.fileno())
        if os.name != 'nt':
            try:
                os.chmod(temporary, file_mode(destination))
            except PermissionError:
                # File systems without Unix permissions (e.g. vfat) can refuse
                # chmod; the file then keeps the restrictive temporary mode 0600.
                pass
        # Atomic on the same file system: the old file stays intact until the
        # new one is complete. A symlink at destination is replaced, not followed.
        os.replace(temporary, destination)
        return received
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(prog='download', description='NetworkLuki HTTP/HTTPS Downloader')
    parser.add_argument('target', help='URL or hostname with optional path')
    parser.add_argument('-o', '--output', metavar='FILE',
                        help='save as FILE instead of the file name from the URL')
    parser.add_argument('-V', '--version', action='version', version=f'%(prog)s {__version__}')
    args = parser.parse_args(argv)

    status('NetworkLuki | Downloader', '1;36')
    print('Download files over HTTP or HTTPS. HTTPS is recommended.\n')
    try:
        url = args.target
        if '://' not in url:
            url = f'https://{url}'
        parts = validate_url(url)
        if parts.scheme == 'http':
            if input('Warning: HTTP is unencrypted. Continue? [y/N]: ').strip().lower() != 'y':
                raise ValueError('Download cancelled.')
        filename = args.output if args.output is not None else filename_from_url(url)
        if not filename or '\x00' in filename:
            raise ValueError('Invalid filename.')
        destination = Path(filename)
        if args.output is not None:
            # Only a path given with -o may use ~ for a home directory (useful
            # on Windows, where the shell does not expand it). A name from the
            # URL stays literal, so a URL can never pick another directory.
            try:
                destination = destination.expanduser()
            except RuntimeError:
                raise ValueError(
                    f'Cannot expand ~ in {filename!r}: unknown user or no home directory.'
                ) from None
        replacing = os.path.lexists(destination)
        print(f'Saving as: {filename!r}' + (' (replacing existing file)' if replacing else ''), flush=True)
        progress = None
        if sys.stderr.isatty():
            progress = ProgressBar(sys.stderr, title=terminal_title(sys.stderr),
                                   label=destination.name, refresh=0.5)
        # Measures the speed also without a progress bar, for the completion line.
        meter = TransferMeter(progress)
        started = time.perf_counter()
        completed = False
        try:
            received = download(
                url, destination, meter,
                on_size=lambda total: print(f'Size: {filename!r} {format_total(total)}', flush=True),
            )
            completed = True
        finally:
            if progress is not None:
                progress.finish(completed, end_rate=meter.rate)
        elapsed = time.perf_counter() - started
        summary = format_summary(received, elapsed, meter.rate)
        status(f'Download completed: {filename!r} ({summary})', '1;32')
        return 0
    except (OSError, ValueError, EOFError, HTTPException) as exc:
        status(f'Error: {str(exc)!r}', '1;31', sys.stderr)
        return 1
    except KeyboardInterrupt:
        print('\nDownload cancelled.', file=sys.stderr)
        return 130


if __name__ == '__main__':
    sys.exit(main())
