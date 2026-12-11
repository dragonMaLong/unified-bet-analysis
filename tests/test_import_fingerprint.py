from __future__ import annotations

import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from openpyxl import Workbook

from bet_telemetry.fingerprint import (
    FINGERPRINT_MAX_JSON_BYTES,
    find_markers,
    fingerprint_json_bytes,
    fit_fingerprint,
    is_clean_text,
    sanitize_text,
    validate_fingerprint,
)
from bet_telemetry.schema import MAX_BODY_BYTES, validate_event
from tristar_bet import load_file
from tristar_bet.import_fingerprint import import_failure_fingerprint
from tristar_bet.telemetry import TelemetryClient, _batch_entries

PRIVATE = ("SECRET", "Zhang", "张三", "20260718", "260718", "保密客户")


def _event(data: dict) -> dict:
    return {"event_id": str(uuid4()), "occurred_at": "2026-12-11T08:00:00Z", "name": "import_file", "data": data}


def _failure(**extra) -> dict:
    return {"status": "failure", "error_code": "parse_error", "duration_ms": 12,
            "extension": "xls", "parser": "excel", **extra}


class SanitizeTextTests(unittest.TestCase):
    def test_vendor_headers_survive(self):
        self.assertEqual(sanitize_text("∑V(STP)/(ml/g)", 60), "∑v(stp)/(ml/g)")
        self.assertEqual(sanitize_text("P/(Pa)", 60), "p/(pa)")
        self.assertEqual(sanitize_text("∑V/(cm³/g.STP)", 60), "∑v/(cm3/g.stp)")
        self.assertEqual(sanitize_text("等温线P比P0报告", 60), "等温线p比p0报告")
        self.assertEqual(sanitize_text("单点比表面积/(㎡/g)", 60), "单点比表面积/(m2/g)")

    def test_unknown_words_and_numbers_are_masked(self):
        self.assertEqual(sanitize_text("Sample SECRET-20260718 张三", 60), "sample ?-# ?")
        self.assertEqual(sanitize_text("L260718", 60), "?")
        self.assertEqual(sanitize_text("保密客户样品", 60), "?样品")
        for text in ("Sample SECRET-20260718 张三", "保密客户 Zhang 的样品 260718", "C:\\Users\\Zhang\\SECRET.xls"):
            cleaned = sanitize_text(text, 80)
            self.assertTrue(is_clean_text(cleaned, 80), cleaned)
            for private in PRIVATE:
                self.assertNotIn(private.lower(), cleaned)

    def test_shortening_keeps_whole_words(self):
        cleaned = sanitize_text("relative pressure quantity adsorbed", 20)
        self.assertEqual(cleaned, "relative pressure")
        self.assertTrue(is_clean_text(cleaned, 20))

    def test_free_text_is_not_clean(self):
        for text in ("SECRET", "sample L260718", "张三", "pressure 123", "", "p" * 200):
            self.assertFalse(is_clean_text(text, 120), text)

    def test_markers_are_anchored_on_vendor_words(self):
        text = "仪器型号: BSD-PS2型 FWR-3.20 样品 SECRET-9 V.9.1.15.0 Date 26.04.28 TriStar II 3020"
        self.assertEqual(find_markers(text), ["BSD-PS2", "FWR-3.20", "V.9.1.15.0", "TriStar II 3020"])
        self.assertEqual(find_markers("SECRET-20260718 张三"), [])


class ValidateFingerprintTests(unittest.TestCase):
    def test_accepts_structure_and_rejects_free_text(self):
        good = {"site": "excel_import:parse:105", "exc": "ExcelParseError", "size_kb": 135, "head": "binary",
                "magic": "d0cf11e0a1b11ae1", "markers": ["BSD-PS2", "FWR-3.20"], "sheet_count": 13,
                "sheets": ["等温线p比p0报告", "?"], "headers": ["p/bar | p/p0 | ∑v(stp)/(ml/g) | t/(h:m)"],
                "keywords": ["pressure", "sample"]}
        self.assertEqual(validate_fingerprint(good), good)
        validate_event(_event(_failure(fingerprint=good)))
        for key, bad in (("sheets", ["SECRET sample"]), ("headers", ["张三 | p/p0"]), ("markers", ["SECRET-1"]),
                         ("markers", ["BSD-PS2", "bsd-ps2x" * 9]), ("keywords", ["secret"]), ("site", "C:/Users/x:1"),
                         ("exc", "Value Error"), ("magic", "zz"), ("head", "pdf"), ("size_kb", -1),
                         ("sheets", ["?", "?"]), ("sheets", []), ("sample", "SECRET")):
            with self.subTest(key=key, bad=bad), self.assertRaises(ValueError):
                validate_fingerprint({**good, key: bad})
        with self.assertRaises(ValueError):
            validate_fingerprint({"magic": "d0cf", "head": "text"})
        with self.assertRaises(ValueError):
            validate_fingerprint({})

    def test_only_failures_may_carry_a_fingerprint(self):
        success = {"status": "success", "error_code": "none", "duration_ms": 1, "extension": "xls",
                   "parser": "excel", "fingerprint": {"head": "binary"}}
        with self.assertRaises(ValueError):
            validate_event(_event(success))

    def test_oversized_fingerprint_is_trimmed_then_valid(self):
        big = {"head": "text", "keywords": ["pressure", "sample"],
               "headers": [" | ".join(["相对压力"] * 12 + [f"p/p0{'.' * index}"]) for index in range(6)],
               "sheets": ["等温线报告数据汇总" * 3 + "." * index for index in range(12)]}
        self.assertGreater(fingerprint_json_bytes(big), FINGERPRINT_MAX_JSON_BYTES)
        with self.assertRaises(ValueError):
            validate_fingerprint(big)
        fitted = fit_fingerprint(big)
        self.assertLessEqual(fingerprint_json_bytes(fitted), FINGERPRINT_MAX_JSON_BYTES)
        validate_fingerprint(fitted)


class ImportFailureFingerprintTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)

    def _unsupported_workbook(self) -> Path:
        path = self.root / "SECRET 张三 20260718.xlsx"
        book = Workbook()
        sheet = book.active
        sheet.title = "等温线P比P0报告"
        sheet.append(["FWR-9.99"])
        sheet.append(["样品名称:", None, "SECRET-张三-20260718", None, "测试人员:", "Zhang"])
        sheet.append(["送样单位:", None, "保密客户", None, "样品质量/mg:", 260718])
        sheet.append([None, "Pressure/torr", "Relative P", "Uptake SECRET", "备注"])
        for index in range(1, 6):
            sheet.append([None, 7.6 * index, 0.01 * index, 20260718 + index, 260718])
        sheet.append(["仪器型号:", "BSD-XY9型", None, None, "设备制造商：贝士德仪器科技（北京）有限公司"])
        private_sheet = book.create_sheet("SECRET 张三")
        private_sheet.append(["Zhang", "保密客户"])
        book.save(path)
        return path

    def test_excel_failure_reports_layout_without_private_text(self):
        path = self._unsupported_workbook()
        try:
            load_file(path)
        except ValueError as error:  # assertRaises would drop the traceback the site comes from
            fingerprint = import_failure_fingerprint(path, error)
        else:
            self.fail("the unsupported workbook was imported")
        validate_event(_event(_failure(extension="xlsx", fingerprint=fingerprint)))
        self.assertEqual(fingerprint["exc"], "ExcelParseError")
        self.assertRegex(fingerprint["site"], r"^excel_import:parse:\d+$")
        self.assertEqual(fingerprint["head"], "binary")
        self.assertEqual(fingerprint["magic"][:8], "504b0304")
        self.assertEqual(fingerprint["sheet_count"], 2)
        self.assertEqual(fingerprint["sheets"], ["等温线p比p0报告", "? ?"])
        self.assertEqual(fingerprint["headers"], ["pressure/torr | relative p | uptake ? | 备注"])
        self.assertEqual(fingerprint["markers"], ["FWR-9.99", "BSD-XY9", "贝士德"])
        serialized = json.dumps(fingerprint, ensure_ascii=False)
        for private in PRIVATE:
            self.assertNotIn(private, serialized)
        self.assertNotIn(self.root.name, serialized)

    def test_binary_and_text_files(self):
        binary = self.root / "SECRET.qps"
        binary.write_bytes(b"QBINa\x00\x01\x02\x03\x04" + b"\x00" * 64 + "Quantachrome ASiQwin 5.21 SECRET".encode("utf-16-le"))
        fingerprint = import_failure_fingerprint(binary, ValueError("SECRET"))
        self.assertEqual((fingerprint["head"], fingerprint["magic"]), ("binary", b"QBINa".hex()))
        self.assertEqual(fingerprint["markers"], ["Quantachrome", "ASiQwin 5.21"])
        self.assertNotIn("keywords", fingerprint)

        text = self.root / "SECRET.raw"
        text.write_text("REPORT FOR STATION 2\nSAMPLE ID SECRET-20260718\nOPERATOR Zhang\nP/Po  VOLUME (cc)\n", encoding="utf-8")
        fingerprint = import_failure_fingerprint(text, ValueError("SECRET"))
        self.assertEqual(fingerprint["head"], "text")
        self.assertNotIn("magic", fingerprint)
        self.assertEqual(fingerprint["keywords"], ["cc", "for", "id", "operator", "po", "report", "sample", "station", "volume"])
        self.assertNotIn("site", fingerprint)

        for name, fingerprint in (("missing.smp", import_failure_fingerprint(self.root / "missing.smp", OSError("x"))),):
            self.assertEqual(fingerprint["head"], "unreadable", name)
        empty = self.root / "empty.smp"
        empty.write_bytes(b"")
        self.assertEqual(import_failure_fingerprint(empty)["head"], "empty")
        for candidate in (binary, text, empty):
            validate_fingerprint(import_failure_fingerprint(candidate, ValueError("SECRET")))

    def test_binary_magic_never_copies_unknown_or_variable_header_bytes(self):
        path = self.root / "failed.smp"
        path.write_bytes(b"SECRET42\x00" + b"\x00" * 64)
        fingerprint = import_failure_fingerprint(path)
        self.assertEqual(fingerprint["head"], "binary")
        self.assertNotIn("magic", fingerprint)
        self.assertNotIn(b"SECRET42".hex(), json.dumps(fingerprint))

        for content, signature in (
            (b"AZMIC##&&FS\x00SECRET42", b"MIC##&&F"),
            (b"PK\x03\x04SECRET42\x00", b"PK\x03\x04"),
            (b"QBINaSECRET42\x00", b"QBINa"),
            (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1SECRET42\x00", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"),
        ):
            with self.subTest(signature=signature):
                path.write_bytes(content)
                fingerprint = import_failure_fingerprint(path)
                self.assertEqual(fingerprint["magic"], signature.hex())
                validate_fingerprint(fingerprint)


class FingerprintDeliveryTests(unittest.TestCase):
    def test_batches_respect_the_request_size(self):
        big = validate_fingerprint(fit_fingerprint({
            "head": "binary", "sheets": ["等温线报告数据汇总" * 3 + "." * index for index in range(12)],
            "headers": [" | ".join(["相对压力"] * 12 + ["." * index]) for index in range(1, 7)]}))
        entries = [{"session_id": "s", "app_version": "1", "event": _event(_failure(fingerprint=big))} for _ in range(30)]
        chosen = _batch_entries(entries)
        self.assertTrue(1 <= len(chosen) < 30)
        body = json.dumps({"events": [entry["event"] for entry in chosen]}, ensure_ascii=True, separators=(",", ":"))
        self.assertLess(len(body) + 1024, MAX_BODY_BYTES)
        small = [{"session_id": "s", "app_version": "1", "event": _event(_failure())} for _ in range(40)]
        self.assertEqual(len(_batch_entries(small)), 30)

    def test_older_server_rejection_resends_without_fingerprint(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        sent: list[dict] = []

        def fake_send(_endpoint, batch, *, cancelled):
            sent.append(json.loads(json.dumps(batch)))
            if any("fingerprint" in event["data"] for event in batch["events"]):
                raise urllib.error.HTTPError("https://stats.example", 400, "Bad Request", None, None)
            return {event["event_id"] for event in batch["events"]}

        with patch("tristar_bet.telemetry._send_batch", side_effect=fake_send):
            client = TelemetryClient(Path(directory.name), "1.4.1", "https://stats.example/api/v1/events")
            self.addCleanup(client.close)
            self.assertTrue(client.set_enabled(True))
            self.assertTrue(client.record("import_file", **_failure(fingerprint={"head": "binary", "magic": "d0cf"})))
            for _ in range(200):
                if client.pending_count == 0:
                    break
                __import__("time").sleep(0.02)
        self.assertEqual(client.pending_count, 0)
        self.assertEqual(len(sent), 2)
        self.assertIn("fingerprint", sent[0]["events"][0]["data"])
        self.assertNotIn("fingerprint", sent[1]["events"][0]["data"])
        self.assertEqual(sent[0]["events"][0]["event_id"], sent[1]["events"][0]["event_id"])


if __name__ == "__main__":
    unittest.main()
