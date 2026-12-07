# Changelog

All notable changes to `download` are documented in this file.

The version scheme is `MAJOR.MEDIUM.MINOR`:

- **MAJOR** — large / breaking changes
- **MEDIUM** — medium-sized feature changes
- **MINOR** — small changes and fixes

## [2.1.0] - 2026-12-06

### Added

- File name first on the progress line, shortened in the middle to at most a
  quarter of the terminal width (30 columns at most; left out in terminals
  narrower than 33 columns). Control and format characters are removed, characters the
  terminal encoding cannot show become `?`, and wide characters count as two
  columns.

### Changed

- When the progress line does not fit, the repeated total is left out first
  (`312.4 MiB / 700.0 MiB` becomes `312.4 MiB`), before the ETA and the speed.
- The completed progress line drops the full bar and the repeated total
  before any number when it does not fit, so in 80 columns it keeps file
  name, average speed, speed at the end and total time:
  `tool.tar.gz  100%  18.0 MiB  9.5 MiB/s avg  10.2 MiB/s end  in 0:02`.
- The `Size:` line shows the file name, as on the `Saving as:` line:
  `Size: 'tool.tar.gz' 18.0 MiB (18,868,922 bytes)`.
- The `Download completed` line shows the size readable and in bytes, as on
  the `Size:` line: `(18.0 MiB (18,868,922 bytes) in 1.9 s, ...)`; files
  under 1 KiB in bytes only.

- After a successful download the final window title (average speed, speed
  at the end, total time) stays instead of the old title being restored, so
  the result remains visible. After an error or Ctrl+C the old title is
  restored as before. On xterm-compatible terminals the saved title is still
  taken off the title stack, so the stack does not grow. A shell prompt that
  sets the title (for example the default `PS1` on Ubuntu) replaces it as
  soon as the prompt returns.

### Fixed

- **Security:** a file name from the URL starting with `~` was expanded as a
  home directory. `~name` for an unknown user crashed with a traceback;
  `~user` for an existing user pointed at that user's home directory, so the
  download was refused when it is a directory, and written outside the
  current directory when it does not exist but its parent is writable (for
  example `/nonexistent` for `~nobody` on Debian/Ubuntu when run as root).
  Names from the URL are now always literal;
  `~` is expanded only in a path given with `-o`, where an unknown user is
  reported as an error instead of a traceback.

## [2.0.0] - 2026-12-06

### Changed

- **Breaking:** the `File:` prompt is removed. The file is saved in the
  current directory under the name from the last path segment of the given
  URL (percent-decoded; query string and fragment ignored; `index.html` when
  the path has no file name). Input that scripts piped for the prompt is no
  longer read.
- **Breaking:** the protocol prompt is removed. A target without a scheme
  always uses `https://`; `http` must be given explicitly as `http://` and
  still requires confirming the unencrypted-transfer warning.
- **Breaking:** an existing file is now replaced instead of refused. The
  download goes to a temporary file that is atomically renamed over the old
  one (`os.replace`), so a failed download keeps the old file. A symlink at
  the destination is replaced, not followed; a directory is refused.
- Hard links are no longer required (they failed on FAT32/exFAT and some
  network shares). Not tested on those file systems.
- On Linux, a new file gets `0666` minus the umask instead of `0600`; a
  replaced file keeps its permission bits without setuid/setgid/sticky.

### Added

- `-o` / `--output FILE` to choose the destination name or path.
- `Saving as:` line before the transfer starts.
- File name sanitizing on all platforms: path separators, characters invalid
  on Windows, control and bidirectional characters become `_`; trailing dots
  and spaces removed; Windows device names prefixed with `_`; names over
  255 bytes rejected. A leading `.` gets a `_` prefix so a URL cannot create
  or replace a hidden file such as `.bashrc`.
- `(replacing existing file)` note on the `Saving as:` line.
- Progress bar on stderr while downloading (only when stderr is a terminal):
  percentage, bar, size, current speed (over the last 2 seconds, redrawn
  every 0.5 seconds also while no data arrives, so a stall shows `0 B/s`;
  data is counted as it arrives, not per 64 KiB block)
  and ETA from the average speed (`--:--` until a speed is known; once
  completed, the average speed, the speed at the end and the total time, as on
  the completion line: `9.5 MiB/s avg  10.2 MiB/s end  in 0:02`), fitted to the
  terminal width; size and speed only when the server sends no
  `Content-Length`. The line uses ASCII and carriage returns only, no ANSI
  escape codes.
- Window title shows file name, percentage, received amount and file size,
  current speed (same real-time value as the progress line; once completed,
  the average and the speed at the end, as on the completion line), time
  since start and ETA while downloading
  (`file.iso - 45%, 8.1 MiB / 18.0 MiB, 3.1 MiB/s, elapsed 0:02, ETA 0:04`; file name
  first so truncated tabs still show it, shortened beyond 80 characters; total
  time `in 0:02` once completed; received amount when the size is unknown),
  updated at most once per second plus the final state:
  xterm `OSC 0` with title stack push/pop on Linux/macOS
  terminals, `SetConsoleTitleW` on Windows; the old title is restored at the
  end. Off for `TERM=dumb`, `TERM=linux`, unset `TERM` and non-terminals.
- Total time, average speed and the real-time speed at the end (last
  2 seconds of the transfer) on the `Download completed` line, also without a
  terminal, for example
  `(18,868,922 bytes in 1.9 s, 9.5 MiB/s average, 10.2 MiB/s at the end)`.
- `Size:` line with the file size from `Content-Length` as soon as the
  response headers arrive, before the transfer starts (`unknown` without the
  header).

## [1.0.0] - 2026-12-06

### Added

- `download` command for Linux (installed copy of `download.py`) and Windows
  (`download.cmd` launcher using `py -3`).
- Download of one file over HTTP or HTTPS, from a full URL or a hostname with
  optional path; interactive protocol choice (default `https`), HTTP warning,
  and destination file name prompt.
- URL validation (scheme allowlist, no credentials, control characters,
  whitespace or backslashes), validated redirects, HTTPS-to-HTTP redirect block.
- No-overwrite publish via temporary file and hard link; temporary file is
  removed on failure; `Content-Length` mismatch is an error.
- `-V` / `--version`; help shows the program name `download`.
- `test_download.py` with validation, local end-to-end, and CLI tests.
