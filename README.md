# download

`download` fetches a single file over HTTP or HTTPS and saves it in the current
directory under the file name from the URL, replacing an existing file with
that name. It runs on Linux and Windows with the same Python script; Windows
uses a small `download.cmd` launcher.

```text
download example.com/path/file.iso
download https://example.com/path/file.iso
```

Standard library only. Requires Python 3.8 or newer (`Path.unlink(missing_ok=)`);
tested with Python 3.13 on Linux.

## Files

| File | Purpose |
| --- | --- |
| `download.py` | The command itself (all platforms) |
| `download.cmd` | Windows launcher: runs `download.py` with `py -3` |
| `test_download.py` | Unit and local end-to-end tests |

## Installation on Linux

Check that the name is free, then install for the current user (no root needed):

```bash
command -v download || echo "download is free"
```

```bash
install -D -m 0755 python/download/download.py ~/.local/bin/download
```

`~/.local/bin` must be on `PATH`. Debian's default `~/.profile` adds it at login
if the directory exists; on Arch add it yourself if `command -v download`
finds nothing after a new login:

```bash
echo 'export PATH="$HOME/.local/bin:$PATH"' >> ~/.bashrc
```

System-wide instead:

```bash
sudo install -m 0755 python/download/download.py /usr/local/bin/download
```

The installed file is a copy; reinstall after updating the repository.

## Installation on Windows

Install Python 3 from python.org with the `py` launcher (default option) and
check it with `py -3 --version`. Copy `download.cmd` and `download.py` into
one folder, for example `%USERPROFILE%\bin`, and keep the two files together:
the launcher runs `download.py` from its own folder.

Add that folder to your user `Path`: Start → *Edit environment variables for
your account* → `Path` → *Edit* → *New*. Open a new terminal, then:

```powershell
download --version
```

For the current PowerShell session only, from the folder holding both files:

```powershell
$env:Path = (Get-Location).Path + ';' + $env:Path
download --version
```

`download.cmd` works from both PowerShell and Command Prompt, is not affected
by the PowerShell execution policy, and does not need WSL.

## Usage

```text
download [-h] [-o FILE] [-V] target
```

| Argument | Meaning |
| --- | --- |
| `target` | Full URL, or hostname with optional path (`example.com/dir/file`) |
| `-o`, `--output FILE` | Save as `FILE` (relative or absolute path; `~` and `~user` expand to a home directory) instead of the name from the URL |
| `-V`, `--version` | Show the version |
| `-h`, `--help` | Show help |

`download` runs without questions: a target without a scheme uses `https://`
(`example.com/file` → `https://example.com/file`), and the file name comes from
the URL. The only prompt left is for an explicit `http://` URL: it warns that the
transfer is unencrypted and continues only on `y`. Plain HTTP is never chosen
automatically.

```text
$ download example.com/files/tool.tar.gz
NetworkLuki | Downloader
Download files over HTTP or HTTPS. HTTPS is recommended.

Saving as: 'tool.tar.gz'
Size: 'tool.tar.gz' 18.0 MiB (18,868,922 bytes)
tool.tar.gz  100%  18.0 MiB  9.5 MiB/s avg  10.2 MiB/s end  in 0:02
Download completed: 'tool.tar.gz' (18.0 MiB (18,868,922 bytes) in 1.9 s, 9.5 MiB/s average, 10.2 MiB/s at the end)
```

The `Size:` line appears as soon as the server's response headers arrive,
before any file content is transferred. It comes from `Content-Length`; without
that header it reads `Size: 'tool.tar.gz' unknown (server sent no Content-Length)`.
Files under 1 KiB are shown in bytes only (`Size: 'robots.txt' 325 bytes`). The
file name is written as on the `Saving as:` line.

The completion line always shows the size (readable and in bytes, as on the
`Size:` line; files under 1 KiB in bytes only), the total time, the average
speed and the speed at the end (the real-time speed over the last 2 seconds of
the transfer, as on the progress line), also when no progress bar is shown
(output redirected). For downloads shorter than 2 seconds the speed at the end
covers the whole transfer. The time and the average run from sending the
request until the file is in place, so they include the connection and TLS
handshake.

### Progress bar

While downloading, a single line is redrawn in place (at most 10 times per
second) with file name, percentage, bar, received/total size, speed and
estimated time left:

```text
tool.tar.gz   45% [=======>          ] 12.3 MiB / 27.0 MiB  3.1 MiB/s  ETA 0:04
```

- It is written to stderr, and only when stderr is a terminal; redirected or
  piped output stays free of progress lines.
- The speed is the current speed, measured over the last 2 seconds, so it
  follows changes in real time. The ETA uses the average speed since the
  start, which is steadier.
- When no data arrives, the line is still redrawn every 0.5 seconds, so a
  stalled download shows the speed dropping to `0 B/s`.
- `ETA --:--` is shown until a speed is known.
- When the download has completed, the last redraw shows the average speed
  and the speed at the end, the same values as the completion line, and
  replaces the ETA with the total time (`9.5 MiB/s avg  10.2 MiB/s end  in 0:02`).
  After an error the last ETA stays, so a failed download never shows a
  completion time or an end speed.
- The file name comes first. It takes at most a quarter of the terminal width
  (30 columns at most) and is shortened in the middle, so the start and the
  extension stay visible (`ubuntu-24.04.1-live-server-amd64.iso` becomes
  `ubuntu-2...md64.iso` in 80 columns). Its length does not change while
  the numbers do. In terminals narrower than 33 columns it is left out.
- It fits the terminal width. When the line does not fit, the repeated total
  is left out first (`312.4 MiB / 700.0 MiB` becomes `312.4 MiB`; the
  percentage still shows the progress), then the ETA, then the speed, before
  the bar. The completed line first drops the full bar and the repeated
  total, so in 80 columns it keeps everything:
  `tool.tar.gz  100%  18.0 MiB  9.5 MiB/s avg  10.2 MiB/s end  in 0:02`;
  narrower, the total time, then the end speed, then the average are left out.
- Without a `Content-Length` from the server the total is unknown, so it shows
  only the received size and speed (no percentage or bar).
- Apart from the file name, the progress line uses only ASCII characters and
  carriage returns, no ANSI escape codes, so it also works in the classic
  Windows console. In the file name, control and format characters (escape
  sequences, bidirectional controls) are removed, characters the terminal's
  encoding cannot show become `?`, and wide characters (for example Chinese
  or Japanese) count as two columns.

### Window title

While the progress bar is shown, the terminal window title shows the file name,
the percentage, the received amount and file size, the current speed (the
same real-time value as the progress line, `0 B/s` during a stall), the time
since the start and the ETA (from the average speed), for example
`tool.tar.gz - 45%, 8.1 MiB / 18.0 MiB, 3.1 MiB/s, elapsed 0:02, ETA 0:04`. The
file name comes first so it stays visible when tabs or the taskbar cut the
title; names longer than 80 characters are shortened with `...`. When the size
is unknown (no `Content-Length`) it shows only the received amount instead of
percentage and size, and no ETA; speed and ETA appear once data has arrived.
After a successful download the title shows the average speed and the speed
at the end, the same values as the completion line, and the elapsed time and
ETA are replaced by the total time
(`tool.tar.gz - 100%, 18.0 MiB / 18.0 MiB, 9.5 MiB/s average, 10.2 MiB/s at the end, in 0:02`),
and this final title **stays** after the command ends instead of the old
title, so the result remains visible. After an error or Ctrl+C the old title is
restored. To stay readable the title changes at most once per second, plus the
first and final state, and only when the text differs.

Many shells set the window title at every prompt, which replaces the final
title as soon as the prompt returns. For example, the default `~/.bashrc` on
Ubuntu sets it in `PS1` for `TERM=xterm*` and `rxvt*`. To keep the final
title visible there, remove the title part (`\e]0;...\a`) from `PS1`.

- **Linux/macOS terminals:** set with the xterm escape sequence `OSC 0`. The
  previous title is saved on the xterm title stack (`CSI 22;0 t`) before the
  first change and taken off it again at the end (`CSI 23;0 t`), so the stack
  does not grow with every download. After an error the old title comes back
  that way; after a successful download the final title is set again right
  after it. Terminals without a title stack ignore the save and keep the
  last title in both cases.
- **Windows:** set with the console API (`SetConsoleTitleW`), which works in
  the classic console and Windows Terminal; the old title is read first and
  restored after an error, while a successful download leaves the final
  title. If the old title cannot be read, the title is left unchanged. Not
  tested on Windows, including whether `cmd.exe` resets the title after the
  command.
- Not used for `TERM=dumb`, `TERM=linux` (the Linux text console has no
  window title), an unset `TERM` outside Windows, or when stderr is not a
  terminal.
- Control characters are removed from the title text, so a file name given
  with `-o` cannot inject escape sequences.
- The old title is restored after errors and Ctrl+C, but not if the process
  is killed.

### File name

The name is the last path segment of the URL you give, percent-decoded
(`my%20file.zip` → `my file.zip`). Query string and fragment are ignored.
Redirect targets and server-supplied names (`Content-Disposition`) are never
used, so the server cannot choose the local file name.

The name is made safe and portable, with the same rules on Linux and Windows:

- `/`, `\`, `< > : " | ? *`, control characters and Unicode
  bidirectional controls are replaced with `_`. The name can never contain a
  path separator, so the file always lands in the current directory.
- Leading and trailing spaces and trailing dots are removed.
- A name starting with `.` gets a `_` prefix (`.bashrc` → `_.bashrc`), so a
  URL can never create or replace a hidden file such as `~/.bashrc`. Use `-o`
  to save under a dot name on purpose.
- Windows device names (`CON`, `PRN`, `AUX`, `NUL`, `COM1`–`COM9`,
  `LPT1`–`LPT9`, `CONIN$`, `CONOUT$`, also with an extension) get a `_` prefix.
- An empty result, `.` or `..` (for example `example.com/` or
  `example.com/dir/`) becomes `index.html`.
- Names longer than 255 bytes (UTF-8) are rejected; use `-o`.
- A leading `~` is kept as a literal character (`example.com/~file.bin` saves
  `~file.bin` in the current directory); it never means a home directory.
  Only a path given with `-o` expands `~` and `~user`; an unknown user there
  is an error.

### Existing files

An existing file with the same name is **replaced without asking**, whether the
name comes from the URL or from `-o`; the output then shows
`Saving as: 'name' (replacing existing file)`. Use `-o` to keep the old file.

- The old file stays untouched until the new one is completely downloaded; a
  failed or interrupted download leaves it as it was.
- If the name is a symbolic link, the link itself is replaced by the downloaded
  file; the file it pointed to is not modified.
- A directory is never replaced: the command fails before downloading.
- On Linux, the new file keeps the old file's permission bits (setuid, setgid
  and sticky bits are dropped). Owner and group become those of the user
  running `download`, and other hard links to the old file keep the old
  content.

Quote URLs that contain shell-special characters such as `?`, `&`, `*` or `;`.
Use single quotes in Bash and PowerShell, double quotes in Command Prompt:

```bash
download 'https://example.com/get?id=1&format=zip'
```

```bat
download "https://example.com/get?id=1&format=zip"
```

`download` fetches exactly one URL. It does not expand wildcards or follow
links on the server; `*` in a URL is sent as a literal character.

## Behavior and safety

- Only `http` and `https`. URLs with credentials (`user:pass@`), whitespace,
  control characters or backslashes are rejected.
- Redirects are followed (up to the Python default of 10), each target is
  validated, and HTTPS-to-HTTP redirects are blocked.
- TLS certificates are verified with the system trust store. Proxy settings
  come from the environment (`https_proxy`, `no_proxy`) and, on Windows, from
  the system proxy configuration.
- Any status other than `200 OK` is an error. A body shorter than
  `Content-Length` is an error.
- The file is written to a temporary `.download-*` file in the destination
  folder, flushed to disk, then atomically renamed to the final name
  (`os.replace`). On any failure the temporary file is removed and no partial
  file is left behind.
- On Linux, a new file gets mode `0666` minus the umask (normally `0644`).
- 30-second timeout per network operation (not a limit on total time).
  No size limit: make sure the destination has enough free space.

### Limitations

- Replacing files was tested on Linux only. On Windows, permissions follow the
  folder's ACLs, and replacing a file that another program has open, or a
  read-only file, can fail; the command then reports an error and the old
  file is kept.
- Output is not colored on Windows.
- On Windows, Ctrl+C can be followed by the Command Prompt question
  *Terminate batch job (Y/N)?*, because the command runs through `download.cmd`.

## Exit codes

| Code | Meaning |
| --- | --- |
| `0` | Download completed |
| `1` | Error, invalid input, or cancelled at the HTTP warning |
| `2` | Invalid command-line arguments |
| `130` | Interrupted with Ctrl+C |

## Tests

```bash
cd python/download
python3 -m unittest -v test_download
```

The tests use a local HTTP server on `127.0.0.1` and need no internet access.

## Versioning

The version is `__version__` in `download.py`, shown by `download --version`.
Format `MAJOR.MEDIUM.MINOR`; see [CHANGELOG.md](CHANGELOG.md).
