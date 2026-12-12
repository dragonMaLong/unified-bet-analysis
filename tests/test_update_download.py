"""The update download can be cancelled, survives leftovers and changes source.

Reported on v1.4.1 -> v1.4.2: the title-bar x of the download progress window did
nothing (the window came straight back and the download carried on), and after the
program had been killed in the middle of a download the next update attempt ended in
an error.
"""

import hashlib
import os
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt5 import QtCore, QtWidgets, sip

import tristar_bet.ui.main_window as main_window
from tristar_bet import update_checker, updater
from tristar_bet.ui.main_window import BackgroundNetworkJob, MainWindow

PAYLOAD = b'MZ' + bytes(range(256)) * 4096          # about 1 MB, looks like an installer
PAYLOAD_SHA256 = hashlib.sha256(PAYLOAD).hexdigest()


class _Source(BaseHTTPRequestHandler):
    """/ok serves the file, /slow trickles it, /cut drops the line half-way, /down is broken."""

    protocol_version = 'HTTP/1.1'

    def log_message(self, *_args):
        pass

    def do_GET(self):
        self.server.requests.append(self.path)
        if self.path == '/down':
            self.send_error(503)
            return
        if self.path == '/page':            # a web page instead of the installer
            body = b'<html>please sign in</html>'
            self.send_response(200)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(200)
        self.send_header('Content-Length', str(len(PAYLOAD)))
        self.send_header('Connection', 'close')
        self.end_headers()
        try:
            if self.path == '/cut':
                self.wfile.write(PAYLOAD[: len(PAYLOAD) // 2])
            elif self.path == '/slow':
                for start in range(0, len(PAYLOAD), 16 * 1024):
                    self.wfile.write(PAYLOAD[start:start + 16 * 1024])
                    self.wfile.flush()
                    time.sleep(0.05)
                self.server.slow_completed.set()
            else:
                self.wfile.write(PAYLOAD)
        except OSError:
            self.server.client_gone.set()
        self.close_connection = True


def make_info(server, path='/ok', fallbacks=(), sha256=PAYLOAD_SHA256, version='9.9.9'):
    base = f'http://127.0.0.1:{server.server_address[1]}'
    return update_checker.UpdateInfo(
        current_version='1.4.1', latest_version=version, update_available=True,
        release_url='', download_url=base + path, asset_name='BET-DragonScience.exe',
        release_name='', release_notes='', published_at='', sha256=sha256,
        fallback_download_urls=tuple(base + item for item in fallbacks),
    )


class _ServerCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.updates = Path(self.temp.name) / 'updates'
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), _Source)
        self.server.daemon_threads = True
        self.server.requests = []
        self.server.client_gone = threading.Event()
        self.server.slow_completed = threading.Event()
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        for patcher in (
            patch.object(updater, '_download_dir', return_value=self.updates),
            patch.dict(os.environ, {'NO_PROXY': '*'}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def leftovers(self):
        return sorted(path.name for path in self.updates.glob('*.part'))


class DownloadUpdateTests(_ServerCase):
    def test_plain_download_is_verified_and_leaves_no_partial(self):
        seen = []
        path = updater.download_update(make_info(self.server), progress_callback=lambda *a: seen.append(a))
        self.assertEqual(path.read_bytes(), PAYLOAD)
        self.assertEqual(seen[-1], (len(PAYLOAD), len(PAYLOAD)))
        self.assertEqual(self.leftovers(), [])

    def test_leftover_of_a_killed_download_cannot_block_the_next_one(self):
        # The old program wrote to "<name>.part".  Hold that file open the way a process
        # that is still alive (or a scanner) would: on Windows it then cannot be deleted.
        self.updates.mkdir(parents=True)
        stale = self.updates / 'Micromeritics-BET-v9.9.9.exe.part'
        stale.write_bytes(PAYLOAD[:1000])
        with stale.open('ab'):
            path = updater.download_update(make_info(self.server))
        self.assertEqual(path.read_bytes(), PAYLOAD)
        # Once nothing holds the leftover any more, the next download clears it away.
        (self.updates / path.name).unlink()
        updater.download_update(make_info(self.server))
        self.assertEqual(self.leftovers(), [])

    def test_cancel_stops_the_transfer_and_removes_the_partial_file(self):
        cancel = threading.Event()
        seen = []

        def progress(done, total):
            seen.append(done)
            cancel.set()

        with self.assertRaises(updater.UpdateDownloadCancelled):
            updater.download_update(make_info(self.server, '/slow'), progress_callback=progress,
                                    cancel_event=cancel)
        self.assertLess(seen[-1], len(PAYLOAD))
        self.assertEqual(self.leftovers(), [])
        self.assertFalse(list(self.updates.glob('*.exe')))
        # The connection is really dropped: the server never gets to send the whole file.
        self.assertTrue(self.server.client_gone.wait(5))
        self.assertFalse(self.server.slow_completed.is_set())

    def test_cancelled_before_start_downloads_nothing(self):
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(updater.UpdateDownloadCancelled):
            updater.download_update(make_info(self.server), cancel_event=cancel)
        self.assertEqual(self.server.requests, [])

    def test_second_source_is_used_when_the_first_fails(self):
        for number, broken in enumerate(('/down', '/cut', '/page')):
            with self.subTest(broken=broken):
                self.server.requests.clear()
                info = make_info(self.server, broken, fallbacks=('/ok',), version=f'9.9.{number}')
                path = updater.download_update(info)
                self.assertEqual(path.read_bytes(), PAYLOAD)
                self.assertEqual(self.server.requests, [broken, '/ok'])
                self.assertEqual(self.leftovers(), [])

    def test_dropped_connection_is_reported_as_such(self):
        with self.assertRaises(updater.UpdateDownloadError) as caught:
            updater.download_update(make_info(self.server, '/cut'))
        self.assertNotIsInstance(caught.exception, updater.UpdateDownloadCancelled)
        self.assertIn('连接中断', str(caught.exception))
        self.assertEqual(self.leftovers(), [])

    def test_error_names_every_source_that_failed(self):
        info = make_info(self.server, '/down', fallbacks=('/page',))
        with self.assertRaises(updater.UpdateDownloadError) as caught:
            updater.download_update(info)
        message = str(caught.exception)
        self.assertIn('HTTP 503', message)
        self.assertIn('SHA256', message)
        self.assertEqual(self.server.requests, ['/down', '/page'])
        self.assertEqual(self.leftovers(), [])


class ManifestSourcesTests(unittest.TestCase):
    PAYLOAD = {
        'version': '1.4.2',
        'download_url': 'https://github.example/BET.exe',
        'gitee_download_url': 'https://gitee.example/BET.exe',
        'github_download_url': 'https://github.example/BET.exe',
        'sha256': PAYLOAD_SHA256,
    }

    def test_the_other_mirror_becomes_the_fallback(self):
        gitee = update_checker._info_from_manifest(self.PAYLOAD, '1.4.1', update_checker.DEFAULT_GITEE_MANIFEST_URL)
        github = update_checker._info_from_manifest(self.PAYLOAD, '1.4.1', update_checker.DEFAULT_GITHUB_MANIFEST_URL)
        self.assertEqual(gitee.download_url, 'https://gitee.example/BET.exe')
        self.assertEqual(gitee.fallback_download_urls, ('https://github.example/BET.exe',))
        self.assertEqual(github.download_url, 'https://github.example/BET.exe')
        self.assertEqual(github.fallback_download_urls, ('https://gitee.example/BET.exe',))

    def test_single_source_manifest_has_no_fallback(self):
        info = update_checker._info_from_manifest(
            {'version': '1.4.2', 'download_url': 'https://only.example/BET.exe'}, '1.4.1',
            update_checker.DEFAULT_GITHUB_MANIFEST_URL)
        self.assertEqual(info.fallback_download_urls, ())


class ProgressWindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.settings = QtCore.QSettings(str(Path(self.temp.name) / 'settings.ini'), QtCore.QSettings.IniFormat)
        with patch.object(MainWindow, '_auto_check_for_updates'), patch.object(MainWindow, '_initialize_telemetry'), \
                patch('tristar_bet.ui.main_window.QtCore.QSettings', return_value=self.settings):
            self.window = MainWindow()
        self.window.show()
        self.info = main_window.UpdateInfo(
            current_version='1.4.1', latest_version='1.4.2', update_available=True, release_url='',
            download_url='https://example.invalid/BET.exe', asset_name='BET.exe', release_name='',
            release_notes='', published_at='',
        )
        self.release = threading.Event()
        self.addCleanup(self.release.set)
        self.cancel_events = []
        self.warnings = Mock()
        for patcher in (
            patch.object(main_window, 'download_update', side_effect=self.fake_download),
            patch.object(QtWidgets.QMessageBox, 'warning', self.warnings),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def tearDown(self):
        self.release.set()
        self.pump_until(lambda: not BackgroundNetworkJob.active_jobs())
        self.window.close()
        self.window.deleteLater()
        self.app.sendPostedEvents(None, QtCore.QEvent.DeferredDelete)
        self.temp.cleanup()

    def fake_download(self, _info, progress_callback=None, cancel_event=None):
        """A slow download: keeps reporting progress until it is cancelled or released."""
        self.cancel_events.append(cancel_event)
        done = 0
        while not self.release.is_set():
            if cancel_event is not None and cancel_event.is_set():
                raise updater.UpdateDownloadCancelled('cancelled')
            done = min(done + 1, 90)
            progress_callback(done, 100)
            time.sleep(0.01)
        progress_callback(100, 100)
        return Path(self.temp.name) / 'BET.exe'

    def pump_until(self, predicate, timeout=5.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            self.app.processEvents()
            if predicate():
                return True
            time.sleep(0.005)
        return False

    def pump(self, seconds):
        self.pump_until(lambda: False, seconds)

    @staticmethod
    def is_open(dialog):
        # A window the program has closed for good is also deleted.
        return not sip.isdeleted(dialog) and dialog.isVisible()

    def start_download(self):
        self.window._download_and_install_update(self.info)
        dialog = self.window._update_progress_dialog
        self.assertTrue(self.pump_until(lambda: dialog.isVisible() and dialog.value() > 0))
        return dialog

    def test_title_bar_close_cancels_the_download(self):
        dialog = self.start_download()
        self.assertFalse(self.window.update_button.isEnabled())

        dialog.close()                      # what the title-bar x does

        self.assertFalse(self.is_open(dialog))
        self.assertTrue(self.cancel_events[0].is_set())
        self.assertIsNone(self.window._update_download_job)
        self.assertIsNone(self.window._update_progress_dialog)
        self.assertTrue(self.window.update_button.isEnabled())
        self.assertTrue(self.window.update_available_button.isEnabled())
        self.assertIn('取消', self.window.statusBar().currentMessage())
        # The window must stay closed (it used to come back with the next progress
        # report) and a cancelled download is not an error to tell the user about.
        self.pump(0.3)
        self.assertFalse(self.is_open(dialog))
        self.assertTrue(self.pump_until(lambda: not BackgroundNetworkJob.active_jobs()))
        self.warnings.assert_not_called()

    def test_escape_key_cancels_too(self):
        dialog = self.start_download()
        dialog.reject()                     # what Esc does
        self.assertTrue(self.cancel_events[0].is_set())
        self.assertIsNone(self.window._update_progress_dialog)
        self.pump(0.2)
        self.assertFalse(self.is_open(dialog))

    def test_new_download_can_start_right_after_cancelling(self):
        self.start_download().close()
        second = self.start_download()
        self.assertEqual(len(self.cancel_events), 2)
        self.assertFalse(self.cancel_events[1].is_set())
        # The cancelled one winding down must not disturb the new one.
        self.assertTrue(self.pump_until(lambda: len(BackgroundNetworkJob.active_jobs()) == 1))
        self.pump(0.2)
        self.assertIs(self.window._update_progress_dialog, second)
        self.assertTrue(second.isVisible())
        self.assertIsNotNone(self.window._update_download_job)
        self.warnings.assert_not_called()

    def test_download_that_is_left_alone_still_installs(self):
        with patch.object(main_window, 'launch_update_and_exit') as launch, \
                patch.object(main_window.threading, 'Timer'), \
                patch.object(QtWidgets.QApplication, 'exit'), \
                patch.object(QtWidgets.QApplication, 'topLevelWidgets', return_value=[]):
            self.start_download()
            self.release.set()
            self.assertTrue(self.pump_until(lambda: launch.called, timeout=5))
        launch.assert_called_once_with(Path(self.temp.name) / 'BET.exe')
        self.assertFalse(self.cancel_events[0].is_set())

    def test_close_after_download_finished_stops_the_install(self):
        with patch.object(main_window, 'launch_update_and_exit') as launch:
            dialog = self.start_download()
            self.release.set()
            self.assertTrue(self.pump_until(lambda: self.window._update_download_job is None))
            self.assertEqual(dialog.value(), 100)
            dialog.close()                  # in the short pause before the installer starts
            self.pump(1.2)
        launch.assert_not_called()
        self.assertTrue(self.window.update_button.isEnabled())

    def test_download_error_still_shows_one_message(self):
        with patch.object(main_window, 'download_update', side_effect=updater.UpdateDownloadError('boom')):
            self.window._download_and_install_update(self.info)
            self.assertTrue(self.pump_until(lambda: self.window._update_download_job is None))
        self.warnings.assert_called_once()
        self.assertEqual(self.warnings.call_args.args[2], 'boom')
        self.assertIsNone(self.window._update_progress_dialog)
        self.assertTrue(self.window.update_button.isEnabled())
        self.assertNotIn('取消', self.window.statusBar().currentMessage())


if __name__ == '__main__':
    unittest.main()
