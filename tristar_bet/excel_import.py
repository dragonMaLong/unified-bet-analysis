from __future__ import annotations

import math
import re
import warnings
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
import functools
from functools import cached_property
import contextvars
from pathlib import Path
from typing import Any, Iterable

from .i18n import tr
from .models import (
    AdsorptiveProperties,
    FreeSpaceInfo,
    IsothermPoint,
    RunConditions,
    SampleInfo,
    SmpHeader,
    TargetPressureRow,
    TriStarResult,
)


MMHG_TO_KPA = 101.325 / 760.0
KPA_TO_MMHG = 760.0 / 101.325
CM3_STP_PER_MMOL = 22.414
EXCEL_EPOCH = datetime(1899, 12, 30)


class ExcelParseError(ValueError):
    """Raised when an Excel workbook is not a supported BET export."""


@dataclass(frozen=True)
class SheetGrid:
    name: str
    values: list[list[Any]]

    @property
    def nrows(self) -> int:
        return len(self.values)

    @cached_property
    def ncols(self) -> int:
        # Cached: table searches ask for it once per row, which made long sheets quadratic.
        return max((len(row) for row in self.values), default=0)

    def cell(self, row: int, column: int) -> Any:
        if row < 0 or row >= len(self.values):
            return None
        values = self.values[row]
        if column < 0 or column >= len(values):
            return None
        return values[column]


@dataclass(frozen=True)
class ExcelWorkbook:
    sheets: list[SheetGrid]

    def text_values(self) -> Iterable[str]:
        for sheet in self.sheets:
            for row in sheet.values:
                for value in row:
                    text = _text(value)
                    if text:
                        yield text


@dataclass(frozen=True)
class IsothermTable:
    points: list[IsothermPoint]
    source: str


def load_excel(path: str | Path) -> TriStarResult:
    return OfficialExcelParser().parse(path)


CROSS_SECTION_ASSUMED_NOTE = ("工作簿没有给出 {0} 的分子截面积，BET 面积按氮气的 0.162 nm² 计算，仅供参考；"
                              "同一实验的仪器原始文件若保存了截面积，结果会与此不同。")


def _note_assumed_cross_section(result: TriStarResult) -> None:
    """Say so when a non-nitrogen workbook gives no molecular cross-sectional area.

    The BET area then uses the nitrogen value. The same CO2 run read from its SMP (0.142 nm2
    stored there) and from its report workbook (no value) gave 304 and 346 m2/g without a word.
    Nothing is guessed: the value the instrument used is not in the workbook.
    """
    gas = (result.run_conditions.adsorptive_short or "").strip()
    properties = result.adsorptive_properties
    if not gas or re.sub(r"[^A-Z0-9]", "", gas.upper()) in ("N2", "NITROGEN"):
        return
    if properties is not None and properties.molecular_cross_sectional_area_nm2:
        return
    options = result.method_options
    options["molecular_cross_sectional_area_source"] = "assumed nitrogen 0.162 nm2 (not given in the workbook)"
    options["import_notice"] = (str(options.get("import_notice") or "") + tr(CROSS_SECTION_ASSUMED_NOTE, gas)).strip()


def _with_decimal_comma(parse):
    """Run ``parse`` with the workbook's own decimal mark (see ``_DECIMAL_COMMA``).

    A decorator rather than a second method, so that a failure is still reported from
    ``excel_import:parse`` (the import-failure statistics group by that name).
    """
    @functools.wraps(parse)
    def wrapper(self, path):
        token = _DECIMAL_COMMA.set(None)
        try:
            result = parse(self, path)
            if _DECIMAL_COMMA.get():
                result.method_options["excel_number_format"] = "decimal comma (text values such as '86,886 K')"
            _note_assumed_cross_section(result)
            return result
        finally:
            _DECIMAL_COMMA.reset(token)
    return wrapper


class OfficialExcelParser:
    @_with_decimal_comma
    def parse(self, path: str | Path) -> TriStarResult:
        file_path = Path(path)
        workbook = _read_workbook(file_path)
        _DECIMAL_COMMA.set(_workbook_uses_decimal_comma(workbook))
        # BELSORP AdsDes reports and MAX G measurement records are recognised by their own structure
        # before the generic label scan, which would misread their label rows. The older "Isotherm"
        # sheet keeps its existing branch below.
        if not any(sheet.name.lower() == "isotherm" for sheet in workbook.sheets):
            from .belsorp import workbook_result

            bel_result = workbook_result(file_path, ((sheet.name, sheet.values) for sheet in workbook.sheets))
            if bel_result is not None:
                return bel_result
        labels = _collect_labels(workbook.sheets)
        _add_quantachrome_text_labels(workbook, labels)
        _add_jwgb_labels(workbook, labels)
        instrument = _detect_instrument(workbook)
        sample = self._build_sample(file_path, labels, workbook, instrument)
        run_conditions = self._build_run_conditions(labels)
        free_space = self._build_free_space(labels)
        adsorptive_properties = self._build_adsorptive_properties(labels, run_conditions)

        table = self._parse_bsd_isotherm(workbook)
        if table is None:
            table = self._parse_jwgb_isotherm(workbook)
        if table is None:
            table = self._parse_belmaster_isotherm(workbook)
        if table is None:
            table = self._parse_quantachrome_text_isotherm(workbook, sample)
        if table is None:
            table = self._parse_micromeritics_flex_report_isotherm(workbook, sample)
        if table is None:
            table = self._parse_micromeritics_isotherm(workbook, sample)
        if table is None:
            table = self._parse_micromeritics_report_block_isotherm(workbook, sample)
        if table is None or not table.points:
            raise ExcelParseError(f"No supported isotherm table found in {file_path}")

        created_raw, created_time = self._parse_started_time(labels)
        completed_raw, completed_time = self._parse_completed_time(labels)
        report_raw, report_time = self._parse_report_time(labels)
        modified_raw, modified_time = _file_modified_timestamp(file_path)
        if not created_time:
            created_raw, created_time = modified_raw, modified_time
        header = SmpHeader(
            file_path=str(file_path.resolve()),
            file_name=file_path.name,
            byte_count=file_path.stat().st_size,
            magic="OFFICIAL_EXCEL",
            version=instrument.get("instrument_software", ""),
            created_raw=created_raw,
            created_time=created_time,
            modified_raw=modified_raw,
            modified_time=modified_time,
            directory_offset=0,
            directory_size=0,
        )

        method_options: dict[str, Any] = {
            **instrument,
            "excel_import_source": table.source,
            "excel_quantity_source": "official_report_quantity_adsorbed_cm3_g_stp",
            "excel_phase_source": "pressure_sequence_peak" if table.source.startswith("micromeritics") else "sheet_branch_marker",
            "excel_elapsed_time_note": "source display text preserved; not used for analysis",
            "target_pressure_table_source": "measured_isotherm_pressure_sequence",
            "sample_saved_time": modified_time,
            "sample_saved_raw": modified_raw,
            "sample_saved_time_source": "Windows file LastWriteTime",
            "excel_missing_method_settings": (
                "Excel reports often omit method settings such as selected thickness curve, "
                "BET/t-plot ranges, smoothing and BJH correction details."
            ),
        }
        if created_time:
            method_options["test_started_time"] = created_time
            method_options["test_started_raw"] = created_raw
        if completed_time:
            method_options["test_completed_time"] = completed_time
            method_options["test_completed_raw"] = completed_raw
        if report_time:
            method_options["excel_report_time"] = report_time
            method_options["excel_report_raw"] = report_raw
        duration_text, duration_seconds = _duration_text(created_raw, completed_raw)
        if duration_text:
            method_options["test_duration_time"] = duration_text
            method_options["test_duration_seconds"] = duration_seconds
            method_options["test_duration_source"] = "Excel Started/Completed fields"
        self._add_report_values(labels, method_options)
        self._add_bsd_report_values(workbook, method_options)
        self._add_jwgb_report_values(workbook, method_options)
        self._add_quantachrome_text_report_values(workbook, method_options)
        self._add_micromeritics_flex_report_values(workbook, method_options)
        self._add_micromeritics_dh_report_values(workbook, method_options)
        self._add_bet_fit_range(workbook, method_options)
        result = TriStarResult(
            header=header,
            subsets=[],
            sample=sample,
            run_conditions=run_conditions,
            target_pressure_table=_target_pressure_table_from_isotherm(table.points),
            free_space=free_space,
            po_records=[],
            isotherm=table.points,
            adsorptive_properties=adsorptive_properties,
            log_messages=[],
            sample_tube_strings=[],
            method_options=method_options,
            raw_strings={},
        )
        if table.source.startswith("micromeritics_report_block:"):
            self._add_micromeritics_report_block_values(workbook, result)
        return result

    def _build_sample(
        self,
        file_path: Path,
        labels: dict[str, Any],
        workbook: ExcelWorkbook,
        instrument: dict[str, Any],
    ) -> SampleInfo:
        sample_name = _as_clean_string(_first_label(labels, "sample", "样品名称"))
        if not sample_name and instrument.get("instrument_manufacturer") == "MicrotracBEL":
            sample_name = self._belmaster_sample_name(workbook, labels)
        if not sample_name:
            data_file = _as_clean_string(_first_label(labels, "data file", "file"))
            sample_name = Path(data_file).stem if data_file else file_path.stem
        return SampleInfo(
            sample_name=sample_name,
            operator=_as_clean_string(_first_label(labels, "operator", "测试人员")),
            submitter=_as_clean_string(_first_label(labels, "submitter", "送样人员", "送样单位")),
            bar_code=_as_clean_string(_first_label(labels, "bar code")),
            sample_mass_g=_sample_mass_g(labels),
            sample_density_g_cm3=_number(_first_label(labels, "sample density", "样品密度")),
        )

    @staticmethod
    def _belmaster_sample_name(workbook: ExcelWorkbook, labels: dict[str, Any]) -> str:
        for sheet in workbook.sheets:
            if sheet.name.lower() not in {"summary", "isotherm"}:
                continue
            for row_index in range(min(sheet.nrows, 10)):
                if _label_key(sheet.cell(row_index, 0)):
                    continue
                value = sheet.cell(row_index, 2)
                if not isinstance(value, str):
                    continue
                text = _as_clean_string(value)
                if text and not any(mark in text.lower() for mark in ("data file", "vacuum", ".dat")):
                    return text
        data_file = _as_clean_string(_first_label(labels, "data file"))
        return Path(data_file).stem if data_file else ""

    @staticmethod
    def _build_run_conditions(labels: dict[str, Any]) -> RunConditions:
        raw_adsorptive = _as_clean_string(_first_label(labels, "analysis adsorptive", "adsorptive", "吸附质"))
        adsorptive = _adsorptive_short(raw_adsorptive)
        bath_temperature = _temperature_k(
            _first_label(
                labels,
                "analysis bath temp.",
                "analysis bath temp",
                "adsorption temperature",
                "temperature",
                "恒温浴温度/k",
            )
        )
        if bath_temperature is None:
            bath_temperature = _adsorptive_temperature_k(raw_adsorptive)
        equilibration = _number(_first_label(labels, "equilibration interval"))
        return RunConditions(
            evacuation_rate_mmHg_s=None,
            unrestricted_evacuate_from_mmHg=None,
            evacuation_time_h=None,
            leak_test_time_s=None,
            equilibration_interval_s=equilibration,
            free_space_equilibration_time_h=None,
            ambient_free_space_entered_cm3=_number(_first_label(labels, "ambient free space")),
            analysis_free_space_entered_cm3=_number(_first_label(labels, "analysis free space")),
            desorption_test_time_s=None,
            po_reference_mmHg=None,
            bath_temperature_K=bath_temperature,
            adsorptive_short=adsorptive,
            adsorptive_name=adsorptive,
        )

    @staticmethod
    def _build_free_space(labels: dict[str, Any]) -> FreeSpaceInfo:
        warm = _number(_first_label(labels, "warm free space"))
        cold = _number(_first_label(labels, "cold free space"))
        generic = _number(_first_label(labels, "free space"))
        analysis = _number(_first_label(labels, "analysis free space"))
        ambient = _number(_first_label(labels, "ambient free space"))
        return FreeSpaceInfo(
            analysis_entered_cm3=analysis,
            ambient_entered_cm3=ambient,
            nonideality_factor=None,
            cold_free_space_cm3=cold,
            warm_free_space_cm3=warm,
            stem_volume_cm3=None,
            vbath_cm3=None,
            vfree_factor_cm3=generic,
            vfree_factor_source="official_excel_report",
        )

    @staticmethod
    def _build_adsorptive_properties(labels: dict[str, Any], run_conditions: RunConditions) -> AdsorptiveProperties | None:
        cross_section = _number(_first_label(labels, "molecular cross-sectional area"))
        density_factor = _number(_first_label(labels, "density conversion factor"))
        psat_kpa = _number(_first_label(labels, "saturation vapor pressure"))
        if psat_kpa is None:
            psat_bar = _number(_first_label(labels, "饱和蒸汽压/bar"))
            if psat_bar is not None:
                psat_kpa = psat_bar * 100.0
        if not run_conditions.adsorptive_short and cross_section is None and density_factor is None and psat_kpa is None:
            return None
        psat_table = []
        if psat_kpa is not None:
            psat_table.append({"index": 1, "saturation_pressure_mmHg": psat_kpa * KPA_TO_MMHG})
        return AdsorptiveProperties(
            adsorptive=run_conditions.adsorptive_short,
            mnemonic=run_conditions.adsorptive_short,
            max_manifold_pressure_mmHg=None,
            max_manifold_pressure_kPa=None,
            nonideality_factor=None,
            density_conversion_factor=density_factor,
            thermal_transpiration_hard_sphere_A=None,
            thermal_transpiration_hard_sphere_nm=None,
            molecular_cross_sectional_area_nm2=cross_section,
            ui_field_rel101=None,
            psat_table=psat_table,
        )

    def _parse_jwgb_isotherm(self, workbook: ExcelWorkbook) -> IsothermTable | None:
        if not _is_jwgb_workbook(workbook):
            return None
        sheet = next((item for item in workbook.sheets if item.name.lower() == "isotherm"), None)
        if sheet is None:
            return None
        table_position = self._find_jwgb_isotherm_table(sheet)
        if table_position is None:
            return None
        header_row, columns = table_position
        points: list[IsothermPoint] = []
        phase = "adsorption"
        point_index = 1
        for row_index in range(header_row + 1, sheet.nrows):
            relative = _number(sheet.cell(row_index, columns["relative_pressure"]))
            quantity = _number(sheet.cell(row_index, columns["quantity"]))
            if relative is None or quantity is None:
                if points and phase == "adsorption":
                    phase = "desorption"
                    point_index = 1
                continue
            pressure_kpa = _number(sheet.cell(row_index, columns["pressure_kpa"]))
            saturation_kpa = _number(sheet.cell(row_index, columns["saturation_kpa"]))
            elapsed_seconds = None
            elapsed_col = columns.get("elapsed")
            if elapsed_col is not None:
                elapsed_seconds = _elapsed_display_seconds(sheet.cell(row_index, elapsed_col))
            if pressure_kpa is None:
                pressure_kpa = float(relative) * (saturation_kpa or 101.325)
            if saturation_kpa is None or saturation_kpa <= 0.0:
                saturation_kpa = pressure_kpa / float(relative) if relative > 0.0 else 101.325
            row_id = _number(sheet.cell(row_index, columns["id"]))
            point_index_value = int(row_id) if row_id is not None else point_index
            points.append(
                IsothermPoint(
                    index=point_index_value,
                    phase=phase,
                    record_rel_offset=0,
                    absolute_pressure_mmHg=float(pressure_kpa) * KPA_TO_MMHG,
                    relative_pressure=float(relative),
                    raw_internal_cm3_stp=float(quantity),
                    saturation_pressure_mmHg=float(saturation_kpa) * KPA_TO_MMHG,
                    elapsed_seconds=elapsed_seconds,
                    quantity_adsorbed_cm3_g_stp=float(quantity),
                    quantity_adsorbed_mmol_g=float(quantity) / CM3_STP_PER_MMOL,
                )
            )
            point_index += 1
        return IsothermTable(points=points, source=f"jwgb:{sheet.name}") if points else None

    @staticmethod
    def _find_jwgb_isotherm_table(sheet: SheetGrid) -> tuple[int, dict[str, int]] | None:
        for row_index in range(sheet.nrows):
            headers = [_normalize_header(sheet.cell(row_index, column_index)) for column_index in range(sheet.ncols)]
            columns: dict[str, int] = {}
            for column_index, header in enumerate(headers):
                compact = header.replace(" ", "").replace("po", "p0")
                if compact == "id":
                    columns["id"] = column_index
                elif compact in {"p(kpa)", "pressure(kpa)"}:
                    columns["pressure_kpa"] = column_index
                elif compact in {"p/p0", "p/po"}:
                    columns["relative_pressure"] = column_index
                elif compact.startswith("v(") and "cm3/gstp" in compact:
                    columns["quantity"] = column_index
                elif compact in {"p0(kpa)", "po(kpa)"}:
                    columns["saturation_kpa"] = column_index
                elif compact == "time":
                    columns["elapsed"] = column_index
            required = {"id", "pressure_kpa", "relative_pressure", "quantity", "saturation_kpa"}
            if required.issubset(columns):
                return row_index, columns
        return None

    def _parse_belmaster_isotherm(self, workbook: ExcelWorkbook) -> IsothermTable | None:
        sheet = next((item for item in workbook.sheets if item.name.lower() == "isotherm"), None)
        if sheet is None:
            return None
        header = None
        for row_index, row in enumerate(sheet.values):
            normalized = [_normalize_header(value) for value in row]
            if "p/p0" in normalized and any("va/cm3" in item or "va/cm" in item for item in normalized):
                header = row_index
                break
        if header is None:
            return None

        phase = "adsorption"
        points: list[IsothermPoint] = []
        point_index = 0
        for row_index in range(header + 1, sheet.nrows):
            first = _as_clean_string(sheet.cell(row_index, 0)).upper()
            if first in {"ADS", "ADSORPTION"}:
                phase = "adsorption"
                continue
            if first in {"DES", "DESORPTION"}:
                phase = "desorption"
                continue
            pe_kpa = _number(sheet.cell(row_index, 1))
            p0_kpa = _number(sheet.cell(row_index, 2))
            relative = _number(sheet.cell(row_index, 3))
            quantity = _number(sheet.cell(row_index, 4))
            if pe_kpa is None or p0_kpa is None or relative is None or quantity is None:
                continue
            points.append(
                IsothermPoint(
                    index=point_index,
                    phase=phase,
                    record_rel_offset=0,
                    absolute_pressure_mmHg=pe_kpa * KPA_TO_MMHG,
                    relative_pressure=relative,
                    raw_internal_cm3_stp=quantity,
                    saturation_pressure_mmHg=p0_kpa * KPA_TO_MMHG,
                    elapsed_seconds=None,
                    quantity_adsorbed_cm3_g_stp=quantity,
                    quantity_adsorbed_mmol_g=quantity / CM3_STP_PER_MMOL,
                )
            )
            point_index += 1
        return IsothermTable(points=points, source=f"belmaster:{sheet.name}") if points else None

    def _parse_quantachrome_text_isotherm(
        self,
        workbook: ExcelWorkbook,
        sample: SampleInfo,
    ) -> IsothermTable | None:
        if not _is_quantachrome_text_workbook(workbook):
            return None
        sheet = next((item for item in workbook.sheets if item.name.lower() == "isotherm"), None)
        if sheet is None:
            return None
        raw_rows = _quantachrome_text_numeric_rows_after_units(sheet, expected_columns=2)
        if len(raw_rows) < 3:
            return None

        max_position = max(range(len(raw_rows)), key=lambda index: raw_rows[index][0])
        points: list[IsothermPoint] = []
        for index, row in enumerate(raw_rows, start=1):
            relative = float(row[0])
            quantity = float(row[1])
            if not (0.0 < relative < 1.1) or quantity < 0.0:
                continue
            phase = "adsorption" if index - 1 <= max_position else "desorption"
            points.append(
                IsothermPoint(
                    index=index,
                    phase=phase,
                    record_rel_offset=0,
                    absolute_pressure_mmHg=relative * 760.0,
                    relative_pressure=relative,
                    raw_internal_cm3_stp=quantity * sample.sample_mass_g if sample.sample_mass_g else quantity,
                    saturation_pressure_mmHg=760.0,
                    elapsed_seconds=None,
                    quantity_adsorbed_cm3_g_stp=quantity,
                    quantity_adsorbed_mmol_g=quantity / CM3_STP_PER_MMOL,
                )
            )
        return IsothermTable(points=points, source=f"quantachrome_text:{sheet.name}") if points else None

    def _parse_bsd_isotherm(self, workbook: ExcelWorkbook) -> IsothermTable | None:
        if not _is_bsd_workbook(workbook):
            return None
        for sheet in workbook.sheets:
            table_position = self._find_bsd_isotherm_table(sheet)
            if table_position is None:
                continue
            header_row, columns = table_position
            # Older BSD-PS (FWR) reports list P in bar and have no Serial/P0 columns.
            legacy_layout = "pressure_bar" in columns
            legacy_p0_pa = None
            if legacy_layout:
                legacy_p0_bar = _bsd_legacy_saturation_pressure_bar(sheet)
                legacy_p0_pa = legacy_p0_bar * 1.0e5 if legacy_p0_bar else None
            raw_rows: list[dict[str, Any]] = []
            invalid_streak = 0
            for row_index in range(header_row + 1, sheet.nrows):
                relative = _number(sheet.cell(row_index, columns["relative_pressure"]))
                quantity = _number(sheet.cell(row_index, columns["quantity"]))
                if legacy_layout:
                    serial = float(len(raw_rows) + 1)
                    pressure_bar = _number(sheet.cell(row_index, columns["pressure_bar"]))
                    pressure_pa = pressure_bar * 1.0e5 if pressure_bar is not None else None
                    p0_pa = legacy_p0_pa
                    if p0_pa is None and pressure_pa is not None and relative:
                        p0_pa = pressure_pa / relative
                else:
                    serial = _number(sheet.cell(row_index, columns["serial"]))
                    pressure_pa = _number(sheet.cell(row_index, columns["pressure_pa"]))
                    p0_pa = _number(sheet.cell(row_index, columns["p0_pa"]))
                if serial is None or pressure_pa is None or p0_pa is None or relative is None or quantity is None:
                    if raw_rows:
                        invalid_streak += 1
                        if invalid_streak >= 3:
                            break
                    continue
                invalid_streak = 0
                elapsed_seconds = None
                elapsed_col = columns.get("elapsed")
                if elapsed_col is not None:
                    elapsed_seconds = _elapsed_display_seconds(sheet.cell(row_index, elapsed_col))
                raw_rows.append(
                    {
                        "relative": relative,
                        "absolute_mmHg": pressure_pa * KPA_TO_MMHG / 1000.0,
                        "saturation_mmHg": p0_pa * KPA_TO_MMHG / 1000.0,
                        "quantity": quantity,
                        "elapsed_seconds": elapsed_seconds,
                    }
                )
            if not raw_rows:
                continue
            peak_index = max(range(len(raw_rows)), key=lambda index: raw_rows[index]["relative"])
            points = []
            for index, row in enumerate(raw_rows):
                quantity = float(row["quantity"])
                points.append(
                    IsothermPoint(
                        index=index,
                        phase="adsorption" if index <= peak_index else "desorption",
                        record_rel_offset=0,
                        absolute_pressure_mmHg=float(row["absolute_mmHg"]),
                        relative_pressure=float(row["relative"]),
                        raw_internal_cm3_stp=quantity,
                        saturation_pressure_mmHg=float(row["saturation_mmHg"]),
                        elapsed_seconds=row["elapsed_seconds"],
                        quantity_adsorbed_cm3_g_stp=quantity,
                        quantity_adsorbed_mmol_g=quantity / CM3_STP_PER_MMOL,
                    )
                )
            return IsothermTable(points=points, source=f"bsd:{sheet.name}")
        return None

    @staticmethod
    def _find_bsd_isotherm_table(sheet: SheetGrid) -> tuple[int, dict[str, int]] | None:
        for row_index in range(sheet.nrows):
            headers = [_normalize_header(sheet.cell(row_index, column_index)) for column_index in range(sheet.ncols)]
            columns: dict[str, int] = {}
            for column_index, header in enumerate(headers):
                compact = header.replace(" ", "")
                if compact == "serial":
                    columns["serial"] = column_index
                elif "p/(pa)" in compact or compact == "p(pa)":
                    columns["pressure_pa"] = column_index
                elif compact in {"p/bar", "p/(bar)", "p(bar)"}:
                    columns["pressure_bar"] = column_index
                elif "p0/(pa)" in compact or compact == "p0(pa)":
                    columns["p0_pa"] = column_index
                elif compact in {"p/p0", "p/po"}:
                    columns["relative_pressure"] = column_index
                elif "v/(cm3/g.stp)" in compact or "∑v/(cm3/g.stp)" in compact or "v(stp)/(ml/g)" in compact:
                    columns["quantity"] = column_index
                elif compact in {"t/(h:m)", "t(s)"}:
                    columns["elapsed"] = column_index
            required = {"serial", "pressure_pa", "p0_pa", "relative_pressure", "quantity"}
            if required.issubset(columns):
                columns.pop("pressure_bar", None)
                return row_index, columns
            legacy_required = {"pressure_bar", "relative_pressure", "quantity"}
            if legacy_required.issubset(columns) and "pressure_pa" not in columns:
                return row_index, columns
        return None

    def _parse_micromeritics_flex_report_isotherm(
        self,
        workbook: ExcelWorkbook,
        sample: SampleInfo,
    ) -> IsothermTable | None:
        if not _is_micromeritics_flex_workbook(workbook):
            return None
        sheet = next((item for item in workbook.sheets if item.name == "Isotherm Tabular Report"), None)
        if sheet is None:
            return None
        return self._micromeritics_tabular_isotherm(sheet, sample, f"micromeritics_flex_report:{sheet.name}")

    def _parse_micromeritics_report_block_isotherm(
        self,
        workbook: ExcelWorkbook,
        sample: SampleInfo,
    ) -> IsothermTable | None:
        """MicroActive export with every report side by side on one sheet (ASAP 2460 3.01).

        Each report is a block of columns whose title sits in one row and whose
        right edge is a "|" column.  The "Isotherm Tabular Report" block has the
        same Relative Pressure / Quantity Adsorbed / Saturation Pressure table as
        the separate-sheet Flex report.
        """
        for sheet in workbook.sheets:
            block = _report_block(sheet, "Isotherm Tabular Report")
            if block is None:
                continue
            title_row, first_column, end_column = block
            grid = SheetGrid(sheet.name, [list(row[first_column:end_column]) for row in sheet.values[title_row:]])
            table = self._micromeritics_tabular_isotherm(grid, sample, f"micromeritics_report_block:{sheet.name}")
            if table is not None:
                return table
        return None

    def _micromeritics_tabular_isotherm(self, sheet: SheetGrid, sample: SampleInfo, source: str) -> IsothermTable | None:
        table_position = self._find_micromeritics_flex_isotherm_table(sheet)
        if table_position is None:
            return None
        header_row, columns = table_position
        saturation_kpa = None
        saturation_col = columns.get("saturation")
        if saturation_col is not None:
            for row_index in range(header_row + 1, min(sheet.nrows, header_row + 8)):
                saturation_kpa = _number(sheet.cell(row_index, saturation_col))
                if saturation_kpa is not None:
                    break

        raw_rows: list[dict[str, float]] = []
        invalid_streak = 0
        for row_index in range(header_row + 1, sheet.nrows):
            relative = _number(sheet.cell(row_index, columns["relative_pressure"]))
            quantity = _number(sheet.cell(row_index, columns["quantity"]))
            row_saturation = _number(sheet.cell(row_index, saturation_col)) if saturation_col is not None else None
            if row_saturation is not None:
                saturation_kpa = row_saturation
            if relative is None or quantity is None:
                if raw_rows:
                    invalid_streak += 1
                    if invalid_streak >= 4:
                        break
                continue
            if not (0.0 < relative < 1.1):
                if raw_rows:
                    break
                continue
            invalid_streak = 0
            absolute_mmHg = relative * saturation_kpa * KPA_TO_MMHG if saturation_kpa is not None else relative * 760.0
            raw_rows.append(
                {
                    "relative": float(relative),
                    "quantity": float(quantity),
                    "absolute_mmHg": float(absolute_mmHg),
                    "saturation_mmHg": float(saturation_kpa * KPA_TO_MMHG) if saturation_kpa is not None else 760.0,
                }
            )
        if not raw_rows:
            return None

        max_relative = max(row["relative"] for row in raw_rows)
        peak_index = max(
            index
            for index, row in enumerate(raw_rows)
            if math.isclose(row["relative"], max_relative, rel_tol=0.0, abs_tol=1e-12)
        )
        points = []
        for index, row in enumerate(raw_rows, start=1):
            quantity = float(row["quantity"])
            points.append(
                IsothermPoint(
                    index=index,
                    phase="adsorption" if index - 1 <= peak_index else "desorption",
                    record_rel_offset=0,
                    absolute_pressure_mmHg=float(row["absolute_mmHg"]),
                    relative_pressure=float(row["relative"]),
                    raw_internal_cm3_stp=quantity * sample.sample_mass_g if sample.sample_mass_g else quantity,
                    saturation_pressure_mmHg=float(row["saturation_mmHg"]),
                    elapsed_seconds=None,
                    quantity_adsorbed_cm3_g_stp=quantity,
                    quantity_adsorbed_mmol_g=quantity / CM3_STP_PER_MMOL,
                )
            )
        return IsothermTable(points=points, source=source)

    @staticmethod
    def _find_micromeritics_flex_isotherm_table(sheet: SheetGrid) -> tuple[int, dict[str, int]] | None:
        for row_index in range(sheet.nrows):
            headers = [_normalize_header(sheet.cell(row_index, column_index)) for column_index in range(sheet.ncols)]
            columns: dict[str, int] = {}
            for column_index, header in enumerate(headers):
                compact = header.replace(" ", "")
                if _is_relative_pressure_header(header):
                    columns["relative_pressure"] = column_index
                elif "quantityadsorbed" in compact and "cm3/gstp" in compact:
                    columns["quantity"] = column_index
                elif "saturationpressure" in compact and "kpa" in compact:
                    columns["saturation"] = column_index
            if {"relative_pressure", "quantity"}.issubset(columns):
                return row_index, columns
        return None

    def _parse_micromeritics_isotherm(self, workbook: ExcelWorkbook, sample: SampleInfo) -> IsothermTable | None:
        for sheet in workbook.sheets:
            table_position = self._find_micromeritics_table(sheet)
            if table_position is None:
                continue
            header_row, columns, pressure_to_mmhg, quantity_to_cm3 = table_position
            saturation_to_mmhg = columns.get("saturation_factor", pressure_to_mmhg)
            table_saturation = None
            raw_rows: list[dict[str, Any]] = []
            invalid_streak = 0
            for row_index in range(header_row + 1, sheet.nrows):
                relative = _number(sheet.cell(row_index, columns["relative"]))
                absolute = _number(sheet.cell(row_index, columns["absolute"]))
                quantity = _number(sheet.cell(row_index, columns["quantity"]))
                elapsed_seconds = (
                    _elapsed_display_seconds(sheet.cell(row_index, columns["elapsed"]), columns.get("elapsed_h_min", False))
                    if "elapsed" in columns else None
                )
                saturation = _number(sheet.cell(row_index, columns["saturation"])) if "saturation" in columns else None
                # Runs with one saturation pressure print it once, on a row of its own above the
                # points; it applies to the points below until another value appears.
                if saturation is not None:
                    table_saturation = saturation
                else:
                    saturation = table_saturation
                if relative is None or absolute is None or quantity is None:
                    if raw_rows:
                        invalid_streak += 1
                        if invalid_streak >= 5:
                            break
                    continue
                invalid_streak = 0
                raw_rows.append(
                    {
                        "relative": relative,
                        "absolute": absolute * pressure_to_mmhg,
                        "quantity": quantity * quantity_to_cm3,
                        "elapsed_seconds": elapsed_seconds,
                        "saturation": saturation * saturation_to_mmhg if saturation is not None else None,
                    }
                )
            if not raw_rows:
                continue
            peak_index = max(range(len(raw_rows)), key=lambda index: raw_rows[index]["relative"])
            points = []
            for index, row in enumerate(raw_rows):
                quantity = float(row["quantity"])
                points.append(
                    IsothermPoint(
                        index=index,
                        phase="adsorption" if index <= peak_index else "desorption",
                        record_rel_offset=0,
                        absolute_pressure_mmHg=float(row["absolute"]),
                        relative_pressure=float(row["relative"]),
                        raw_internal_cm3_stp=quantity * sample.sample_mass_g if sample.sample_mass_g else quantity,
                        saturation_pressure_mmHg=row["saturation"],
                        elapsed_seconds=row["elapsed_seconds"],
                        quantity_adsorbed_cm3_g_stp=quantity,
                        quantity_adsorbed_mmol_g=quantity / CM3_STP_PER_MMOL,
                    )
                )
            return IsothermTable(points=points, source=f"micromeritics:{sheet.name}")
        return None

    @staticmethod
    def _find_micromeritics_table(sheet: SheetGrid) -> tuple[int, dict[str, Any], float, float] | None:
        """Header row, columns by title, and the factors to mmHg and cm3(STP)/g.

        The columns are taken from their titles, not from fixed positions: reports insert
        "Weight %" after the quantity, or an untitled column before it, and print pressures in
        mmHg, kPa or mbar and quantities in cm3/g STP or mmol/g as chosen in the instrument
        software. A table whose units are not recognised is not read (rather than read wrongly).
        """
        for row_index in range(sheet.nrows):
            for column_index in range(sheet.ncols - 2):
                if "relative pressure" not in _normalize_header(sheet.cell(row_index, column_index)):
                    continue
                if "absolute pressure" not in _normalize_header(sheet.cell(row_index, column_index + 1)):
                    continue
                columns: dict[str, Any] = {"relative": column_index, "absolute": column_index + 1}
                pressure_to_mmhg = _pressure_unit_to_mmhg(sheet.cell(row_index, column_index + 1))
                quantity_to_cm3 = None
                for column in range(column_index + 2, min(sheet.ncols, column_index + 8)):
                    cell = sheet.cell(row_index, column)
                    header = _normalize_header(cell)
                    if _text(cell).strip() == "|" or "relative pressure" in header:
                        break
                    if "quantity adsorbed" in header and "quantity" not in columns:
                        columns["quantity"] = column
                        quantity_to_cm3 = _quantity_unit_to_cm3_g(cell)
                    elif "elapsed time" in header and "elapsed" not in columns:
                        columns["elapsed"] = column
                        columns["elapsed_h_min"] = "h:min" in header
                    elif "saturation pressure" in header and "saturation" not in columns:
                        factor = _pressure_unit_to_mmhg(cell)
                        if factor is not None:
                            columns["saturation"] = column
                            columns["saturation_factor"] = factor
                if "quantity" in columns and pressure_to_mmhg is not None and quantity_to_cm3 is not None:
                    return row_index, columns, pressure_to_mmhg, quantity_to_cm3
        return None

    @staticmethod
    def _parse_started_time(labels: dict[str, Any]) -> tuple[int, str]:
        started = _first_label(labels, "started", "开始时间", "测试开始时间")
        if started:
            return _timestamp_pair(started)
        analysis_date = _first_label(labels, "analysis date")
        analysis_time = _first_label(labels, "analysis time")
        combined = _combine_date_time(analysis_date, analysis_time)
        return _timestamp_pair(combined) if combined else (0, "")

    @staticmethod
    def _parse_completed_time(labels: dict[str, Any]) -> tuple[int, str]:
        return _timestamp_pair(_first_label(labels, "completed", "结束时间", "测试结束时间"))

    @staticmethod
    def _parse_report_time(labels: dict[str, Any]) -> tuple[int, str]:
        return _timestamp_pair(_first_label(labels, "report time"))

    @staticmethod
    def _add_report_values(labels: dict[str, Any], method_options: dict[str, Any]) -> None:
        mappings = {
            "bet surface area": "excel_bet_surface_area_m2_g",
            "langmuir surface area": "excel_langmuir_surface_area_m2_g",
            "t-plot micropore area": "excel_t_plot_micropore_area_m2_g",
            "t-plot external surface area": "excel_t_plot_external_surface_area_m2_g",
            "t-plot micropore volume": "excel_t_plot_micropore_volume_cm3_g",
        }
        for label, option_key in mappings.items():
            value = _number(_first_label(labels, label))
            if value is not None:
                method_options[option_key] = value
                method_options["official_fit_value_usage"] = "validation_only"

    @staticmethod
    def _add_bet_fit_range(workbook: ExcelWorkbook, method_options: dict[str, Any]) -> None:
        if "stored_bet_pressure_min" in method_options and "stored_bet_pressure_max" in method_options:
            return
        bsd_range = _bsd_bet_pressure_range(workbook)
        if bsd_range is not None:
            p_min, p_max, source = bsd_range
            method_options["stored_bet_pressure_min"] = p_min
            method_options["stored_bet_pressure_max"] = p_max
            method_options["excel_bet_range_source"] = source
            method_options["official_fit_range_usage"] = "validation_only"
            return
        fit_range = _bet_fit_pressure_range(workbook)
        if fit_range is None:
            return
        p_min, p_max, source = fit_range
        method_options["stored_bet_pressure_min"] = p_min
        method_options["stored_bet_pressure_max"] = p_max
        method_options["excel_bet_range_source"] = source
        method_options["official_fit_range_usage"] = "validation_only"

    @staticmethod
    def _add_bsd_report_values(workbook: ExcelWorkbook, method_options: dict[str, Any]) -> None:
        if not _is_bsd_workbook(workbook):
            return
        method_options["bsd_excel_import"] = True
        method_options["bsd_bjh_thickness_method"] = "halsey"
        method_options["bsd_bjh_kelvin_factor_nm"] = 0.954853
        for sheet in workbook.sheets:
            title = sheet.name
            if "BET" in title:
                _update_from_label_pairs(
                    sheet,
                    method_options,
                    {
                        "斜率a": "bsd_bet_slope",
                        "截距b": "bsd_bet_intercept",
                        "相关系数r": "bsd_bet_r",
                        "BET常数C": "bsd_bet_c_constant",
                        "BET常数c": "bsd_bet_c_constant",
                        "单层吸附量Vm": "bsd_bet_monolayer_capacity_cm3_g_stp",
                        "BET比表面积": "excel_bet_surface_area_m2_g",
                    },
                )
                if "excel_bet_surface_area_m2_g" not in method_options:
                    legacy_bet_area = _bsd_legacy_bet_surface_area(sheet)
                    if legacy_bet_area is not None:
                        method_options["excel_bet_surface_area_m2_g"] = legacy_bet_area
            elif "Langmuir" in title:
                _update_from_label_pairs(
                    sheet,
                    method_options,
                    {
                        "斜率a": "bsd_langmuir_slope",
                        "截距b": "bsd_langmuir_intercept",
                        "相关系数r": "bsd_langmuir_r",
                        "常数C": "bsd_langmuir_c_constant",
                        "常数c": "bsd_langmuir_c_constant",
                        "单层吸附量Vm": "bsd_langmuir_monolayer_capacity_cm3_g_stp",
                        "Langmuir比表面积": "excel_langmuir_surface_area_m2_g",
                    },
                )
                langmuir_range = _bsd_range_from_label(sheet, "P取点范围/kPa")
                if langmuir_range is not None:
                    method_options["bsd_langmuir_pressure_min_kpa"] = langmuir_range[0]
                    method_options["bsd_langmuir_pressure_max_kpa"] = langmuir_range[1]
                    method_options["official_fit_range_usage"] = "validation_only"
            elif "T-Plot" in title or "T-plot" in title:
                _update_from_label_pairs(
                    sheet,
                    method_options,
                    {
                        "斜率a": "bsd_t_plot_slope",
                        "截距b": "bsd_t_plot_intercept",
                        "相关系数r": "bsd_t_plot_r",
                        "T-Plot微孔容积": "excel_t_plot_micropore_volume_cm3_g",
                        "T-Plot微孔比表面积": "excel_t_plot_micropore_area_m2_g",
                        "T-Plot外比表面积": "excel_t_plot_external_surface_area_m2_g",
                        "微孔容积/": "excel_t_plot_micropore_volume_cm3_g",
                        "微孔比表面积/": "excel_t_plot_micropore_area_m2_g",
                        "外比表面积/": "excel_t_plot_external_surface_area_m2_g",
                    },
                )
                t_range = _bsd_range_from_label(sheet, "P/P0取点范围")
                if t_range is not None:
                    method_options["bsd_t_plot_pressure_min"] = t_range[0]
                    method_options["bsd_t_plot_pressure_max"] = t_range[1]
                    method_options["official_fit_range_usage"] = "validation_only"
            elif "BJH" in title:
                phase_key = "adsorption" if "吸附" in title else "desorption" if "脱附" in title else "unknown"
                prefix = f"bsd_bjh_{phase_key}"
                _update_from_label_pairs(
                    sheet,
                    method_options,
                    {
                        "BJH累积孔容积": f"{prefix}_pore_volume_cm3_g",
                        "BJH平均孔直径": f"{prefix}_average_diameter_nm",
                        "累计孔面积S": f"{prefix}_pore_area_m2_g",
                        "累积孔容积V": f"{prefix}_pore_volume_cm3_g",
                        "平均孔直径/": f"{prefix}_average_diameter_nm",
                        "累积孔面积S": f"{prefix}_pore_area_m2_g",
                        "最可几孔直径": f"{prefix}_mode_diameter_nm",
                        "D10孔直径": f"{prefix}_d10_nm",
                        "D50孔直径": f"{prefix}_d50_nm",
                        "D90孔直径": f"{prefix}_d90_nm",
                        "D99孔直径": f"{prefix}_d99_nm",
                    },
                )
                table_rows = _bsd_bjh_table_rows(sheet, phase_key)
                if table_rows:
                    method_options["official_bjh_table_usage"] = "validation_only"
                    method_options[f"{prefix}_rows"] = table_rows
        if any(
            key in method_options
            for key in (
                "excel_bet_surface_area_m2_g",
                "excel_langmuir_surface_area_m2_g",
                "excel_t_plot_micropore_volume_cm3_g",
                "excel_t_plot_micropore_area_m2_g",
                "excel_t_plot_external_surface_area_m2_g",
            )
        ):
            method_options["official_fit_value_usage"] = "validation_only"

    @staticmethod
    def _add_jwgb_report_values(workbook: ExcelWorkbook, method_options: dict[str, Any]) -> None:
        if not _is_jwgb_workbook(workbook):
            return
        method_options["jwgb_excel_import"] = True
        method_options["vendor_bjh_thickness_method"] = "halsey"
        method_options["vendor_bjh_correction"] = "standard"
        method_options["vendor_bjh_smooth_derivative"] = False
        method_options["jwgb_t_plot_thickness_method"] = "harkins_jura"
        method_options["jwgb_bjh_thickness_method"] = "halsey"
        method_options["jwgb_bjh_kelvin_factor_nm"] = 0.954853
        method_options["official_fit_value_usage"] = "validation_only"
        method_options["official_fit_range_usage"] = "vendor_default_from_excel_fit_tables"
        method_options["use_official_excel_fit_ranges"] = True

        info = _jwgb_info_labels(workbook)
        mapping = {
            "单点BET比表面积在P/Po为0.20000": "jwgb_single_point_bet_surface_area_m2_g",
            "BET Surface Area": "excel_bet_surface_area_m2_g",
            "Langmuir比表面分析设置": "excel_langmuir_surface_area_m2_g",
            "t-Plot Micropore Area": "excel_t_plot_micropore_area_m2_g",
            "t-Plot External Surface Area": "excel_t_plot_external_surface_area_m2_g",
            "BJH Adsorption Cumulative Surface Area": "jwgb_bjh_adsorption_cumulative_area_m2_g",
            "BJH Desorption Cumulative Surface Area": "jwgb_bjh_desorption_cumulative_area_m2_g",
            "吸附总孔体积在P/Po为0.99000": "jwgb_total_pore_volume_cm3_g",
            "t-Plot Micropore Volume": "excel_t_plot_micropore_volume_cm3_g",
            "BJH Adsorption Cumulative Volume": "jwgb_bjh_adsorption_cumulative_volume_cm3_g",
            "BJH Desorption Cumulative Volume": "jwgb_bjh_desorption_cumulative_volume_cm3_g",
            "Average Pore Diameter (4V/A)": "jwgb_average_pore_diameter_4v_a_nm",
            "BJH Adsorption Average Pore Diameter (4V/A)": "jwgb_bjh_adsorption_average_diameter_4v_a_nm",
            "BJH Adsorption Most Frequent Pore Diameter (dV/dD)": "jwgb_bjh_adsorption_mode_diameter_dv_dD_nm",
            "BJH Desorption Average Pore Diameter (4V/A)": "jwgb_bjh_desorption_average_diameter_4v_a_nm",
            "BJH Desorption Most Frequent Pore Diameter (dV/dD)": "jwgb_bjh_desorption_mode_diameter_dv_dD_nm",
        }
        for label, option_key in mapping.items():
            value = _number(info.get(label))
            if value is not None:
                method_options[option_key] = value

        for sheet_name, prefix in (
            ("BET Surface Area", "bet"),
            ("Langmuir Surface Area", "langmuir"),
            ("t-Plot ", "t_plot"),
        ):
            fit_range = _jwgb_fit_pressure_range(workbook, sheet_name)
            if fit_range is None:
                continue
            p_min, p_max, ids = fit_range
            method_options[f"stored_{prefix}_pressure_min"] = p_min
            method_options[f"stored_{prefix}_pressure_max"] = p_max
            method_options[f"excel_{prefix}_range_source"] = f"JWGB {sheet_name} ID rows"
            method_options[f"jwgb_{prefix}_fit_point_ids"] = ids

        for phase in ("adsorption", "desorption"):
            rows = _jwgb_bjh_distribution_rows(workbook, phase)
            if rows:
                method_options["official_bjh_table_usage"] = "validation_only"
                method_options[f"jwgb_bjh_{phase}_rows"] = rows

    @staticmethod
    def _add_quantachrome_text_report_values(workbook: ExcelWorkbook, method_options: dict[str, Any]) -> None:
        if not _is_quantachrome_text_workbook(workbook):
            return
        method_options["quantachrome_excel_import"] = True
        method_options["vendor_bjh_thickness_method"] = "harkins_jura"
        method_options["vendor_bjh_smooth_derivative"] = False
        method_options["quantachrome_bjh_thickness_method"] = "harkins_jura"
        method_options["quantachrome_bjh_table_source"] = "NovaWin text Excel BJH table"
        method_options["official_bjh_table_usage"] = "validation_only"
        for phase in ("adsorption", "desorption"):
            rows = _quantachrome_text_bjh_distribution_rows(workbook, phase)
            if rows:
                method_options[f"quantachrome_bjh_{phase}_rows"] = rows

    @staticmethod
    def _add_micromeritics_flex_report_values(workbook: ExcelWorkbook, method_options: dict[str, Any]) -> None:
        if not _is_micromeritics_flex_workbook(workbook):
            return
        method_options["micromeritics_flex_excel_import"] = True
        method_options["vendor_bjh_thickness_method"] = "harkins_jura"
        method_options["vendor_bjh_correction"] = "faas"
        method_options["vendor_bjh_smooth_derivative"] = False
        method_options["micromeritics_flex_bjh_source"] = "isotherm_recalculation"
        method_options["official_bjh_table_usage"] = "validation_only"

        langmuir_range = _micromeritics_flex_langmuir_range(workbook)
        if langmuir_range is not None:
            method_options["stored_langmuir_pressure_min"] = langmuir_range[0]
            method_options["stored_langmuir_pressure_max"] = langmuir_range[1]
            method_options["excel_langmuir_range_source"] = langmuir_range[2]
            method_options["official_fit_range_usage"] = "validation_only"

        t_plot_range = _micromeritics_flex_t_plot_range(workbook)
        if t_plot_range is not None:
            method_options["stored_t_plot_pressure_min"] = t_plot_range[0]
            method_options["stored_t_plot_pressure_max"] = t_plot_range[1]
            method_options["excel_t_plot_range_source"] = t_plot_range[2]
            method_options["official_fit_range_usage"] = "validation_only"

    @staticmethod
    def _add_micromeritics_report_block_values(
        workbook: ExcelWorkbook, result: TriStarResult
    ) -> None:
        """Use printed selections; infer missing settings only after this report verifies them."""
        from .analysis import langmuir_analysis

        method_options = result.method_options
        method_options["micromeritics_report_block_excel_import"] = True
        method_options["use_official_excel_fit_ranges"] = True
        method_options["official_fit_range_usage"] = "vendor_report_selection"
        micromeritics = method_options.get("instrument_manufacturer") == "Micromeritics"
        if micromeritics:
            # Same measured-point rule as the supported Micromeritics SMP families.
            method_options["single_point_bet_method"] = "nearest_measured_point"
            method_options["single_point_bet_method_source"] = "recognized Micromeritics instrument"

        for method in ("bet", "t_plot", "langmuir"):
            selection = _report_block_fit_selection(workbook, result.isotherm, method)
            if selection is None:
                continue
            selected, source = selection
            method_options[f"excel_report_{method}_point_indices"] = [point.index for point in selected]
            bounds_points = selected or [point for point in result.isotherm if point.phase == "adsorption"]
            if bounds_points:
                # An explicit empty/unresolvable selection stays empty in analysis;
                # the envelope only supplies a UI range, never replacement points.
                pressures = [float(point.relative_pressure) for point in bounds_points]
                method_options[f"stored_{method}_pressure_min"] = min(pressures)
                method_options[f"stored_{method}_pressure_max"] = max(pressures)
            method_options[f"excel_{method}_range_source"] = source

        if micromeritics and "excel_report_langmuir_point_indices" not in method_options:
            adsorption = [float(point.relative_pressure) for point in result.isotherm if point.phase == "adsorption"]
            expected = method_options.get("excel_langmuir_surface_area_m2_g")
            if len(adsorption) >= 3 and expected is not None:
                fit = langmuir_analysis(result, min(adsorption), max(adsorption))
                if _report_value_matches(fit.surface_area_m2_g, expected, absolute=5e-5):
                    method_options["stored_langmuir_pressure_min"] = min(adsorption)
                    method_options["stored_langmuir_pressure_max"] = max(adsorption)
                    method_options["excel_langmuir_range_source"] = (
                        "inferred all adsorption points; verified against this report's Langmuir summary"
                    )

        if micromeritics:
            _add_report_block_pore_settings(workbook, result)

    @staticmethod
    def _add_micromeritics_dh_report_values(workbook: ExcelWorkbook, method_options: dict[str, Any]) -> None:
        rows_by_phase: dict[str, list[dict[str, float]]] = {}
        for phase in ("adsorption", "desorption"):
            rows = _micromeritics_dh_distribution_rows(workbook, phase)
            if rows:
                rows_by_phase[phase] = rows
        if not rows_by_phase:
            return

        method_options["official_dh_table_usage"] = "validation_only"
        method_options["vendor_dh_thickness_method"] = "harkins_jura" if _is_micromeritics_flex_workbook(workbook) else "reference"
        method_options["vendor_dh_smooth_derivative"] = False
        method_options["micromeritics_dh_table_source"] = "Micromeritics Excel Dollimore-Heal table"
        if _is_micromeritics_flex_workbook(workbook):
            method_options["micromeritics_flex_dh_source"] = "official_excel_table"
        else:
            method_options["micromeritics_tristar_dh_source"] = "official_excel_table"
        for phase, rows in rows_by_phase.items():
            method_options[f"micromeritics_dh_{phase}_rows"] = rows


def _read_workbook(path: Path) -> ExcelWorkbook:
    suffix = path.suffix.lower()
    if suffix == ".xls":
        return _read_xls(path)
    if suffix in {".xlsx", ".xlsm"}:
        return _read_xlsx(path)
    raise ExcelParseError(f"Unsupported Excel extension: {path.suffix}")


def _read_xls(path: Path) -> ExcelWorkbook:
    try:
        import xlrd
    except ModuleNotFoundError as exc:  # pragma: no cover - dependency guard
        raise ExcelParseError("Reading .xls files requires xlrd. Please run: python -m pip install xlrd") from exc
    try:
        book = xlrd.open_workbook(str(path), on_demand=True)
    except Exception as exc:
        raise ExcelParseError(f"Unsupported or corrupt .xls workbook: {path}") from exc
    sheets = []
    try:
        for sheet in book.sheets():
            rows = []
            for row_index in range(sheet.nrows):
                values = []
                for column_index in range(sheet.ncols):
                    cell = sheet.cell(row_index, column_index)
                    if cell.ctype == xlrd.XL_CELL_EMPTY:
                        values.append(None)
                    elif cell.ctype == xlrd.XL_CELL_DATE:
                        values.append(_xlrd_datetime(cell.value, book.datemode))
                    else:
                        values.append(cell.value)
                rows.append(values)
            sheets.append(SheetGrid(name=sheet.name, values=rows))
    finally:
        # An on-demand workbook keeps the file mapped until released (Windows then
        # refuses to delete, rename or overwrite the imported file).
        book.release_resources()
    if not sheets:
        raise ExcelParseError(f"Workbook has no sheets: {path}")
    return ExcelWorkbook(sheets=sheets)


def _read_xlsx(path: Path) -> ExcelWorkbook:
    try:
        from openpyxl import load_workbook
    except ModuleNotFoundError as exc:  # pragma: no cover - dependency guard
        raise ExcelParseError("Reading .xlsx/.xlsm files requires openpyxl. Please run: python -m pip install openpyxl") from exc
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            book = load_workbook(path, data_only=True, read_only=True)
    except Exception as exc:
        raise ExcelParseError(f"Unsupported or corrupt .xlsx/.xlsm workbook: {path}") from exc
    sheets = []
    try:
        for worksheet in book.worksheets:
            rows = [list(row) for row in worksheet.iter_rows(values_only=True)]
            if len(rows) <= 1 and max((len(row) for row in rows), default=0) <= 1:
                # Some writers declare <dimension ref="A1"/> for a full sheet; the read-only
                # reader then stops at A1. Ignore the declared size and read the rows themselves.
                worksheet.reset_dimensions()
                rows = [list(row) for row in worksheet.iter_rows(values_only=True)]
            sheets.append(SheetGrid(name=worksheet.title, values=rows))
    finally:
        # A read-only workbook keeps the file open until closed (Windows then
        # refuses to delete, rename or overwrite the imported file).
        book.close()
    if not sheets:
        raise ExcelParseError(f"Workbook has no sheets: {path}")
    return ExcelWorkbook(sheets=sheets)


def _xlrd_datetime(value: float, datemode: int) -> Any:
    try:
        import xlrd

        moment = xlrd.xldate_as_datetime(value, datemode)
    except Exception:
        return value
    if 0 <= value < 1:
        return moment.time().replace(microsecond=0)
    if moment.time() == time(0, 0):
        return moment.date()
    return moment.replace(microsecond=0)


def _collect_labels(sheets: list[SheetGrid]) -> dict[str, Any]:
    labels: dict[str, Any] = {}
    for sheet in sheets:
        for row in sheet.values:
            for column_index, value in enumerate(row):
                label = _label_key(value)
                if not _is_label(label, value):
                    continue
                label_value = _scan_label_value(row, column_index)
                if label_value in (None, ""):
                    continue
                labels.setdefault(label, label_value)
    return labels


def _add_quantachrome_text_labels(workbook: ExcelWorkbook, labels: dict[str, Any]) -> None:
    if not _is_quantachrome_text_workbook(workbook):
        return
    for text in _quantachrome_text_lines(workbook):
        sample = re.search(r"\bSample ID:\s*(.*?)\s+Filename:", text, re.IGNORECASE)
        if sample:
            labels.setdefault("sample", sample.group(1).strip())
        filename = re.search(r"\bFilename:\s*(\S+)", text, re.IGNORECASE)
        if filename:
            labels.setdefault("file", filename.group(1).strip())
        operator = re.search(r"\bOperator:\s*(\S+)", text, re.IGNORECASE)
        if operator:
            labels.setdefault("operator", operator.group(1).strip())
        sample_mass = re.search(r"\bSample weight:\s*([0-9.+\-Ee]+)\s*g\b", text, re.IGNORECASE)
        if sample_mass:
            labels.setdefault("sample mass", sample_mass.group(1))
        completed = re.search(r"\bEnd of run:\s*([0-9/: -]+?)\s+Instrument:", text, re.IGNORECASE)
        if completed:
            labels.setdefault("completed", completed.group(1).strip())
        analysis_gas = re.search(
            r"\bAnalysis gas:\s*(.*?)\s+Bath Temp:\s*([0-9.+\-Ee]+)\s*K\b",
            text,
            re.IGNORECASE,
        )
        if analysis_gas:
            labels.setdefault("analysis adsorptive", analysis_gas.group(1).strip())
            labels.setdefault("analysis bath temp", f"{analysis_gas.group(2)} K")
        properties = re.search(
            r"\bMolec\.\s*Wt\.:\s*([0-9.+\-Ee]+)\s+Cross Section:\s*([0-9.+\-Ee]+).*?"
            r"Liquid Density:\s*([0-9.+\-Ee]+)\s*g/cc",
            text,
            re.IGNORECASE,
        )
        if properties:
            molecular_weight = float(properties.group(1))
            cross_section_angstrom2 = float(properties.group(2))
            liquid_density = float(properties.group(3))
            labels.setdefault("molecular cross-sectional area", cross_section_angstrom2 / 100.0)
            if liquid_density > 0.0:
                density_factor = (molecular_weight / liquid_density) / (CM3_STP_PER_MMOL * 1000.0)
                labels.setdefault("density conversion factor", density_factor)
    if "quantachrome novawin" in "\n".join(_quantachrome_text_lines(workbook)).lower():
        labels.setdefault("adsorptive", labels.get("analysis adsorptive", "Nitrogen"))


def _add_jwgb_labels(workbook: ExcelWorkbook, labels: dict[str, Any]) -> None:
    if not _is_jwgb_workbook(workbook):
        return
    info = _jwgb_info_labels(workbook)
    label_mapping = {
        "送样单位": "submitter",
        "样品名称": "sample",
        "样品编号": "bar code",
        "吸附质": "adsorptive",
        "质量": "sample mass",
        "开始时间": "started",
        "结束时间": "completed",
        "BET Surface Area": "bet surface area",
        "Langmuir比表面分析设置": "langmuir surface area",
        "t-Plot Micropore Area": "t-plot micropore area",
        "t-Plot External Surface Area": "t-plot external surface area",
        "t-Plot Micropore Volume": "t-plot micropore volume",
    }
    for source, target in label_mapping.items():
        value = info.get(source)
        if value not in (None, ""):
            labels.setdefault(target, value)
    if "adsorptive" in labels and "analysis adsorptive" not in labels:
        labels["analysis adsorptive"] = labels["adsorptive"]


def _scan_label_value(row: list[Any], column_index: int) -> Any:
    for offset in range(1, 5):
        index = column_index + offset
        if index >= len(row):
            return None
        candidate = row[index]
        if _is_separator(candidate):
            return None
        if _is_blank(candidate):
            continue
        if _is_label(_label_key(candidate), candidate):
            return None
        return candidate
    return None


KNOWN_LABELS = {
    "adsorptive",
    "adsorption temperature",
    "analysis adsorptive",
    "analysis bath temp",
    "analysis bath temp.",
    "analysis date",
    "analysis free space",
    "analysis time",
    "automatic degas",
    "bar code",
    "cold free space",
    "comment",
    "completed",
    "data file",
    "density conversion factor",
    "equilibration interval",
    "file",
    "free space",
    "langmuir surface area",
    "molecular cross-sectional area",
    "molecular diameter",
    "operator",
    "report time",
    "sample",
    "sample density",
    "sample mass",
    "sample weight/g",
    "saturation vapor pressure",
    "started",
    "submitter",
    "t-plot external surface area",
    "t-plot micropore area",
    "t-plot micropore volume",
    "warm free space",
}


def _is_label(label: str, value: Any) -> bool:
    text = _as_clean_string(value)
    return bool(label) and (text.endswith(":") or label in KNOWN_LABELS)


def _label_key(value: Any) -> str:
    text = _as_clean_string(value).replace("：", ":")
    text = re.sub(r"\s+", " ", text).strip()
    text = text.rstrip(":").strip()
    return text.lower()


def _detect_instrument(workbook: ExcelWorkbook) -> dict[str, Any]:
    texts = list(workbook.text_values())
    joined = "\n".join(texts[:500])
    lower = joined.lower()

    def first_contains(pattern: str) -> str:
        regex = re.compile(pattern, re.IGNORECASE)
        return next((text for text in texts if regex.search(text)), "")

    if "bsd-660" in lower or "贝士德" in joined or "bsd instrument" in lower:
        model = first_contains(r"BSD-660[^\s]*")
        if not model:
            model_match = next(
                (match for match in (re.search(r"BSD-[0-9A-Za-z]+", text) for text in texts) if match),
                None,
            )
            model = model_match.group(0) if model_match else "BSD-660"
        version = first_contains(r"V\.\d+(?:\.\d+)+(?:\s+Date\s+\d{2}\.\d{2}\.\d{2})?")
        if not version:
            version = _bsd_legacy_software_version(workbook)
        return {
            "instrument_manufacturer": "BSD",
            "instrument_model": model,
            "instrument_software": version,
        }
    if _is_jwgb_workbook(workbook):
        return {
            "instrument_manufacturer": "JWGB",
            "instrument_model": "JWGB surface area and porosity analyzer",
            "instrument_software": "JWGB Excel export",
        }
    if "microactive for tristar ii plus" in lower:
        software = first_contains(r"MicroActive for TriStar II Plus")
        return {
            "instrument_manufacturer": "Micromeritics",
            "instrument_model": "TriStar II Plus",
            "instrument_software": software,
        }
    if re.search(r"\bflex\s+\d+(?:\.\d+)+", lower) and re.search(r"\b3500\b", lower):
        software = first_contains(r"\bFlex\s+\d+(?:\.\d+)+")
        return {
            "instrument_manufacturer": "Micromeritics",
            "instrument_model": "3Flex 3500",
            "instrument_software": software,
        }
    if "tristar ii 3020" in lower:
        software = first_contains(r"TriStar II 3020")
        return {
            "instrument_manufacturer": "Micromeritics",
            "instrument_model": "TriStar II 3020",
            "instrument_software": software,
        }
    if "asap 2460" in lower:
        software = first_contains(r"ASAP 2460")
        return {
            "instrument_manufacturer": "Micromeritics",
            "instrument_model": "ASAP 2460",
            "instrument_software": software,
        }
    if "asap 2020 plus" in lower:
        software = first_contains(r"ASAP 2020 Plus")
        return {
            "instrument_manufacturer": "Micromeritics",
            "instrument_model": "ASAP 2020 Plus",
            "instrument_software": software,
        }
    if "belmaster" in lower:
        software = first_contains(r"BELMaster")
        return {
            "instrument_manufacturer": "MicrotracBEL",
            "instrument_model": "BELMaster",
            "instrument_software": software,
        }
    if "quantachrome" in lower or "autosorb" in lower or "novawin" in lower or "quadrasorb" in lower:
        version = first_contains(r"version\s+\d+(?:\.\d+)+")
        software = f"NovaWin {version}".strip() if version else first_contains(r"Quantachrome|Autosorb|NovaWin")
        model = "QuadraSorb" if "quadrasorb" in lower else "Autosorb"
        return {
            "instrument_manufacturer": "Quantachrome",
            "instrument_model": model,
            "instrument_software": software,
        }
    return {
        "instrument_manufacturer": "",
        "instrument_model": "",
        "instrument_software": "",
    }


def _report_grids(workbook: ExcelWorkbook, titles: Iterable[str]) -> Iterable[SheetGrid]:
    for title in titles:
        for sheet in workbook.sheets:
            block = _report_block(sheet, title)
            if block is not None:
                row, first, end = block
                yield SheetGrid(f"{title}:{sheet.name}", [list(values[first:end]) for values in sheet.values[row:]])


def _report_block_fit_selection(
    workbook: ExcelWorkbook, points: list[IsothermPoint], method: str
) -> tuple[list[IsothermPoint], str] | None:
    titles = {
        "bet": ("BET Report", "BET Surface Area Report", "BET Surface Area Plot"),
        "t_plot": ("t-Plot Report", "t-Plot Tabular Report"),
        "langmuir": ("Langmuir Tabular Report", "Langmuir Report", "Langmuir Surface Area Plot"),
    }[method]
    for grid in _report_grids(workbook, titles):
        for row_index in range(grid.nrows):
            headers = [_normalize_header(grid.cell(row_index, c)) for c in range(grid.ncols)]
            fitted = next((c for c, h in enumerate(headers) if h == "fitted"), None)
            for column, header in enumerate(headers):
                absolute = method == "langmuir" and "pressure" in header and (
                    "kpa" in header or "mmhg" in header or "torr" in header
                )
                if not _is_relative_pressure_header(header) and not absolute:
                    continue
                if method == "bet" and not any(_is_bet_transform_header(h) for h in headers[column + 1:column + 3]):
                    continue
                if method == "t_plot" and fitted is None:
                    continue
                quantity_column = next(
                    (c for c in range(column + 1, min(column + 3, len(headers))) if "quantity adsorbed" in headers[c]),
                    None,
                )
                selected: list[IsothermPoint] = []
                used: set[int] = set()
                seen = False
                blanks = 0
                for data_row in range(row_index + 1, grid.nrows):
                    pressure = _number(grid.cell(data_row, column))
                    if pressure is None:
                        if seen:
                            blanks += 1
                            if blanks >= 2:
                                break
                        continue
                    seen = True
                    blanks = 0
                    if fitted is not None and _as_clean_string(grid.cell(data_row, fitted)) != "*":
                        continue
                    quantity = _number(grid.cell(data_row, quantity_column)) if quantity_column is not None else None
                    matches = []
                    for point in points:
                        if point.phase != "adsorption" or point.index in used:
                            continue
                        value = point.absolute_pressure_mmHg if absolute else point.relative_pressure
                        if value is None:
                            continue
                        if absolute and "kpa" in header:
                            value *= MMHG_TO_KPA
                        if not math.isclose(float(value), pressure, rel_tol=1e-7, abs_tol=1e-10):
                            continue
                        if quantity is not None and not math.isclose(
                            float(point.quantity_adsorbed_cm3_g_stp or 0.0), quantity, rel_tol=1e-6, abs_tol=5e-5
                        ):
                            continue
                        matches.append(point)
                    # Ambiguous/unmatched rows cannot safely be turned into a fit range.
                    if len(matches) != 1:
                        return [], f"unresolved explicit selection in {grid.name}"
                    selected.append(matches[0])
                    used.add(matches[0].index)
                if seen:
                    return selected, f"explicit selected rows in {grid.name}"
    return None


_REPORT_NUMBER = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?"
_REPORT_LENGTH_UNIT = r"(?:nm|å|angstroms?)"


def _report_lengths_angstrom(text: str, count: int) -> list[float] | None:
    number = rf"({_REPORT_NUMBER})"
    expression = number if count == 1 else rf"{number}\s*(?:to|-)\s*{number}"
    match = re.fullmatch(rf"\s*{expression}\s*({_REPORT_LENGTH_UNIT})\s*", text.lower())
    if match is None:
        return None
    factor = 10.0 if match[count + 1] == "nm" else 1.0
    values = [float(match[i]) * factor for i in range(1, count + 1)]
    if not all(math.isfinite(v) and v > 0.0 for v in values):
        return None
    return values


def _report_harkins_jura_params(equation: str) -> dict[str, float] | None:
    number = rf"({_REPORT_NUMBER})"
    match = re.fullmatch(
        rf"\s*t\s*=\s*\[\s*{number}\s*/\s*\(\s*{number}\s*-\s*"
        rf"log(?:10)?\s*\(\s*p\s*/\s*p(?:0|o|°|₀)\s*\)\s*\)\s*\]\s*\^\s*{number}\s*",
        equation.lower().replace("−", "-"),
    )
    if match is None:
        return None
    numerator, offset, exponent = (float(v) for v in match.groups())
    if not (1.0 < numerator < 100.0 and 0.0 < offset < 1.0 and 0.0 < exponent <= 1.0):
        return None
    return {"numerator": numerator, "offset": offset, "exponent": exponent}


def _micromeritics_report_block_pore_settings(grid: SheetGrid) -> dict[str, Any] | None:
    """Read only this method/branch's printed, supported options."""
    texts = [[_as_clean_string(value) for value in row] for row in grid.values[1:30]]
    flat = [text for row in texts for text in row if text]
    correction = "faas" if any(text.lower() == "faas correction" for text in flat) else (
        "standard" if any(text.lower() == "standard correction" for text in flat) else None
    )
    params = next((parsed for text in flat if (parsed := _report_harkins_jura_params(text)) is not None), None)
    values = {row[0].rstrip(":").strip().lower(): row[1] for row in texts if len(row) >= 2 and row[0]}
    width = _report_lengths_angstrom(values.get("width range", ""), 2)
    factor = _report_lengths_angstrom(values.get("adsorbate property factor", ""), 1)
    if (correction is None or params is None or not any(text.lower() == "harkins and jura" for text in flat)
            or width is None or factor is None or not width[0] < width[1] <= 1e5 or not 1.0 < factor[0] < 50.0):
        return None
    open_fraction = _number(values.get("fraction of pores open at both ends", 0.0))
    if open_fraction is None or open_fraction != 0.0:
        return None  # the vendor implementation supports closed-end pores only
    settings: dict[str, Any] = {
        "thickness_method": "harkins_jura", "thickness_params": params,
        "kelvin_factor_angstrom": factor[0],
        "diameter_min_angstrom": width[0], "diameter_max_angstrom": width[1],
        "correction": correction, "settings_source": f"printed options in {grid.name}",
    }
    for label in ("relative pressure range", "pressure range (p/p0)", "pressure range (p/p°)"):
        if label not in values:
            continue
        match = re.fullmatch(rf"\s*({_REPORT_NUMBER})\s*(?:to|-)\s*({_REPORT_NUMBER})\s*", values[label])
        if match is None or not 0.0 <= float(match[1]) < float(match[2]) <= 1.0:
            return None
        settings["pressure_range"] = [float(match[1]), float(match[2])]
        settings["pressure_range_source"] = "printed report range"
    return settings


def _report_value_matches(actual: Any, expected: Any, *, absolute: float) -> bool:
    return (isinstance(actual, (int, float)) and isinstance(expected, (int, float))
            and math.isfinite(actual) and math.isfinite(expected) and expected > 0.0
            and math.isclose(actual, expected, rel_tol=2e-5, abs_tol=absolute))


def _report_pore_summary(workbook: ExcelWorkbook, method: str, phase: str) -> dict[str, Any]:
    values: dict[str, Any] = {}
    prefixes = ("bjh",) if method == "bjh" else ("d-h", "dh", "dollimore-heal")
    for grid in _report_grids(workbook, ("Summary Report",)):
        for row_index, row in enumerate(grid.values):
            for column, value in enumerate(row):
                label = _normalize_header(value)
                if not any(label.startswith(f"{prefix} {phase} cumulative") for prefix in prefixes):
                    continue
                key = "area" if "surface area" in label else "volume" if "volume" in label else None
                if key is None:
                    continue
                for next_row in range(row_index, min(row_index + 3, grid.nrows)):
                    reported = _number(grid.cell(next_row, column + 1))
                    if reported is not None:
                        values[key] = reported
                        width_text = _as_clean_string(grid.cell(next_row, column)).lower()
                        width = re.fullmatch(
                            rf"between\s+({_REPORT_NUMBER})\s*({_REPORT_LENGTH_UNIT})\s+and\s+"
                            rf"({_REPORT_NUMBER})\s*({_REPORT_LENGTH_UNIT})\s+width:?", width_text,
                        )
                        if width:
                            bounds = [float(width[1]) * (10 if width[2] == "nm" else 1),
                                      float(width[3]) * (10 if width[4] == "nm" else 1)]
                            values[f"{key}_width"] = bounds
                        break
    return values


def _report_pore_table_totals(grid: SheetGrid) -> dict[str, Any]:
    for row_index, row in enumerate(grid.values):
        headers = [_normalize_header(v).replace(" ", "") for v in row]
        volume = next((i for i, h in enumerate(headers) if "cumulativeporevolume" in h), None)
        area = next((i for i, h in enumerate(headers) if "cumulativeporearea" in h), None)
        if volume is None or area is None:
            continue
        totals = {}
        for data_row in range(row_index + 1, grid.nrows):
            v, a = _number(grid.cell(data_row, volume)), _number(grid.cell(data_row, area))
            if v is None or a is None:
                if totals:
                    break
                continue
            totals = {"volume": v, "area": a}
        return totals
    return {}


def _pore_candidate_matches(result: TriStarResult, method: str, phase: str, settings: dict[str, Any],
                            expected: dict[str, Any]) -> bool:
    from .analysis import micromeritics_vendor_pore_rows

    if "volume" not in expected or "area" not in expected:
        return False
    bounds = [settings["diameter_min_angstrom"], settings["diameter_max_angstrom"]]
    for key in ("volume_width", "area_width"):
        if key in expected and any(not math.isclose(a, b, rel_tol=1e-6) for a, b in zip(expected[key], bounds)):
            return False
    candidate = replace(result, method_options={
        **result.method_options, f"vendor_{method}_report_settings": {phase: settings},
    })
    rows = micromeritics_vendor_pore_rows(
        candidate, phase, settings["thickness_method"], settings["thickness_params"],
        settings["correction"], 0.0, dollimore_heal=method == "dh",
    )
    return bool(rows and _report_value_matches(rows[-1]["cumulative_pore_volume_cm3_g"], expected["volume"], absolute=5e-7)
                and _report_value_matches(rows[-1]["cumulative_pore_area_m2_g"], expected["area"], absolute=5e-5))


def _add_report_block_pore_settings(workbook: ExcelWorkbook, result: TriStarResult) -> None:
    options = result.method_options
    for method in ("bjh", "dh"):
        by_phase = {}
        for phase in ("adsorption", "desorption"):
            prefixes = ("BJH",) if method == "bjh" else ("Dollimore-Heal", "D-H", "DH")
            titles = tuple(f"{prefix} {phase.title()} Pore Distribution Report" for prefix in prefixes)
            grid = next(_report_grids(workbook, titles), None)
            expected = _report_pore_summary(workbook, method, phase)
            if grid is not None:
                settings = _micromeritics_report_block_pore_settings(grid)
                if settings is None:
                    continue  # never substitute another branch for unsupported explicit settings
                if not {"volume", "area"}.issubset(expected):
                    expected = _report_pore_table_totals(grid)
                if "pressure_range" not in settings:
                    # One candidate, never an optimization to reproduce the summary.
                    settings["pressure_range"] = [0.1, 0.995]
                    if not _pore_candidate_matches(result, method, phase, settings, expected):
                        continue
                    settings["pressure_range_source"] = "inferred 0.1-0.995; verified against this report's cumulative volume and area"
            elif method == "dh":
                # Some exports print DH totals without its options. A same-branch BJH
                # candidate is accepted only when both independent DH totals verify it.
                source = options.get("vendor_bjh_report_settings", {}).get(phase)
                if source is None:
                    continue
                settings = {**source, "thickness_params": dict(source["thickness_params"])}
                if "area_width" in expected and expected.get("volume_width") == expected["area_width"]:
                    settings["diameter_min_angstrom"], settings["diameter_max_angstrom"] = expected["area_width"]
                if not _pore_candidate_matches(result, method, phase, settings, expected):
                    continue
                settings["settings_source"] = "inferred from same-phase BJH; verified against this report's DH cumulative volume and area"
            else:
                continue
            if result.run_conditions.adsorptive_short:
                settings["kelvin_adsorptive"] = result.run_conditions.adsorptive_short
            by_phase[phase] = settings
        if by_phase:
            options[f"vendor_{method}_report_settings"] = by_phase
            first = next(iter(by_phase.values()))
            options[f"vendor_{method}_thickness_method"] = first["thickness_method"]
            options[f"official_{method}_table_usage"] = "validation_only"
            if method == "bjh":
                options["vendor_bjh_correction"] = first["correction"]
                options["vendor_bjh_smooth_derivative"] = first["correction"] == "standard"


def _report_block(sheet: SheetGrid, title: str) -> tuple[int, int, int] | None:
    """(title row, first column, end column) of a report block titled ``title`` on a combined sheet."""
    wanted = _normalize_header(title)
    for row_index in range(sheet.nrows):
        for column_index in range(sheet.ncols):
            if _normalize_header(sheet.cell(row_index, column_index)) != wanted:
                continue
            end = column_index + 1
            while end < sheet.ncols and not _as_clean_string(sheet.cell(row_index, end)):
                end += 1
            return row_index, column_index, end
    return None


def _first_label(labels: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        value = labels.get(key.lower())
        if value not in (None, ""):
            return value
    return None


def _target_pressure_table_from_isotherm(isotherm: list[IsothermPoint]) -> list[TargetPressureRow]:
    previous_by_phase: dict[str, float] = {}
    rows = []
    for row_index, point in enumerate(isotherm, start=1):
        pressure = float(point.relative_pressure)
        previous = previous_by_phase.get(point.phase, 0.0)
        rows.append(
            TargetPressureRow(
                row=row_index,
                branch=point.phase,
                starting_pressure_p_po=previous,
                ending_pressure_p_po=pressure,
                pressure_increment_p_po=pressure - previous,
                ending_pressure_rel_offset=0,
            )
        )
        previous_by_phase[point.phase] = pressure
    return rows


def _sample_mass_g(labels: dict[str, Any]) -> float | None:
    mass_g = _number(_first_label(labels, "sample mass", "sample weight/g", "样品质量", "脱气后样品质量"))
    if mass_g is not None:
        return mass_g
    mass_mg = _number(_first_label(labels, "样品质量/mg"))
    return mass_mg / 1000.0 if mass_mg is not None else None


def _bsd_legacy_saturation_pressure_bar(sheet: SheetGrid) -> float | None:
    for row in sheet.values:
        for column_index, value in enumerate(row):
            if _label_key(value) != "饱和蒸汽压/bar":
                continue
            pressure = _number(_scan_label_value(row, column_index))
            if pressure is not None and pressure > 0.0:
                return pressure
    return None


def _bsd_legacy_bet_surface_area(sheet: SheetGrid) -> float | None:
    for row_index, row in enumerate(sheet.values):
        for column_index, value in enumerate(row):
            text = _as_clean_string(value)
            if not re.search(r"BET多点法\s*[(（]\s*P/P0.*[)）]\s*比表面积", text):
                continue
            area = _next_numeric_value(sheet, row_index, column_index)
            if area is not None:
                return area
    return None


def _bsd_legacy_software_version(workbook: ExcelWorkbook) -> str:
    report_format = ""
    software = ""
    for sheet in workbook.sheets:
        for row in sheet.values:
            for column_index, value in enumerate(row):
                text = _as_clean_string(value)
                if not report_format and re.fullmatch(r"FWR-\d+(?:\.\d+)+", text):
                    report_format = text
                if not software and _label_key(value) == "软件版本":
                    software = _as_clean_string(_scan_label_value(row, column_index))
        if report_format and software:
            break
    return " ".join(part for part in (report_format, software) if part)


def _is_bsd_workbook(workbook: ExcelWorkbook) -> bool:
    for text in workbook.text_values():
        lower = text.lower()
        if "bsd-660" in lower or "bsd instrument" in lower or "贝士德" in text:
            return True
    return False


def _is_jwgb_workbook(workbook: ExcelWorkbook) -> bool:
    # Only "Info" and "Isotherm" are always exported: the report sheets (BET, Langmuir, t-Plot, BJH)
    # depend on which analyses the operator ticked, so their absence must not reject the workbook.
    info = _jwgb_info_labels(workbook)
    if not all(key in info for key in ("样品名称", "吸附质", "质量")):
        return False
    sheet = next((item for item in workbook.sheets if item.name.strip().lower() == "isotherm"), None)
    return sheet is not None and OfficialExcelParser._find_jwgb_isotherm_table(sheet) is not None


def _jwgb_info_labels(workbook: ExcelWorkbook) -> dict[str, Any]:
    sheet = next((item for item in workbook.sheets if item.name.strip().lower() == "info"), None)
    if sheet is None:
        return {}
    labels: dict[str, Any] = {}
    for row in sheet.values:
        if not row:
            continue
        label = _as_clean_string(row[0])
        if not label:
            continue
        label = _JWGB_ENGLISH_INFO_LABELS.get(label, label)
        match = re.fullmatch(r"Total Pore Volume at p/p0 = (\d\.\d+)", label)
        if match:
            label = f"吸附总孔体积在P/Po为{match[1]}"
        labels[label] = row[1] if len(row) > 1 else None
    return labels


# The English interface of the vendor software writes the same Info sheet with these labels.
_JWGB_ENGLISH_INFO_LABELS = {
    "Project": "送样单位", "Sample": "样品名称", "Charge Name": "样品编号", "Adsorbate": "吸附质",
    "Sample Weight": "质量", "Started Time": "开始时间", "Stoped Time": "结束时间", "Stopped Time": "结束时间",
}


def _jwgb_adsorption_pressure_by_id(workbook: ExcelWorkbook) -> dict[int, float]:
    sheet = next((item for item in workbook.sheets if item.name.strip().lower() == "isotherm"), None)
    if sheet is None:
        return {}
    table = OfficialExcelParser._find_jwgb_isotherm_table(sheet)
    if table is None:
        return {}
    header_row, columns = table
    pressures: dict[int, float] = {}
    phase = "adsorption"
    for row_index in range(header_row + 1, sheet.nrows):
        point_id = _number(sheet.cell(row_index, columns["id"]))
        pressure = _number(sheet.cell(row_index, columns["relative_pressure"]))
        quantity = _number(sheet.cell(row_index, columns["quantity"]))
        if point_id is None or pressure is None or quantity is None:
            if pressures and phase == "adsorption":
                phase = "desorption"
            continue
        if phase == "adsorption" and 0.0 < float(pressure) < 1.0:
            pressures[int(point_id)] = float(pressure)
    return pressures


def _jwgb_fit_pressure_range(workbook: ExcelWorkbook, sheet_name: str) -> tuple[float, float, list[int]] | None:
    sheet = next((item for item in workbook.sheets if item.name.strip().lower() == sheet_name.strip().lower()), None)
    if sheet is None:
        return None
    pressure_by_id = _jwgb_adsorption_pressure_by_id(workbook)
    ids: list[int] = []
    fallback_pressures: list[float] = []
    for row_index in range(1, sheet.nrows):
        point_id = _number(sheet.cell(row_index, 0))
        pressure = _number(sheet.cell(row_index, 1))
        quantity = _number(sheet.cell(row_index, 2))
        if point_id is None or pressure is None or quantity is None:
            continue
        ids.append(int(point_id))
        if 0.0 < float(pressure) < 1.0:
            fallback_pressures.append(float(pressure))
    pressures = [pressure_by_id[point_id] for point_id in ids if point_id in pressure_by_id]
    if len(pressures) < 3:
        pressures = fallback_pressures
    if len(pressures) < 3:
        return None
    return min(pressures), max(pressures), ids


def _jwgb_bjh_distribution_rows(workbook: ExcelWorkbook, phase: str) -> list[dict[str, float]]:
    sheet_name = "BJH Adsorption" if phase == "adsorption" else "BJH Desorption"
    sheet = next((item for item in workbook.sheets if item.name.strip().lower() == sheet_name.lower()), None)
    if sheet is None:
        return []
    rows: list[dict[str, float]] = []
    # Newer exports drop the incremental "dV" column and add area columns, which shifts every
    # later column; such a table is not read as the older layout.
    headers = [_as_clean_string(sheet.cell(0, column)) for column in range(7)]
    if headers[2:] != ["D (nm)", "dV", "sum_dV", "dV/dD", "dV/dlogD"]:
        return []
    for row_index in range(1, sheet.nrows):
        point_id = _number(sheet.cell(row_index, 0))
        diameter = _number(sheet.cell(row_index, 2))
        incremental_volume = _number(sheet.cell(row_index, 3))
        cumulative_volume = _number(sheet.cell(row_index, 4))
        differential_per_nm = _number(sheet.cell(row_index, 5))
        differential_log = _number(sheet.cell(row_index, 6))
        if diameter is None or incremental_volume is None or cumulative_volume is None:
            continue
        diameter_range = _diameter_range_from_text(sheet.cell(row_index, 1))
        row: dict[str, float] = {
            "phase": phase,
            "point_id": float(point_id) if point_id is not None else float(len(rows) + 1),
            "pore_diameter_nm": float(diameter),
            "incremental_pore_volume_cm3_g": float(incremental_volume),
            "cumulative_pore_volume_cm3_g": float(cumulative_volume),
        }
        if diameter_range is not None:
            row["pore_diameter_range_high_nm"] = diameter_range[0]
            row["pore_diameter_range_low_nm"] = diameter_range[1]
        if differential_per_nm is not None:
            row["differential_pore_volume_per_nm_cm3_g_nm"] = float(differential_per_nm)
        if differential_log is not None:
            row["differential_pore_volume_cm3_g"] = float(differential_log)
        rows.append(row)
    return rows


def _is_quantachrome_text_workbook(workbook: ExcelWorkbook) -> bool:
    names = {sheet.name.lower() for sheet in workbook.sheets}
    if not {"isotherm", "bjh-adsorption", "bjh-desorption"}.issubset(names):
        return False
    joined = "\n".join(_quantachrome_text_lines(workbook)[:30]).lower()
    return "quantachrome novawin" in joined or "for nova instruments" in joined


def _quantachrome_text_lines(workbook: ExcelWorkbook) -> list[str]:
    lines: list[str] = []
    for sheet in workbook.sheets:
        for row in sheet.values:
            if not row:
                continue
            text = _as_clean_string(row[0])
            if text:
                lines.append(text)
    return lines


def _quantachrome_text_numeric_rows_after_units(
    sheet: SheetGrid,
    *,
    expected_columns: int,
) -> list[list[float]]:
    start_row = None
    for row_index in range(sheet.nrows):
        text = _as_clean_string(sheet.cell(row_index, 0)).strip().lower()
        if text == "cc/g" or text.startswith("nm "):
            start_row = row_index + 1
            break
    if start_row is None:
        return []

    rows: list[list[float]] = []
    for row_index in range(start_row, sheet.nrows):
        text = _as_clean_string(sheet.cell(row_index, 0))
        numbers = _numbers_from_text(text)
        if len(numbers) < expected_columns:
            continue
        rows.append(numbers[:expected_columns])
    return rows


def _quantachrome_text_bjh_distribution_rows(workbook: ExcelWorkbook, phase: str) -> list[dict[str, float]]:
    sheet_name = "BJH-adsorption" if phase == "adsorption" else "BJH-desorption"
    sheet = next((item for item in workbook.sheets if item.name.lower() == sheet_name.lower()), None)
    if sheet is None:
        return []
    table_rows = _quantachrome_text_numeric_rows_after_units(sheet, expected_columns=7)
    rows: list[dict[str, float]] = []
    for values in table_rows:
        diameter, cumulative_volume, cumulative_area, dv_d, ds_d, dv_log, ds_log = values[:7]
        if diameter <= 0.0 or cumulative_volume < 0.0:
            continue
        rows.append(
            {
                "phase": phase,
                "pore_diameter_nm": float(diameter),
                "cumulative_pore_volume_cm3_g": float(cumulative_volume),
                "cumulative_pore_area_m2_g": float(cumulative_area),
                "differential_pore_volume_per_nm_cm3_g_nm": float(dv_d),
                "differential_pore_area_per_nm_m2_g_nm": float(ds_d),
                "differential_pore_volume_cm3_g": float(dv_log),
                "differential_pore_area_m2_g": float(ds_log),
            }
        )
    return rows


def _is_micromeritics_flex_workbook(workbook: ExcelWorkbook) -> bool:
    has_flex = False
    has_3500 = False
    for text in workbook.text_values():
        clean = _as_clean_string(text)
        lower = clean.lower()
        if re.search(r"\bflex\s+\d+(?:\.\d+)+", lower):
            has_flex = True
        if clean == "3500" or "3flex" in lower:
            has_3500 = True
        if has_flex and has_3500:
            return True
    return False


def _micromeritics_flex_saturation_kpa(workbook: ExcelWorkbook) -> float | None:
    sheet = next((item for item in workbook.sheets if item.name == "Isotherm Tabular Report"), None)
    if sheet is None:
        return None
    for row_index in range(sheet.nrows):
        for column_index in range(sheet.ncols):
            header = _normalize_header(sheet.cell(row_index, column_index)).replace(" ", "")
            if "saturationpressure" not in header or "kpa" not in header:
                continue
            for data_row in range(row_index + 1, min(sheet.nrows, row_index + 8)):
                value = _number(sheet.cell(data_row, column_index))
                if value is not None and value > 0.0:
                    return float(value)
    return None


def _micromeritics_flex_langmuir_range(workbook: ExcelWorkbook) -> tuple[float, float, str] | None:
    sheet = next((item for item in workbook.sheets if item.name == "Langmuir Tabular Report"), None)
    if sheet is None:
        return None
    saturation_kpa = _micromeritics_flex_saturation_kpa(workbook) or 101.325
    for row_index in range(sheet.nrows):
        headers = [_normalize_header(sheet.cell(row_index, column_index)) for column_index in range(sheet.ncols)]
        pressure_col = None
        quantity_col = None
        for column_index, header in enumerate(headers):
            compact = header.replace(" ", "")
            if "pressure(kpa)" in compact:
                pressure_col = column_index
            elif "quantityadsorbed" in compact:
                quantity_col = column_index
        if pressure_col is None or quantity_col is None:
            continue
        pressures: list[float] = []
        blank_streak = 0
        for data_row in range(row_index + 1, sheet.nrows):
            pressure_kpa = _number(sheet.cell(data_row, pressure_col))
            quantity = _number(sheet.cell(data_row, quantity_col))
            if pressure_kpa is None or quantity is None:
                if pressures:
                    blank_streak += 1
                    if blank_streak >= 2:
                        break
                continue
            relative = float(pressure_kpa) / float(saturation_kpa)
            if 0.0 < relative <= 1.1:
                pressures.append(relative)
                blank_streak = 0
            elif pressures:
                break
        if len(pressures) >= 3:
            return min(pressures), max(pressures), f"Micromeritics Flex Langmuir report:{sheet.name}"
    return None


def _micromeritics_flex_t_plot_range(workbook: ExcelWorkbook) -> tuple[float, float, str] | None:
    sheet = next((item for item in workbook.sheets if item.name == "t-Plot Tabular Report"), None)
    if sheet is None:
        return None
    for row_index in range(sheet.nrows):
        headers = [_normalize_header(sheet.cell(row_index, column_index)) for column_index in range(sheet.ncols)]
        rel_col = None
        fitted_col = None
        for column_index, header in enumerate(headers):
            if _is_relative_pressure_header(header):
                rel_col = column_index
            elif header == "fitted":
                fitted_col = column_index
        if rel_col is None or fitted_col is None:
            continue
        pressures: list[float] = []
        for data_row in range(row_index + 1, sheet.nrows):
            pressure = _number(sheet.cell(data_row, rel_col))
            fitted = _as_clean_string(sheet.cell(data_row, fitted_col))
            if pressure is None:
                if pressures:
                    break
                continue
            if fitted == "*":
                pressures.append(float(pressure))
        if len(pressures) >= 3:
            return min(pressures), max(pressures), f"Micromeritics Flex t-Plot fitted rows:{sheet.name}"
    return None


def _micromeritics_flex_bjh_distribution_rows(workbook: ExcelWorkbook, phase: str) -> list[dict[str, float]]:
    phase_title = "adsorption" if phase == "adsorption" else "desorption"
    for sheet in workbook.sheets:
        title_found = False
        for row in sheet.values:
            for value in row:
                text = _as_clean_string(value).lower()
                if f"bjh {phase_title} pore distribution report" in text:
                    title_found = True
                    break
            if title_found:
                break
        if not title_found:
            continue

        header_row = None
        columns: dict[str, int] = {}
        for row_index in range(sheet.nrows):
            headers = [_normalize_header(sheet.cell(row_index, column_index)) for column_index in range(sheet.ncols)]
            for column_index, header in enumerate(headers):
                compact = header.replace(" ", "")
                if "porediameterrange" in compact or "porewidthrange" in compact:
                    columns["range"] = column_index
                elif "averagediameter" in compact or "averagewidth" in compact:
                    columns["average"] = column_index
                elif "incrementalporevolume" in compact:
                    columns["incremental_volume"] = column_index
                elif "cumulativeporevolume" in compact:
                    columns["cumulative_volume"] = column_index
                elif "incrementalporearea" in compact:
                    columns["incremental_area"] = column_index
                elif "cumulativeporearea" in compact:
                    columns["cumulative_area"] = column_index
            if {"range", "average", "incremental_volume", "cumulative_volume"}.issubset(columns):
                header_row = row_index
                break
        if header_row is None:
            continue

        rows: list[dict[str, float]] = []
        blank_streak = 0
        for row_index in range(header_row + 1, sheet.nrows):
            average = _number(sheet.cell(row_index, columns["average"]))
            incremental_volume = _number(sheet.cell(row_index, columns["incremental_volume"]))
            cumulative_volume = _number(sheet.cell(row_index, columns["cumulative_volume"]))
            diameter_range = _diameter_range_from_text(sheet.cell(row_index, columns["range"]))
            if average is None or incremental_volume is None or cumulative_volume is None or diameter_range is None:
                if rows:
                    blank_streak += 1
                    if blank_streak >= 2:
                        break
                continue
            blank_streak = 0
            high, low = diameter_range
            row: dict[str, float] = {
                "phase": phase,
                "pore_diameter_range_high_nm": high,
                "pore_diameter_range_low_nm": low,
                "pore_diameter_nm": float(average),
                "incremental_pore_volume_cm3_g": float(incremental_volume),
                "cumulative_pore_volume_cm3_g": float(cumulative_volume),
            }
            incremental_area_col = columns.get("incremental_area")
            cumulative_area_col = columns.get("cumulative_area")
            incremental_area = _number(sheet.cell(row_index, incremental_area_col)) if incremental_area_col is not None else None
            cumulative_area = _number(sheet.cell(row_index, cumulative_area_col)) if cumulative_area_col is not None else None
            if incremental_area is not None:
                row["incremental_pore_area_m2_g"] = float(incremental_area)
            if cumulative_area is not None:
                row["cumulative_pore_area_m2_g"] = float(cumulative_area)
            rows.append(row)
        if rows:
            return rows
    return []


def _micromeritics_dh_distribution_rows(workbook: ExcelWorkbook, phase: str) -> list[dict[str, float]]:
    phase_title = "adsorption" if phase == "adsorption" else "desorption"
    title = f"dollimore-heal {phase_title} pore distribution report"
    rows = _micromeritics_distribution_report_rows(workbook, title, phase)
    if not rows:
        return []

    metric_specs = (
        (
            f"dollimore-heal {phase_title} cumulative pore volume",
            "cumulative_pore_diameter_nm",
            "cumulative_pore_volume_cm3_g",
        ),
        (
            f"dollimore-heal {phase_title} cumulative pore area",
            "cumulative_pore_diameter_nm",
            "cumulative_pore_area_m2_g",
        ),
        (
            f"dollimore-heal {phase_title} dv/dlog(d) pore volume",
            "pore_diameter_nm",
            "differential_pore_volume_cm3_g",
        ),
        (
            f"dollimore-heal {phase_title} dv/dd pore volume",
            "pore_diameter_nm",
            "differential_pore_volume_per_nm_cm3_g_nm",
        ),
        (
            f"dollimore-heal {phase_title} dv/dw pore volume",
            "pore_diameter_nm",
            "differential_pore_volume_per_nm_cm3_g_nm",
        ),
        (
            f"dollimore-heal {phase_title} da/dlog(d) pore area",
            "pore_diameter_nm",
            "differential_pore_area_m2_g",
        ),
    )
    for metric_title, x_field, y_field in metric_specs:
        pairs = _micromeritics_plot_pairs(workbook, metric_title)
        if pairs:
            _merge_metric_pairs_by_order(rows, pairs, x_field, y_field)

    _finalize_official_pore_distribution_rows(rows, phase, source="micromeritics_dh_official_excel_table")
    return rows


def _micromeritics_distribution_report_rows(
    workbook: ExcelWorkbook,
    title: str,
    phase: str,
) -> list[dict[str, float]]:
    for sheet, title_row, start_col, end_col in _micromeritics_report_blocks(workbook, title):
        header_position = _distribution_report_header(sheet, title_row, start_col, end_col)
        if header_position is None:
            continue
        header_row, columns = header_position
        rows: list[dict[str, float]] = []
        blank_streak = 0
        for row_index in range(header_row + 1, sheet.nrows):
            average = _number(sheet.cell(row_index, columns["average"]))
            incremental_volume = _number(sheet.cell(row_index, columns["incremental_volume"]))
            cumulative_volume = _number(sheet.cell(row_index, columns["cumulative_volume"]))
            diameter_range = _diameter_range_from_text(sheet.cell(row_index, columns["range"]))
            if average is None or incremental_volume is None or cumulative_volume is None or diameter_range is None:
                if rows:
                    blank_streak += 1
                    if blank_streak >= 2:
                        break
                continue
            blank_streak = 0
            high, low = diameter_range
            row: dict[str, float] = {
                "phase": phase,
                "pore_diameter_range_high_nm": high,
                "pore_diameter_range_low_nm": low,
                "cumulative_pore_diameter_nm": low,
                "pore_diameter_nm": float(average),
                "incremental_pore_volume_cm3_g": float(incremental_volume),
                "cumulative_pore_volume_cm3_g": float(cumulative_volume),
            }
            incremental_area_col = columns.get("incremental_area")
            cumulative_area_col = columns.get("cumulative_area")
            incremental_area = _number(sheet.cell(row_index, incremental_area_col)) if incremental_area_col is not None else None
            cumulative_area = _number(sheet.cell(row_index, cumulative_area_col)) if cumulative_area_col is not None else None
            if incremental_area is not None:
                row["incremental_pore_area_m2_g"] = float(incremental_area)
            if cumulative_area is not None:
                row["cumulative_pore_area_m2_g"] = float(cumulative_area)
            rows.append(row)
        if rows:
            return rows
    return []


def _micromeritics_report_blocks(
    workbook: ExcelWorkbook,
    title: str,
) -> Iterable[tuple[SheetGrid, int, int, int]]:
    target = title.lower()
    for sheet in workbook.sheets:
        for row_index in range(sheet.nrows):
            for column_index in range(sheet.ncols):
                text = _as_clean_string(sheet.cell(row_index, column_index)).strip()
                if target not in text.lower():
                    continue
                end_col = sheet.ncols
                for candidate in range(column_index + 1, sheet.ncols):
                    candidate_text = _as_clean_string(sheet.cell(row_index, candidate)).strip()
                    candidate_lower = candidate_text.lower()
                    if candidate_text == "|" or (
                        "pore distribution report" in candidate_lower
                        and "dollimore-heal" in candidate_lower
                    ):
                        end_col = candidate
                        break
                yield sheet, row_index, column_index, end_col


def _distribution_report_header(
    sheet: SheetGrid,
    title_row: int,
    start_col: int,
    end_col: int,
) -> tuple[int, dict[str, int]] | None:
    for row_index in range(title_row + 1, sheet.nrows):
        columns: dict[str, int] = {}
        for column_index in range(start_col, min(end_col, sheet.ncols)):
            compact = _normalize_header(sheet.cell(row_index, column_index)).replace(" ", "")
            if "porediameterrange" in compact or "porewidthrange" in compact:
                columns["range"] = column_index
            elif "averagediameter" in compact or "averagewidth" in compact:
                columns["average"] = column_index
            elif "incrementalporevolume" in compact:
                columns["incremental_volume"] = column_index
            elif "cumulativeporevolume" in compact:
                columns["cumulative_volume"] = column_index
            elif "incrementalporearea" in compact:
                columns["incremental_area"] = column_index
            elif "cumulativeporearea" in compact:
                columns["cumulative_area"] = column_index
        if {"range", "average", "incremental_volume", "cumulative_volume"}.issubset(columns):
            return row_index, columns
    return None


def _micromeritics_plot_pairs(workbook: ExcelWorkbook, title: str) -> list[tuple[float, float]]:
    for sheet, title_row, start_col, end_col in _micromeritics_report_blocks(workbook, title):
        header: tuple[int, int] | None = None
        for row_index in range(title_row + 1, sheet.nrows):
            for column_index in range(start_col, min(end_col - 1, sheet.ncols - 1) + 1):
                first = _normalize_header(sheet.cell(row_index, column_index)).replace(" ", "")
                second = _normalize_header(sheet.cell(row_index, column_index + 1)).replace(" ", "")
                if (
                    ("porediameter" in first or "porewidth" in first)
                    and second
                    and ("porevolume" in second or "porearea" in second)
                ):
                    header = (row_index, column_index)
                    break
            if header is not None:
                break
        if header is None:
            continue
        header_row, column = header
        pairs: list[tuple[float, float]] = []
        blank_streak = 0
        for row_index in range(header_row + 1, sheet.nrows):
            x_value = _number(sheet.cell(row_index, column))
            y_value = _number(sheet.cell(row_index, column + 1))
            if x_value is None or y_value is None:
                if pairs:
                    blank_streak += 1
                    if blank_streak >= 2:
                        break
                continue
            if x_value <= 0.0:
                if pairs:
                    break
                continue
            blank_streak = 0
            pairs.append((float(x_value), float(y_value)))
        if pairs:
            return pairs
    return []


def _merge_metric_pairs_by_order(
    rows: list[dict[str, float]],
    pairs: list[tuple[float, float]],
    x_field: str,
    y_field: str,
) -> None:
    for row, (x_value, y_value) in zip(rows, pairs):
        row[x_field] = float(x_value)
        row[y_field] = float(y_value)


def _finalize_official_pore_distribution_rows(
    rows: list[dict[str, float]],
    phase: str,
    *,
    source: str,
) -> None:
    cumulative_area = 0.0
    for index, row in enumerate(rows, start=1):
        row["phase"] = phase
        row["interval_index"] = float(index)
        row["pore_distribution_source"] = source
        high = _number(row.get("pore_diameter_range_high_nm"))
        low = _number(row.get("pore_diameter_range_low_nm"))
        diameter = _number(row.get("pore_diameter_nm"))
        incremental_volume = _number(row.get("incremental_pore_volume_cm3_g"))
        dlog_diameter = 0.0
        width = 0.0
        if high is not None and low is not None and high > 0.0 and low > 0.0:
            dlog_diameter = abs(math.log10(float(high)) - math.log10(float(low)))
            width = abs(float(high) - float(low))
            row.setdefault("cumulative_pore_diameter_nm", float(low))
        elif diameter is not None:
            row.setdefault("cumulative_pore_diameter_nm", float(diameter))
        row["dlog_diameter"] = dlog_diameter

        if incremental_volume is not None and "differential_pore_volume_cm3_g" not in row and dlog_diameter > 1e-12:
            row["differential_pore_volume_cm3_g"] = float(incremental_volume) / dlog_diameter
        if incremental_volume is not None and "differential_pore_volume_per_nm_cm3_g_nm" not in row and width > 1e-12:
            row["differential_pore_volume_per_nm_cm3_g_nm"] = float(incremental_volume) / width
        if (
            "differential_pore_volume_per_nm_cm3_g_nm" not in row
            and "differential_pore_volume_cm3_g" in row
            and diameter is not None
            and diameter > 1e-12
        ):
            row["differential_pore_volume_per_nm_cm3_g_nm"] = (
                float(row["differential_pore_volume_cm3_g"]) / (math.log(10.0) * float(diameter))
            )
        if "differential_pore_volume_cm3_g" in row:
            row["raw_differential_pore_volume_cm3_g"] = float(row["differential_pore_volume_cm3_g"])

        incremental_area = _number(row.get("incremental_pore_area_m2_g"))
        if incremental_area is None and incremental_volume is not None and diameter is not None and diameter > 1e-12:
            incremental_area = 4000.0 * float(incremental_volume) / float(diameter)
            row["incremental_pore_area_m2_g"] = float(incremental_area)
        if incremental_area is not None:
            cumulative_area += float(incremental_area)
            row.setdefault("cumulative_pore_area_m2_g", cumulative_area)
        if incremental_area is not None and "differential_pore_area_m2_g" not in row and dlog_diameter > 1e-12:
            row["differential_pore_area_m2_g"] = float(incremental_area) / dlog_diameter
        if incremental_area is not None and "differential_pore_area_per_nm_m2_g_nm" not in row and width > 1e-12:
            row["differential_pore_area_per_nm_m2_g_nm"] = float(incremental_area) / width


def _diameter_range_from_text(value: Any) -> tuple[float, float] | None:
    text = _as_clean_string(value)
    numbers = re.findall(r"[-+]?(?:(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d*)?|\.\d+)(?:[Ee][-+]?\d+)?", text)
    if len(numbers) < 2:
        return None
    try:
        left = float(numbers[0].replace(",", ""))
        right = float(numbers[1].replace(",", ""))
    except ValueError:
        return None
    return max(left, right), min(left, right)


def _bsd_bet_pressure_range(workbook: ExcelWorkbook) -> tuple[float, float, str] | None:
    for sheet in workbook.sheets:
        if "BET" not in sheet.name:
            continue
        values = _bsd_numeric_table_column(sheet, "p/p0")
        if len(values) >= 3:
            return min(values), max(values), f"BSD BET data table:{sheet.name}"
        label_range = _bsd_range_from_label(sheet, "P/P0取点范围")
        if label_range is not None:
            return label_range[0], label_range[1], f"BSD BET range label:{sheet.name}"
    return None


def _bsd_numeric_table_column(sheet: SheetGrid, header_text: str) -> list[float]:
    target = _normalize_header(header_text).replace(" ", "")
    for row_index in range(sheet.nrows):
        for column_index in range(sheet.ncols):
            header = _normalize_header(sheet.cell(row_index, column_index)).replace(" ", "")
            if header != target:
                continue
            values: list[float] = []
            blank_streak = 0
            for data_row in range(row_index + 1, sheet.nrows):
                value = _number(sheet.cell(data_row, column_index))
                if value is None:
                    if values:
                        blank_streak += 1
                        if blank_streak >= 2:
                            return values
                    continue
                if 0.0 < value < 1.0:
                    values.append(float(value))
                    blank_streak = 0
                elif values:
                    return values
            if values:
                return values
    return []


def _bsd_range_from_label(sheet: SheetGrid, label_text: str) -> tuple[float, float] | None:
    for row_index, row in enumerate(sheet.values):
        for column_index, value in enumerate(row):
            if label_text not in _as_clean_string(value):
                continue
            for offset in range(1, 7):
                raw = sheet.cell(row_index, column_index + offset)
                parsed = _range_from_text(raw)
                if parsed is not None:
                    return parsed
    return None


def _bsd_bjh_table_rows(sheet: SheetGrid, phase: str) -> list[dict[str, float]]:
    start: tuple[int, int] | None = None
    for row_index in range(sheet.nrows):
        for column_index in range(max(0, sheet.ncols - 8)):
            header = _normalize_header(sheet.cell(row_index, column_index)).replace(" ", "")
            next_header = _as_clean_string(sheet.cell(row_index, column_index + 1)).replace(" ", "")
            next_two = _as_clean_string(sheet.cell(row_index, column_index + 2)).replace(" ", "")
            if header in {"p/p0", "p/po"} and next_header == "dnm" and next_two == "Dnm":
                start = (row_index, column_index)
                break
        if start is not None:
            break
    if start is None:
        return []

    header_row, start_col = start
    raw_rows: list[dict[str, float]] = []
    blank_streak = 0
    for row_index in range(header_row + 1, sheet.nrows):
        values = [_number(sheet.cell(row_index, start_col + offset)) for offset in range(9)]
        if any(value is None for value in values):
            if raw_rows:
                blank_streak += 1
                if blank_streak >= 2:
                    break
            continue
        blank_streak = 0
        (
            relative_pressure,
            kelvin_pore_diameter,
            pore_diameter,
            cumulative_volume,
            cumulative_area,
            differential_volume_per_nm,
            differential_area_per_nm,
            differential_volume,
            differential_area,
        ) = [float(value) for value in values]
        raw_rows.append(
            {
                "phase": phase,
                "relative_pressure": relative_pressure,
                "kelvin_pore_diameter_nm": kelvin_pore_diameter,
                "pore_diameter_nm": pore_diameter,
                "cumulative_pore_volume_cm3_g": cumulative_volume,
                "cumulative_pore_area_m2_g": cumulative_area,
                "differential_pore_volume_per_nm_cm3_g_nm": differential_volume_per_nm,
                "differential_pore_area_per_nm_m2_g_nm": differential_area_per_nm,
                "differential_pore_volume_cm3_g": differential_volume,
                "differential_pore_area_m2_g": differential_area,
            }
        )
    return raw_rows


def _update_from_label_pairs(sheet: SheetGrid, options: dict[str, Any], mapping: dict[str, str]) -> None:
    for row_index, row in enumerate(sheet.values):
        for column_index, value in enumerate(row):
            text = _as_clean_string(value)
            if not text:
                continue
            for label, option_key in mapping.items():
                if label not in text or option_key in options:
                    continue
                candidate = _next_numeric_value(sheet, row_index, column_index)
                if candidate is not None:
                    options[option_key] = candidate


def _next_numeric_value(sheet: SheetGrid, row_index: int, column_index: int) -> float | None:
    for offset in range(1, 8):
        value = _number(sheet.cell(row_index, column_index + offset))
        if value is not None:
            return value
    return None


def _bet_fit_pressure_range(workbook: ExcelWorkbook) -> tuple[float, float, str] | None:
    for sheet in workbook.sheets:
        candidate = _find_bet_transform_table(sheet)
        if candidate is not None:
            return candidate
    return None


def _find_bet_transform_table(sheet: SheetGrid) -> tuple[float, float, str] | None:
    for row_index in range(sheet.nrows):
        for column_index in range(sheet.ncols - 1):
            current = _normalize_header(sheet.cell(row_index, column_index))
            next_one = _normalize_header(sheet.cell(row_index, column_index + 1))
            next_two = _normalize_header(sheet.cell(row_index, column_index + 2))
            if not _is_relative_pressure_header(current):
                continue
            if _is_bet_transform_header(next_one):
                pressures = _numeric_pressure_column(sheet, row_index + 1, column_index)
                if len(pressures) >= 3:
                    return min(pressures), max(pressures), f"BET Surface Area Plot:{sheet.name}"
            if "quantity adsorbed" in next_one and _is_bet_transform_header(next_two):
                pressures = _numeric_pressure_column(sheet, row_index + 1, column_index)
                if len(pressures) >= 3:
                    return min(pressures), max(pressures), f"BET Surface Area Report:{sheet.name}"
    return None


def _numeric_pressure_column(sheet: SheetGrid, start_row: int, column_index: int) -> list[float]:
    values: list[float] = []
    blank_streak = 0
    for row_index in range(start_row, sheet.nrows):
        pressure = _number(sheet.cell(row_index, column_index))
        if pressure is None:
            if values:
                blank_streak += 1
                if blank_streak >= 2:
                    break
            continue
        if 0.0 < pressure < 1.0:
            values.append(float(pressure))
            blank_streak = 0
            continue
        if values:
            break
    return values


def _is_relative_pressure_header(value: str) -> bool:
    compact = value.replace(" ", "").replace("°", "0").replace("po", "p0")
    return "relative pressure" in value or compact in {"p/p0"}


def _is_bet_transform_header(value: str) -> bool:
    compact = value.replace(" ", "").replace("°", "0").replace("po", "p0")
    return "1/[q(p0/p-1)]" in compact or "1/[q(p0/p-1)]" in compact.replace("−", "-")


def _normalize_header(value: Any) -> str:
    return _as_clean_string(value).lower().replace("³", "3").replace("²", "2")


def _as_clean_string(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, date) and not isinstance(value, datetime):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, time):
        return value.strftime("%H:%M:%S")
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _text(value: Any) -> str:
    return _as_clean_string(value)


# Reports written on a system with a decimal comma keep their tables numeric but print the
# header values as text ("86,886 K", "0,0908 g", "1.589,6174 m²/g"). Read with the usual rule
# those became 86886 K, 90 g and 1.589 m²/g. The convention is decided once per workbook from
# its own text values and applies to text only; numeric cells are never touched.
_DECIMAL_COMMA: contextvars.ContextVar[bool | None] = contextvars.ContextVar("excel_decimal_comma", default=False)
_VALUE_WITH_UNIT = re.compile(r"^\s*[-+]?(\d[\d.,]*\d|\d)(?:[Ee][-+]?\d+)?(?:\s*[^\d\s][^\d]*)?$")


def _decimal_mark_evidence(text: str) -> str:
    """'comma', 'dot' or '' for one text cell that is a single number with an optional unit."""
    match = _VALUE_WITH_UNIT.match(text)
    if not match:
        return ""
    token = match.group(1)
    commas, dots = token.count(","), token.count(".")
    if commas and dots:
        return "comma" if token.rfind(",") > token.rfind(".") else "dot"
    if not commas and not dots:
        return ""
    mark = "," if commas else "."
    whole, _, fraction = token.rpartition(mark)
    if commas + dots > 1:
        return ""  # 1,234,567 or 11.07.2022: grouping or a date, no decimal mark to learn from
    # One mark followed by exactly three digits can be either (298,000 K; 1,234 g). A leading
    # zero settles it (0,908).
    if len(fraction) == 3 and whole.lstrip("0"):
        return ""
    return "comma" if commas else "dot"


def _workbook_uses_decimal_comma(workbook: "ExcelWorkbook") -> bool:
    comma = dot = 0
    for sheet in workbook.sheets:
        for row in sheet.values[:400]:
            for cell in row:
                if isinstance(cell, str) and len(cell) <= 60:
                    evidence = _decimal_mark_evidence(cell)
                    comma += evidence == "comma"
                    dot += evidence == "dot"
    return comma >= 2 and dot == 0


def _localized(text: str) -> str:
    """Text of a decimal-comma workbook rewritten with a decimal point."""
    if not _DECIMAL_COMMA.get():
        return text
    text = re.sub(r"(?<=\d)\.(?=\d{3}(?!\d))", "", text)
    return re.sub(r"(?<=\d),(?=\d)", ".", text)


_PRESSURE_UNITS_TO_MMHG = {
    "mmhg": 1.0, "torr": 1.0, "kpa": KPA_TO_MMHG, "mbar": 760.0 / 1013.25, "hpa": 760.0 / 1013.25,
    "bar": 760.0 / 1.01325, "pa": KPA_TO_MMHG / 1000.0, "atm": 760.0, "psia": 760.0 / 14.6959488,
}


def _header_unit(value: Any) -> str | None:
    """Unit printed in the last parentheses of a column title, lower case; '' when there is none."""
    units = re.findall(r"\(([^()]*)\)", _as_clean_string(value))
    return units[-1].strip().lower().replace(" ", "") if units else ""


def _pressure_unit_to_mmhg(value: Any) -> float | None:
    unit = _header_unit(value)
    if unit == "":
        return 1.0      # older exports without a unit are in mmHg
    return _PRESSURE_UNITS_TO_MMHG.get(unit)


def _quantity_unit_to_cm3_g(value: Any) -> float | None:
    unit = _header_unit(value).replace("³", "3").replace("stp", "").replace("@", "").strip()
    if unit in ("", "cm3/g", "cc/g", "ml/g"):
        return 1.0
    if unit == "mmol/g":
        return CM3_STP_PER_MMOL
    if unit == "mol/kg":
        return CM3_STP_PER_MMOL
    return None


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return number if math.isfinite(number) else None
    text = _localized(_as_clean_string(value))
    if not text:
        return None
    match = re.search(r"[-+]?(?:(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d*)?|\.\d+)(?:[Ee][-+]?\d+)?", text)
    if not match:
        return None
    try:
        number = float(match.group(0).replace(",", ""))
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def _numbers_from_text(value: Any) -> list[float]:
    text = _localized(_as_clean_string(value))
    if not text:
        return []
    numbers: list[float] = []
    for match in re.findall(r"[-+]?(?:(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d*)?|\.\d+)(?:[Ee][-+]?\d+)?", text):
        try:
            number = float(match.replace(",", ""))
        except ValueError:
            continue
        if math.isfinite(number):
            numbers.append(number)
    return numbers


def _range_from_text(value: Any) -> tuple[float, float] | None:
    text = _localized(_as_clean_string(value))
    if not text:
        return None
    numbers = re.findall(r"[-+]?(?:(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d*)?|\.\d+)(?:[Ee][-+]?\d+)?", text)
    if len(numbers) < 2:
        return None
    try:
        left = float(numbers[0].replace(",", ""))
        right = float(numbers[1].replace(",", ""))
    except ValueError:
        return None
    return (min(left, right), max(left, right))


def _adsorptive_short(value: str) -> str:
    text = value.strip()
    if not text:
        return ""
    first = re.split(r"[,，;；\s]+", text, maxsplit=1)[0].strip()
    first = re.sub(r"[(（][^()（）]*[)）]$", "", first).strip() or first
    return first or text


def _adsorptive_temperature_k(value: str) -> float | None:
    text = value.strip()
    if not text:
        return None
    match = re.search(r"([-+]?(?:\d+(?:\.\d*)?|\.\d+))\s*[kK]\b", text)
    if match:
        try:
            return float(match.group(1))
        except ValueError:
            return None
    match = re.search(r"([-+]?(?:\d+(?:\.\d*)?|\.\d+))\s*(?:℃|°C|°c)\b", text)
    if match:
        try:
            return float(match.group(1)) + 273.15
        except ValueError:
            return None
    return None


def _temperature_k(value: Any) -> float | None:
    number = _number(value)
    if number is None:
        return None
    text = _as_clean_string(value).lower()
    if "°c" in text or re.search(r"\bc\b", text):
        return number + 273.15
    if number < 0.0:
        return number + 273.15
    return number


def _elapsed_display_seconds(value: Any, hours_minutes: bool = False) -> int | None:
    """Seconds of "mm:ss" or "h:mm:ss"; with ``hours_minutes`` a two-part value is "h:min"
    (the unit printed in the column title, e.g. "Elapsed Time (h:min)": 02:27 is 8820 s)."""
    text = _as_clean_string(value)
    match = re.match(r"^\s*(\d+):([0-5]\d)(?::([0-5]\d))?\s*$", text)
    if not match:
        return None
    first = int(match.group(1))
    second = int(match.group(2))
    third = int(match.group(3) or 0)
    if match.group(3) is None:
        return (first * 60 + second) * (60 if hours_minutes else 1)
    return first * 3600 + second * 60 + third


def _timestamp_pair(value: Any) -> tuple[int, str]:
    moment = _as_datetime(value)
    if moment is None:
        return 0, _as_clean_string(value)
    try:
        raw = int(moment.timestamp())
    except (OverflowError, OSError, ValueError):
        raw = 0
    return raw, moment.strftime("%Y-%m-%d %H:%M:%S")


def _as_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value.replace(microsecond=0)
    if isinstance(value, date) and not isinstance(value, datetime):
        return datetime.combine(value, time())
    text = _as_clean_string(value)
    if not text:
        return None
    for fmt in (
        "%Y-%m-%d %H:%M:%S",
        "%Y/%m/%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y/%m/%d %H:%M",
        "%m/%d/%Y %I:%M:%S %p",
        "%m/%d/%Y %H:%M:%S",
        "%m/%d/%Y %I:%M %p",
        "%m/%d/%Y %H:%M",
        "%Y-%m-%d",
        "%Y/%m/%d",
    ):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def _combine_date_time(date_value: Any, time_value: Any) -> datetime | None:
    date_part = _as_datetime(date_value)
    if date_part is None:
        return None
    if isinstance(time_value, time):
        return datetime.combine(date_part.date(), time_value)
    time_part = _as_datetime(time_value)
    if time_part is not None:
        return datetime.combine(date_part.date(), time_part.time())
    text = _as_clean_string(time_value)
    for fmt in ("%H:%M:%S", "%H:%M"):
        try:
            parsed = datetime.strptime(text, fmt).time()
        except ValueError:
            continue
        return datetime.combine(date_part.date(), parsed)
    return date_part


def _duration_text(start_raw: int, end_raw: int) -> tuple[str, int]:
    if not start_raw or not end_raw or end_raw < start_raw:
        return "", 0
    total = int(end_raw - start_raw)
    hours, remainder = divmod(total, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}", total


def _file_modified_timestamp(path: Path) -> tuple[int, str]:
    try:
        raw = int(path.stat().st_mtime)
    except OSError:
        return 0, ""
    try:
        return raw, datetime.fromtimestamp(raw).strftime("%Y-%m-%d %H:%M:%S")
    except (OSError, OverflowError, ValueError):
        return raw, ""


def _is_blank(value: Any) -> bool:
    return value is None or _as_clean_string(value) == ""


def _is_separator(value: Any) -> bool:
    return _as_clean_string(value) == "|"
