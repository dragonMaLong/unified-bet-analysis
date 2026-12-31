"""Regressions from the v1.4.6 check against 189 public sample files.

All inputs are generated here. Layouts and reference behaviour come from public
datasets, compared with the vendor programs before these tests were written:

* NOVA / Autosorb iQ CO2 runs: seven .qps + vendor table pairs (pressure ratio 24600/760).
* Decimal-comma MicroActive reports (text header values such as "86,886 K").
* ASAP 2010 V5.03 SMP: Zenodo 13684228, 13684421, 15340642 (431 points equal to MicroActive 7.00).
* 3Flex V5.01 SMP (record version 14): Zenodo 14160928 (153 points equal to MicroActive 7.00).
* Quantachrome Autosorb text RAW: DaRUS doi:10.18419/darus-1774 (CC BY 4.0).

Second round (194 more files):

* MicroActive report tables in kPa / mbar and mmol/g: Zenodo 5089946, 5236792.
* 3Flex analysis temperature from the logged P0 and warm-bath free space: Zenodo 5089946.
* TriStar II Plus 3.03 SMP: Borealis (312 points equal to the vendor workbooks).
"""
from __future__ import annotations

import struct
import tempfile
import unittest
from pathlib import Path

from openpyxl import Workbook

from tests.test_jwgb_project_import import project
from tests.test_quantachrome_qps_reduction import build_qps, sample_groups
from tests.test_smp_row_frames import FRAME_PREFIX, POINTS, _block_303, _mic_string
from tristar_bet import analysis, bet_analysis, load_file
from tristar_bet import excel_import
from tristar_bet.excel_import import SheetGrid, ExcelWorkbook, OfficialExcelParser, load_excel
from tristar_bet.models import SampleInfo
from tristar_bet.quantachrome import load_qps
from tristar_bet.real_gas import saturation_temperature
from tristar_bet.smp import TriStarSmpParser


class _Files(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def write(self, name: str, data: bytes) -> Path:
        path = self.folder / name
        path.write_bytes(data)
        return path


WARM = {"adminData": {"bathTemp": 273.15}, "material__Adsorbate": {"AdsTemp": 273.15}}


class NominalSaturationPressureTests(_Files):
    """A .qps without a measured p0 keeps 760 mmHg per point: label it, never rescale it."""

    def load(self, **overrides):
        return load_qps(self.write("synthetic.qps", build_qps(sample_groups(**overrides))))

    def test_run_far_above_boiling_point_is_labelled_and_left_as_stored(self) -> None:
        stored = sample_groups()["Data"]
        result = self.load(**WARM, runData={"adsName": "CO2"}, DRedParams={"thermalOn": 0})
        options = result.method_options
        self.assertEqual(options["relative_pressure_basis"], "absolute_pressure_over_nominal_760_mmHg")
        self.assertIn("760 mmHg", options["import_notice"])
        self.assertEqual(result.point_count, stored["NPoints"])
        for index, point in enumerate(result.isotherm):
            self.assertAlmostEqual(point.relative_pressure, stored[f"Pt#0#{index:03d}"], places=12)
        fit = bet_analysis(result)
        self.assertEqual(fit.status, "nominal_saturation_pressure")
        self.assertIsNone(fit.surface_area_m2_g)

    def test_every_method_that_needs_true_relative_pressure_is_blocked(self) -> None:
        result = self.load(**WARM, runData={"adsName": "CO2"}, DRedParams={"thermalOn": 0})
        blocked = [
            analysis.single_point_bet_analysis(result, 0.2), analysis.single_point_bet_analysis(result),
            analysis.t_plot_analysis(result), analysis.t_plot_analysis_by_thickness(result, 0.35, 0.5),
            analysis.bjh_pore_distribution(result), analysis.bjh_pore_distribution(result, dollimore_heal=True),
            analysis.dh_pore_distribution(result), analysis.dft_pore_distribution(result),
            analysis.horvath_kawazoe_pore_distribution(result),
        ]
        self.assertEqual({item.status for item in blocked}, {"nominal_saturation_pressure"})
        self.assertIsNone(blocked[0].surface_area_m2_g)
        self.assertEqual([len(item.rows) for item in blocked[4:]], [0] * 5)
        # Langmuir's monolayer capacity does not depend on the pressure scale.
        self.assertNotEqual(analysis.langmuir_analysis(result).status, "nominal_saturation_pressure")

    def test_cryogenic_run_with_760_is_an_ordinary_isotherm(self) -> None:
        result = self.load()
        self.assertNotIn("relative_pressure_basis", result.method_options)
        self.assertEqual(bet_analysis(result).status, "ok")
        self.assertEqual(analysis.single_point_bet_analysis(result, 0.2).status, "ok")
        self.assertEqual(analysis.t_plot_analysis(result).status, "ok")

    def test_measured_or_user_saturation_pressure_is_not_labelled(self) -> None:
        measured = sample_groups(**WARM)
        for key in list(measured["Data"]):
            if key.startswith("Pt#1#"):
                measured["Data"][key] = 26140.0
        result = load_qps(self.write("measured.qps", build_qps(measured)))
        self.assertNotIn("relative_pressure_basis", result.method_options)
        entered = self.load(**WARM, DRedParams={"overridePo": 1, "PoOverride": 26140.0})
        self.assertNotIn("relative_pressure_basis", entered.method_options)


def _report_workbook(path: Path, values: dict[str, object]) -> None:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Sheet1"
    sheet.cell(2, 1, "ASAP 2460 3.01")
    sheet.cell(2, 2, "2460")
    sheet.cell(6, 1, "Sample:")
    sheet.cell(6, 2, "S-1")
    for row, (label, value) in enumerate(values.items(), start=7):
        sheet.cell(row, 1, label)
        sheet.cell(row, 2, value)
    sheet.cell(12, 1, "Summary Report")
    sheet.cell(12, 6, "|")
    sheet.cell(12, 7, "Isotherm Tabular Report")
    sheet.cell(14, 7, "Relative Pressure (p/p°)")
    sheet.cell(14, 8, "Quantity Adsorbed (cm³/g STP)")
    for row, pressure in enumerate((0.01, 0.03, 0.05, 0.08, 0.10, 0.15, 0.20, 0.25, 0.30, 0.50, 0.90), start=15):
        sheet.cell(row, 7, pressure)
        sheet.cell(row, 8, 300.0 * 40 * pressure / (1 + 40 * pressure) + 20 * pressure)
    workbook.save(path)
    workbook.close()


class DecimalCommaWorkbookTests(_Files):
    def load(self, values: dict[str, object]):
        path = self.folder / "report.xlsx"
        _report_workbook(path, values)
        return load_excel(path)

    def test_decimal_comma_text_values(self) -> None:
        result = self.load({"Sample Mass:": "0,0908 g", "Analysis Bath Temp.:": "86,886 K",
                            "Warm Free Space:": "20,8967 cm³ Measured", "BET Surface Area:": "1.589,6174 m²/g"})
        self.assertAlmostEqual(result.sample.sample_mass_g, 0.0908)
        self.assertAlmostEqual(result.run_conditions.bath_temperature_K, 86.886)
        self.assertAlmostEqual(result.free_space.warm_free_space_cm3, 20.8967)
        self.assertAlmostEqual(result.method_options["excel_bet_surface_area_m2_g"], 1589.6174)
        self.assertIn("decimal comma", result.method_options["excel_number_format"])
        # The numeric table is not touched.
        self.assertEqual(result.point_count, 11)
        self.assertAlmostEqual(result.isotherm[2].relative_pressure, 0.05)

    def test_ambiguous_three_digit_value_follows_the_rest_of_the_workbook(self) -> None:
        comma = self.load({"Sample Mass:": "0,1025 g", "Analysis Bath Temp.:": "298,000 K",
                           "Warm Free Space:": "18,5929 cm³ Measured"})
        self.assertAlmostEqual(comma.run_conditions.bath_temperature_K, 298.0)
        self.assertAlmostEqual(comma.sample.sample_mass_g, 0.1025)

    def test_decimal_point_and_thousands_separator_are_unchanged(self) -> None:
        result = self.load({"Sample Mass:": "0.0908 g", "Analysis Bath Temp.:": "77.350 K",
                            "Warm Free Space:": "20.8967 cm³ Measured", "BET Surface Area:": "1,589.6174 m²/g"})
        self.assertAlmostEqual(result.sample.sample_mass_g, 0.0908)
        self.assertAlmostEqual(result.run_conditions.bath_temperature_K, 77.35)
        self.assertAlmostEqual(result.method_options["excel_bet_surface_area_m2_g"], 1589.6174)
        self.assertNotIn("excel_number_format", result.method_options)

    def test_numeric_cells_are_read_as_they_are(self) -> None:
        result = self.load({"Sample Mass:": 0.0908, "Analysis Bath Temp.:": 86.886,
                            "Warm Free Space:": "20,8967 cm³ Measured", "Cold Free Space:": "60,1234 cm³"})
        self.assertAlmostEqual(result.sample.sample_mass_g, 0.0908)
        self.assertAlmostEqual(result.run_conditions.bath_temperature_K, 86.886)

    def test_non_nitrogen_workbook_without_cross_section_says_so(self) -> None:
        carbon_dioxide = self.load({"Analysis adsorptive:": "CO2", "Analysis bath temp.:": "273.150 K"})
        self.assertEqual(carbon_dioxide.run_conditions.adsorptive_short, "CO2")
        self.assertIn("0.162", carbon_dioxide.method_options["import_notice"])
        self.assertIn("assumed nitrogen", carbon_dioxide.method_options["molecular_cross_sectional_area_source"])
        for values in ({"Analysis adsorptive:": "N2"},
                       {"Analysis adsorptive:": "Ar", "Molecular cross-sectional area:": "0.1430 nm²"}):
            with self.subTest(values=values):
                result = self.load(values)
                self.assertNotIn("molecular_cross_sectional_area_source", result.method_options)
                self.assertNotIn("0.162", str(result.method_options.get("import_notice", "")))

    def test_evidence_per_text_cell(self) -> None:
        cases = {"0,0908 g": "comma", "1.589,6174 m²/g": "comma", "2,5E-03 mmHg": "comma", "25,0 °C": "comma",
                 "1,589.6 m²/g": "dot", "0.0908 g": "dot",
                 "298,000 K": "", "77.350 K": "", "1,234,567": "", "11.07.2022": "", "Sample 1,2": "", "S-1": ""}
        for text, expected in cases.items():
            with self.subTest(text):
                self.assertEqual(excel_import._decimal_mark_evidence(text), expected)

    def test_workbook_rule_needs_two_comma_values_and_no_decimal_point_value(self) -> None:
        def uses_comma(*cells):
            return excel_import._workbook_uses_decimal_comma(ExcelWorkbook([SheetGrid("s", [list(cells)])]))

        self.assertTrue(uses_comma("0,0908 g", "86,886 K", "25,0 °C"))
        self.assertFalse(uses_comma("0,0908 g"))
        self.assertFalse(uses_comma("0,0908 g", "20,8967 cm³", "0.95300 nm"))
        self.assertFalse(uses_comma("298,000 K", "1,234 g"))

    def test_text_conversion_inside_a_decimal_comma_workbook(self) -> None:
        token = excel_import._DECIMAL_COMMA.set(True)
        try:
            self.assertAlmostEqual(excel_import._number("2,5E-03 mmHg"), 0.0025)
            self.assertAlmostEqual(excel_import._number("1.589,6174 m²/g"), 1589.6174)
            self.assertAlmostEqual(excel_import._temperature_k("25,0 °C"), 298.15)
            self.assertEqual(excel_import._numbers_from_text("0,05 to 0,30"), [0.05, 0.3])
            self.assertEqual(excel_import._number(77.35), 77.35)
        finally:
            excel_import._DECIMAL_COMMA.reset(token)
        self.assertAlmostEqual(excel_import._temperature_k("25.0 °C"), 298.15)
        self.assertEqual(excel_import._number("1,589.6 m²/g"), 1589.6)


class Asap2010RowFrameTests(unittest.TestCase):
    def setUp(self) -> None:
        self.parser = TriStarSmpParser()

    def test_software_string_selects_the_family(self) -> None:
        self.assertEqual(self.parser._row_frame_family(_block_303("ASAP 2010 V5.03", POINTS)), "ASAP 2010")
        self.assertEqual(self.parser._row_frame_family(_block_303("ASAP 2010 V5.03", POINTS, version=12)), "")
        self.assertEqual(self.parser._row_frame_family(_block_303("ASAP 2010", POINTS)), "")

    @staticmethod
    def _tagged_block(tag_counts) -> bytes:
        """Frames with u16 minutes, u16 tag count and that many u16 tags after the doubles."""
        block = bytearray(b"SUBSET303\x00" + b"\x00" * 8 + bytes([13]) + b"\xe0\x02\x00\x00\x01\x00\x03\x00")
        block += _mic_string("ASAP 2010 V5.03") + b"\x00" * 60
        for index, ((absolute, relative, dosed), tags) in enumerate(zip(POINTS, tag_counts)):
            frame = FRAME_PREFIX + struct.pack("<ddd", absolute, relative, dosed)
            frame += struct.pack("<HH", 100 + 7 * index, tags) + struct.pack("<H", 0x6B) * tags
            block += frame + b"\x00" * (58 + 2 * tags - len(frame))
        return bytes(block + b"\x00" * 200)

    def test_tagged_frames_stay_in_the_point_table(self) -> None:
        # One file has four desorption frames with one tag each (60 bytes to the next frame);
        # MicroActive lists all 44 points, the fixed 58-byte chain stopped at 32.
        block = self._tagged_block([0, 0, 0, 0, 1, 1, 0, 1])
        rows = self.parser._scan_row_frames(block, len(block) - 18)
        self.assertEqual([row[1] for row in rows], [point[0] for point in POINTS])
        self.assertEqual({b[0] - a[0] for a, b in zip(rows, rows[1:])}, {58, 60})

    def test_frame_off_the_expected_spacing_still_ends_the_table(self) -> None:
        block = bytearray(self._tagged_block([0] * len(POINTS)))
        first = self.parser._scan_row_frames(bytes(block), len(block) - 18)[0][0]
        at = first + 58 * 4 - len(FRAME_PREFIX)
        block[at:at] = b"\x00\x00\x00"            # frame 5 no longer 58 bytes after frame 4
        rows = self.parser._scan_row_frames(bytes(block), len(block) - 18)
        self.assertEqual(len(rows), 4)

    def test_run_time_is_minutes_only_where_confirmed(self) -> None:
        block = self._tagged_block([0] * len(POINTS))
        sample = SampleInfo("s", "", "", "", 1.0, None)
        free_space = self.parser._parse_row_frame_free_space(b"", "ASAP 2010", None, None)
        plain = self.parser._parse_row_frame_isotherm(block, len(block) - 18, sample, free_space)
        timed = self.parser._parse_row_frame_isotherm(block, len(block) - 18, sample, free_space, elapsed_minutes=True)
        self.assertTrue(all(point.elapsed_seconds is None for point in plain))
        self.assertEqual([point.elapsed_seconds for point in timed[:3]], [6000, 6420, 6840])

    def test_entered_free_space_uses_the_asap_relation(self) -> None:
        from tests.test_smp_row_frames import _run
        block = _block_303("ASAP 2010 V5.03", POINTS, tube_values={-48: 45.0, -40: 16.0, -32: 6.2e-05, 196: 2})
        free_space = self.parser._parse_row_frame_free_space(block, "ASAP 2010", _run(), None)
        reference = self.parser._parse_row_frame_free_space(block, "ASAP 2020 Plus", _run(), None)
        self.assertEqual((free_space.analysis_entered_cm3, free_space.ambient_entered_cm3), (45.0, 16.0))
        self.assertEqual(free_space.vfree_factor_cm3, reference.vfree_factor_cm3)
        self.assertEqual(free_space.vfree_factor_source, "asap_2010_row_frame_entered_free_space")


class ThreeFlexVersion14Tests(unittest.TestCase):
    def test_record_versions(self) -> None:
        parser = TriStarSmpParser()
        for version, expected in ((12, True), (13, True), (14, True), (15, False), (11, False)):
            with self.subTest(version=version):
                block = bytearray(400)
                block[18] = version
                block[100:100] = _mic_string("3Flex Version 5.01")
                self.assertEqual(parser._is_3flex_raw(bytes(block)), expected)


AUTOSORB_RAW = """REPORT FOR STATION 1
SAMPLE ID synthetic
SAMPLE WEIGHT = 0.0500 g
P/Po TOLERANCE = 3
EQUILIBRATION TIME = 2
ANALYSIS TIME = 600.0 minutes
GASTYPE: NITROGEN
NONIDEALITY CORR FACTOR: 6.580E-05 / torr

P/Po VOLUME (cc) P/Po TOLERANCE EQUILIBRATION TIME
5.00000E-02 5.000000 3 2 A   T L R
1.00000E-01 5.500000 3 2 A   T L
2.00000E-01 6.000000 3 2 A
3.00000E-01 6.500000 3 2 A
9.90000E-01 20.000000 3 2 A D
5.00000E-01 9.000000 3 2  D
3.00000E-01 6.600000 3 2  D

ENDRUN: 09/16/2020 09:07
DATE: Wed Sep 16 09:07:44 2020
OPERATOR: XX
AMBIENT TEMPERATURE: 298.320
BATH TEMPERATURE: 77.400
LAST Po: 738.23
"""


class AutosorbTextRawTests(_Files):
    def test_branch_columns_bath_temperature_and_last_po(self) -> None:
        result = load_file(self.write("autosorb.RAW", AUTOSORB_RAW.replace("\n", "\r\n").encode("ascii")))
        self.assertEqual([point.phase for point in result.isotherm], ["adsorption"] * 5 + ["desorption"] * 2)
        self.assertAlmostEqual(result.isotherm[0].quantity_adsorbed_cm3_g_stp, 100.0)
        self.assertAlmostEqual(result.isotherm[0].absolute_pressure_mmHg, 0.05 * 738.23)
        self.assertEqual(result.run_conditions.bath_temperature_K, 77.4)
        self.assertEqual(result.run_conditions.adsorptive_short, "N2")
        options = result.method_options
        self.assertEqual(options["instrument_manufacturer"], "Quantachrome")
        self.assertEqual(options["quantity_validation"], "not compared with a vendor report")

    def test_two_column_jwgb_export_keeps_its_own_labels(self) -> None:
        text = "REPORT FOR STATION 1\nSAMPLE ID s\nSAMPLE WEIGHT = 0.05\nGASTYPE: N2\n\nP/Po VOLUME (cc)\n" \
               "0.05 5.0 AP\n0.10 5.5 MAP\n0.20 6.0 MAP\n0.30 6.5 MAP\n"
        result = load_file(self.write("jwgb.raw", text.encode("ascii")))
        self.assertEqual(result.method_options["instrument_manufacturer"], "JWGB")
        self.assertEqual(result.isotherm[0].saturation_pressure_mmHg, 760.0)
        self.assertNotIn("quantity_validation", result.method_options)


class JwgbProjectStoredRangeTests(_Files):
    def test_stored_range_with_three_points_is_used(self) -> None:
        result = load_file(self.write("Synthetic_[S1]_20240227.jwgbp", project()))
        self.assertTrue(result.method_options["use_stored_fit_ranges"])
        self.assertNotIn("jwgb_stored_bet_range_unused_points", result.method_options)

    def test_stored_range_with_too_few_points_falls_back_and_says_so(self) -> None:
        narrow = project(changes=[("<MinRange>0.050000</MinRange><MaxRange>0.350000</MaxRange>",
                                   "<MinRange>0.150000</MinRange><MaxRange>0.250000</MaxRange>")])
        result = load_file(self.write("Synthetic_[S1]_20240227.jwgbp", narrow))
        options = result.method_options
        self.assertNotIn("use_stored_fit_ranges", options)
        self.assertEqual(options["jwgb_stored_bet_range_unused_points"], 1)
        self.assertEqual((options["stored_bet_pressure_min"], options["stored_bet_pressure_max"]), (0.15, 0.25))
        self.assertIn("已改用自动选区", options["import_notice"])
        self.assertNotEqual(bet_analysis(result).status, "not_enough_points")


class ReportTableUnitTests(unittest.TestCase):
    """Columns are found by title and converted by the unit in the title."""

    SAMPLE = SampleInfo("s", "", "", "", 0.05, None)

    def table(self, headers, rows):
        grid = SheetGrid("Sheet1", [["Isotherm Tabular Report"], list(headers)] + [list(row) for row in rows])
        return OfficialExcelParser()._parse_micromeritics_isotherm(ExcelWorkbook([grid]), self.SAMPLE)

    def test_mbar_and_mmol_with_weight_percent_column(self) -> None:
        headers = ["|", "Relative Pressure (p/p°)", "Absolute Pressure (mbar)", "Quantity Adsorbed (mmol/g)",
                   "Weight % (MW = 44.01)", "Elapsed Time (h:min)", "Saturation Pressure (mbar)", "|"]
        rows = [[None, 0.001, 1013.25, 1.0, 4.4, "02:30", 34856.0, None],
                [None, 0.002, 2026.5, 2.0, 8.8, "03:00", 34856.0, None]]
        points = self.table(headers, rows).points
        self.assertAlmostEqual(points[0].absolute_pressure_mmHg, 760.0)
        self.assertAlmostEqual(points[0].quantity_adsorbed_cm3_g_stp, 22.414)
        self.assertAlmostEqual(points[0].quantity_adsorbed_mmol_g, 1.0)
        self.assertAlmostEqual(points[0].saturation_pressure_mmHg, 34856.0 * 760.0 / 1013.25)
        self.assertEqual(points[0].elapsed_seconds, 9000)     # 02:30 under "h:min"; not a saturation pressure

    def test_kpa_and_mmhg(self) -> None:
        for unit, factor in (("kPa", 760.0 / 101.325), ("mmHg", 1.0)):
            with self.subTest(unit):
                headers = ["Relative Pressure (p/p°)", f"Absolute Pressure ({unit})", "Quantity Adsorbed (cm³/g STP)",
                           "Elapsed Time (h:min)", f"Saturation Pressure ({unit})"]
                points = self.table(headers, [[0.1, 10.0, 50.0, "01:00", 100.0], [0.2, 20.0, 60.0, "01:10", 100.0]]).points
                self.assertAlmostEqual(points[0].absolute_pressure_mmHg, 10.0 * factor)
                self.assertAlmostEqual(points[0].saturation_pressure_mmHg, 100.0 * factor)
                self.assertAlmostEqual(points[0].quantity_adsorbed_cm3_g_stp, 50.0)

    def test_untitled_column_before_the_quantity(self) -> None:
        headers = ["Relative Pressure (p/p°)", "Absolute Pressure (mbar)", None, "Quantity Adsorbed (mmol/g)",
                   "Elapsed Time (h:min)", "Saturation Pressure (mbar)"]
        points = self.table(headers, [[0.001, 10.0, 99.0, 1.0, "01:00", None], [0.002, 20.0, 99.0, 2.0, "01:10", None]]).points
        self.assertEqual(len(points), 2)
        self.assertAlmostEqual(points[1].quantity_adsorbed_mmol_g, 2.0)

    def test_single_saturation_pressure_above_the_points(self) -> None:
        headers = ["Relative Pressure (p/p°)", "Absolute Pressure (mbar)", "Quantity Adsorbed (mmol/g)",
                   "Elapsed Time (h:min)", "Saturation Pressure (mbar)"]
        rows = [[None, None, None, None, 34856.0], [0.001, 34.856, 1.0, "02:27", None], [0.002, 69.712, 2.0, "03:00", None]]
        points = self.table(headers, rows).points
        self.assertEqual(len(points), 2)
        for point in points:
            self.assertAlmostEqual(point.saturation_pressure_mmHg, 34856.0 * 760.0 / 1013.25)
        self.assertEqual([point.elapsed_seconds for point in points], [8820, 10800])

    def test_elapsed_time_without_the_h_min_title_stays_minutes_and_seconds(self) -> None:
        self.assertEqual(excel_import._elapsed_display_seconds("02:27"), 147)
        self.assertEqual(excel_import._elapsed_display_seconds("02:27", True), 8820)
        self.assertEqual(excel_import._elapsed_display_seconds("1:02:27", True), 3747)

    def test_unknown_unit_is_not_read(self) -> None:
        headers = ["Relative Pressure (p/p°)", "Absolute Pressure (furlongs)", "Quantity Adsorbed (cm³/g STP)"]
        self.assertIsNone(self.table(headers, [[0.1, 10.0, 50.0], [0.2, 20.0, 60.0]]))


class ThreeFlexTemperatureAndFreeSpaceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.parser = TriStarSmpParser()
        run = bytearray(200)
        run[93:93] = _mic_string("N2")
        at = self.parser._read_mic_strings(bytes(run))[0].rel_offset - 31
        struct.pack_into("<d", run, at, 77.1)          # entered temperature
        struct.pack_into("<d", run, at + 16, 298.0)    # ambient
        run[at - 18] = 1                               # derived from P0
        self.run = bytes(run)
        # Low-pressure frames whose stored P/P0 carries the transpiration correction: P/x = 800.
        self.frames = [(100 + 58 * k, 0.01 * (k + 1), 0.01 * (k + 1) / 800.0, 1.0) for k in range(3)]

    def block(self, p0_field: float) -> bytes:
        block = bytearray(700)
        end = self.frames[-1][0] + 52
        struct.pack_into("<d", block, end + 48, p0_field)
        struct.pack_into("<H", block, 400, 3)
        for k in range(3):
            struct.pack_into("<Hd", block, 412 + 10 * k, k + 1, 750.0)
        return bytes(block)

    def test_logged_p0_is_used_when_the_p0_field_is_empty(self) -> None:
        for field in (0.0, 760.0):
            with self.subTest(field=field):
                temperature, source = self.parser._flex_analysis_temperature(self.run, self.block(field), self.frames, 600, "N2")
                self.assertAlmostEqual(temperature, saturation_temperature("N2", 750.0, 77.1), places=9)
                self.assertIn("mean logged P0", source)

    def test_point_p0_is_used_when_the_field_holds_another_pressure(self) -> None:
        temperature, source = self.parser._flex_analysis_temperature(self.run, self.block(744.89), self.frames, 600, "N2")
        self.assertAlmostEqual(temperature, saturation_temperature("N2", 800.0, 77.1), places=9)
        self.assertIn("mean point P0", source)


class TriStarPlusRowFrameTests(unittest.TestCase):
    def test_family_and_free_space_relation(self) -> None:
        from tests.test_smp_row_frames import _run
        parser = TriStarSmpParser()
        values = {-24: 22.6417, -16: 9.43322, -32: 6.2e-05, 196: 0, 218: -0.262035}
        block = _block_303("TriStar II Plus Version 3.03", POINTS, tag=5, tube_values=values)
        self.assertEqual(parser._row_frame_family(block), "TriStar II Plus")
        self.assertEqual(parser._row_frame_family(_block_303("TriStar II Plus Version 2.02", POINTS, tag=5)), "")
        free_space = parser._parse_row_frame_free_space(block, "TriStar II Plus", _run(77.3), None)
        reference = parser._parse_row_frame_free_space(block, "TriStar II 3020", _run(77.3), None)
        # Vendor workbook of this file: free gas = 22.33510 p + 1.1058e-3 p P (p in atm, P in mmHg).
        self.assertAlmostEqual(free_space.vfree_factor_cm3, 22.33510, places=4)
        self.assertAlmostEqual(free_space.vbath_cm3 * free_space.nonideality_factor, 1.1058e-3, places=6)
        self.assertEqual(free_space.vfree_factor_cm3, reference.vfree_factor_cm3)
        self.assertEqual(free_space.vfree_factor_source, "tristar_ii_plus_row_frame_measured_free_space")


if __name__ == "__main__":
    unittest.main()
