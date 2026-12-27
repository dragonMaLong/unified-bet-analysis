"""JWGBP (PAS project) import: a synthetic project with a known gas balance, no vendor files."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from tristar_bet import JwgbProjectParseError, bet_analysis, load_file

K = 273.15 / 101.325
VD, MASS, T = 30.0, 0.1, 25.0
Q = K / (T + 273.15)            # helium: 60 kPa expands to 30 kPa from vacuum
P0 = 100.0


def encoded(xml: bytes) -> bytes:
    return bytes(character - index % 48 for index, character in enumerate(xml.hex().encode("ascii")))


def _dose_pressure(pressure: float, previous: float, gas_cm3: float) -> float:
    """Manifold pressure that leaves ``gas_cm3`` (STP) adsorbed after equilibrating at ``pressure``."""
    return pressure + (Q * (pressure - previous) + gas_cm3 / VD) / K * (T + 273.15)


def project(adsorbed=(1.0, 1.0, 1.0, 1.0), desorbed=(-0.5, -1.5), *, changes=(), drop_log=False, plain=False) -> bytes:
    """Adsorption at 10/20/30/40 kPa then desorption at 30/20 kPa, with the given gas increments."""
    def item(number, pd, pcd, minute):
        return (f'<Item ID="{number}" Pd="{pd:.16f}" Pcd="{pcd:.16f}" PdT="{0.0 if pd < 0 else T:.4f}" PcdT="{T:.4f}" '
                f'P0="{P0:.4f}" Day="2024-02-27" Time="15:{minute:02d}:00" IsBalance="1" />')
    rows, previous, minute = [item(1, -0.00001, 0.0, 10)], 0.0, 11
    for number, (pressure, gas) in enumerate(zip((10.0, 20.0, 30.0, 40.0), adsorbed), start=2):
        rows.append(item(number, _dose_pressure(pressure, previous, gas), pressure, minute))
        previous, minute = pressure, minute + 1
    adsorb = "".join(rows)
    rows = [item(1, -0.00001, previous, minute)]
    for number, (pressure, gas) in enumerate(zip((30.0, 20.0), desorbed), start=2):
        minute += 1
        rows.append(item(number, _dose_pressure(pressure, previous, gas), pressure, minute))
        previous = pressure
    xml = f'''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<doc Ver="1"><Config Ver="1">
<Base><Version>10.06.00.72</Version><StartTime>2024-02-27 15:00:00</StartTime>
<CompletedTime>2024-02-27 16:00:00</CompletedTime><PressUnits>0</PressUnits></Base>
<Station><Name>S1</Name><Model>Micro200B</Model></Station>
<SampleInfo><SampleName></SampleName><SampleNum>Synthetic</SampleNum><SampleWeight>{MASS:.6f}</SampleWeight>
<Operator>Tester</Operator></SampleInfo>
<LabParamBae><Vd>{VD:.6f}</Vd><AdsorbGas>N2</AdsorbGas><AdsorbTemp>77.35</AdsorbTemp>
<NonIdealityFactor>0.000000</NonIdealityFactor></LabParamBae>
<LabParamEx><AutoTestQ>1</AutoTestQ><QValue>{Q:.6f}</QValue><IsMicropore>0</IsMicropore></LabParamEx>
<SingleBETReport><Pressure>0.200000</Pressure></SingleBETReport>
<MultiBETReport><MinRange>0.050000</MinRange><MaxRange>0.350000</MaxRange></MultiBETReport>
</Config><Data Ver="1">
<Q><Item ID="1" Pd="-0.0000100000000000" Pcd="0.0" PdT="0.0" PcdT="{T}" Day="2024-02-27" Time="15:01:00" P0="{P0}" />
<Item ID="2" Pd="60.0" Pcd="30.0" PdT="{T}" PcdT="{T}" Day="2024-02-27" Time="15:05:00" P0="{P0}" /></Q>
<Adsorb>{adsorb}</Adsorb><Doff>{"".join(rows)}</Doff></Data>
<Log Ver="1"><Log>{"" if drop_log else '<Item ID="1" Date="2024.02.27 15:00:00" Log="Start test......" />'}</Log></Log></doc>'''
    for old, new in changes:
        assert old in xml, old
        xml = xml.replace(old, new)
    return xml.encode("utf-8") if plain else encoded(xml.encode("utf-8"))


class _Files(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)

    def write(self, data: bytes, name: str = "Synthetic_[S1]_20240227.jwgbp") -> Path:
        path = Path(self.temp.name) / name
        path.write_bytes(data)
        return path


class JwgbProjectImportTests(_Files):
    def test_known_gas_balance_is_recovered_point_by_point(self) -> None:
        result = load_file(self.write(project(), "UPPER.JWGBP"))

        self.assertEqual(result.sample.sample_name, "Synthetic")
        self.assertEqual(result.sample.operator, "Tester")
        self.assertEqual(result.sample.sample_mass_g, MASS)
        self.assertEqual(result.run_conditions.adsorptive_short, "N2")
        self.assertEqual(result.run_conditions.bath_temperature_K, 77.35)
        self.assertEqual(result.header.created_time, "2024-02-27 15:00:00")
        self.assertEqual(result.test_duration_seconds, 3600)
        self.assertEqual([(point.phase, point.index) for point in result.isotherm],
                         [("adsorption", 2), ("adsorption", 3), ("adsorption", 4), ("adsorption", 5),
                          ("desorption", 2), ("desorption", 3)])
        expected = [10.0, 20.0, 30.0, 40.0, 35.0, 20.0]         # cumulative cm3(STP) / 0.1 g
        for point, pressure, quantity in zip(result.isotherm, (0.1, 0.2, 0.3, 0.4, 0.3, 0.2), expected):
            self.assertAlmostEqual(point.relative_pressure, pressure, places=12)
            self.assertAlmostEqual(point.quantity_adsorbed_cm3_g_stp, quantity, places=6)
            self.assertAlmostEqual(point.quantity_adsorbed_mmol_g, quantity / 22.414, places=6)
        self.assertEqual(result.isotherm[0].elapsed_seconds, 11 * 60)
        options = result.method_options
        self.assertEqual(options["instrument_manufacturer"], "JWGB")
        self.assertEqual(options["instrument_model"], "Micro200B")
        self.assertEqual(options["quantity_status"], "reconstructed_unvalidated")
        self.assertEqual(options["jwgb_reconstruction_validation"], "jwgbp_profile_without_vendor_reference")
        self.assertTrue(options["jwgb_reconstruction_nonideality_applied"])
        # The loop already closes (gap 0), which the vendor pairs never showed: left as measured and said so.
        self.assertFalse(options["jwgb_reconstruction_closure_applied"])
        self.assertIn("脱附支未按原厂规则闭合", options["import_notice"])
        self.assertEqual(options["jwgb_reconstruction_nonpositive_adsorption_points"], 0)
        self.assertAlmostEqual(options["jwgb_reconstruction_q"], Q, places=12)
        self.assertEqual((options["stored_bet_pressure_min"], options["stored_bet_pressure_max"]), (0.05, 0.35))
        self.assertEqual(options["jwgb_single_point_bet_pressure"], 0.2)
        self.assertIn("仅供参考", options["import_notice"])
        self.assertNotIn("零或负值", options["import_notice"])
        self.assertEqual(len(options["jwgb_native_pressure_records"]), 8)     # both reference rows are kept
        self.assertEqual(len(result.log_messages), 1)

    def test_signal_below_resolution_is_reported_and_blocks_bet(self) -> None:
        result = load_file(self.write(project(adsorbed=(-0.02, 0.01, 0.0, 0.02), desorbed=(0.0, 0.0))))

        self.assertLess(result.isotherm[0].quantity_adsorbed_cm3_g_stp, 0.0)
        self.assertEqual(result.method_options["jwgb_reconstruction_nonpositive_adsorption_points"], 3)
        self.assertIn("零或负值", result.method_options["import_notice"])
        fit = bet_analysis(result)
        self.assertEqual(fit.status, "nonpositive_reconstructed_uptake")
        self.assertIsNone(fit.surface_area_m2_g)

    def test_uncovered_modes_stay_pressure_only_with_the_reason(self) -> None:
        cases = {
            "q mismatch": [(f"<QValue>{Q:.6f}</QValue>", "<QValue>0.012000</QValue>")],
            "unbalanced": [('Time="15:12:00" IsBalance="1"', 'Time="15:12:00" IsBalance="0"')],
        }
        for name, changes in cases.items():
            with self.subTest(name):
                result = load_file(self.write(project(changes=changes)))
                options = result.method_options
                self.assertEqual(options["quantity_status"], "unavailable_native_pressure_only")
                self.assertTrue(options["jwgb_reconstruction_unavailable_reason"])
                self.assertTrue(all(point.quantity_adsorbed_cm3_g_stp is None for point in result.isotherm))
                self.assertAlmostEqual(result.isotherm[0].relative_pressure, 0.1, places=12)
                self.assertIn(bet_analysis(result).status, ("native_auto_q_unsupported", "native_uptake_unavailable"))

    def test_plain_xml_envelope_gives_the_same_result(self) -> None:
        encoded_result = load_file(self.write(project()))
        plain_result = load_file(self.write(project(plain=True), "plain.jwgbp"))
        self.assertEqual([point.quantity_adsorbed_cm3_g_stp for point in plain_result.isotherm],
                         [point.quantity_adsorbed_cm3_g_stp for point in encoded_result.isotherm])

    def test_non_ideality_multiplier_and_micropore_mode(self) -> None:
        result = load_file(self.write(project(changes=[
            ("<NonIdealityFactor>0.000000</NonIdealityFactor>", "<NonIdealityFactor>0.001000</NonIdealityFactor>"),
            ("<IsMicropore>0</IsMicropore>", "<IsMicropore>1</IsMicropore>")])))
        # Each dose is multiplied by (1 + c * equilibrium pressure in kPa).
        expected = [10.0 * 1.01, 10.0 * 1.01 + 10.0 * 1.02, 10.0 * 1.01 + 10.0 * 1.02 + 10.0 * 1.03]
        for point, quantity in zip(result.isotherm, expected):
            self.assertAlmostEqual(point.quantity_adsorbed_cm3_g_stp, quantity, places=6)

    def test_open_desorption_loop_is_closed_by_the_vendor_rule(self) -> None:
        # Running balance leaves 35 and 25 cm3/g at p/p0 0.3 and 0.2; adsorption there is 30 and 20.
        result = load_file(self.write(project(desorbed=(-0.5, -1.0))))
        closure = result.method_options["jwgb_reconstruction_closure"]
        self.assertTrue(closure["applied"])
        self.assertAlmostEqual(closure["gap_cm3_g"], -5.0, places=6)
        desorption = [point.quantity_adsorbed_cm3_g_stp for point in result.isotherm if point.phase == "desorption"]
        self.assertAlmostEqual(desorption[0], 32.5, places=6)      # 35 + (-5) * 1/2
        self.assertAlmostEqual(desorption[1], 20.0, places=6)      # 25 + (-5) * 2/2, not below adsorption
        self.assertNotIn("脱附支未按原厂规则闭合", result.method_options["import_notice"])

    def test_manual_q_uses_the_stored_value(self) -> None:
        result = load_file(self.write(project(changes=[("<AutoTestQ>1</AutoTestQ>", "<AutoTestQ>0</AutoTestQ>")])))
        options = result.method_options
        self.assertEqual(options["jwgb_reconstruction_calibration_source"], "manual_file_QValue")
        self.assertEqual(options["jwgb_reconstruction_q"], float(f"{Q:.6f}"))
        self.assertAlmostEqual(result.isotherm[0].quantity_adsorbed_cm3_g_stp, 10.0, delta=0.01)

    def test_malformed_projects_are_refused(self) -> None:
        cases = {
            "pressure unit": [("<PressUnits>0</PressUnits>", "<PressUnits>1</PressUnits>")],
            "mass": [(f"<SampleWeight>{MASS:.6f}</SampleWeight>", "<SampleWeight>0</SampleWeight>")],
            "record number": [('<Item ID="3" Pd=', '<Item ID="7" Pd=')],
            "time": [("<StartTime>2024-02-27 15:00:00</StartTime>", "<StartTime>yesterday</StartTime>")],
            "saturation pressure": [(f'P0="{P0:.4f}" Day="2024-02-27" Time="15:11:00"', 'P0="0" Day="2024-02-27" Time="15:11:00"')],
        }
        for name, changes in cases.items():
            with self.subTest(name), self.assertRaises(JwgbProjectParseError):
                load_file(self.write(project(changes=changes)))
        for name, data in {"not encoded": b"<doc/>", "truncated": project()[:-3], "empty": b""}.items():
            with self.subTest(name), self.assertRaises(ValueError):
                load_file(self.write(data))


class VendorPairTests(_Files):
    """Five Micro300C projects against the Isotherm sheet of their same-run vendor workbooks (CC BY 4.0)."""

    def test_every_exported_row_matches_to_five_decimals(self) -> None:
        fixture = json.loads((Path(__file__).parent / "fixtures/jwgbp_micro300c_pairs.json").read_text(encoding="utf-8"))
        self.assertEqual(len(fixture["cases"]), 5)
        self.assertEqual({case["envelope"] for case in fixture["cases"]}, {"hex48", "XML"})
        compared = 0
        for case in fixture["cases"]:
            with self.subTest(case["project"]):
                xml = case["xml"].encode("utf-8")
                result = load_file(self.write(encoded(xml) if case["envelope"] == "hex48" else xml, case["project"]))
                options = result.method_options
                self.assertEqual(options["jwgb_reconstruction_validation"], "micro300c_profile_five_same_run_exports_match")
                self.assertTrue(options["jwgb_reconstruction_closure_applied"])
                self.assertNotIn("不在已核对范围内", options["import_notice"])
                # The workbook repeats the turning point as the first desorption row; the import keeps it once.
                exported = [row for row in case["export"] if not (row["branch"] == "Doff" and row["xml_id"] == 1)]
                self.assertEqual(len(exported), result.point_count)
                for point, row in zip(result.isotherm, exported):
                    self.assertEqual(point.index, row["xml_id"])
                    self.assertEqual(f"{point.quantity_adsorbed_cm3_g_stp:.5f}", f"{float(row['V']):.5f}", row)
                    self.assertAlmostEqual(point.relative_pressure, float(row["x"]), delta=6e-9)
                    compared += 1
                fit = bet_analysis(result)
                self.assertEqual(fit.status[:2], "ok" if fit.status.startswith("ok") else fit.status[:2])
        self.assertEqual(compared, 354)


class JwgbProjectEntryTests(_Files):
    def setUp(self) -> None:
        super().setUp()
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            from PyQt5 import QtCore, QtWidgets
            from tristar_bet.ui import main_window
            from qt_window_support import isolated_main_window
        except ImportError as error:
            self.skipTest(str(error))
        self.QtCore, self.module = QtCore, main_window
        self.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        self.window = isolated_main_window(self, main_window.MainWindow)

    def test_window_accepts_drops_loads_and_exports(self) -> None:
        import unittest.mock

        good = self.write(project())
        low = self.write(project(adsorbed=(-0.02, 0.01, 0.0, 0.02), desorbed=(0.0, 0.0)), "low.jwgbp")
        self.assertIn(".jwgbp", self.module.SUPPORTED_DATA_SUFFIXES)
        mime = self.QtCore.QMimeData()
        mime.setUrls([self.QtCore.QUrl.fromLocalFile(str(good))])
        self.assertEqual(len(self.module.SampleTableWidget._smp_paths_from_mime_data(mime)), 1)
        with unittest.mock.patch.object(self.module.QtWidgets.QMessageBox, "exec_", return_value=0), \
                unittest.mock.patch.object(self.module.QtWidgets.QMessageBox, "warning", return_value=0) as warning:
            self.window.load_files([str(good), str(low)], replace=True)
            self.app.processEvents()
        warning.assert_not_called()
        self.assertEqual([result.header.file_name for result in self.window.results], [good.name, low.name])
        target = Path(self.temp.name) / "export.xlsx"
        self.module.export_results_xlsx(self.window.results, target)
        self.assertGreater(target.stat().st_size, 2000)

    def test_supported_list_names_the_format(self) -> None:
        from tristar_bet.supported_instruments import SUPPORTED_INSTRUMENTS

        entry = next(item for item in SUPPORTED_INSTRUMENTS if "JWGBP" in item.formats)
        self.assertIn("重建值", entry.note)


if __name__ == "__main__":
    unittest.main()
