import contextlib
import io
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.request import Request

import download

SCRIPT = Path(download.__file__).resolve()
PAYLOAD = b'0123456789' * 10_000
PROXY_VARS = ('http_proxy', 'https_proxy', 'all_proxy', 'HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY')


def clean_env():
    env = {key: value for key, value in os.environ.items() if key not in PROXY_VARS}
    env['no_proxy'] = env['NO_PROXY'] = '*'
    return env


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        path = self.path.split('?', 1)[0]
        if path in ('/file.bin', '/~artifact.bin', '/~root'):
            self.send_response(200)
            self.send_header('Content-Length', str(len(PAYLOAD)))
            self.end_headers()
            self.wfile.write(PAYLOAD)
        elif path == '/short.bin':
            self.send_response(200)
            self.send_header('Content-Length', str(len(PAYLOAD)))
            self.end_headers()
            self.wfile.write(PAYLOAD[:100])
            self.close_connection = True
        elif path == '/unknown-length':
            self.send_response(200)
            self.end_headers()
            self.wfile.write(PAYLOAD)
            self.close_connection = True
        elif path == '/trickle.bin':
            # First part, then a pause: a reader waiting for a full chunk
            # would see nothing until the rest arrives.
            self.send_response(200)
            self.send_header('Content-Length', str(len(PAYLOAD)))
            self.end_headers()
            self.wfile.write(PAYLOAD[:10240])
            self.wfile.flush()
            time.sleep(0.3)
            self.wfile.write(PAYLOAD[10240:])
        elif path == '/no-content':
            self.send_response(204)
            self.end_headers()
        else:
            self.send_error(404)


class DownloadTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        cls.base = f'http://127.0.0.1:{cls.server.server_address[1]}'
        thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        env = patch.dict(os.environ, clean_env(), clear=True)
        env.start()
        self.addCleanup(env.stop)

    def leftovers(self):
        return sorted(p.name for p in self.root.iterdir() if p.name.startswith('.download-'))

    def test_downloads_file(self):
        target = self.root / 'out.bin'
        self.assertEqual(download.download(f'{self.base}/file.bin', target), len(PAYLOAD))
        self.assertEqual(target.read_bytes(), PAYLOAD)
        self.assertEqual(self.leftovers(), [])

    def test_overwrites_existing_destination(self):
        target = self.root / 'out.bin'
        target.write_bytes(b'old')
        self.assertEqual(download.download(f'{self.base}/file.bin', target), len(PAYLOAD))
        self.assertEqual(target.read_bytes(), PAYLOAD)
        self.assertEqual(self.leftovers(), [])

    def test_failed_download_keeps_existing_file(self):
        target = self.root / 'out.bin'
        target.write_bytes(b'keep')
        for path in ('/missing', '/short.bin', '/no-content'):
            with self.subTest(path=path):
                with self.assertRaises((OSError, ValueError, download.HTTPException)):
                    download.download(f'{self.base}{path}', target)
                self.assertEqual(target.read_bytes(), b'keep')
                self.assertEqual(self.leftovers(), [])

    def test_directory_destination_rejected(self):
        target = self.root / 'dir'
        target.mkdir()
        with self.assertRaises(IsADirectoryError):
            download.download(f'{self.base}/file.bin', target)
        self.assertTrue(target.is_dir())
        self.assertEqual(self.leftovers(), [])

    @unittest.skipIf(os.name == 'nt', 'POSIX permissions and symlinks')
    def test_symlink_destination_replaced_not_followed(self):
        outside = self.root / 'outside.txt'
        outside.write_bytes(b'secret')
        link = self.root / 'out.bin'
        link.symlink_to(outside)
        download.download(f'{self.base}/file.bin', link)
        self.assertFalse(link.is_symlink())
        self.assertEqual(link.read_bytes(), PAYLOAD)
        self.assertEqual(outside.read_bytes(), b'secret')

    @unittest.skipIf(os.name == 'nt', 'POSIX permissions')
    def test_new_file_mode_follows_umask(self):
        old = os.umask(0o027)
        self.addCleanup(os.umask, old)
        target = self.root / 'new.bin'
        download.download(f'{self.base}/file.bin', target)
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o640)

    @unittest.skipIf(os.name == 'nt', 'POSIX permissions')
    def test_chmod_refused_keeps_private_mode(self):
        target = self.root / 'vfat.bin'
        with patch('download.os.chmod', side_effect=PermissionError(1, 'Operation not permitted')):
            download.download(f'{self.base}/file.bin', target)
        self.assertEqual(target.read_bytes(), PAYLOAD)
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)

    @unittest.skipIf(os.name == 'nt', 'POSIX permissions')
    def test_overwrite_keeps_mode_without_special_bits(self):
        for before, after in ((0o644, 0o644), (0o600, 0o600), (0o4755, 0o755), (0o2775, 0o775)):
            with self.subTest(mode=oct(before)):
                target = self.root / f'mode-{before:o}.bin'
                target.write_bytes(b'old')
                os.chmod(target, before)
                download.download(f'{self.base}/file.bin', target)
                self.assertEqual(stat.S_IMODE(target.stat().st_mode), after)

    def test_http_error_leaves_nothing(self):
        target = self.root / 'out.bin'
        with self.assertRaises(OSError):
            download.download(f'{self.base}/missing', target)
        self.assertFalse(target.exists())
        self.assertEqual(self.leftovers(), [])

    def test_truncated_body_leaves_nothing(self):
        target = self.root / 'out.bin'
        with self.assertRaises((OSError, download.HTTPException)):
            download.download(f'{self.base}/short.bin', target)
        self.assertFalse(target.exists())
        self.assertEqual(self.leftovers(), [])

    def test_non_200_status_rejected(self):
        target = self.root / 'out.bin'
        with self.assertRaisesRegex(ValueError, 'Unexpected HTTP status: 204'):
            download.download(f'{self.base}/no-content', target)
        self.assertFalse(target.exists())
        self.assertEqual(self.leftovers(), [])

    def run_cli(self, *args, stdin='y\n'):
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            input=stdin, capture_output=True, text=True,
            cwd=self.root, env=clean_env(), timeout=30, check=False,
        )

    def test_download_keeps_tilde_literal(self):
        previous = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, previous)
        download.download(f'{self.base}/file.bin', '~no-such-user-x9.bin')
        self.assertEqual((self.root / '~no-such-user-x9.bin').read_bytes(), PAYLOAD)

    def test_cli_keeps_tilde_from_url_literal(self):
        result = self.run_cli(f'{self.base}/~artifact.bin')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Saving as: '~artifact.bin'", result.stdout)
        self.assertEqual((self.root / '~artifact.bin').read_bytes(), PAYLOAD)

    @unittest.skipIf(os.name == 'nt', 'POSIX user database')
    def test_cli_tilde_user_from_url_stays_in_current_directory(self):
        import pwd
        try:
            pwd.getpwnam('root')
        except KeyError:
            self.skipTest('no root user')
        # Expanded, '~root' would be root's home directory instead of a file here.
        result = self.run_cli(f'{self.base}/~root')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.root / '~root').read_bytes(), PAYLOAD)

    @unittest.skipIf(os.name == 'nt', 'HOME decides ~ on POSIX only')
    def test_cli_output_expands_tilde(self):
        home = self.root / 'home'
        home.mkdir()
        result = subprocess.run(
            [sys.executable, str(SCRIPT), f'{self.base}/file.bin', '-o', '~/out.bin'],
            input='y\n', capture_output=True, text=True, cwd=self.root,
            env={**clean_env(), 'HOME': str(home)}, timeout=30, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((home / 'out.bin').read_bytes(), PAYLOAD)
        self.assertFalse((self.root / '~').exists())

    @unittest.skipIf(os.name == 'nt', 'POSIX user database')
    def test_cli_output_with_unknown_user_is_an_error(self):
        import pwd
        try:
            pwd.getpwnam('no-such-user-x9')
            self.skipTest('user exists')
        except KeyError:
            pass
        result = self.run_cli(f'{self.base}/file.bin', '-o', '~no-such-user-x9/out.bin')
        self.assertEqual(result.returncode, 1)
        self.assertIn('Error:', result.stderr)
        self.assertIn('~', result.stderr)
        self.assertNotIn('Traceback', result.stderr)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_cli_names_file_from_url(self):
        result = self.run_cli(f'{self.base}/file.bin')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Saving as: 'file.bin'", result.stdout)
        self.assertNotIn('File:', result.stdout)
        self.assertRegex(
            result.stdout,
            r"Download completed: 'file\.bin' \(97\.7 KiB \(100,000 bytes\) in (\d+\.\d{1,2} s|\d+:\d\d), "
            r"\d+(\.\d)? (B|KiB|MiB|GiB|TiB)/s average, "
            r"\d+(\.\d)? (B|KiB|MiB|GiB|TiB)/s at the end\)",
        )
        self.assertEqual((self.root / 'file.bin').read_bytes(), PAYLOAD)

    def test_cli_name_ignores_query_string(self):
        result = self.run_cli(f'{self.base}/file.bin?token=abc&x=1')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ['file.bin'])

    def test_cli_output_option(self):
        for flag in ('-o', '--output'):
            with self.subTest(flag=flag):
                name = f'custom{flag}.bin'
                result = self.run_cli(flag, name, f'{self.base}/file.bin')
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual((self.root / name).read_bytes(), PAYLOAD)
                self.assertFalse((self.root / 'file.bin').exists())

    def test_cli_overwrites_existing_file(self):
        (self.root / 'file.bin').write_bytes(b'old')
        result = self.run_cli(f'{self.base}/file.bin')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Saving as: 'file.bin' (replacing existing file)", result.stdout)
        self.assertEqual((self.root / 'file.bin').read_bytes(), PAYLOAD)
        self.assertEqual(self.leftovers(), [])

    def test_cli_empty_output_rejected(self):
        result = self.run_cli('-o', '', f'{self.base}/file.bin')
        self.assertEqual(result.returncode, 1)
        self.assertIn('Invalid filename', result.stderr)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_download_reports_progress(self):
        calls = []

        class Recorder:
            def update(self, received, total):
                calls.append((received, total))

        download.download(f'{self.base}/file.bin', self.root / 'out.bin', Recorder())
        self.assertEqual(calls[0], (0, len(PAYLOAD)))
        self.assertEqual(calls[-1], (len(PAYLOAD), len(PAYLOAD)))
        self.assertEqual([r for r, _ in calls], sorted(r for r, _ in calls))

    def test_progress_reported_before_a_full_chunk_arrives(self):
        calls = []

        class Recorder:
            def update(self, received, total):
                calls.append(received)

        target = self.root / 'out.bin'
        download.download(f'{self.base}/trickle.bin', target, Recorder())
        self.assertLessEqual(min(r for r in calls if r > 0), 10240)
        self.assertEqual(calls[-1], len(PAYLOAD))
        self.assertEqual(target.read_bytes(), PAYLOAD)

    def test_size_reported_before_transfer(self):
        events = []

        class Recorder:
            def update(self, received, total):
                events.append(('progress', received))

        download.download(f'{self.base}/file.bin', self.root / 'out.bin', Recorder(),
                          on_size=lambda total: events.append(('size', total)))
        self.assertEqual(events[0], ('size', len(PAYLOAD)))
        self.assertEqual([e for e in events if e[0] == 'size'], [('size', len(PAYLOAD))])
        self.assertEqual(events[1], ('progress', 0))

    def test_unknown_length_reported_as_none(self):
        sizes = []
        target = self.root / 'out.bin'
        received = download.download(f'{self.base}/unknown-length', target, on_size=sizes.append)
        self.assertEqual(sizes, [None])
        self.assertEqual(received, len(PAYLOAD))
        self.assertEqual(target.read_bytes(), PAYLOAD)

    def test_cli_shows_size_before_completion(self):
        result = self.run_cli(f'{self.base}/file.bin')
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.splitlines()
        size = lines.index("Size: 'file.bin' 97.7 KiB (100,000 bytes)")
        # The HTTP warning prompt has no newline when stdin is piped.
        saving = next(i for i, line in enumerate(lines) if 'Saving as:' in line)
        done = next(i for i, line in enumerate(lines) if line.startswith('Download completed:'))
        self.assertLess(saving, size)
        self.assertLess(size, done)

    def test_cli_unknown_size(self):
        result = self.run_cli(f'{self.base}/unknown-length', '-o', 'out.bin')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Size: 'out.bin' unknown (server sent no Content-Length)", result.stdout)

    def test_cli_no_progress_when_not_a_terminal(self):
        result = self.run_cli(f'{self.base}/file.bin')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('\r', result.stdout + result.stderr)
        self.assertNotIn('%', result.stderr)
        self.assertNotIn('\x1b]', result.stdout + result.stderr)

    @unittest.skipUnless(hasattr(os, 'openpty'), 'needs a pseudo-terminal')
    def test_cli_shows_progress_on_terminal(self):
        import fcntl
        import struct
        import termios
        master, slave = os.openpty()
        try:
            # 120 columns, so the final frame fits average speed, end speed and
            # total time however fast the local transfer is.
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack('HHHH', 24, 120, 0, 0))
            process = subprocess.Popen(
                [sys.executable, str(SCRIPT), f'{self.base}/file.bin'],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=slave,
                cwd=self.root, env={**clean_env(), 'TERM': 'xterm-256color'},
            )
        finally:
            os.close(slave)
        process.stdin.write(b'y\n')  # confirm the plain-HTTP warning
        process.stdin.close()
        terminal = b''
        try:
            while True:
                try:
                    data = os.read(master, 65536)
                except OSError:  # EIO once the child has closed the terminal
                    break
                if not data:
                    break
                terminal += data
        finally:
            os.close(master)
        stdout = process.stdout.read()
        process.stdout.close()
        self.assertEqual(process.wait(timeout=30), 0, terminal)
        text = terminal.decode('ascii')
        self.assertIn('\r', text)
        final = text.rsplit('\r', 2)[-2]  # last frame before the final newline
        self.assertIn('100% [', final)
        self.assertTrue(final.startswith('file.bin  100% ['), final)
        self.assertRegex(final, r' \S+ (B|KiB|MiB|GiB|TiB)/s avg  \S+ (B|KiB|MiB|GiB|TiB)/s end')
        self.assertRegex(final, r'  in \d+:\d\d\s*$')
        self.assertNotIn('ETA', final)
        self.assertIn('97.7 KiB / 97.7 KiB', text)
        self.assertIn(b'Download completed', stdout)
        self.assertEqual((self.root / 'file.bin').read_bytes(), PAYLOAD)
        # Window title: pushed once, shows the percentage, popped at the end.
        self.assertEqual(text.count('\x1b[22;0t'), 1)
        self.assertRegex(
            text, r'\x1b\]0;file\.bin - 100%, 97\.7 KiB / 97\.7 KiB, \d+(\.\d)? (B|KiB|MiB|GiB|TiB)/s average, '
                  r'\d+(\.\d)? (B|KiB|MiB|GiB|TiB)/s at the end, in \d+:\d\d\x07')
        self.assertNotIn('elapsed', text.rsplit('\x1b]0;', 1)[-1])  # final title: total time only
        # After success: popped once (stack balanced), then the final title is set
        # again so it stays visible instead of the old title.
        self.assertEqual(text.count('\x1b[23;0t'), 1)
        after_pop = text.split('\x1b[23;0t', 1)[1]
        self.assertRegex(after_pop, r'^\x1b\]0;file\.bin - 100%, [^\x07]* at the end, in \d+:\d\d\x07')
        self.assertEqual(after_pop.count('\x1b]0;'), 1)

    def test_cli_cancel_on_http_warning(self):
        result = self.run_cli(f'{self.base}/file.bin', stdin='n\n')
        self.assertEqual(result.returncode, 1)
        self.assertIn('Download cancelled', result.stderr)
        self.assertEqual(list(self.root.iterdir()), [])


class ValidationTests(unittest.TestCase):
    def test_rejects_invalid_urls(self):
        for url in (
            'ftp://example.com/file',
            'file:///etc/passwd',
            'https://user:pass@example.com/file',
            'https://exa mple.com/file',
            'https://example.com\\file',
            'https://example.com:0/file',
            'https://example.com:99999/file',
            'https:///file',
            'https://example.com/\x00',
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                download.validate_url(url)

    def test_accepts_http_and_https(self):
        for url in ('http://example.com/a', 'https://example.com:8443/a/b.iso?x=1'):
            with self.subTest(url=url):
                download.validate_url(url)

    def test_blocks_https_to_http_redirect(self):
        handler = download.SafeRedirectHandler()
        request = Request('https://example.com/a')
        with self.assertRaisesRegex(ValueError, 'HTTPS-to-HTTP'):
            handler.redirect_request(request, None, 302, 'Found', {}, 'http://example.com/b')

    def test_blocks_redirect_to_other_scheme(self):
        handler = download.SafeRedirectHandler()
        request = Request('http://example.com/a')
        with self.assertRaises(ValueError):
            handler.redirect_request(request, None, 302, 'Found', {}, 'file:///etc/passwd')


class FilenameTests(unittest.TestCase):
    def test_names(self):
        cases = {
            'https://example.com/dir/file.iso': 'file.iso',
            'https://example.com/file.tar.gz?x=1#frag': 'file.tar.gz',
            'https://example.com/my%20file.zip': 'my file.zip',
            'https://example.com/%C3%A5%C3%A4%C3%B6.txt': '\u00e5\u00e4\u00f6.txt',
            'https://example.com': 'index.html',
            'https://example.com/': 'index.html',
            'https://example.com/dir/': 'index.html',
            'https://example.com/%2E%2E': 'index.html',
            'https://example.com/.': 'index.html',
            'https://example.com/%2E%2E%2Fetc%2Fpasswd': '_.._etc_passwd',
            'https://example.com/a%5C..%5Cb': 'a_.._b',
            'https://example.com/C%3A%5Cwin.ini': 'C__win.ini',
            'https://example.com/*': '_',
            'https://example.com/a%3Cb%3E%7C%22%3F': 'a_b____',
            'https://example.com/x%00y%0Az%7F': 'x_y_z_',
            'https://example.com/file.txt%3Astream': 'file.txt_stream',
            'https://example.com/%E2%80%AEgpj.exe': '_gpj.exe',
            'https://example.com/name...': 'name',
            'https://example.com/%20name%20': 'name',
            'https://example.com/.htaccess': '_.htaccess',
            'https://example.com/%2Ebashrc': '_.bashrc',
            'https://example.com/%20.profile': '_.profile',
            'https://example.com/CON': '_CON',
            'https://example.com/nul.txt': '_nul.txt',
            'https://example.com/Com1.tar.gz': '_Com1.tar.gz',
            'https://example.com/LPT9': '_LPT9',
            'https://example.com/COM10': 'COM10',
            'https://example.com/console.log': 'console.log',
            'https://example.com/%FF.bin': '\ufffd.bin',
        }
        for url, expected in cases.items():
            with self.subTest(url=url):
                self.assertEqual(download.filename_from_url(url), expected)

    def test_name_never_contains_separator(self):
        for url in ('https://e.com/%2F', 'https://e.com/a%2Fb', 'https://e.com/%5C%5C'):
            with self.subTest(url=url):
                name = download.filename_from_url(url)
                self.assertNotIn('/', name)
                self.assertNotIn('\\', name)
                self.assertNotIn(name, ('', '.', '..'))

    def test_too_long_name(self):
        self.assertEqual(len(download.filename_from_url('https://e.com/' + 'a' * 255)), 255)
        with self.assertRaisesRegex(ValueError, 'too long'):
            download.filename_from_url('https://e.com/' + 'a' * 256)
        with self.assertRaisesRegex(ValueError, 'too long'):
            download.filename_from_url('https://e.com/' + '%C3%A5' * 128)


class ProgressFormatTests(unittest.TestCase):
    def test_format_size(self):
        cases = {0: '0 B', 1023: '1023 B', 1024: '1.0 KiB', 1536: '1.5 KiB',
                 5 * 2**20: '5.0 MiB', 3 * 2**30: '3.0 GiB', 2**50: '1024.0 TiB'}
        for size, expected in cases.items():
            with self.subTest(size=size):
                self.assertEqual(download.format_size(size), expected)

    def test_format_elapsed(self):
        cases = {0.0: '0.00 s', 0.042: '0.04 s', 2.54: '2.5 s', 59.94: '59.9 s', 61: '1:01', 3661: '1:01:01'}
        for seconds, expected in cases.items():
            with self.subTest(seconds=seconds):
                self.assertEqual(download.format_elapsed(seconds), expected)

    def test_format_total(self):
        cases = {None: 'unknown (server sent no Content-Length)', 0: '0 bytes',
                 325: '325 bytes', 1023: '1,023 bytes', 1024: '1.0 KiB (1,024 bytes)',
                 18_868_922: '18.0 MiB (18,868,922 bytes)'}
        for total, expected in cases.items():
            with self.subTest(total=total):
                self.assertEqual(download.format_total(total), expected)

    def test_format_summary(self):
        self.assertEqual(download.format_summary(18_868_922, 2.0),
                         '18.0 MiB (18,868,922 bytes) in 2.0 s, 9.0 MiB/s')
        self.assertEqual(download.format_summary(0, 0.1), '0 bytes in 0.10 s, 0 B/s')
        self.assertEqual(download.format_summary(512, 0.5), '512 bytes in 0.50 s, 1.0 KiB/s')
        self.assertEqual(download.format_summary(5, 0.0), '5 bytes')
        self.assertEqual(download.format_summary(1024, 0.0), '1.0 KiB (1,024 bytes)')
        self.assertEqual(download.format_summary(1023, 1.0), '1,023 bytes in 1.0 s, 1023 B/s')
        self.assertEqual(download.format_summary(3_145_728, 13.3, 203_571.2),
                         '3.0 MiB (3,145,728 bytes) in 13.3 s, 231.0 KiB/s average, 198.8 KiB/s at the end')
        self.assertEqual(download.format_summary(512, 0.5, 0.0),
                         '512 bytes in 0.50 s, 1.0 KiB/s average, 0 B/s at the end')
        self.assertEqual(download.format_summary(5, 0.0, 100.0), '5 bytes')

    def test_format_duration(self):
        cases = {0: '0:00', 59.9: '0:59', 61: '1:01', 3600: '1:00:00', 36061: '10:01:01'}
        for seconds, expected in cases.items():
            with self.subTest(seconds=seconds):
                self.assertEqual(download.format_duration(seconds), expected)

    def test_line_always_has_exact_width(self):
        for received, total, rate in ((0, 1000, 0.0), (500, 1000, 10.0), (1000, 1000, 10.0),
                                      (2000, 1000, 10.0), (5 * 2**20, None, 2**20), (0, 0, 0.0)):
            for width in (20, 40, 60, 79, 200):
                with self.subTest(received=received, total=total, width=width):
                    line = download.format_progress(received, total, rate, width)
                    self.assertEqual(len(line), width)
                    self.assertTrue(line.isascii())

    def test_known_total(self):
        line = download.format_progress(500, 1000, 100.0, 79)
        self.assertTrue(line.startswith(' 50% ['))
        self.assertIn('] 500 B / 1000 B  100 B/s  ETA 0:05', line)
        self.assertIn('0 B / 1000 B  0 B/s  ETA --:--', download.format_progress(0, 1000, 0.0, 79))
        self.assertEqual(download.format_progress(1000, 1000, 1.0, 79)[:5], '100% ')
        self.assertEqual(download.format_progress(2000, 1000, 1.0, 79)[:5], '100% ')

    def test_narrow_terminal_drops_total_then_eta_then_speed(self):
        def line(width):
            return download.format_progress(500, 1000, 100.0, width)
        self.assertEqual(line(51), ' 50% [====>     ] 500 B / 1000 B  100 B/s  ETA 0:05')
        # The repeated total goes first (the percentage shows the progress).
        self.assertEqual(line(50), ' 50% [========>         ] 500 B  100 B/s  ETA 0:05')
        self.assertEqual(line(40), ' 50% [========>         ] 500 B  100 B/s')
        self.assertEqual(line(31), ' 50% [========>         ] 500 B')
        self.assertEqual(line(20), ' 50% 500 B'.ljust(20))

    def test_finished_line_shows_total_time_instead_of_eta(self):
        line = download.format_progress(1000, 1000, 500.0, 79, elapsed=1.9)
        self.assertIn('] 1000 B / 1000 B  500 B/s  in 0:02', line)
        self.assertNotIn('ETA', line)
        line = download.format_progress(1000, 1000, 500.0, 79, elapsed=125.2)
        self.assertIn('in 2:05', line)
        line = download.format_progress(5 * 2**20, None, 2**20, 79, elapsed=5.0)
        self.assertEqual(line.rstrip(), '5.0 MiB  1.0 MiB/s  in 0:05')
        for width in (20, 40, 60, 79):
            with self.subTest(width=width):
                self.assertEqual(len(download.format_progress(1000, 1000, 1.0, width, elapsed=3)), width)

    def test_format_progress_eta_from_separate_rate(self):
        line = download.format_progress(500, 1000, 50.0, 79, eta_rate=100.0)
        self.assertIn('500 B / 1000 B  50 B/s  ETA 0:05', line)
        self.assertEqual(len(line), 79)
        line = download.format_progress(1000, 1000, 50.0, 79, elapsed=4.0, eta_rate=100.0)
        self.assertIn('50 B/s  in 0:04', line)

    def test_completed_line_shows_average_and_end_speed(self):
        def line(width, total=18_868_922):
            return download.format_progress(18_868_922, total, 9.5 * 2**20, width, elapsed=1.9,
                                            eta_rate=9.5 * 2**20, end_rate=10.2 * 2**20)
        self.assertEqual(line(79), '100% [============] 18.0 MiB / 18.0 MiB  '
                                   '9.5 MiB/s avg  10.2 MiB/s end  in 0:02')
        # Narrower: first the bar and the repeated total go, then the total
        # time, the end speed and the average.
        self.assertEqual(line(70), '100%  18.0 MiB  9.5 MiB/s avg  10.2 MiB/s end  in 0:02'.ljust(70))
        self.assertEqual(line(54), '100%  18.0 MiB  9.5 MiB/s avg  10.2 MiB/s end  in 0:02')
        self.assertEqual(line(53), '100%  18.0 MiB  9.5 MiB/s avg  10.2 MiB/s end'.ljust(53))
        self.assertEqual(line(38), '100%  18.0 MiB  9.5 MiB/s avg'.ljust(38))
        self.assertEqual(line(20), '100%  18.0 MiB'.ljust(20))
        self.assertEqual(line(79, total=None).rstrip(),
                         '18.0 MiB  9.5 MiB/s avg  10.2 MiB/s end  in 0:02')
        self.assertEqual(line(40, total=None), '18.0 MiB  9.5 MiB/s avg  10.2 MiB/s end'.ljust(40))
        for width in (20, 33, 52, 79, 120):
            with self.subTest(width=width):
                self.assertEqual(len(line(width)), width)
                self.assertEqual(len(line(width, total=None)), width)

    def test_file_name_first(self):
        name = 'numpy-2.1.0.tar.gz'
        line = download.format_progress(6_500_000, 18_868_922, 3.1 * 2**20, 79,
                                        eta_rate=3.1 * 2**20, name=name)
        self.assertEqual(line, 'numpy-2.1.0.tar.gz   34% [===>        ] '
                               '6.2 MiB / 18.0 MiB  3.1 MiB/s  ETA 0:03')
        final = download.format_progress(18_868_922, 18_868_922, 9.5 * 2**20, 79, elapsed=1.9,
                                         eta_rate=9.5 * 2**20, end_rate=10.2 * 2**20, name=name)
        # 80 columns: compact, nothing left out.
        self.assertEqual(final.rstrip(), 'numpy-2.1.0.tar.gz  100%  18.0 MiB  9.5 MiB/s avg  '
                                         '10.2 MiB/s end  in 0:02')
        self.assertEqual(len(final), 79)
        wide = download.format_progress(18_868_922, 18_868_922, 9.5 * 2**20, 120, elapsed=1.9,
                                        eta_rate=9.5 * 2**20, end_rate=10.2 * 2**20, name=name)
        self.assertTrue(wide.startswith('numpy-2.1.0.tar.gz  100% [====='), wide)
        self.assertTrue(wide.endswith('] 18.0 MiB / 18.0 MiB  9.5 MiB/s avg  10.2 MiB/s end  in 0:02'))

    def test_long_file_name_shortened_with_stable_width(self):
        name = 'ubuntu-24.04.1-live-server-amd64.iso'
        lines = [download.format_progress(received, 734_003_200, 50.3 * 2**20, 79,
                                          eta_rate=50.3 * 2**20, name=name)
                 for received in (0, 9_999_999, 327_571_456)]
        for line in lines:
            self.assertTrue(line.startswith('ubuntu-2...md64.iso  '), line)
            self.assertEqual(len(line), 79)
        # 80 columns with a name: the total gives way so the ETA stays.
        self.assertEqual(lines[2], 'ubuntu-2...md64.iso   44% [=======>           ] '
                                   '312.4 MiB  50.3 MiB/s  ETA 0:07')
        # A quarter of the width, at most 30 columns, none below 8.
        self.assertTrue(download.format_progress(0, 100, 0.0, 200, name=name)
                        .startswith('ubuntu-24.04.1...ver-amd64.iso  '))
        self.assertTrue(download.format_progress(0, 100, 0.0, 32, name=name).startswith('ubu...so  '))
        self.assertTrue(download.format_progress(0, 100, 0.0, 31, name=name).startswith('  0% ['))

    def test_wide_characters_in_file_name(self):
        name = '\u65e5\u672c\u8a9e\u306e\u30d5\u30a1\u30a4\u30eb\u540d\u304c\u9577\u3044.zip'
        line = download.format_progress(500, 1000, 100.0, 79, name=name)
        self.assertEqual(download.text_columns(line), 79)
        self.assertLessEqual(download.text_columns(line.split('  ', 1)[0]), 19)
        self.assertIn('...', line)
        self.assertTrue(line.split('  ', 1)[0].endswith('.zip'))

    def test_shorten_middle(self):
        self.assertEqual(download.shorten_middle('short.iso', 19), 'short.iso')
        self.assertEqual(download.shorten_middle('abcdefghijklmnop', 9), 'abc...nop')
        self.assertEqual(download.shorten_middle('abcdefghijklmnop', 10), 'abcd...nop')
        cjk = '\u65e5\u672c\u8a9e\u65e5\u672c\u8a9e.bin'   # 12 + 4 columns
        self.assertEqual(download.text_columns(cjk), 16)
        short = download.shorten_middle(cjk, 9)
        self.assertLessEqual(download.text_columns(short), 9)
        self.assertEqual(short, '\u65e5...bin')

    def test_line_name_removes_controls_and_unshowable_characters(self):
        self.assertEqual(download.line_name('a\x1b]0;x\x07\u202eb\x9b.bin'), 'a]0;xb.bin')
        self.assertEqual(download.line_name('r\u00e4ka.zip', 'ascii'), 'r?ka.zip')
        self.assertEqual(download.line_name('r\u00e4ka.zip', 'utf-8'), 'r\u00e4ka.zip')
        self.assertEqual(download.line_name('r\u00e4ka.zip', 'no-such-codec'), 'r\u00e4ka.zip')

    def test_end_speed_only_on_completed_line(self):
        line = download.format_progress(500, 1000, 100.0, 79, end_rate=50.0)
        self.assertNotIn('avg', line)
        self.assertNotIn('end', line)
        self.assertIn('100 B/s  ETA 0:05', line)

    def test_format_eta(self):
        self.assertEqual(download.format_eta(500, 1000, 100.0), 'ETA 0:05')
        self.assertEqual(download.format_eta(1000, 1000, 100.0), 'ETA 0:00')
        self.assertEqual(download.format_eta(2000, 1000, 100.0), 'ETA 0:00')
        self.assertIsNone(download.format_eta(0, 1000, 0.0))
        self.assertIsNone(download.format_eta(500, None, 100.0))
        self.assertEqual(download.format_eta(500, None, 100.0, elapsed=61.6), 'in 1:02')
        self.assertEqual(download.format_eta(1000, 1000, 100.0, elapsed=1.9), 'in 0:02')

    def test_unknown_total_has_no_percentage(self):
        line = download.format_progress(5 * 2**20, None, 2**20, 79)
        self.assertEqual(line.rstrip(), '5.0 MiB  1.0 MiB/s')


class ProgressBarTests(unittest.TestCase):
    def make(self):
        self.now = 100.0
        self.stream = io.StringIO()
        return download.ProgressBar(self.stream, interval=0.1, clock=lambda: self.now)

    def test_throttles_redraws(self):
        bar = self.make()
        for step, received in ((0.0, 0), (0.05, 10), (0.2, 20), (0.25, 30), (0.4, 40)):
            self.now = 100.0 + step
            bar.update(received, 100)
        self.assertEqual(self.stream.getvalue().count('\r'), 3)
        self.assertNotIn('\n', self.stream.getvalue())

    def test_finish_draws_final_state_and_newline(self):
        bar = self.make()
        bar.update(0, 100)
        self.now += 0.01
        bar.update(100, 100)
        bar.finish()
        output = self.stream.getvalue()
        self.assertTrue(output.endswith('\n'))
        self.assertIn('100% [', output.rsplit('\r', 1)[-1])
        bar.finish()
        self.assertEqual(self.stream.getvalue(), output)

    def test_finish_completed_shows_total_time(self):
        bar = self.make()
        bar.update(0, 100)
        self.now += 2.4
        bar.update(100, 100)
        bar.finish(completed=True)
        last = self.stream.getvalue().rsplit('\r', 1)[-1]
        self.assertIn('in 0:02', last)
        self.assertNotIn('ETA', last)
        self.assertTrue(last.endswith('\n'))

    def test_finish_after_failure_keeps_eta(self):
        bar = self.make()
        bar.update(0, 100)
        self.now += 1.0
        bar.update(50, 100)
        bar.finish(completed=False)
        last = self.stream.getvalue().rsplit('\r', 1)[-1]
        self.assertIn(' 50% [', last)
        self.assertIn('ETA 0:01', last)
        self.assertNotIn(' in ', last)

    def test_finish_completed_shows_average_and_end_speed(self):
        bar = self.make()
        bar.update(0, 100)
        self.now += 1.7
        bar.update(100, 100)
        bar.finish(completed=True, end_rate=40.0)
        last = self.stream.getvalue().rsplit('\r', 1)[-1]
        self.assertIn('100 B / 100 B  58 B/s avg  40 B/s end  in 0:02', last)

    def test_finish_after_failure_has_no_end_speed(self):
        bar = self.make()
        bar.update(0, 100)
        self.now += 1.0
        bar.update(50, 100)
        bar.finish(completed=False, end_rate=40.0)
        last = self.stream.getvalue().rsplit('\r', 1)[-1]
        self.assertIn('50 B/s  ETA 0:01', last)
        self.assertNotIn('avg', last)

    def test_line_starts_with_cleaned_file_name(self):
        self.now = 100.0
        self.stream = io.StringIO()
        bar = download.ProgressBar(self.stream, clock=lambda: self.now, label='evil\x1b[2J.bin')
        bar.update(50, 100)
        line = self.stream.getvalue()
        self.assertTrue(line.startswith('\revil[2J.bin   50% ['), repr(line))
        self.assertNotIn('\x1b', line)
        self.assertEqual(len(line), 1 + 79)

    def test_finish_without_update_writes_nothing(self):
        bar = self.make()
        bar.finish()
        self.assertEqual(self.stream.getvalue(), '')

    def test_line_fits_default_width(self):
        bar = self.make()
        bar.update(50, 100)
        self.assertEqual(len(self.stream.getvalue()), 1 + 79)

    def test_line_and_title_show_current_speed_eta_uses_average(self):
        title = FakeTitle()
        self.now = 100.0
        self.stream = io.StringIO()
        bar = download.ProgressBar(self.stream, interval=0.1, clock=lambda: self.now,
                                   title=title, label='f', title_interval=0.0)
        frames = []
        for at, received in ((100.0, 0), (101.0, 1000), (102.0, 1100), (104.0, 1200)):
            self.now = at
            bar.update(received, 2400)
            frames.append(self.stream.getvalue().rsplit('\r', 1)[-1])
        # Within the first 2 s the window starts at the beginning.
        self.assertIn('1000 B/s  ETA 0:01', frames[1])
        self.assertIn('550 B/s  ETA 0:02', frames[2])
        # 2 s window: 100 B in the last 2 s; ETA from the average, 300 B/s.
        self.assertIn(' 50% [', frames[3])
        self.assertIn('50 B/s  ETA 0:04', frames[3])
        self.assertEqual(title.calls[-1], ('set', 'f - 50%, 1.2 KiB / 2.3 KiB, 50 B/s, elapsed 0:04, ETA 0:04'))
        bar.finish(completed=True)
        last = self.stream.getvalue().rsplit('\r', 1)[-1]
        self.assertIn('300 B/s  in 0:04', last)  # average, as in the completion line
        self.assertEqual(title.calls[-2], ('set', 'f - 50%, 1.2 KiB / 2.3 KiB, 300 B/s, in 0:04'))
        self.assertEqual(title.calls[-1], ('keep', 'f - 50%, 1.2 KiB / 2.3 KiB, 300 B/s, in 0:04'))

    def test_current_speed_window_is_bounded(self):
        bar = self.make()
        for step in range(200):
            self.now = 100.0 + step * 0.1
            bar.update(step * 10, None)
        self.assertLessEqual(len(bar.speed.samples), 23)
        samples = bar.speed.samples
        self.assertGreaterEqual(samples[-1][0] - samples[0][0], 2.0)
        self.assertIn('100 B/s', self.stream.getvalue().rsplit('\r', 1)[-1])

    def test_no_background_redraw_without_refresh(self):
        bar = self.make()
        bar.update(10, 100)
        self.assertIsNone(bar.ticker)
        bar.finish()

    def test_stalled_download_speed_drops_to_zero(self):
        stream = io.StringIO()
        title = FakeTitle()
        bar = download.ProgressBar(stream, refresh=0.05, speed_window=0.2,
                                   title=title, label='f', title_interval=0.05)
        bar.update(1000, None)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            time.sleep(0.05)
            with bar.lock:
                last = stream.getvalue().rsplit('\r', 1)[-1]
            if '1000 B  0 B/s' in last:
                break
        self.assertIn('1000 B  0 B/s', last)
        self.assertIn(('set', '0 B/s'), [(c[0], c[1].split(', ')[1]) for c in title.calls if c[0] == 'set'])
        bar.finish()
        self.assertFalse(bar.ticker.is_alive())
        output = stream.getvalue()
        self.assertTrue(output.endswith('\n'))
        time.sleep(0.15)
        self.assertEqual(stream.getvalue(), output)  # nothing drawn after finish


class SpeedMeterTests(unittest.TestCase):
    def test_window_and_start(self):
        meter = download.SpeedMeter(10.0, window=2.0)
        self.assertEqual(meter.add(10.0, 0), 0.0)
        self.assertEqual(meter.add(11.0, 1000), 1000.0)   # since start
        self.assertEqual(meter.add(12.0, 1100), 550.0)
        self.assertEqual(meter.add(14.0, 1200), 50.0)     # last 2 s only
        self.assertEqual(meter.add(17.0, 1200), 0.0)      # stalled

    def test_samples_bounded_however_often_called(self):
        meter = download.SpeedMeter(0.0, window=2.0, resolution=0.05)
        for step in range(100_000):
            rate = meter.add(step * 0.0001, step * 10)
        self.assertLessEqual(len(meter.samples), 42)
        self.assertAlmostEqual(rate, 100_000.0, delta=1.0)


class TransferMeterTests(unittest.TestCase):
    def test_measures_and_forwards(self):
        now = [0.0]
        calls = []

        class Recorder:
            def update(self, received, total):
                calls.append((received, total))

        meter = download.TransferMeter(Recorder(), clock=lambda: now[0])
        for at, received in ((0.5, 0), (1.0, 4000), (2.0, 5000), (4.0, 6000)):
            now[0] = at
            meter.update(received, 6000)
        self.assertEqual(calls, [(0, 6000), (4000, 6000), (5000, 6000), (6000, 6000)])
        # 1000 B in the last 2 s; the average since start would be 1500 B/s.
        self.assertEqual(meter.rate, 500.0)

    def test_without_progress(self):
        now = [0.0]
        meter = download.TransferMeter(clock=lambda: now[0])
        now[0] = 1.0
        meter.update(2048, None)
        self.assertEqual(meter.rate, 2048.0)

    def test_completion_line_shows_end_speed(self):
        def fake_download(url, filename, progress, on_size=None):
            progress.rate = 500.0  # as measured at the last update
            return 6000

        with tempfile.TemporaryDirectory() as temp, \
                patch.object(download, 'download', side_effect=fake_download) as fetch, \
                patch.object(download, 'status') as status, \
                patch.object(download.time, 'perf_counter', side_effect=[0.0, 4.0]), \
                contextlib.redirect_stdout(io.StringIO()):
            code = download.main(['example.com/f.bin', '-o', str(Path(temp) / 'f.bin')])
        self.assertEqual(code, 0)
        self.assertIsInstance(fetch.call_args.args[2], download.TransferMeter)
        self.assertTrue(status.call_args.args[0].endswith(
            '(5.9 KiB (6,000 bytes) in 4.0 s, 1.5 KiB/s average, 500 B/s at the end)'), status.call_args.args[0])


class FakeTitle:
    def __init__(self):
        self.calls = []

    def set(self, text):
        self.calls.append(('set', text))

    def restore(self):
        self.calls.append(('restore',))

    def keep(self, text):
        self.calls.append(('keep', text))


class FakeKernel32:
    def __init__(self, original='Windows PowerShell'):
        self.original = original
        self.titles = []
        self.reads = 0

    def GetConsoleTitleW(self, buffer, size):
        self.reads += 1
        buffer.value = self.original
        return len(self.original)

    def SetConsoleTitleW(self, text):
        self.titles.append(text)
        return 1


class WindowTitleTests(unittest.TestCase):
    def test_clean_title_removes_control_characters(self):
        self.assertEqual(download.clean_title('a\x07b\x1b]0;c\x9c\x9dd\ne'), 'ab]0;cde')
        self.assertEqual(download.clean_title('45% - download \u00e5.zip'), '45% - download \u00e5.zip')
        self.assertEqual(len(download.clean_title('x' * 500)), 200)

    def test_xterm_title_push_set_pop(self):
        stream = io.StringIO()
        title = download.XtermTitle(stream)
        title.restore()
        self.assertEqual(stream.getvalue(), '')
        title.set('10% - download f')
        title.set('20% - download f\x07\x1b]0;evil')
        title.restore()
        title.restore()
        self.assertEqual(
            stream.getvalue(),
            '\x1b[22;0t\x1b]0;10% - download f\x07\x1b]0;20% - download f]0;evil\x07\x1b[23;0t',
        )

    def test_xterm_title_keep_pops_and_sets_final_title(self):
        stream = io.StringIO()
        title = download.XtermTitle(stream)
        title.keep('unused')
        self.assertEqual(stream.getvalue(), '')  # nothing was changed, nothing to keep
        title.set('10% - f')
        title.keep('100% - f\x07\x1b]0;evil')
        title.restore()
        title.keep('again')
        self.assertEqual(
            stream.getvalue(),
            '\x1b[22;0t\x1b]0;10% - f\x07\x1b[23;0t\x1b]0;100% - f]0;evil\x07',
        )

    def test_windows_title_keep_does_not_restore(self):
        kernel32 = FakeKernel32()
        title = download.WindowsConsoleTitle(kernel32)
        title.set('10% - f')
        title.keep('100% - f\x07')
        title.restore()
        self.assertEqual(kernel32.titles, ['10% - f', '100% - f'])

    def test_windows_title_keep_untouched_when_unreadable(self):
        kernel32 = FakeKernel32()
        kernel32.GetConsoleTitleW = lambda buffer, size: 0
        title = download.WindowsConsoleTitle(kernel32)
        title.set('10% - f')
        title.keep('100% - f')
        self.assertEqual(kernel32.titles, [])

    def test_windows_title_saved_and_restored(self):
        kernel32 = FakeKernel32()
        title = download.WindowsConsoleTitle(kernel32)
        title.set('10% - download f')
        title.set('20% - download f')
        title.restore()
        title.restore()
        self.assertEqual(kernel32.reads, 1)
        self.assertEqual(kernel32.titles, ['10% - download f', '20% - download f', 'Windows PowerShell'])

    def test_windows_title_untouched_when_unreadable(self):
        kernel32 = FakeKernel32()
        kernel32.GetConsoleTitleW = lambda buffer, size: 0
        title = download.WindowsConsoleTitle(kernel32)
        title.set('10% - download f')
        title.restore()
        self.assertEqual(kernel32.titles, [])

    @unittest.skipIf(os.name == 'nt', 'POSIX terminal selection')
    def test_terminal_selection(self):
        stream = io.StringIO()
        for term, expected in (('', None), ('dumb', None), ('linux', None),
                               ('xterm-256color', download.XtermTitle), ('screen', download.XtermTitle)):
            with self.subTest(term=term), patch.dict(os.environ, {'TERM': term}):
                result = download.terminal_title(stream)
                if expected is None:
                    self.assertIsNone(result)
                else:
                    self.assertIsInstance(result, expected)
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(download.terminal_title(stream))

    def test_progress_bar_title_shows_speed_throttled_and_kept(self):
        now = [0.0]
        title = FakeTitle()
        bar = download.ProgressBar(io.StringIO(), interval=0.1, clock=lambda: now[0],
                                   title=title, label='file.iso', title_interval=1.0)
        for at, received in ((0.5, 0), (1.0, 50), (1.6, 60), (1.7, 100)):
            now[0] = at
            bar.update(received, 100)
        bar.finish(completed=True)
        self.assertEqual(title.calls, [
            ('set', 'file.iso - 0%, 0 B / 100 B, elapsed 0:00'),                      # first; no speed yet
            ('set', 'file.iso - 60%, 60 B / 100 B, 37 B/s, elapsed 0:01, ETA 0:01'),   # 1.1 s after the first
            ('set', 'file.iso - 100%, 100 B / 100 B, 58 B/s, in 0:02'),   # final, total time
            ('keep', 'file.iso - 100%, 100 B / 100 B, 58 B/s, in 0:02'),  # stays after success
        ])

    def test_progress_bar_title_shows_end_speed_when_completed(self):
        now = [0.0]
        title = FakeTitle()
        bar = download.ProgressBar(io.StringIO(), interval=0.1, clock=lambda: now[0],
                                   title=title, label='file.iso', title_interval=1.0)
        for at, received in ((0.5, 0), (1.0, 50), (1.6, 60), (1.7, 100)):
            now[0] = at
            bar.update(received, 100)
        bar.finish(completed=True, end_rate=40.0)
        self.assertEqual(title.calls[-2:], [
            ('set', 'file.iso - 100%, 100 B / 100 B, 58 B/s average, 40 B/s at the end, in 0:02'),
            ('keep', 'file.iso - 100%, 100 B / 100 B, 58 B/s average, 40 B/s at the end, in 0:02'),
        ])

    def test_progress_bar_title_end_speed_only_when_completed(self):
        now = [0.0]
        title = FakeTitle()
        bar = download.ProgressBar(io.StringIO(), interval=0.1, clock=lambda: now[0],
                                   title=title, label='f', title_interval=0.0)
        now[0] = 2.0
        bar.update(50, 100)
        now[0] = 3.0
        bar.finish(completed=False, end_rate=40.0)
        sets = [c[1] for c in title.calls if c[0] == 'set']
        self.assertEqual(sets[-1], 'f - 50%, 50 B / 100 B, 16 B/s, elapsed 0:03, ETA 0:03')
        self.assertEqual(title.calls[-1], ('restore',))  # old title back after a failure

    def test_progress_bar_title_end_speed_without_total(self):
        now = [0.0]
        title = FakeTitle()
        bar = download.ProgressBar(io.StringIO(), interval=0.1, clock=lambda: now[0],
                                   title=title, label='f')
        now[0] = 2.0
        bar.update(6 * 2**20, None)
        bar.finish(completed=True, end_rate=2.5 * 2**20)
        self.assertEqual(title.calls[-2:], [
            ('set', 'f - 6.0 MiB, 3.0 MiB/s average, 2.5 MiB/s at the end, in 0:02'),
            ('keep', 'f - 6.0 MiB, 3.0 MiB/s average, 2.5 MiB/s at the end, in 0:02'),
        ])

    def test_progress_bar_title_restored_when_completed_without_progress(self):
        title = FakeTitle()
        bar = download.ProgressBar(io.StringIO(), clock=lambda: 0.0, title=title, label='f')
        bar.finish(completed=True, end_rate=1.0)
        self.assertEqual(title.calls, [('restore',)])

    def test_progress_bar_title_not_rewritten_when_unchanged(self):
        now = [0.0]
        title = FakeTitle()
        bar = download.ProgressBar(io.StringIO(), interval=0.1, clock=lambda: now[0],
                                   title=title, label='f', title_interval=1.0)
        now[0] = 1.0
        bar.update(100, 100)
        now[0] = 4.0
        bar.update(100, 200)  # new text, due after 3 s; the final redraw repeats it
        bar.finish(completed=False)
        self.assertEqual([c for c in title.calls if c[0] == 'set'], [
            ('set', 'f - 100%, 100 B / 100 B, 100 B/s, elapsed 0:01, ETA 0:00'),
            # Nothing arrived in the last 3 s: current speed 0, ETA from the average.
            ('set', 'f - 50%, 100 B / 200 B, 0 B/s, elapsed 0:04, ETA 0:04'),
        ])

    def test_progress_bar_title_after_failure_keeps_eta(self):
        now = [0.0]
        title = FakeTitle()
        bar = download.ProgressBar(io.StringIO(), interval=0.1, clock=lambda: now[0],
                                   title=title, label='f', title_interval=0.0)
        now[0] = 2.0
        bar.update(50, 100)
        now[0] = 3.0
        bar.finish(completed=False)
        sets = [c[1] for c in title.calls if c[0] == 'set']
        self.assertEqual(sets[-1], 'f - 50%, 50 B / 100 B, 16 B/s, elapsed 0:03, ETA 0:03')
        self.assertNotIn(' in ', sets[-1])
        self.assertEqual(title.calls[-1], ('restore',))

    def test_progress_bar_title_shortens_long_file_name(self):
        now = [0.0]
        title = FakeTitle()
        bar = download.ProgressBar(io.StringIO(), interval=0.1, clock=lambda: now[0],
                                   title=title, label='n' * 200 + '.iso')
        bar.update(0, 100)
        self.assertEqual(title.calls, [('set', 'n' * 77 + '... - 0%, 0 B / 100 B, elapsed 0:00')])
        title.calls.clear()
        bar = download.ProgressBar(io.StringIO(), clock=lambda: now[0], title=title, label='x' * 80)
        bar.update(0, 100)
        self.assertEqual(title.calls, [('set', 'x' * 80 + ' - 0%, 0 B / 100 B, elapsed 0:00')])

    def test_progress_bar_title_without_total_shows_size(self):
        now = [0.0]
        title = FakeTitle()
        bar = download.ProgressBar(io.StringIO(), interval=0.1, clock=lambda: now[0],
                                   title=title, label='f')
        now[0] += 1
        bar.update(3 * 2**20, None)
        bar.finish(completed=False)
        self.assertEqual(title.calls, [('set', 'f - 3.0 MiB, 3.0 MiB/s, elapsed 0:01'), ('restore',)])


class CommandLineTests(unittest.TestCase):
    def run_main(self, *args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                code = download.main(list(args))
            except SystemExit as exc:
                code = exc.code
        return code, stdout.getvalue(), stderr.getvalue()

    def test_version(self):
        for flag in ('-V', '--version'):
            with self.subTest(flag=flag):
                code, out, _ = self.run_main(flag)
                self.assertEqual(code, 0)
                self.assertEqual(out.strip(), f'download {download.__version__}')

    def test_help_uses_command_name(self):
        code, out, _ = self.run_main('--help')
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith('usage: download '))

    def test_hostname_uses_https_without_prompt(self):
        cases = {
            'example.com/dir/file.bin': ('https://example.com/dir/file.bin', 'file.bin'),
            'example.com:8443/a.iso': ('https://example.com:8443/a.iso', 'a.iso'),
            'example.com': ('https://example.com', 'index.html'),
        }
        for target, expected in cases.items():
            with self.subTest(target=target), \
                    patch('download.status'), \
                    patch('builtins.input', side_effect=AssertionError('unexpected prompt')), \
                    patch('download.download', return_value=3) as fetch:
                code, _, _ = self.run_main(target)
                self.assertEqual(code, 0)
                fetch.assert_called_once()
                self.assertEqual(fetch.call_args.args[:2], (expected[0], Path(expected[1])))

    def test_unsupported_scheme_rejected_without_prompt(self):
        with patch('download.status') as status, \
                patch('builtins.input', side_effect=AssertionError('unexpected prompt')), \
                patch('download.download') as fetch:
            code, _, _ = self.run_main('ftp://example.com/file')
        self.assertEqual(code, 1)
        self.assertIn('Only valid HTTP and HTTPS', status.call_args.args[0])
        fetch.assert_not_called()


if __name__ == '__main__':
    unittest.main()
