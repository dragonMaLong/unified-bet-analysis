import json
import os
import tempfile
import threading
import unittest
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import uuid4

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from bet_telemetry.upload import (
    MAX_UPLOAD_BYTES, decode_body, encode_body, safe_file_name, upload_extension, validate_upload_fields,
)
from telemetry_server import app as server
from tests.test_telemetry_server import _ServerFixture
from tristar_bet import failed_file_upload as upload
from tristar_bet.ui.main_window import MainWindow, QtWidgets


class UploadProtocolTests(unittest.TestCase):
    def test_file_name_keeps_only_the_bare_name(self):
        self.assertEqual(safe_file_name("C:\\data\\客户A\\样品 1.xls"), "样品 1.xls")
        self.assertEqual(safe_file_name("../../etc/passwd"), "passwd")
        self.assertEqual(safe_file_name("..\x00a\nb.smp"), "ab.smp")
        self.assertEqual(len(safe_file_name("x" * 500)), 120)
        self.assertEqual(safe_file_name(None), "")

    def test_extension_is_from_the_fixed_list(self):
        self.assertEqual(upload_extension("a.XLS"), "xls")
        self.assertEqual(upload_extension("a.exe"), "other")
        self.assertEqual(upload_extension("other"), "other")

    def test_fields_reject_unknown_and_malformed_values(self):
        good = {"app_version": "1.4.1", "extension": "qps", "error_code": "parse_error"}
        self.assertEqual(validate_upload_fields(good)["app_id"], "bet")
        for change in ({"extension": "exe"}, {"error_code": "none"}, {"app_version": "x"}, {"install_id": "abc"},
                       {"comment": "free text"}, {"encoding": "gzip"}, {"app_id": "other"}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                validate_upload_fields({**good, **change})

    def test_body_round_trip_and_decompression_limit(self):
        content = b"P/P0 0.1 0.2 0.3\n" * 1000
        body, encoding = encode_body(content)
        self.assertEqual(encoding, "deflate")
        self.assertEqual(decode_body(body, encoding), content)
        random = os.urandom(2000)
        self.assertEqual(encode_body(random), (random, "identity"))
        with self.assertRaises(OverflowError):
            decode_body(zlib.compress(b"\0" * (MAX_UPLOAD_BYTES + 1)), "deflate")
        for bad in (b"not zlib", zlib.compress(content)[:-5], zlib.compress(content) + b"extra"):
            with self.assertRaises(ValueError):
                decode_body(bad, "deflate")
        with self.assertRaises(ValueError):
            decode_body(b"", "identity")


class FailedFileServerTests(_ServerFixture):
    def setUp(self):
        super().setUp()
        self.directory = Path(self.app.config["FAILED_FILES_DIR"])

    def send(self, content=b"report bytes", *, name="样品 1.xls", client=None, **changes):
        body, encoding = encode_body(content)
        fields = {"app_version": "1.4.1", "extension": "xls", "error_code": "parse_error", "encoding": encoding,
                  "install_id": self.install_id, "session_id": self.session_id, "name": name, **changes}
        fields = {key: value for key, value in fields.items() if value is not None}
        return (client or self.client).post("/api/v1/failed-files?" + urlencode(fields), data=body,
                                            content_type="application/octet-stream")

    def test_file_is_stored_once_and_downloadable_only_by_the_administrator(self):
        content = b"\xd0\xcf\x11\xe0" + b"sample data " * 500
        response = self.send(content)
        self.assertEqual((response.status_code, response.get_json()), (200, {"stored": True, "duplicate": False}))
        self.assertEqual(self.send(content, name="copy.xls").get_json(), {"stored": True, "duplicate": True})
        rows = self.query("SELECT upload_id, file_name, size, extension, install_id FROM failed_files")
        self.assertEqual(len(rows), 1)
        upload_id, name, size, extension, install_id = rows[0]
        self.assertEqual((name, size, extension, install_id), ("样品 1.xls", len(content), "xls", self.install_id))
        self.assertEqual([path.name for path in self.directory.iterdir()], [f"{upload_id}.bin"])
        self.assertEqual((self.directory / f"{upload_id}.bin").read_bytes(), content)

        self.assertEqual(self.client.get(f"/admin?download={upload_id}").status_code, 401)
        download = self.client.get(f"/admin?download={upload_id}", headers=self.auth)
        self.assertEqual(download.status_code, 200)
        self.assertEqual(download.data, content)
        self.assertEqual(download.mimetype, "application/octet-stream")
        self.assertTrue(download.headers["Content-Disposition"].startswith("attachment;"))
        self.assertEqual(download.headers["X-Content-Type-Options"], "nosniff")
        for missing in (str(uuid4()), "../telemetry.sqlite3", ""):
            self.assertEqual(self.client.get("/admin", query_string={"download": missing}, headers=self.auth).status_code, 404)

        page = self.client.get("/admin", headers=self.auth)
        self.assertEqual(page.status_code, 200)
        html = page.get_data(as_text=True)
        self.assertIn("用户发送的失败文件 · 共 1 个", html)
        self.assertIn("样品 1.xls", html)
        self.assertIn(f"?download={upload_id}", html)
        summary = self.client.get("/admin/summary", headers=self.auth).get_json()
        self.assertEqual(summary["failed_files"]["rows"][0]["user_id"], self.install_id[:8])

    def test_upload_works_without_identifiers_and_strips_directories_from_the_name(self):
        response = self.send(name="C:\\客户\\<b>x</b>.qps", install_id=None, session_id=None, extension="qps")
        self.assertEqual(response.status_code, 200)
        name, install_id = self.query("SELECT file_name, install_id FROM failed_files")[0]
        self.assertEqual((name, install_id), ("b.qps", None))
        self.assertNotIn("<b>x", self.client.get("/admin", headers=self.auth).get_data(as_text=True))

    def test_invalid_uploads_are_rejected_and_nothing_is_stored(self):
        self.assertEqual(self.send(extension="exe").status_code, 400)
        self.assertEqual(self.send(comment="free text").status_code, 400)
        self.assertEqual(self.send(b"").status_code, 400)
        fields = urlencode({"app_version": "1.4.1", "extension": "xls", "error_code": "parse_error"})
        self.assertEqual(self.client.post("/api/v1/failed-files?" + fields + "&extension=smp", data=b"x",
                                          content_type="application/octet-stream").status_code, 400)
        self.assertEqual(self.client.post("/api/v1/failed-files?" + fields, data=b"x",
                                          content_type="text/plain").status_code, 415)
        self.assertEqual(self.client.post("/api/v1/failed-files?" + fields, data=b"x" * (MAX_UPLOAD_BYTES + 2000),
                                          content_type="application/octet-stream").status_code, 413)
        bomb = zlib.compress(b"\0" * (MAX_UPLOAD_BYTES + 1))
        self.assertEqual(self.client.post("/api/v1/failed-files?" + fields + "&encoding=deflate", data=bomb,
                                          content_type="application/octet-stream").status_code, 413)
        self.assertEqual(self.query("SELECT COUNT(*) FROM failed_files")[0][0], 0)
        self.assertFalse(self.directory.exists() and any(self.directory.iterdir()))

    def test_statistics_endpoint_keeps_its_64k_limit(self):
        response = self.client.post("/api/v1/events", data=b" " * 65537, content_type="application/json")
        self.assertEqual(response.status_code, 413)
        self.assertEqual(self.client.get("/admin", data=b" " * 70000, headers=self.auth).status_code, 413)

    def test_daily_and_total_limits(self):
        with patch.object(server, "FAILED_FILES_DAILY_PER_IP", 2):
            self.assertEqual(self.send(b"a").status_code, 200)
            self.assertEqual(self.send(b"b").status_code, 200)
            self.assertEqual(self.send(b"c").status_code, 429)
            self.assertEqual(self.send(b"a").get_json()["duplicate"], True)
            self.now += server.DAY + 1
            self.assertEqual(self.send(b"c").status_code, 200)
        with patch.object(server, "FAILED_FILES_DAILY_BYTES", 5):
            self.assertEqual(self.send(b"123456").status_code, 429)
        with patch.object(server, "FAILED_FILES_MAX_BYTES", 5):
            response = self.send(b"1234")
            self.assertEqual((response.status_code, response.get_json()), (507, {"error": "storage_full"}))
        self.assertEqual(self.query("SELECT COUNT(*) FROM failed_files")[0][0], 3)
        self.assertEqual(len(list(self.directory.iterdir())), 3)


class _Receiver(BaseHTTPRequestHandler):
    status = 200
    reply = b'{"stored":true,"duplicate":false}'
    requests = []

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        type(self).requests.append((self.path, dict(self.headers), body))
        self.send_response(type(self).status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(type(self).reply)))
        self.end_headers()
        self.wfile.write(type(self).reply)

    def log_message(self, *_args):
        pass


class FailedFileClientTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        _Receiver.status, _Receiver.reply, _Receiver.requests = 200, b'{"stored":true,"duplicate":false}', []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Receiver)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.endpoint = f"http://127.0.0.1:{self.server.server_port}/bet-telemetry/api/v1/failed-files"

    def file(self, name, content):
        path = Path(self.temporary.name) / name
        path.write_bytes(content)
        return str(path)

    def test_endpoint_is_derived_from_the_statistics_address(self):
        self.assertEqual(upload.upload_endpoint("https://dragonscience.top/bet-telemetry/api/v1/events"),
                         "https://dragonscience.top/bet-telemetry/api/v1/failed-files")
        for value in ("", None, "https://example.com/collect", "https://example.com/api/v1/events?x=1"):
            self.assertEqual(upload.upload_endpoint(value), "")

    def test_request_carries_the_file_and_only_the_bare_name(self):
        content = b"relative pressure\n" * 300
        install_id = str(uuid4())
        path = self.file("客户样品 7.qps", content)
        self.assertTrue(upload.send_failed_file(self.endpoint, path, app_version="1.4.1", error_code="parse_error",
                                                install_id=install_id))
        request_path, headers, body = _Receiver.requests[0]
        fields = {key: values[0] for key, values in parse_qs(urlsplit(request_path).query).items()}
        self.assertEqual(fields, {"app_id": "bet", "app_version": "1.4.1", "extension": "qps",
                                  "error_code": "parse_error", "encoding": "deflate", "name": "客户样品 7.qps",
                                  "install_id": install_id})
        self.assertEqual(headers["Content-Type"], "application/octet-stream")
        self.assertEqual(decode_body(body, "deflate"), content)
        self.assertNotIn(self.temporary.name.encode(), request_path.encode() + body)
        validate_upload_fields(fields)

    def test_duplicate_and_failure_reasons(self):
        path = self.file("a.smp", b"data")
        _Receiver.reply = b'{"stored":true,"duplicate":true}'
        self.assertFalse(upload.send_failed_file(self.endpoint, path, app_version="1.4.1", error_code="no_points"))
        for status, reason in ((404, upload.REFUSED), (400, upload.REFUSED), (413, upload.TOO_LARGE),
                               (429, upload.BUSY), (507, upload.BUSY)):
            _Receiver.status = status
            with self.subTest(status=status), self.assertRaises(upload.UploadError) as caught:
                upload.send_failed_file(self.endpoint, path, app_version="1.4.1", error_code="parse_error")
            self.assertEqual(caught.exception.reason, reason)
        _Receiver.status, _Receiver.reply = 200, b"<html>not the service</html>"
        with self.assertRaises(upload.UploadError) as caught:
            upload.send_failed_file(self.endpoint, path, app_version="1.4.1", error_code="parse_error")
        self.assertEqual(caught.exception.reason, upload.NETWORK)

    def test_local_problems_never_reach_the_network(self):
        cases = ((self.file("empty.smp", b""), upload.EMPTY), (str(Path(self.temporary.name) / "gone.smp"), upload.UNREADABLE))
        with patch.object(upload, "MAX_UPLOAD_BYTES", 10):
            cases += ((self.file("big.smp", b"x" * 11), upload.TOO_LARGE),)
            for path, reason in cases:
                with self.subTest(reason=reason), self.assertRaises(upload.UploadError) as caught:
                    upload.send_failed_file(self.endpoint, path, app_version="1.4.1", error_code="parse_error")
                self.assertEqual(caught.exception.reason, reason)
        self.assertEqual(_Receiver.requests, [])

    def test_batch_reports_progress_and_the_files_not_sent(self):
        good, missing = self.file("a.smp", b"data"), str(Path(self.temporary.name) / "gone.smp")
        progress = Mock()
        failed = upload.send_failed_files(self.endpoint, [(good, "parse_error"), (missing, "io_error")],
                                          app_version="1.4.1", progress=progress)
        self.assertEqual(failed, [(missing, upload.UNREADABLE)])
        self.assertEqual([call.args for call in progress.call_args_list], [(0, 2), (1, 2)])
        self.assertEqual(len(_Receiver.requests), 1)


class FailedFileDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.path = str(Path(self.temporary.name) / "sample.qps")
        Path(self.path).write_bytes(b"data")
        self.receiver = QtWidgets.QWidget()  # the dialog needs a real parent widget
        self.addCleanup(self.receiver.deleteLater)
        self.receiver._send_failed_files = Mock()

    def show(self, failed, *, endpoint="https://dragonscience.top/bet-telemetry/api/v1/events", press="send"):
        shown = {}

        def run(box):
            shown["text"] = box.text() + "\n" + box.informativeText()
            buttons = {button.text(): button for button in box.buttons()}
            shown["buttons"] = set(buttons)
            shown["visible"] = {button.text() for button in box.buttons() if not button.isHidden()}
            shown["escape"] = box.escapeButton()
            # Closing with the title-bar × or Esc activates the escape button.
            (buttons["OK"] if press == "send" else box.escapeButton()).click()
            return 0

        with patch("tristar_bet.ui.main_window.configured_endpoint", return_value=endpoint), \
                patch.object(QtWidgets.QMessageBox, "exec_", run), \
                patch.object(QtWidgets.QMessageBox, "warning") as plain:
            MainWindow._show_import_failures(self.receiver, ["sample.qps: 无法解析"], failed)
        return shown, plain

    def test_send_button_states_what_is_sent_and_sends_only_when_pressed(self):
        shown, plain = self.show([(self.path, "parse_error")])
        plain.assert_not_called()
        self.assertIn("同意把未加载的 1 个文件上传到软件开发者的服务器", shown["text"])
        self.assertEqual(shown["visible"], {"OK"})
        self.assertIsNot(shown["escape"], None)
        self.assertNotEqual(shown["escape"].text(), "OK")
        self.receiver._send_failed_files.assert_called_once_with(
            "https://dragonscience.top/bet-telemetry/api/v1/failed-files", [(self.path, "parse_error")])

    def test_closing_the_dialog_sends_nothing(self):
        self.show([(self.path, "parse_error")], press="close")
        self.receiver._send_failed_files.assert_not_called()

    def test_plain_warning_without_a_server_or_a_readable_file(self):
        for failed, endpoint in (([(self.path, "parse_error")], ""),
                                 ([(str(Path(self.temporary.name) / "gone.qps"), "io_error")], "https://x.test/api/v1/events")):
            _shown, plain = self.show(failed, endpoint=endpoint)
            plain.assert_called_once()
            plain.reset_mock()
        self.receiver._send_failed_files.assert_not_called()

    def test_sending_is_silent_whatever_the_outcome(self):
        receiver = SimpleNamespace(_telemetry=None)
        done = threading.Event()
        outcomes = iter(([], [(self.path, upload.NETWORK)], RuntimeError("boom")))

        def fake_send(*_args, **_kwargs):
            try:
                outcome = next(outcomes)
                if isinstance(outcome, Exception):
                    raise outcome
                return outcome
            finally:
                done.set()

        with patch.object(upload, "send_failed_files", side_effect=fake_send) as send, \
                patch.object(QtWidgets.QMessageBox, "information") as information, \
                patch.object(QtWidgets.QMessageBox, "warning") as warning, \
                patch.object(QtWidgets.QMessageBox, "exec_") as shown:
            for _ in range(3):
                done.clear()
                MainWindow._send_failed_files(receiver, "https://x.test/api/v1/failed-files", [(self.path, "parse_error")])
                self.assertTrue(done.wait(10))
                for _ in range(20):
                    self.app.processEvents()
            self.assertEqual(send.call_count, 3)
            self.assertNotIn("progress", send.call_args.kwargs)
            for dialog in (information, warning, shown):
                dialog.assert_not_called()


if __name__ == "__main__":
    unittest.main()
