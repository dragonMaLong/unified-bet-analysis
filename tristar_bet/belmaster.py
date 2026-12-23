"""Parser for MicrotracBEL BELSORP (BELMaster) ``.DAT`` export files.

BELMaster writes four files per measurement port:

* ``*.DAT``   - a compact, tab-separated text report with the final isotherm.
* ``*.mcs`` / ``*.NDAT`` - the full raw instrument record (identical to each
  other) holding every intermediate equilibration step in Pa units.
* ``*.xls``  - a formatted spreadsheet report.

The ``.DAT`` file is the right import target: it already carries the reduced
adsorption/desorption isotherm (Pe, P0 and quantity adsorbed per gram) together
with the sample mass and run conditions, with no binary decoding required. This
module reads it and produces the same :class:`TriStarResult` the Micromeritics
``.smp`` parser emits, so the rest of the application treats both identically.
"""

from __future__ import annotations

import math
import re
import unicodedata
from datetime import datetime
from pathlib import Path

from .models import (
    FreeSpaceInfo,
    IsothermPoint,
    RunConditions,
    SampleInfo,
    SmpHeader,
    TargetPressureRow,
    TriStarResult,
)

MMHG_TO_KPA = 101.325 / 760.0
CM3_STP_PER_MMOL = 22.414

INSTRUMENT_MANUFACTURER = "MicrotracBEL"


# First section of the report. Older software writes it without the model, or as "Instrument ID".
_SYSTEM_TITLES = ("System property", "Instrument ID", "装置情報")
_ADSORPTION_TITLES = ("Adsorption data", "吸着データ")
_DESORPTION_TITLES = ("Desorption data", "脱着データ")
# Japanese labels (after NFKC folding) under the English names used below.
_JAPANESE_LABELS = {
    "装置S/N": "Instrument S/N",
    "基準容積/ml": "Vs/ml",
    "吸着質名称": "Adsorptive",
    "吸着温度/K": "Meas. Temp./K",
    "試料重量/g": "Sample weight/g",
    "コメント1": "Comment1",
    "コメント2": "Comment2",
    "コメント3": "Comment3",
    "コメント4": "Comment4",
    "測定開始日": "Date of measurement",
    "測定時間": "Time of measurement",
    "死容積平均": "Average dead volume",
}
_ENCODING_MARKERS = _SYSTEM_TITLES + _ADSORPTION_TITLES + _DESORPTION_TITLES + (
    "Sample weight", "Adsorptive", "試料重量", "吸着質名称", "測定条件", "サンプル質量", "吸着データ数", "コメント", "ファイル名")


class BELMasterParseError(ValueError):
    """Raised when a file is not a supported BELMaster ``.DAT`` export."""


def pick_sample_name(comment1: str, comment2: str, file_names: list[str], *, default: int) -> tuple[str, str]:
    """Sample name among the two free comments, and where it came from.

    BELMaster has no sample-name field. Laboratories put the name in Comment1 or in Comment2 and use
    the other for the operator or the pretreatment, so the comment that repeats the data file name is
    taken; when neither does, ``default`` (1 or 2) decides, then the other comment.
    """
    def folded(text: str) -> str:
        return "".join(char for char in unicodedata.normalize("NFKC", text).casefold() if char.isalnum())

    stems = [folded(Path(name).stem) for name in file_names if name]
    matches = []
    for number, comment in ((1, comment1), (2, comment2)):
        key = folded(comment)
        if len(key) >= 3 and any(len(stem) >= 3 and (key in stem or stem in key) for stem in stems):
            matches.append(number)
    if len(matches) == 1:
        return (comment1, "comment1_matches_file_name") if matches[0] == 1 else (comment2, "comment2_matches_file_name")
    first, second = (comment1, comment2) if default == 1 else (comment2, comment1)
    if first:
        return first, f"comment{default}_default"
    if second:
        return second, f"comment{3 - default}_fallback"
    return "", ""


def decode_bel_text(data: bytes) -> str:
    """Decode a BEL text export: UTF-8, else the candidate in which the known section names appear.

    A Shift-JIS file also decodes as GBK without an error, into unrelated characters, so the first
    encoding that merely succeeds is not good enough.
    """
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        pass
    best_text, best_score = None, -1
    for encoding in ("gbk", "cp932", "latin-1"):
        try:
            text = data.decode(encoding)
        except UnicodeDecodeError:
            continue
        folded = unicodedata.normalize("NFKC", text)
        score = sum(marker in folded for marker in _ENCODING_MARKERS)
        if score > best_score:
            best_text, best_score = text, score
    return best_text if best_text is not None else data.decode("latin-1", errors="replace")


def load_dat(path: str | Path) -> TriStarResult:
    return BELMasterDatParser().parse(path)


class BELMasterDatParser:
    def parse(self, path: str | Path) -> TriStarResult:
        file_path = Path(path)
        text = self._read_text(file_path)
        lines = text.splitlines()
        # The extension alone says nothing (other vendors write .DAT too): the report is known by its
        # first section and by an adsorption table with the expected columns and units.
        if not any(self._section_title(line, _SYSTEM_TITLES) for line in lines) or not self._has_data_header(lines):
            raise BELMasterParseError(f"Unsupported BELMaster .DAT file: {file_path}")

        labels = self._collect_labels(lines)
        model, software_version = self._parse_system_property(lines)

        adsorption_rows = self._parse_data_table(lines, _ADSORPTION_TITLES)
        desorption_rows = self._parse_data_table(lines, _DESORPTION_TITLES)

        sample = self._build_sample(labels, file_path)
        sample_name_source = pick_sample_name(self._label_text(labels, "Comment1"), self._label_text(labels, "Comment2"),
                                              [file_path.name], default=2)[1]
        run_conditions = self._build_run_conditions(labels)
        free_space = self._build_free_space(labels)
        isotherm = self._build_isotherm(adsorption_rows, desorption_rows)
        if not isotherm:
            raise BELMasterParseError(f"No isotherm points found in {file_path}")

        created_raw, created_time = self._parse_measurement_date(labels)
        modified_raw, modified_time = self._file_modified_timestamp(file_path)
        header = SmpHeader(
            file_path=str(file_path.resolve()),
            file_name=file_path.name,
            byte_count=len(text.encode("utf-8", errors="replace")),
            magic="BELMASTER",
            version=software_version,
            created_raw=created_raw,
            created_time=created_time,
            modified_raw=modified_raw,
            modified_time=modified_time,
            directory_offset=0,
            directory_size=0,
        )

        method_options: dict[str, object] = {
            "instrument_manufacturer": INSTRUMENT_MANUFACTURER,
            "instrument_model": model,
            "instrument_software": f"{model} {software_version}".strip(),
            "instrument_serial": labels.get("Instrument S/N"),
            "belsorp_sample_name_source": sample_name_source,
            "belsorp_comments": [self._label_text(labels, f"Comment{number}") for number in range(1, 5)],
            "test_started_time": created_time,
            "test_started_raw": created_raw,
            "belmaster_quantity_source": "dat_v_ml_stp_per_g",
            "target_pressure_table_source": "measured_isotherm_pressure_sequence",
        }
        duration_text, duration_seconds = self._parse_measurement_duration(labels)
        if duration_text:
            method_options["test_duration_time"] = duration_text
            method_options["test_duration_seconds"] = duration_seconds
            method_options["test_duration_source"] = "DAT Time of measurement"
        vs = self._label_float(labels, "Vs/ml")
        if vs is not None:
            method_options["belmaster_vs_cm3"] = vs
        average_dead_volume = self._label_float(labels, "Average dead volume")
        if average_dead_volume is not None:
            method_options["belmaster_average_dead_volume_cm3"] = average_dead_volume
        pretreatment = self._label_text(labels, "Comment1")
        if pretreatment and pretreatment != sample.sample_name:
            method_options["belmaster_pretreatment"] = pretreatment

        return TriStarResult(
            header=header,
            subsets=[],
            sample=sample,
            run_conditions=run_conditions,
            target_pressure_table=self._build_target_pressure_table(isotherm),
            free_space=free_space,
            po_records=[],
            isotherm=isotherm,
            adsorptive_properties=None,
            log_messages=[],
            sample_tube_strings=[],
            method_options=method_options,
            raw_strings={},
        )

    # -- file/text helpers --------------------------------------------------

    @staticmethod
    def _read_text(path: Path) -> str:
        return decode_bel_text(path.read_bytes())

    @staticmethod
    def _section_title(line: str, titles: tuple[str, ...]) -> str:
        """The part of a section title line after one of ``titles``, or "" when the line is not such a title."""
        text = unicodedata.normalize("NFKC", line).strip()
        if "\t" in line or text.startswith('"'):
            return ""
        for title in titles:
            if text == title:
                return " "
            if text.startswith(title + " "):
                return text[len(title):]
        return ""

    @classmethod
    def _has_data_header(cls, lines: list[str]) -> bool:
        in_section = False
        for line in lines:
            if cls._section_title(line, _ADSORPTION_TITLES):
                in_section = True
                continue
            if in_section and cls._table_columns(line) is not None:
                return True
        return False

    @staticmethod
    def _table_columns(line: str) -> dict[str, int] | None:
        """Positions of No., Pe, P0 and V in a table header row; ``None`` when the line is not that header."""
        cells = [unicodedata.normalize("NFKC", cell).strip().strip('"').replace(" ", "").lower()
                 for cell in line.split("\t")]
        if not cells or cells[0] not in ("no.", "no"):
            return None
        columns: dict[str, int] = {"no": 0}
        for index, cell in enumerate(cells):
            name, _, unit = cell.partition("/")
            if name in ("pe", "p0"):
                if unit != "kpa":
                    raise BELMasterParseError(f"Unsupported pressure unit in BELMaster .DAT table: {cell}")
                columns.setdefault(name, index)
            elif name == "vd":
                columns.setdefault("vd", index)
            elif name == "v":
                if unit not in ("ml(stp)g-1", "cm3(stp)g-1", "ml(stp)/g", "cm3(stp)/g"):
                    raise BELMasterParseError(f"Unsupported adsorbed-quantity unit in BELMaster .DAT table: {cell}")
                columns.setdefault("v", index)
        return columns if {"pe", "p0", "v"} <= columns.keys() else None

    @staticmethod
    def _collect_labels(lines: list[str]) -> dict[str, str]:
        """Map ``"label:"`` keys to their (unquoted) values across all sections."""
        labels: dict[str, str] = {}
        for line in lines:
            if "\t" not in line:
                continue
            key, _, value = line.partition("\t")
            # Full-width punctuation of the Japanese report ("試料重量／g：") folds to the plain form.
            key = unicodedata.normalize("NFKC", key).strip().strip('"').strip()
            if not key.endswith(":"):
                continue
            key = key[:-1].strip()
            key = _JAPANESE_LABELS.get(key, key)
            value = value.strip().strip('"')
            if key and key not in labels:
                labels[key] = value
        return labels

    @classmethod
    def _parse_system_property(cls, lines: list[str]) -> tuple[str, str]:
        """Model and software version from the first section title.

        The title may name both ("BELSORP-max Ver1.3.2t"), only the version ("Ver1.2.6") or neither;
        a version is never taken for the model, and a missing model stays the family name.
        """
        for line in lines:
            rest = cls._section_title(line, _SYSTEM_TITLES)
            if not rest:
                continue
            model, version = "", ""
            for token in rest.split():
                if re.match(r"(?i)^ver(sion)?\.?\d", token):
                    version = version or token
                elif token.upper().startswith("BELSORP"):
                    model = model or token
            return model or "BELSORP", version
        return "BELSORP", ""

    @classmethod
    def _parse_data_table(cls, lines: list[str], section_titles: tuple[str, ...]) -> list[list[float]]:
        rows: list[list[float]] = []
        in_section = False
        columns: dict[str, int] | None = None
        for line in lines:
            if not in_section:
                if cls._section_title(line, section_titles):
                    in_section = True
                continue
            stripped = line.strip()
            if columns is None:
                # The "====" divider closing the section *title* block appears before
                # the header row, so only treat dividers as section-end once data has begun.
                columns = cls._table_columns(line)
                continue
            if stripped.startswith("===="):
                break
            if not stripped:
                continue
            # Columns keep their position: an empty field must not shift the ones after it.
            fields = [field.strip().strip('"') for field in line.split("\t")]
            try:
                index = int(float(fields[columns["no"]]))
                pe = float(fields[columns["pe"]])
                p0 = float(fields[columns["p0"]])
                quantity = float(fields[columns["v"]])
            except (ValueError, IndexError):
                continue
            try:
                vd = float(fields[columns["vd"]]) if "vd" in columns else 0.0
            except (ValueError, IndexError):
                vd = 0.0
            if index == 0 and pe == 0.0 and p0 == 0.0:
                # Terminator row written by BELMaster at the end of each table.
                break
            rows.append([float(index), pe, p0, vd, quantity])
        return rows

    # -- section builders ---------------------------------------------------

    def _build_sample(self, labels: dict[str, str], file_path: Path | None = None) -> SampleInfo:
        # All four comments are kept in ``belsorp_comments``; Comment2 stays the default here.
        sample_name = pick_sample_name(self._label_text(labels, "Comment1"), self._label_text(labels, "Comment2"),
                                       [file_path.name] if file_path else [], default=2)[0]
        if not sample_name and file_path is not None:
            sample_name = file_path.stem
        mass = self._label_float(labels, "Sample weight/g")
        if mass is not None and not (1e-8 < mass < 100.0):
            mass = None
        return SampleInfo(
            sample_name=sample_name,
            operator="",
            submitter="",
            bar_code="",
            sample_mass_g=mass,
            sample_density_g_cm3=None,
        )

    def _build_run_conditions(self, labels: dict[str, str]) -> RunConditions:
        # A report always names its adsorptive; nitrogen is only assumed for a file without the field.
        adsorptive = self._label_text(labels, "Adsorptive") or "N2"
        bath_temperature = self._label_float(labels, "Meas. Temp./K")
        return RunConditions(
            evacuation_rate_mmHg_s=None,
            unrestricted_evacuate_from_mmHg=None,
            evacuation_time_h=None,
            leak_test_time_s=None,
            equilibration_interval_s=None,
            free_space_equilibration_time_h=None,
            ambient_free_space_entered_cm3=None,
            analysis_free_space_entered_cm3=None,
            desorption_test_time_s=None,
            po_reference_mmHg=None,
            bath_temperature_K=bath_temperature,
            adsorptive_short=adsorptive,
            adsorptive_name=adsorptive,
        )

    def _build_free_space(self, labels: dict[str, str]) -> FreeSpaceInfo:
        return FreeSpaceInfo(
            analysis_entered_cm3=None,
            ambient_entered_cm3=None,
            nonideality_factor=None,
            cold_free_space_cm3=None,
            warm_free_space_cm3=None,
            stem_volume_cm3=None,
            vbath_cm3=None,
            vfree_factor_cm3=None,
            vfree_factor_source="belmaster_dat_direct",
        )

    def _build_isotherm(
        self,
        adsorption_rows: list[list[float]],
        desorption_rows: list[list[float]],
    ) -> list[IsothermPoint]:
        points: list[IsothermPoint] = []
        index = 0
        for phase, rows in (("adsorption", adsorption_rows), ("desorption", desorption_rows)):
            for _, pe_kpa, p0_kpa, _vd, quantity in rows:
                if p0_kpa <= 0.0:
                    continue
                relative = pe_kpa / p0_kpa
                if not math.isfinite(relative):
                    continue
                index += 1
                absolute_mmhg = pe_kpa / MMHG_TO_KPA
                saturation_mmhg = p0_kpa / MMHG_TO_KPA
                points.append(
                    IsothermPoint(
                        index=index,
                        phase=phase,
                        record_rel_offset=0,
                        absolute_pressure_mmHg=absolute_mmhg,
                        relative_pressure=relative,
                        raw_internal_cm3_stp=quantity,
                        saturation_pressure_mmHg=saturation_mmhg,
                        elapsed_seconds=None,
                        quantity_adsorbed_cm3_g_stp=quantity,
                        quantity_adsorbed_mmol_g=quantity / CM3_STP_PER_MMOL,
                    )
                )
        return points

    @staticmethod
    def _build_target_pressure_table(isotherm: list[IsothermPoint]) -> list[TargetPressureRow]:
        rows: list[TargetPressureRow] = []
        previous_end = 0.0
        for point in isotherm:
            pressure = float(point.relative_pressure)
            if not math.isfinite(pressure) or pressure <= 0.0:
                continue
            rows.append(
                TargetPressureRow(
                    row=len(rows) + 1,
                    branch=point.phase,
                    starting_pressure_p_po=previous_end,
                    ending_pressure_p_po=pressure,
                    pressure_increment_p_po=pressure - previous_end,
                    ending_pressure_rel_offset=0,
                )
            )
            previous_end = pressure
        return rows

    # -- value helpers ------------------------------------------------------

    @staticmethod
    def _label_text(labels: dict[str, str], key: str) -> str:
        return labels.get(key, "").strip()

    @staticmethod
    def _label_float(labels: dict[str, str], key: str) -> float | None:
        value = labels.get(key)
        if value is None:
            return None
        try:
            return float(value.strip())
        except ValueError:
            return None

    def _parse_measurement_date(self, labels: dict[str, str]) -> tuple[int, str]:
        raw_date = labels.get("Date of measurement", "").strip()
        # BELMaster writes the date as yy/mm/dd (e.g. "26/01/06" == 2026-01-06).
        match = re.match(r"^(\d{2})/(\d{2})/(\d{2})$", raw_date)
        if match:
            yy, mm, dd = (int(group) for group in match.groups())
            year = 2000 + yy
            try:
                moment = datetime(year, mm, dd)
                return int(moment.timestamp()), moment.strftime("%Y-%m-%d")
            except (ValueError, OverflowError, OSError):
                pass
        return 0, raw_date

    @staticmethod
    def _parse_measurement_duration(labels: dict[str, str]) -> tuple[str, int]:
        raw_time = labels.get("Time of measurement", "").strip()
        match = re.match(r"^(\d+):([0-5]?\d):([0-5]?\d)$", raw_time)
        if not match:
            return raw_time, 0
        hours, minutes, seconds = (int(group) for group in match.groups())
        total_seconds = hours * 3600 + minutes * 60 + seconds
        return f"{hours:02d}:{minutes:02d}:{seconds:02d}", total_seconds

    @staticmethod
    def _file_modified_timestamp(path: Path) -> tuple[int, str]:
        try:
            raw = int(path.stat().st_mtime)
        except OSError:
            return 0, ""
        try:
            return raw, datetime.fromtimestamp(raw).strftime("%Y-%m-%d %H:%M:%S")
        except (OSError, OverflowError, ValueError):
            return raw, ""
