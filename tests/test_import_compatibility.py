from __future__ import annotations

import math
import struct
import tempfile
import unittest
from pathlib import Path

from tristar_bet import (
    JwgbRawParseError,
    automatic_bet_range,
    bet_analysis,
    load_file,
    single_point_bet_analysis,
)
from tristar_bet.models import (
    AdsorptiveProperties,
    FreeSpaceInfo,
    IsothermPoint,
    RunConditions,
    SampleInfo,
    SmpHeader,
    TriStarResult,
)
from tristar_bet.smp import TriStarSmpParser


JWGB_RAW = """REPORT FOR STATION 2
SAMPLE ID K2861
ANALYSIS TIME 857.18 minutes
GASTYPE: Nitrogen
SAMPLE WEIGHT 0.1216
P/Po        VOLUME (cc)
3.07192e-07 1.53084 AP
0.0475277 13.919 AP
0.0919782 14.4086 MAP
0.970533 20.3729 ADPV
0.893722 20.088 DP
0.161159 15.1034 DP

ENDRUN: 2026-04-03
DATE: 2026-04-03
OPERATOR: Test Operator
USE THERMAL: 0
"""


def _mic_string(text: str, text_offset: int = 34) -> bytes:
    encoded = (text + "\0").encode("utf-16le")
    block = bytearray(text_offset + len(encoded) + 8)
    block[text_offset - 7 : text_offset] = b"\xe0\x01\x00" + struct.pack("<I", len(encoded))
    block[text_offset : text_offset + len(encoded)] = encoded
    return bytes(block)


def _mic_log_block(entries: list[tuple[int, tuple[int, int, int, int, int, int], str]]) -> bytes:
    block_size = max(offset + len((text + "\0").encode("utf-16le")) for offset, _parts, text in entries) + 8
    block = bytearray(block_size)
    for text_offset, (year, month, day, hour, minute, second), text in entries:
        encoded = (text + "\0").encode("utf-16le")
        struct.pack_into(
            "<9H",
            block,
            text_offset - 25,
            second,
            minute,
            hour,
            day,
            month - 1,
            year - 1900,
            0,
            0,
            0,
        )
        block[text_offset - 7 : text_offset] = b"\xe0\x01\x00" + struct.pack("<I", len(encoded))
        block[text_offset : text_offset + len(encoded)] = encoded
    return bytes(block)


class JwgbRawImportTests(unittest.TestCase):
    def test_dispatches_and_normalizes_raw_volume_by_sample_weight(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sample.RAW"
            path.write_text(JWGB_RAW, encoding="ascii")
            result = load_file(path)

        self.assertEqual(result.method_options["format_family"], "JWGB APAS text RAW")
        self.assertEqual(result.method_options["instrument_model"], "JWGB (RAW)")
        self.assertEqual(result.sample.sample_name, "K2861")
        self.assertEqual(result.sample.operator, "Test Operator")
        self.assertEqual(result.point_count, 6)
        self.assertEqual([point.phase for point in result.isotherm], ["adsorption"] * 4 + ["desorption"] * 2)
        self.assertTrue(
            math.isclose(
                result.isotherm[0].quantity_adsorbed_cm3_g_stp or 0.0,
                1.53084 / 0.1216,
                rel_tol=0.0,
                abs_tol=1e-12,
            )
        )
        self.assertEqual(result.test_duration_seconds, 51431)
        self.assertEqual(result.run_conditions.adsorptive_short, "N2")

    def test_map_rows_are_the_official_raw_bet_selection(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sample.raw"
            path.write_text(JWGB_RAW, encoding="ascii")
            result = load_file(path)

        self.assertEqual(result.method_options["jwgb_raw_bet_fit_point_ids"], [3])
        self.assertEqual(automatic_bet_range(result), (0.0919782, 0.0919782))
        fit = bet_analysis(result)
        self.assertEqual(fit.status, "not_enough_points")
        self.assertEqual(fit.point_count, 1)
        self.assertIsNone(fit.surface_area_m2_g)
        self.assertEqual([int(row["point_index"]) for row in fit.rows], [3])

    def test_jwgb_raw_single_point_bet_matches_k2861_report(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sample.raw"
            path.write_text(JWGB_RAW, encoding="ascii")
            result = load_file(path)

        self.assertEqual(result.method_options["jwgb_single_point_bet_pressure"], 0.05)
        self.assertEqual(result.method_options["jwgb_single_point_bet_source_point_id"], 2)
        fit = single_point_bet_analysis(result)
        self.assertEqual(fit.status, "ok")
        self.assertEqual(fit.point_count, 1)
        self.assertAlmostEqual(fit.pressure_min or 0.0, 0.05, places=12)
        self.assertAlmostEqual(fit.surface_area_m2_g or 0.0, 474.29168, delta=0.1)

    def test_default_raw_bet_uses_only_map_rows_not_intervening_ap_rows(self) -> None:
        raw = """REPORT FOR STATION 1
SAMPLE ID MAP selection
GASTYPE: Nitrogen
SAMPLE WEIGHT 1
P/Po VOLUME (cc)
0.05 20 MAP
0.10 21 AP
0.15 22 MAP
0.20 23 AP
0.25 24 MAP
ENDRUN: 2026-04-03
"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "selection.raw"
            path.write_text(raw, encoding="ascii")
            result = load_file(path)

        fit = bet_analysis(result)
        self.assertEqual(fit.point_count, 3)
        self.assertEqual([int(row["point_index"]) for row in fit.rows], [1, 3, 5])

    def test_rejects_an_unrelated_raw_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "camera.raw"
            path.write_bytes(b"not an APAS export")
            with self.assertRaises(JwgbRawParseError):
                load_file(path)


class LegacyAsap2020ImportTests(unittest.TestCase):
    def test_asap_2020_v4_software_name_is_recognized(self) -> None:
        parser = TriStarSmpParser()
        self.assertEqual(parser._asap_software_text(_mic_string("ASAP 2020 V4.04")), "ASAP 2020 V4.04")
        self.assertEqual(parser._asap_software_text(_mic_string("unrelated text")), "")

    def test_v4_short_analysis_log_events_supply_exact_start_and_last_completion(self) -> None:
        parser = TriStarSmpParser()
        log_block = _mic_log_block(
            [
                (50, (2026, 8, 11, 17, 26, 26), "Analysis started."),
                (125, (2026, 8, 12, 7, 6, 48), "Analysis done."),
                (195, (2026, 8, 12, 7, 6, 49), "Analysis done."),
            ]
        )
        header = SmpHeader("", "", 0, "", "", 0, "", 0, "", 0, 0)

        options = parser._parse_test_time_options(header, {"instrument_model": "ASAP 2020"}, log_block)

        self.assertEqual(options["test_started_time"], "2026-08-11 17:26:26")
        self.assertEqual(options["test_completed_time"], "2026-08-12 07:06:49")
        self.assertEqual(options["test_duration_seconds"], 49223)
        self.assertEqual(options["test_duration_time"], "13:40:23")
        self.assertEqual(options["test_time_source"], "SMP log Started event timestamp")
        self.assertEqual(options["test_completed_time_source"], "SMP log Finished/Done event timestamp")

    def test_invalid_new_layout_run_fields_are_removed(self) -> None:
        parser = TriStarSmpParser()
        run = RunConditions(5.0, 5.0, 0.5, 7864320, 0.0, 0.0, 1e-307, 1e-307, 1493172224, None, 77.35, "N2", "")
        props = AdsorptiveProperties("Nitrogen @ 77.35 K", "N2", 925.0, 123.3, 6.2e-5, 0.0015468, 3.86, 0.386, 0.162, 28.01)
        cleaned = parser._sanitize_legacy_asap_2020_run_conditions(run, props)
        self.assertEqual(cleaned.evacuation_rate_mmHg_s, 5.0)
        self.assertIsNone(cleaned.leak_test_time_s)
        self.assertIsNone(cleaned.equilibration_interval_s)
        self.assertIsNone(cleaned.ambient_free_space_entered_cm3)
        self.assertIsNone(cleaned.desorption_test_time_s)
        self.assertEqual(cleaned.adsorptive_name, "Nitrogen @ 77.35 K")

    def test_v4_measured_free_space_uses_legacy_asap_equations(self) -> None:
        parser = TriStarSmpParser()
        block = bytearray(360)
        for text_offset, text in ((34, "ASAP 2020 V4.04"), (300, "Sample Tube")):
            encoded = (text + "\0").encode("utf-16le")
            block[text_offset - 7 : text_offset] = b"\xe0\x01\x00" + struct.pack("<I", len(encoded))
            block[text_offset : text_offset + len(encoded)] = encoded
        struct.pack_into("<d", block, 276, 84.36249542236328)
        struct.pack_into("<d", block, 284, 27.518156051635742)
        run = RunConditions(None, None, None, None, None, None, None, None, None, None, 77.35, "N2", "Nitrogen")
        props = AdsorptiveProperties("Nitrogen", "N2", 925.0, 123.3, 6.2e-5, 0.0015468, 3.86, 0.386, 0.162, 28.01)

        free = parser._parse_asap_free_space(bytes(block), run, props)

        self.assertIsNotNone(free)
        assert free is not None
        self.assertAlmostEqual(free.vfree_factor_cm3 or 0.0, 84.36249542236328)
        self.assertAlmostEqual(
            free.vbath_cm3 or 0.0,
            (84.36249542236328 - 27.518156051635742) / (1.0 - 77.35 / 298.0),
        )
        self.assertEqual(free.vfree_factor_source, "asap_2020_v4_measured_free_space_fields")

    def test_v4_saved_two_point_bet_range_reproduces_microactive_reference(self) -> None:
        parser = TriStarSmpParser()
        sample = SampleInfo("ASAP reference", "", "", "", 0.0845, None)
        free = FreeSpaceInfo(
            84.36249542236328,
            27.518156051635742,
            6.2e-5,
            84.36249542236328,
            27.518156051635742,
            0.0,
            (84.36249542236328 - 27.518156051635742) / (1.0 - 77.35 / 298.0),
            84.36249542236328,
            "asap_2020_v4_measured_free_space_fields",
        )
        raw_rows = (
            (0.3200227916240692, 0.0004239682330935096, 6.412203311920166),
            (7.357598781585693, 0.009747781498860034, 7.682044506072998),
            (17.416303634643555, 0.023074442902312906, 8.948859214782715),
            (42.52552032470703, 0.05634110533504941, 11.896084785461426),
        )
        points = []
        for index, (absolute, relative, raw) in enumerate(raw_rows, 1):
            quantity = parser._calculate_quantity(absolute, raw, sample, free)
            points.append(IsothermPoint(index, "adsorption", index, absolute, relative, raw, absolute / relative, None, quantity, None))
        result = TriStarResult(
            SmpHeader("", "", 0, "", "", 0, "", 0, "", 0, 0),
            [],
            sample,
            RunConditions(None, None, None, None, None, None, None, None, None, None, 77.35, "N2", "Nitrogen"),
            [],
            free,
            [],
            points,
            AdsorptiveProperties("Nitrogen", "N2", 925.0, 123.3, 6.2e-5, 0.0015468, 3.86, 0.386, 0.162, 28.01),
            [],
            [],
            {
                "format_family": "ASAP 2020 V4 SMP",
                "instrument_model": "ASAP 2020",
                "instrument_software": "ASAP 2020 V4.04",
                "use_stored_fit_ranges": True,
                "stored_bet_pressure_min": 0.005157697747482876,
                "stored_bet_pressure_max": 0.05528205128205128,
            },
        )

        self.assertEqual(automatic_bet_range(result), (0.005157697747482876, 0.05528205128205128))
        fit = bet_analysis(result)
        self.assertEqual(fit.point_count, 2)
        self.assertEqual(fit.status, "ok")
        self.assertAlmostEqual(fit.surface_area_m2_g or 0.0, 354.9445, places=4)


if __name__ == "__main__":
    unittest.main()


class JwgbShortExportTests(unittest.TestCase):
    """Exports with only the isotherm: a RAW without GASTYPE and a workbook without the report sheets."""

    RAW = (
        "REPORT FOR STATION 1\nSAMPLE ID Zn-8\nSAMPLE WEIGHT 1\nP/Po\tVOLUME (cc)\n"
        "0\t58.6534\t\t\tA\n8.19755e-9\t117.259\t\t\tA\n0.0594486\t458.968\t\t\tA\n0.110759\t475.169\t\t\tA\n"
        "0.165223\t483.211\t\t\tA\n0.220826\t488.076\t\t\tA\n0.275494\t495.306\t\t\tA\n1.0341\t568.44\t\t\tAD\n"
        "0.961899\t558.994\t\t\tD\n0.149923\t480.952\t\t\tD\n"
    )
    ROWS = [
        ("1", "0.00000000", "0.00000000", "58.65339", "100.000", "10:55:08"),
        ("2", "0.00000082", "0.00000001", "117.25885", "100.000", "11:32:12"),
        ("8", "5.94485548", "0.05944855", "458.96822", "100.000", "14:50:24"),
        ("9", "11.07590460", "0.11075905", "475.16889", "100.000", "15:01:01"),
        ("10", "16.52230369", "0.16522304", "483.21067", "100.000", "15:07:36"),
        ("11", "22.08263566", "0.22082636", "488.07605", "100.000", "15:11:56"),
        ("12", "27.54937990", "0.27549380", "495.30599", "100.000", "15:35:00"),
        ("25", "103.41037455", "1.03410375", "568.44032", "100.000", "16:38:28"),
        ("---",) * 6,
        ("1", "103.41037455", "1.03410375", "568.44032", "100.000", "16:38:29"),
        ("2", "96.18987759", "0.96189878", "558.99354", "100.000", "16:41:55"),
        ("14", "14.99234772", "0.14992348", "480.95164", "100.000", "17:58:01"),
    ]

    CHINESE_INFO = (("送样单位",), ("样品名称",), ("样品编号", "Zn-8"), ("吸附质", "N2"), ("质量", "0.0222(g)"),
                    ("开始时间", "2026-10-23 10:14:11"), ("结束时间", "2026-10-23 18:52:13"),
                    ("BET Surface Area", "1521.496", "(m2/g)"))
    ENGLISH_INFO = (("Project", ""), ("Sample", ""), ("Charge Name", "Zn-8"), ("Adsorbate", "N2"),
                    ("Sample Weight", "0.0222(g)"), ("Started Time", "2026-10-23 10:14:11"),
                    ("Stoped Time", "2026-10-23 18:52:13"), ("BET Surface Area", 1521.496, "m²/g"),
                    ("Total Pore Volume at p/p0 = 0.99000", 0.87, "(cm³/g)"))

    def _workbook(self, directory: str, *, info: bool = True, rows=None, trace_rows: int = 0, bjh=()) -> Path:
        from openpyxl import Workbook

        book = Workbook()
        sheet = book.active
        sheet.title = "Info"
        if info:
            for row in rows or self.CHINESE_INFO:
                sheet.append(row)
        if bjh:
            pores = book.create_sheet("BJH Adsorption")
            for row in bjh:
                pores.append(row)
        if trace_rows:
            trace = book.create_sheet("Equilibration")
            trace.append(("Index", "Time(s)", "Total Time(s)", "Pressure(kPa)"))
            for number in range(trace_rows):
                trace.append((1, 1, number, 0.5))
        table = book.create_sheet("Isotherm")
        table.append(("ID", "p (kPa)", "p/p0", "V (cm3/g STP)", "p0 (kPa)", "Time"))
        for row in self.ROWS:
            table.append(row)
        fit = book.create_sheet("BET Surface Area")
        fit.append(("ID", "p/p0", "V (cm3/g STP)", "1/[V(Po/P-1)]"))
        for row in self.ROWS[2:7]:
            fit.append((row[0], row[2], row[3], "0.0001"))
        path = Path(directory) / "Zn-2.xlsx"
        book.save(path)
        return path

    def test_raw_without_gastype_is_read_as_nitrogen_with_branch_codes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "Zn-2.raw"
            path.write_text(self.RAW, encoding="ascii")
            result = load_file(path)

        self.assertEqual(result.sample.sample_name, "Zn-8")
        self.assertEqual(result.sample.sample_mass_g, 1.0)
        # The zero-pressure row has no usable relative pressure and is left out.
        self.assertEqual([point.phase for point in result.isotherm], ["adsorption"] * 7 + ["desorption"] * 2)
        self.assertEqual(result.isotherm[1].quantity_adsorbed_cm3_g_stp, 458.968)
        self.assertEqual(result.run_conditions.adsorptive_short, "N2")
        self.assertEqual(result.run_conditions.bath_temperature_K, 77.35)
        self.assertIn("assumed nitrogen", result.method_options["jwgb_raw_adsorptive_source"])
        self.assertNotIn("jwgb_raw_bet_fit_point_ids", result.method_options)

    def test_raw_with_gastype_does_not_record_an_assumption(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sample.raw"
            path.write_text(JWGB_RAW, encoding="ascii")
            result = load_file(path)
        self.assertNotIn("jwgb_raw_adsorptive_source", result.method_options)

    def test_raw_without_weight_and_gastype_is_still_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "other.raw"
            path.write_text("REPORT FOR STATION 1\nP/Po\tVOLUME (cc)\n0.1\t2\n0.2\t3\n0.3\t4\n", encoding="ascii")
            with self.assertRaises(JwgbRawParseError):
                load_file(path)

    def test_workbook_with_only_info_isotherm_and_bet_sheets(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            result = load_file(self._workbook(directory))

        self.assertEqual(result.method_options["instrument_manufacturer"], "JWGB")
        self.assertEqual(result.method_options["excel_import_source"], "jwgb:Isotherm")
        self.assertEqual(result.sample.sample_name, "Zn-2")
        self.assertEqual(result.sample.sample_mass_g, 0.0222)
        self.assertEqual(result.run_conditions.adsorptive_short, "N2")
        self.assertEqual([point.phase for point in result.isotherm], ["adsorption"] * 8 + ["desorption"] * 3)
        self.assertEqual(result.isotherm[2].quantity_adsorbed_cm3_g_stp, 458.96822)
        self.assertEqual(result.method_options["jwgb_bet_fit_point_ids"], [8, 9, 10, 11, 12])
        self.assertEqual(result.method_options["excel_bet_surface_area_m2_g"], 1521.496)
        fit = bet_analysis(result, *automatic_bet_range(result))
        self.assertEqual(fit.point_count, 5)
        self.assertAlmostEqual(fit.surface_area_m2_g or 0.0, 1521.5, delta=0.5)

    def test_english_interface_workbook_with_a_long_process_trace(self) -> None:
        import time

        with tempfile.TemporaryDirectory() as directory:
            path = self._workbook(directory, rows=self.ENGLISH_INFO, trace_rows=20000)
            started = time.monotonic()
            result = load_file(path)
            elapsed = time.monotonic() - started

        self.assertEqual(result.method_options["excel_import_source"], "jwgb:Isotherm")
        self.assertEqual(result.sample.sample_mass_g, 0.0222)
        self.assertEqual(result.run_conditions.adsorptive_short, "N2")
        self.assertEqual(result.header.created_time, "2026-10-23 10:14:11")
        self.assertEqual(result.method_options["test_completed_time"], "2026-10-23 18:52:13")
        self.assertEqual(result.method_options["excel_bet_surface_area_m2_g"], 1521.496)
        self.assertEqual(result.method_options["jwgb_total_pore_volume_cm3_g"], 0.87)
        self.assertEqual(result.point_count, 11)
        # A sheet of this length used to take minutes (the column count was recomputed for every row).
        self.assertLess(elapsed, 30.0)

    def test_newer_bjh_sheet_layout_is_not_read_as_the_older_one(self) -> None:
        newer = (("ID", "Pore Range", "D (nm)", "sum_dV", "dV/dD", "dV/dlogD", "sum_dS", "dS/dD", "dS/dlogD"),
                 (11, "2.02-2.15", 2.09, 0.0014, 0.00436, 0.02094, 2.87306, 8.3436, 40.10957))
        older = (("ID", "孔径范围", "D (nm)", "dV", "sum_dV", "dV/dD", "dV/dlogD"),
                 ("12", "2.02-2.17", "2.10", "0.02835", "0.04803", "0.19042", "0.91885"))
        with tempfile.TemporaryDirectory() as directory:
            new_result = load_file(self._workbook(directory, rows=self.ENGLISH_INFO, bjh=newer))
        with tempfile.TemporaryDirectory() as directory:
            old_result = load_file(self._workbook(directory, bjh=older))
        self.assertNotIn("jwgb_bjh_adsorption_rows", new_result.method_options)
        rows = old_result.method_options["jwgb_bjh_adsorption_rows"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["cumulative_pore_volume_cm3_g"], 0.04803)

    def test_workbook_without_the_info_labels_is_not_taken_for_jwgb(self) -> None:
        from tristar_bet.excel_import import ExcelParseError

        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(ExcelParseError):
                load_file(self._workbook(directory, info=False))
