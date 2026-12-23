"""MicrotracBEL BELSORP imports: DAT variants, AdsDes worksheets and CSV, MAX G measurement records.

The public samples (tests/fixtures/belsorp_public_samples.zip, with their licences and a point-by-point
reference) are read through ``load_file`` exactly as the application does. The MAX G workbooks here are
built in the test from invented numbers; no user data is stored in the repository.
"""
from __future__ import annotations

import json
import math
import os
import tempfile
import unittest
import unittest.mock
import zipfile
from datetime import datetime, time, timedelta
from pathlib import Path

from tristar_bet import load_file
from tristar_bet.belmaster import BELMasterParseError, decode_bel_text, pick_sample_name
from tristar_bet.excel_import import ExcelParseError

SAMPLES = Path(__file__).parent / "fixtures" / "belsorp_public_samples.zip"
KPA_TO_MMHG = 760.0 / 101.325


def close(test, actual, expected, label):
    test.assertTrue(actual is not None and math.isclose(float(actual), expected, rel_tol=1e-7, abs_tol=1e-10),
                    f"{label}: {actual} != {expected}")


class _Files(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.dir = Path(directory.name)

    def write(self, name: str, text: str, encoding: str = "utf-8") -> Path:
        path = self.dir / name
        path.write_bytes(text.encode(encoding))
        return path

    def sample(self, name: str) -> Path:
        with zipfile.ZipFile(SAMPLES) as archive:
            member = next(item for item in archive.namelist() if item.endswith("/" + name))
            path = self.dir / name
            path.write_bytes(archive.read(member))
        return path


class PublicSamplesTests(_Files):
    def test_every_public_sample_matches_its_reference_point_by_point(self):
        with zipfile.ZipFile(SAMPLES) as archive:
            references = json.loads(archive.read("reference.json"))
        self.assertEqual(len(references), 32)
        points = 0
        for reference in references:
            name = Path(reference["path"]).name
            with self.subTest(name):
                result = load_file(self.sample(name))
                self.assertEqual([point.phase for point in result.isotherm],
                                 ["adsorption"] * reference["ads"] + ["desorption"] * reference["des"])
                for number, (point, (_branch, pe, p0, quantity)) in enumerate(zip(result.isotherm, reference["points"]), 1):
                    close(self, point.absolute_pressure_mmHg, pe * KPA_TO_MMHG, f"#{number} pe")
                    close(self, point.saturation_pressure_mmHg, p0 * KPA_TO_MMHG, f"#{number} p0")
                    cm3 = quantity * 22414 if reference["unit"] == "mol/g" else quantity
                    close(self, point.quantity_adsorbed_cm3_g_stp, cm3, f"#{number} cm3/g")
                    close(self, point.quantity_adsorbed_mmol_g, cm3 / 22.414, f"#{number} mmol/g")
                    # Printed p/p0 has few digits; the stored one is the ratio of the two pressures.
                    close(self, point.relative_pressure, pe / p0, f"#{number} p/p0")
                    self.assertEqual(point.index, number)
                close(self, result.sample.sample_mass_g, reference["mass_g"], "mass")
                close(self, result.run_conditions.bath_temperature_K, reference["T_K"], "temperature")
                self.assertEqual(result.run_conditions.adsorptive_short.casefold(), reference["gas"].casefold())
                self.assertEqual(result.method_options["instrument_manufacturer"], "MicrotracBEL")
                points += len(result.isotherm)
        self.assertEqual(points, 2780)

    def test_dat_header_variants_never_take_the_version_for_the_model(self):
        expected = {"DUT-49_nbutane_273K.DAT": ("BELSORP-max", "Ver1.3.2t"), "DUT-49_N2_77K.DAT": ("BELSORP", "Ver1.2.6"),
                    "CEP 3xx-2-B 120529.DAT": ("BELSORP", ""), "Sample_E.DAT": ("BELSORP", ""),
                    "200819-2_jis.DAT": ("BELSORP-max", "Ver1.3.1")}
        for name, (model, version) in expected.items():
            result = load_file(self.sample(name))
            self.assertEqual((result.method_options["instrument_model"], result.header.version), (model, version), name)

    def test_japanese_dat_is_read_as_shift_jis_and_keeps_its_comments(self):
        result = load_file(self.sample("200819-2_jis.DAT"))
        self.assertEqual((len(result.isotherm), result.run_conditions.adsorptive_short), (62, "N2"))
        self.assertEqual(result.method_options["belsorp_comments"][2:],
                         ["prevac. R.T. 24h", "リーク量：0.105Pa/Min, 測定前真空度：1.784E-4Pa"])
        self.assertEqual(result.method_options["test_duration_seconds"], 18 * 3600 + 42 * 60 + 2)
        # GBK decodes the same bytes without an error, into other characters.
        raw = self.sample("200819-2_jis.DAT").read_bytes()
        raw.decode("gbk")
        self.assertIn("吸着データ", decode_bel_text(raw))

    def test_japanese_csv_labels(self):
        result = load_file(self.sample("Asch065B_C2H6_298K_Exp190327a_jis.csv"))
        self.assertEqual((result.sample_name, result.sample.operator), ("Asch065B", "noro"))
        self.assertEqual((result.run_conditions.adsorptive_short, result.run_conditions.bath_temperature_K), ("C2H6", 298.0))
        self.assertEqual(result.method_options["belsorp_comments"][2], "120℃24時間真空乾燥")

    def test_the_same_run_in_two_units_agrees(self):
        molar, volume = load_file(self.sample("belsorp.csv")), load_file(self.sample("belsorp2.csv"))
        self.assertEqual(molar.method_options["belsorp_quantity_unit"], "na/mol g^-1")
        self.assertEqual(len(molar.isotherm), 82)
        for first, second in zip(molar.isotherm, volume.isotherm):
            self.assertLess(abs(first.quantity_adsorbed_cm3_g_stp / second.quantity_adsorbed_cm3_g_stp - 1.0), 5e-5)

    def test_gas_and_temperature_come_from_the_file_not_its_name(self):
        result = load_file(self.sample("DUT-49_nbutane_298K.DAT"))
        self.assertEqual((result.run_conditions.bath_temperature_K, result.run_conditions.adsorptive_short), (273.15, "C4H10"))
        result = load_file(self.sample("Sample_D.xls"))
        self.assertEqual((result.run_conditions.adsorptive_short, result.run_conditions.bath_temperature_K), ("H2O", 298.15))
        self.assertEqual(result.method_options["belsorp_import_source"], "adsdes:sheet:AdsDes")
        self.assertEqual(result.method_options["test_duration_seconds"], 151 * 3600 + 47 * 60 + 47)   # over 24 h

    def test_adsorption_only_reports(self):
        for name in ("Sample_C.xls", "Sample_E.DAT"):
            result = load_file(self.sample(name))
            self.assertEqual({point.phase for point in result.isotherm}, {"adsorption"}, name)
            self.assertEqual(len(result.isotherm), 21)

    def test_xls_is_released_after_reading(self):
        path = self.sample("belsorp2.xls")
        load_file(path)
        renamed = path.with_name("renamed.xls")
        os.replace(path, renamed)          # fails on Windows while the workbook is still mapped
        self.assertTrue(renamed.exists())

    def test_upper_case_suffixes(self):
        source = self.sample("belsorp3.csv")
        upper = source.with_name("BELSORP3.CSV")
        os.replace(source, upper)
        self.assertEqual(len(load_file(upper).isotherm), 27)


class SampleNameTests(unittest.TestCase):
    def test_the_comment_that_repeats_the_file_name_is_the_sample(self):
        self.assertEqual(pick_sample_name("200℃ 6h", "WR251007-B04-OT", ["WR251007-B04-OT-Port1.DAT"], default=2),
                         ("WR251007-B04-OT", "comment2_matches_file_name"))
        self.assertEqual(pick_sample_name("Sample_E", "User", ["Sample_E.DAT"], default=2),
                         ("Sample_E", "comment1_matches_file_name"))
        self.assertEqual(pick_sample_name("pretreated", "S1", ["run.DAT"], default=2), ("S1", "comment2_default"))
        self.assertEqual(pick_sample_name("only", "", ["run.DAT"], default=2), ("only", "comment1_fallback"))
        self.assertEqual(pick_sample_name("", "", ["run.DAT"], default=1), ("", ""))


DAT = """====================
 System property BELSORP-max Ver1.3.2t
====================
"Instrument S/N:"\t00001
====================
 Measurement condition
====================
"Adsorptive:"\t{gas}
"Meas. Temp./K:"\t77.00
====================
 Sample information
====================
"Sample weight/g:"\t0.1000
"Comment1:"\t"150C 3h"
"Comment2:"\t"S-7"
====================
 Adsorption data
====================
{header}
1\t1.0000\t100.00\t30.000\t-0.5000
2\t50.000\t100.00\t30.000\t20.000
3\t101.00\t100.00\t30.000\t40.000
0\t0\t0\t0\t0
====================
 Desorption data
====================
{header}
1\t50.000\t100.00\t30.000\t25.000
0\t0\t0\t0\t0
"""
DAT_HEADER = '"No."\t"Pe/kPa"\t"P0/kPa"\t"Vd/ml"\t"V/ml(STP) g-1"'


class DatTests(_Files):
    def test_negative_uptake_and_supersaturated_points_are_kept(self):
        result = load_file(self.write("S-7-Port1.DAT", DAT.format(gas="N2", header=DAT_HEADER)))
        self.assertEqual([(point.phase, point.quantity_adsorbed_cm3_g_stp) for point in result.isotherm],
                         [("adsorption", -0.5), ("adsorption", 20.0), ("adsorption", 40.0), ("desorption", 25.0)])
        self.assertAlmostEqual(result.isotherm[2].relative_pressure, 1.01)
        self.assertEqual((result.sample_name, result.method_options["belmaster_pretreatment"]), ("S-7", "150C 3h"))

    def test_other_dat_files_and_unknown_units_are_refused(self):
        for name, text in (("other.DAT", "Sample,1\nP/Po,Volume\n0.1,2.0\n"),
                           ("titles_only.DAT", " System property BELSORP-max Ver1\n Adsorption data\n1\t2\t3\t4\t5\n")):
            with self.assertRaisesRegex(BELMasterParseError, "Unsupported BELMaster .DAT"):
                load_file(self.write(name, text))
        with self.assertRaisesRegex(BELMasterParseError, "pressure unit"):
            load_file(self.write("torr.DAT", DAT.format(gas="N2", header=DAT_HEADER.replace("Pe/kPa", "Pe/Torr"))))
        with self.assertRaisesRegex(BELMasterParseError, "quantity unit"):
            load_file(self.write("mass.DAT", DAT.format(gas="N2", header=DAT_HEADER.replace("V/ml(STP) g-1", "V/mg g-1"))))

    def test_the_adsorptive_is_not_replaced_by_nitrogen(self):
        result = load_file(self.write("co2.DAT", DAT.format(gas="CO2", header=DAT_HEADER)))
        self.assertEqual(result.run_conditions.adsorptive_short, "CO2")


CSV = """File Name,S-9.DAT
Date of measurement,24/03/05
Time of measurement,26:10:05
COMMENT1,S-9
COMMENT2,op
COMMENT4,, Vacuum degree before measurement:1E-4Pa
Sample weight,5.0000E-02,[g]
Adsorptive,Ar
Adsorption temperature,-186.15,[C]
Number of adsorption data point :,{ads}
Number of desorption data point :,1

No,pi/kPa,{pe},pe2/kPa,p0/kPa,p/p0,{quantity}
ADS
1,9.0,1.0,8.0,100.0,1.0000E-02,2.0
2,9.0,50.0,8.0,100.0,0.5000,4.0
{third}
DES
1,9.0,50.0,8.0,{des_p0},0.5000,5.0
"""


def csv_text(**changes):
    values = {"ads": 3, "pe": "pe/kPa", "quantity": "Va/cm^3(STP) g^-1", "third": "3,9.0,50.0,8.0,100.0,0.5000,4.5",
              "des_p0": "100.0"}
    values.update(changes)
    return CSV.format(**values)


class CsvTests(_Files):
    def test_columns_are_taken_by_name_and_equal_pressures_are_kept(self):
        result = load_file(self.write("S-9.csv", csv_text()))
        self.assertEqual([(point.phase, round(point.absolute_pressure_mmHg / KPA_TO_MMHG, 9), point.quantity_adsorbed_cm3_g_stp)
                          for point in result.isotherm],
                         [("adsorption", 1.0, 2.0), ("adsorption", 50.0, 4.0), ("adsorption", 50.0, 4.5), ("desorption", 50.0, 5.0)])
        self.assertEqual((result.sample_name, result.sample.operator, result.run_conditions.adsorptive_short), ("S-9", "op", "Ar"))
        self.assertAlmostEqual(result.run_conditions.bath_temperature_K, 87.0)
        self.assertEqual(result.method_options["test_duration_seconds"], 26 * 3600 + 10 * 60 + 5)
        self.assertEqual(result.method_options["belsorp_comments"][3], "Vacuum degree before measurement:1E-4Pa")

    def test_units(self):
        molar = load_file(self.write("mol.csv", csv_text(quantity="na/mol g^-1")))
        self.assertAlmostEqual(molar.isotherm[0].quantity_adsorbed_cm3_g_stp, 2.0 * 22414)
        self.assertAlmostEqual(molar.isotherm[0].quantity_adsorbed_mmol_g, 2000.0)
        pascal = load_file(self.write("pa.csv", csv_text(pe="pe/Pa")))
        self.assertAlmostEqual(pascal.isotherm[0].absolute_pressure_mmHg, 0.001 * KPA_TO_MMHG)
        with self.assertRaisesRegex(BELMasterParseError, "quantity unit"):
            load_file(self.write("mg.csv", csv_text(quantity="Va/mg g^-1")))
        with self.assertRaisesRegex(BELMasterParseError, "pressure unit"):
            load_file(self.write("torr.csv", csv_text(pe="pe/Torr")))

    def test_errors_name_the_reason(self):
        cases = {
            "count.csv": (csv_text(ads=4), "declares 4 adsorption points but 3"),
            "order.csv": (csv_text(third="4,9.0,60.0,8.0,100.0,0.6,4.5"), "not consecutive at row 17"),
            "missing.csv": (csv_text(third="3,9.0,,8.0,100.0,0.6,4.5"), r"adsorption point 3 \(row 17\) has no pe"),
            "p0.csv": (csv_text(des_p0="0"), "no positive saturation pressure"),
        }
        for name, (text, message) in cases.items():
            with self.subTest(name), self.assertRaisesRegex(BELMasterParseError, message):
                load_file(self.write(name, text))

    def test_other_csv_files_are_refused_with_the_reason(self):
        for name, text in (("table.csv", "x,y\n1,2\n3,4\n"), ("empty.csv", ""),
                           ("bet.csv", "No,p/p0,1/[W((P0/P)-1)]\n1,0.05,0.1\n"),
                           ("no_marker.csv", "No,pe/kPa,p0/kPa,p/p0,Va/cm^3(STP) g^-1\n1,1,100,0.01,2\n")):
            with self.subTest(name), self.assertRaisesRegex(BELMasterParseError, "not a BELSORP"):
                load_file(self.write(name, text))
        with self.assertRaisesRegex(BELMasterParseError, "Not a text CSV"):
            path = self.dir / "binary.csv"
            path.write_bytes(b"PK\x03\x04\x00\x00\x00\x00")
            load_file(path)


def maxg_rows(*, declared=(3, 2), offset=0, extra=()):
    """Rows of a small MAX G measurement record. ``offset`` leaves empty columns on the left."""
    header = ["N", "Pi_i", "Pi_e", "Vs", "Vd", "Pe", "P0", "V", "V1", "Pe2", "ET", "Mask"]
    rows = [
        ["===================="], ["Instrument information"], ["===================="],
        ["Instrument name", "BELSORP MAX G"], ["Instrument S/N", 7], ["Software version", "Version 1.2.2.2"],
        ["Measurement date", "12/20/2026 8:16:42 AM"], ["Measurement time", timedelta(days=1, seconds=3600)],
        ["Measurement result file path", "[folder]/a.xlsx"], ["Sample name", "TiO2-a"], ["Sample weight(g)", "0.0500"],
        ["Comments", "test"], ["Adsorptive", "Ar"], ["Ads. temp(K)", 87.3], ["P0(kPa)", 101.325],
        ["P0 measurement", "Update continuously"],
        ["TARGET", "ADS", "DES"], [0.1, 1, 0], [0.5, 1, 1],
        ["----"], ["Adsorption side"], ["----"], ["Dosing amount step No", 3], ["Lower range limit", "Upper range limit"],
        ["----"], ["Desorption side"], ["----"], ["Dosing amount step No", 3],
        ["===================="], ["Measurement result"], ["===================="],
        ["----"], ["Adsorption side"], ["----"], ["No of ads. measurement point", declared[0]], header,
        [0, 0, 0, 13.7, "41.1", 0, "106000", 0, 0, 0, time(2, 0, 0), None],
        [None, "2000", "40", 13.7, "41.1", "1000.5", "105000", "5.5", "1", "9", time(2, 30, 0), None],
        [1, "2000", "8", 13.7, "41.1", "1000.5", "105000", "5.5", "1", "9", time(2, 30, 0), None],
        [None, "2000", "40", 13.7, "41.1", "50000", "104000", "20.25", "1", "9", "23:59:59", None],
        [2.0, "2000", "9", 13.7, "41.1", "50000", "104000", "20.25", "1", "9", "23:59:59", None],
        ["3", "2000", "0", 13.7, "41.1", "50000", "103000", "30", "1", "9", datetime(1900, 1, 1, 5, 56, 5), 1],
        ["----"], ["Desorption side"], ["----"], ["No of des. measurement point", declared[1]], header,
        [None, "2000", "40", 13.7, "41.1", "40000", "102000", "28", "1", "9", timedelta(days=1, seconds=30000), None],
        [1, "2000", "0", 13.7, "41.1", "40000", "102000", "28", "1", "9", timedelta(days=1, seconds=30000), None],
        [2, "2000", "0", 13.7, "41.1", "100", "101000", "6", "1", "9", 1.5, None],
    ]
    rows.extend(extra)
    return [[None] * offset + list(row) for row in rows]


class MaxGTests(_Files):
    def workbook(self, name: str, rows, title: str = "any name") -> Path:
        from openpyxl import Workbook

        book = Workbook()
        sheet = book.active
        sheet.title = title
        for row in rows:
            sheet.append(row)
        path = self.dir / name
        book.save(path)
        book.close()
        return path

    def test_only_numbered_points_are_read_with_their_own_p0(self):
        for offset in (0, 2):
            result = load_file(self.workbook(f"record{offset}.xlsx", maxg_rows(offset=offset)))
            self.assertEqual([(point.phase, point.index) for point in result.isotherm],
                             [("adsorption", 1), ("adsorption", 2), ("adsorption", 3), ("desorption", 4), ("desorption", 5)])
            # Pa in the record; the saturation pressure of each row, never the 101.325 kPa parameter.
            self.assertEqual([round(point.absolute_pressure_mmHg / KPA_TO_MMHG, 9) for point in result.isotherm],
                             [1.0005, 50.0, 50.0, 40.0, 0.1])
            self.assertEqual([round(point.saturation_pressure_mmHg / KPA_TO_MMHG, 9) for point in result.isotherm],
                             [105.0, 104.0, 103.0, 102.0, 101.0])
            self.assertAlmostEqual(result.isotherm[2].relative_pressure, 50.0 / 103.0)
            # V is already per gram: not divided by the 0.05 g sample mass again.
            self.assertEqual([point.quantity_adsorbed_cm3_g_stp for point in result.isotherm], [5.5, 20.25, 30.0, 28.0, 6.0])
            self.assertEqual([point.elapsed_seconds for point in result.isotherm],
                             [9000, 86399, 107765, 116400, 129600])           # text, time, date and day values; over 24 h
            self.assertEqual((result.sample_name, result.sample.sample_mass_g), ("TiO2-a", 0.05))
            self.assertEqual((result.run_conditions.adsorptive_short, result.run_conditions.bath_temperature_K), ("Ar", 87.3))
            options = result.method_options
            self.assertEqual((options["instrument_model"], options["instrument_software"], options["instrument_serial"]),
                             ("BELSORP MAX G", "BELSORP MAX G Version 1.2.2.2", "7"))
            self.assertEqual((options["test_started_time"], options["test_duration_seconds"]), ("2026-12-20 08:16:42", 90000))
            self.assertEqual(options["belsorp_mask_flags"], [{"branch": "adsorption", "number": 3, "mask": 1}])
            self.assertEqual(options["belsorp_p0_mode"], "Update continuously")

    def test_declared_counts_and_numbering_are_checked(self):
        with self.assertRaisesRegex(BELMasterParseError, "declares 4 adsorption points but 3"):
            load_file(self.workbook("count.xlsx", maxg_rows(declared=(4, 2))))
        with self.assertRaisesRegex(BELMasterParseError, "desorption point numbers are not consecutive"):
            load_file(self.workbook("order.xlsx", maxg_rows(declared=(3, 3), extra=[[4, "1", "0", 1, "1", "90", "101000", "5", "1", "9", 1.6, None]])))
        with self.assertRaisesRegex(BELMasterParseError, "has no V"):
            load_file(self.workbook("empty.xlsx", maxg_rows(declared=(3, 3), extra=[[3, "1", "0", 1, "1", "90", "101000", None, "1", "9", 1.6, None]])))

    def test_a_record_of_another_instrument_is_not_taken(self):
        rows = [["Instrument name", "Other 9000"] if row[:1] == ["Instrument name"] else row for row in maxg_rows()]
        with self.assertRaisesRegex(ExcelParseError, "No supported isotherm table"):
            load_file(self.workbook("other.xlsx", rows))


class WorkbookTests(MaxGTests):
    ADSDES = [
        ["[Adsorption / desorption isotherm]"], ["File Name", None, "S-3.DAT"], ["COMMENT1", None, "S-3"],
        ["COMMENT2", None, "op"],
        ["Sample weight", None, 0.2, "[g]", None, "Saturated vapor pressure", None, 95.7, "[kPa]"],
        ["Adsorptive", None, "N2", None, None, "Number of adsorption data", None, 2],
        ["Adsorption temperature", None, "77.000", "[K]", None, "Number of desorption data", None, 0],
        [], ["No", " pi /kPa", " pe /kPa", " pe2 /kPa", " p0 /kPa", "p/p0", "Va/cm3(STP) g-1"], ["ADS"],
        [1, 0, 1.0, 0, 95.7, 0.010449, 3.0], [2, 0, 9.57, 0, 95.7, 0.1, 6.0], ["DES"],
        [" ", " ", " ", " ", " ", " ", " "],
    ]

    def test_adsdes_sheet_is_found_behind_other_sheets_by_its_table(self):
        from openpyxl import Workbook

        book = Workbook()
        book.active.title = "Summary"
        book.active.append(["BET surface area", 123.0])
        sheet = book.create_sheet("renamed")
        for row in self.ADSDES:
            sheet.append(row)
        path = self.dir / "report.xlsx"
        book.save(path)
        result = load_file(path)
        self.assertEqual([(point.phase, point.quantity_adsorbed_cm3_g_stp) for point in result.isotherm],
                         [("adsorption", 3.0), ("adsorption", 6.0)])
        self.assertEqual((result.sample_name, result.sample.sample_mass_g, result.run_conditions.bath_temperature_K),
                         ("S-3", 0.2, 77.0))
        self.assertAlmostEqual(result.adsorptive_properties.psat_table[0]["saturation_pressure_mmHg"], 95.7 * KPA_TO_MMHG)

    def test_summary_only_workbook_is_not_an_isotherm(self):
        with self.assertRaisesRegex(ExcelParseError, "No supported isotherm table"):
            load_file(self.workbook("summary.xlsx", [["[BET]"], ["No", "p/p0", "p/Va(p0-p)"], [1, 0.05, 0.001]], "BET"))

    def test_the_older_isotherm_sheet_keeps_its_own_branch(self):
        rows = [["BELMaster"], [None, "pe/kPa", "p0/kPa", "p/p0", "Va/cm3(STP) g-1"], ["ADS"],
                [1, 1.0, 100.0, 0.01, 3.0], [2, 10.0, 100.0, 0.1, 6.0], ["DES"], [1, 5.0, 100.0, 0.05, 5.0]]
        result = load_file(self.workbook("old.xlsx", rows, "Isotherm"))
        self.assertEqual(result.method_options["excel_import_source"], "belmaster:Isotherm")
        self.assertEqual([(point.phase, point.quantity_adsorbed_cm3_g_stp) for point in result.isotherm],
                         [("adsorption", 3.0), ("adsorption", 6.0), ("desorption", 5.0)])


class EntryPointTests(_Files):
    """The window reads the new formats through every entry and analyses and exports them."""

    def setUp(self):
        super().setUp()
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            from PyQt5 import QtCore, QtWidgets
            from tristar_bet.ui import main_window
            from qt_window_support import isolated_main_window
        except ImportError as error:            # no Qt in this environment
            self.skipTest(str(error))
        self.QtCore, self.module = QtCore, main_window
        self.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        self.window = isolated_main_window(self, main_window.MainWindow)

    def test_dialog_folder_scan_and_drop_share_one_suffix_list(self):
        self.assertIn(".csv", self.module.SUPPORTED_DATA_SUFFIXES)
        paths = [self.sample("belsorp3.csv"), self.sample("Sample_C.xls"), self.sample("Sample_E.DAT"),
                 self.write("notes.txt", "x")]
        upper = self.dir / "UPPER.CSV"
        os.replace(self.sample("belsorp2.csv"), upper)
        mime = self.QtCore.QMimeData()
        mime.setUrls([self.QtCore.QUrl.fromLocalFile(str(path)) for path in paths + [upper]])
        dropped = self.module.SampleTableWidget._smp_paths_from_mime_data(mime)
        self.assertEqual(sorted(Path(path).name for path in dropped),
                         ["Sample_C.xls", "Sample_E.DAT", "UPPER.CSV", "belsorp3.csv"])

    def test_folder_listing_offers_only_belsorp_csv_files(self):
        from tristar_bet.belsorp import looks_like_bel_csv

        self.assertTrue(looks_like_bel_csv(self.sample("belsorp3.csv")))
        self.assertTrue(looks_like_bel_csv(self.sample("Asch065B_C2H6_298K_Exp190327a_jis.csv")))
        self.assertTrue(looks_like_bel_csv(self.sample("DUT-13-CH4-190K.csv")))
        self.assertFalse(looks_like_bel_csv(self.write("export.csv", "No,p/p0,Quantity\n1,0.1,2\n")))
        self.assertFalse(looks_like_bel_csv(self.dir / "missing.csv"))
        dialog = self.module.FileImportDialog(self.window, self.dir, existing_paths=[])
        self.addCleanup(dialog.deleteLater)
        listed = [dialog.available_table.item(row, 0).text() for row in range(dialog.available_table.rowCount())]
        self.assertEqual(sorted(name for name in listed if name.lower().endswith(".csv")),
                         ["Asch065B_C2H6_298K_Exp190327a_jis.csv", "DUT-13-CH4-190K.csv", "belsorp3.csv"])

    def test_mixed_batch_is_analysed_and_exported_and_a_bad_file_does_not_stop_it(self):
        from tristar_bet.analysis import automatic_bet_range, bet_analysis

        paths = [self.sample("belsorp3.csv"), self.sample("belsorp2.xls"), self.sample("200819-2_jis.DAT"),
                 self.write("plain.csv", "x,y\n1,2\n")]
        with unittest.mock.patch.object(self.module.QtWidgets.QMessageBox, "exec_", return_value=0), \
                unittest.mock.patch.object(self.module.QtWidgets.QMessageBox, "warning", return_value=0), \
                unittest.mock.patch.object(self.module.QtWidgets.QMessageBox, "critical", return_value=0):
            self.window.load_files([str(path) for path in paths], replace=True)
        self.assertEqual([result.header.file_name for result in self.window.results],
                         ["belsorp3.csv", "belsorp2.xls", "200819-2_jis.DAT"])
        for result in self.window.results:
            fit = bet_analysis(result, *automatic_bet_range(result))
            self.assertGreater(fit.surface_area_m2_g, 1.0, result.header.file_name)
        target = self.dir / "export.xlsx"
        self.module.export_results_xlsx(self.window.results, target)
        self.assertGreater(target.stat().st_size, 2000)


if __name__ == "__main__":
    unittest.main()
