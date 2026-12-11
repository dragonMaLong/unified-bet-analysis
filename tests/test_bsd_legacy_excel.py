from __future__ import annotations

import math
import tempfile
import unittest
from datetime import datetime, time
from pathlib import Path

from openpyxl import Workbook

from tristar_bet import bet_analysis
from tristar_bet.analysis import bjh_pore_distribution
from tristar_bet.excel_import import load_excel


P0_BAR = 1.0163
FOOTER = [
    ["仪器型号:", "BSD-PS2型", None, None, None, "设备制造商：贝士德仪器科技（北京）有限公司 "],
    ["软件版本:", "240407(1019-A)", None, None, None, "咨询与支持：86-10-00000000 "],
]


def _header_rows(title: str) -> list[list[object]]:
    return [
        ["FWR-3.20"],
        [title],
        ["原理:", None, "静态容量法等温线", None, None, "吸附质:", None, "N2(氮气)"],
        ["样品名称:", None, "LEGACY-1\r\n", None, None, "测试人员:", None, "R"],
        ["样品质量/mg:", None, 127.6, None, None, "平衡时长:", None, 120.0],
        ["环境温度/℃:", None, 25.0, None, None, "饱和蒸汽压/bar:", None, P0_BAR],
        ["脱气温度/℃:", None, 150.0, None, None, "常温扣除容积/ml:", None, 1.3038],
        ["恒温浴温度/K:", None, 77.3, None, None, "平衡实时压力百分比/%:", None, 1.0],
        ["测试开始时间:", None, datetime(2026, 8, 3, 15, 56, 38)],
        ["测试结束时间:", None, datetime(2026, 8, 4, 4, 41, 0)],
    ]


def _bet_quantity(relative: float, monolayer: float = 80.0, c_constant: float = 100.0) -> float:
    return monolayer * c_constant * relative / ((1.0 - relative) * (1.0 + (c_constant - 1.0) * relative))


def _mesopore_quantity(relative: float, step_at: float) -> float:
    """Monotonic uptake with a capillary-condensation step (for BJH tests)."""
    return 60.0 + 80.0 * relative + 200.0 / (1.0 + math.exp(-(relative - step_at) / 0.03))


def _write_legacy_workbook(path: Path, *, mesoporous: bool = False) -> None:
    adsorption = [0.01, 0.05, 0.08, 0.12, 0.16, 0.20, 0.25, 0.30, 0.50, 0.80, 0.99]
    desorption = [0.99, 0.80, 0.50, 0.30, 0.10]
    if mesoporous:
        adsorption = [0.01, 0.05, 0.10, 0.20, 0.30, 0.40, 0.50, 0.60, 0.70, 0.75, 0.80, 0.85, 0.90, 0.95, 0.99]
        desorption = [0.99, 0.95, 0.90, 0.85, 0.80, 0.75, 0.70, 0.65, 0.60, 0.55, 0.50, 0.45, 0.40, 0.30, 0.20, 0.10]
    book = Workbook()

    isotherm = book.active
    isotherm.title = "等温线P比P0报告"
    for row in _header_rows("等温线报告"):
        isotherm.append(row)
    isotherm.append(["吸附脱附等温线 数据表"])
    isotherm.append([None, None, "P/bar", "P/P0", "∑V(STP)/(ml/g)", "T/(h:m)"])
    for index, relative in enumerate(adsorption + desorption):
        if mesoporous:
            quantity = _mesopore_quantity(relative, 0.80 if index < len(adsorption) else 0.65)
        else:
            quantity = _bet_quantity(relative)
        isotherm.append([None, None, relative * P0_BAR, relative, quantity, time(1, index)])
    for row in FOOTER:
        isotherm.append(row)

    bet = book.create_sheet("BET多点法报告")
    for row in _header_rows("BET多点法比表面积测试报告"):
        bet.append(row)
    bet.append(["BET 多点法数据表"])
    bet.append([None, None, "P/P0", "∑V/(ml/g)", "x/[∑V（1-x）]", "∑V*(1-x)", "单点比表面积/(㎡/g)"])
    for relative in adsorption[1:8]:
        quantity = _bet_quantity(relative)
        bet.append([None, None, relative, quantity, relative / (quantity * (1.0 - relative)), quantity * (1.0 - relative), 1.0])
    bet.append(["BET多点法测试结果"])
    bet.append([None, None, "斜率a", 0.012375, None, "截距b", 0.000125])
    bet.append([None, None, "相关系数r", 0.99999, None, "BET常数c", 100.0])
    bet.append([None, None, "BET多点法 (P/P0 = 0.0500-0.3000) 比表面积:", None, None, None, "348.2 ㎡/g"])

    t_plot = book.create_sheet("T-Plot法报告")
    t_plot.append(["T-Plot法 微孔分析结果（根据吸附曲线）"])
    t_plot.append([None, None, "微孔容积/ ml/g  ", None, None, 0.1507])
    t_plot.append([None, None, "微孔比表面积/ ㎡/g  ", None, None, 191.4564])
    t_plot.append([None, None, "外比表面积/ ㎡/g   ", None, None, 186.7354])

    bjh = book.create_sheet("BJH法(脱附)报告")
    bjh.append(["BJH法孔径孔容分析结果(根据脱附等温线计算)"])
    bjh.append([None, None, "累积孔容积V/ ml/g", None, None, None, 0.7361])
    bjh.append([None, None, "平均孔直径/ nm", None, None, None, 7.0811])
    bjh.append([None, None, "累积孔面积S/ ㎡/g", None, None, 415.8124, "D10孔直径/ nm", 3.0151])
    book.save(path)


class BsdLegacyExcelTests(unittest.TestCase):
    """BSD-PS (FWR-3.20) reports: P in bar, no Serial/P0 columns, mass in mg."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._directory = tempfile.TemporaryDirectory()
        path = Path(cls._directory.name) / "legacy_bsd.xlsx"
        _write_legacy_workbook(path)
        cls.result = load_excel(path)

    @classmethod
    def tearDownClass(cls) -> None:
        cls._directory.cleanup()

    def test_isotherm_is_read_with_bar_pressures(self) -> None:
        result = self.result
        self.assertEqual(result.method_options["excel_import_source"], "bsd:等温线P比P0报告")
        phases = [point.phase for point in result.isotherm]
        self.assertEqual(phases.count("adsorption"), 11)
        self.assertEqual(phases.count("desorption"), 5)
        first = result.isotherm[0]
        self.assertAlmostEqual(first.relative_pressure, 0.01)
        self.assertAlmostEqual(first.absolute_pressure_mmHg, 0.01 * P0_BAR * 750.0616827, places=4)
        self.assertAlmostEqual(first.saturation_pressure_mmHg, P0_BAR * 750.0616827, places=3)
        self.assertAlmostEqual(first.quantity_adsorbed_cm3_g_stp, _bet_quantity(0.01))

    def test_sample_and_instrument_fields(self) -> None:
        result = self.result
        self.assertEqual(result.sample.sample_name, "LEGACY-1")
        self.assertAlmostEqual(result.sample.sample_mass_g, 0.1276)
        self.assertEqual(result.run_conditions.adsorptive_short, "N2")
        self.assertAlmostEqual(result.run_conditions.bath_temperature_K, 77.3)
        self.assertEqual(result.method_options["instrument_manufacturer"], "BSD")
        self.assertEqual(result.method_options["instrument_model"], "BSD-PS2")
        self.assertEqual(result.method_options["instrument_software"], "FWR-3.20 240407(1019-A)")
        self.assertEqual(result.method_options["test_started_time"], "2026-08-03 15:56:38")
        self.assertEqual(result.method_options["test_completed_time"], "2026-08-04 04:41:00")

    def test_vendor_report_values_are_kept_for_validation(self) -> None:
        options = self.result.method_options
        self.assertAlmostEqual(options["bsd_bet_c_constant"], 100.0)
        self.assertAlmostEqual(options["excel_bet_surface_area_m2_g"], 348.2)
        self.assertAlmostEqual(options["stored_bet_pressure_min"], 0.05)
        self.assertAlmostEqual(options["stored_bet_pressure_max"], 0.30)
        self.assertAlmostEqual(options["excel_t_plot_micropore_volume_cm3_g"], 0.1507)
        self.assertAlmostEqual(options["excel_t_plot_micropore_area_m2_g"], 191.4564)
        self.assertAlmostEqual(options["excel_t_plot_external_surface_area_m2_g"], 186.7354)
        self.assertAlmostEqual(options["bsd_bjh_desorption_pore_volume_cm3_g"], 0.7361)
        self.assertAlmostEqual(options["bsd_bjh_desorption_average_diameter_nm"], 7.0811)
        self.assertAlmostEqual(options["bsd_bjh_desorption_pore_area_m2_g"], 415.8124)

    def test_bet_fit_recovers_synthetic_monolayer(self) -> None:
        fit = bet_analysis(self.result, 0.05, 0.30)
        self.assertEqual(fit.status, "ok")
        self.assertAlmostEqual(fit.monolayer_capacity_cm3_g_stp, 80.0, places=6)
        self.assertAlmostEqual(fit.c_constant, 100.0, places=4)

    def test_bjh_reference_thickness_is_not_replaced_by_halsey(self) -> None:
        path = Path(self._directory.name) / "legacy_bsd_mesoporous.xlsx"
        _write_legacy_workbook(path, mesoporous=True)
        result = load_excel(path)

        def volumes(method: str) -> list[float]:
            distribution = bjh_pore_distribution(result, "desorption", thickness_method=method)
            self.assertEqual(distribution.status, "ok")
            return [row["pore_diameter_nm"] for row in distribution.rows]

        halsey = volumes("halsey")
        reference = volumes("reference")
        self.assertEqual(len(halsey), len(reference))
        self.assertTrue(any(abs(a - b) > 1e-6 for a, b in zip(halsey, reference)))


if __name__ == "__main__":
    unittest.main()
