"""MicrotracBEL BELSORP exports other than the BELMaster ``.DAT`` report.

Two layouts are read here, both from a plain grid of cells so that the same
code serves a worksheet and a CSV file:

* the *AdsDes* report (``[Adsorption / desorption isotherm]``) that BELMaster
  writes as a worksheet or as CSV, in English or Japanese: label rows, one
  header row (``No, pe/kPa, p0/kPa, p/p0, Va/...``) and the points under the
  ``ADS`` and ``DES`` markers;
* the detailed measurement record of a BELSORP MAX G (``Instrument
  information`` ... ``Measurement result``), which lists every dosing step and
  numbers only the equilibrium points.

Columns are found by name and files are recognised by their structure; neither
the sheet name, the file name nor a fixed cell position is relied on.
"""

from __future__ import annotations

import csv
import io
import math
import re
import unicodedata
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Iterable, Sequence

from .belmaster import (
    CM3_STP_PER_MMOL,
    INSTRUMENT_MANUFACTURER,
    MMHG_TO_KPA,
    BELMasterDatParser,
    BELMasterParseError,
    decode_bel_text,
    pick_sample_name,
)
from .models import (
    AdsorptiveProperties,
    FreeSpaceInfo,
    IsothermPoint,
    RunConditions,
    SampleInfo,
    SmpHeader,
    TriStarResult,
)

CM3_STP_PER_MOL = CM3_STP_PER_MMOL * 1000.0
MAX_CSV_BYTES = 20_000_000

Grid = Sequence[Sequence[Any]]

# Quantity units after normalisation (see ``_unit_key``), as a factor to cm3(STP)/g.
_QUANTITY_UNITS = {
    "cm3(stp)g-1": 1.0, "cm3(stp)/g": 1.0, "ml(stp)g-1": 1.0, "ml(stp)/g": 1.0, "cc(stp)g-1": 1.0, "cc(stp)/g": 1.0,
    "molg-1": CM3_STP_PER_MOL, "mol/g": CM3_STP_PER_MOL,
    "mmolg-1": CM3_STP_PER_MMOL, "mmol/g": CM3_STP_PER_MMOL,
}
_PRESSURE_UNITS_KPA = {"kpa": 1.0, "pa": 0.001}

# Label rows of the AdsDes report, English and Japanese, after ``_key``.
_ADSDES_LABELS = {
    "mass": ("sample weight", "sample mass", "サンプル質量", "試料重量"),
    "adsorptive": ("adsorptive", "吸着質名称"),
    "temperature": ("adsorption temperature", "吸着温度"),
    "saturation": ("saturated vapor pressure", "saturation vapor pressure", "飽和蒸気圧"),
    "cross_section": ("adsorptive cross section area", "adsorption cross section area",
                      "molecular cross-sectional area", "吸着断面積"),
    "file_name": ("file name", "data file", "ファイル名"),
    "date": ("date of measurement", "analysis date", "測定日"),
    "duration": ("time of measurement", "analysis time", "測定時間"),
    "serial": ("serial number", "s/n", "シリアルナンバー"),
    "version": ("version", "software version", "バージョン"),
    "comment1": ("comment1", "コメント1"),
    "comment2": ("comment2", "コメント2"),
    "comment3": ("comment3", "コメント3"),
    "comment4": ("comment4", "コメント4"),
    "adsorption_count": ("number of adsorption data point", "number of adsorption data",
                         "adsorption data point number", "吸着データ数"),
    "desorption_count": ("number of desorption data point", "number of desorption data",
                         "desorption data point number", "脱着データ数"),
}
_ADSDES_LABEL_INDEX = {text: name for name, texts in _ADSDES_LABELS.items() for text in texts}
_FREE_TEXT_LABELS = {"comment1", "comment2", "comment3", "comment4", "file_name"}


def load_bel_csv(path: str | Path) -> TriStarResult:
    """Read a BELMaster AdsDes CSV export; anything else is refused with the reason."""
    file_path = Path(path)
    try:
        size = file_path.stat().st_size
    except OSError:
        size = 0
    if size > MAX_CSV_BYTES:
        raise BELMasterParseError(f"CSV file is too large to be a BELSORP isotherm export: {file_path.name}")
    data = file_path.read_bytes()
    if b"\x00" in data[:4096]:
        raise BELMasterParseError(f"Not a text CSV file: {file_path.name}")
    text = decode_bel_text(data)
    grid = [row for row in csv.reader(io.StringIO(text, newline=""))]
    result = adsdes_result(file_path, grid, source="csv", byte_count=len(data))
    if result is None:
        raise BELMasterParseError(
            f"Unsupported CSV file: {file_path.name} is not a BELSORP (BELMaster) adsorption/desorption "
            "isotherm export. Only that CSV layout is supported; a header row with No, pe/kPa, p0/kPa and "
            "Va or na, followed by ADS/DES rows, was not found.")
    return result


def looks_like_bel_csv(path: str | Path) -> bool:
    """Cheap test for folder listings: does the start of a CSV file hold the AdsDes header row?

    Folders of measurement data often hold other CSV files (this application exports some itself);
    only these are offered for import. A file picked explicitly is still parsed and refused with a reason.
    """
    try:
        with open(path, "rb") as stream:
            head = stream.read(16384)
    except OSError:
        return False
    if b"\x00" in head:
        return False
    text = unicodedata.normalize("NFKC", decode_bel_text(head)).replace(" ", "").lower()
    return re.search(r'(?m)^"?no\.?"?,.*\bpe/k?pa\b.*\bp0/k?pa\b', text) is not None


def workbook_result(path: Path, sheets: Iterable[tuple[str, Grid]]) -> TriStarResult | None:
    """A BELSORP result from the sheets of a workbook, or ``None`` when it is not one of these layouts."""
    sheets = list(sheets)
    byte_count = _file_size(path)
    for name, grid in sheets:
        result = maxg_result(path, grid, source=f"sheet:{name}", byte_count=byte_count)
        if result is not None:
            return result
    for name, grid in sheets:
        result = adsdes_result(path, grid, source=f"sheet:{name}", byte_count=byte_count)
        if result is not None:
            return result
    return None


# -- AdsDes report --------------------------------------------------------


def adsdes_result(path: Path, grid: Grid, *, source: str, byte_count: int) -> TriStarResult | None:
    header = _find_adsdes_header(grid)
    if header is None:
        return None
    header_row, columns, quantity_factor, quantity_unit, pressure_factors = header
    where = f"{path.name} ({source})"
    labels = _adsdes_labels(grid[:header_row])

    branch = ""
    numbers = {"adsorption": 0, "desorption": 0}
    rows: list[tuple[str, float, float, float | None, float]] = []
    for row_index in range(header_row + 1, len(grid)):
        row = grid[row_index]
        first = _key(row[columns["no"]] if columns["no"] < len(row) else None)
        if first in ("ads", "adsorption", "des", "desorption"):
            if any(not _blank(cell) for index, cell in enumerate(row) if index != columns["no"]):
                continue
            branch = "adsorption" if first.startswith("ads") else "desorption"
            continue
        number = _positive_integer(row[columns["no"]] if columns["no"] < len(row) else None)
        if number is None:
            if all(_blank(cell) for cell in row):
                continue
            if _number(row[columns["no"]] if columns["no"] < len(row) else None) == 0 and all(
                    (_number(cell) or 0.0) == 0.0 for cell in row if not _blank(cell)):
                continue  # all-zero terminator row
            if branch and any(_number(row[index]) is not None for index in (columns["pe"], columns["p0"])
                              if index < len(row)):
                raise BELMasterParseError(f"{where}: row {row_index + 1} has pressures but no point number")
            continue
        if not branch:
            raise BELMasterParseError(f"{where}: row {row_index + 1} is a data row before the ADS/DES marker")
        numbers[branch] += 1
        if number != numbers[branch]:
            raise BELMasterParseError(
                f"{where}: {branch} point numbers are not consecutive at row {row_index + 1} "
                f"(found {number}, expected {numbers[branch]})")
        values = {}
        for name in ("pe", "p0", "quantity"):
            values[name] = _number(row[columns[name]]) if columns[name] < len(row) else None
            if values[name] is None or not math.isfinite(values[name]):
                raise BELMasterParseError(f"{where}: {branch} point {number} (row {row_index + 1}) has no {name} value")
        reported = None
        if "ratio" in columns and columns["ratio"] < len(row):
            reported = _number(row[columns["ratio"]])
        rows.append((branch, values["pe"] * pressure_factors[0], values["p0"] * pressure_factors[1], reported,
                     values["quantity"] * quantity_factor))
    if not rows:
        raise BELMasterParseError(f"{where}: no isotherm points under the ADS/DES markers")
    for name, key in (("adsorption", "adsorption_count"), ("desorption", "desorption_count")):
        declared = _number(labels.get(key, (None,))[0])
        if declared is not None and int(declared) != numbers[name]:
            raise BELMasterParseError(
                f"{where}: the file declares {int(declared)} {name} points but {numbers[name]} were read")

    points, ratio_note = _points(rows, where)
    mass = _number(labels.get("mass", (None,))[0])
    if mass is not None and not (1e-8 < mass < 100.0):
        mass = None
    adsorptive = _text(labels.get("adsorptive", (None,))[0])
    temperature = _temperature_k(labels.get("temperature"))
    comments = [_text(labels.get(f"comment{index}", (None,))[0]) for index in range(1, 5)]
    file_label = _text(labels.get("file_name", (None,))[0])
    sample_name, name_source = pick_sample_name(comments[0], comments[1], [file_label, path.name], default=1)
    operator = comments[1] if name_source.startswith("comment1") else ""
    if not sample_name:
        sample_name, name_source = (Path(file_label).stem, "data_file_name") if file_label else (path.stem, "file_name")
    created_raw, created_time = _measurement_date(labels.get("date", (None,))[0])
    duration_text, duration_seconds = _duration(labels.get("duration", (None,))[0])
    version = _text(labels.get("version", (None,))[0])
    options: dict[str, Any] = {
        "instrument_manufacturer": INSTRUMENT_MANUFACTURER,
        "instrument_model": "",
        "instrument_software": version,
        "instrument_serial": _text(labels.get("serial", (None,))[0]),
        "belsorp_import_source": f"adsdes:{source}",
        "belsorp_quantity_unit": quantity_unit,
        "belsorp_relative_pressure_note": ratio_note,
        "belsorp_sample_name_source": name_source,
        "belsorp_comments": comments,
        "belsorp_source_data_file": file_label,
        "target_pressure_table_source": "measured_isotherm_pressure_sequence",
    }
    if created_time:
        options["test_started_time"] = created_time
        options["test_started_raw"] = created_raw
    if duration_text:
        options["test_duration_time"] = duration_text
        options["test_duration_seconds"] = duration_seconds
        options["test_duration_source"] = "BELSORP Time of measurement"
    if comments[2]:
        options["belmaster_pretreatment"] = comments[2]
    saturation = _number(labels.get("saturation", (None,))[0])
    cross_section = _number(labels.get("cross_section", (None,))[0])
    return _result(path, byte_count, points, options, version=version, created=(created_raw, created_time),
                   sample_name=sample_name, operator=operator, mass=mass, adsorptive=adsorptive,
                   temperature=temperature, saturation_kpa=saturation, cross_section=cross_section)


def _find_adsdes_header(grid: Grid):
    """Header row of the AdsDes table: (row, columns, quantity factor, quantity unit, pressure factors)."""
    for row_index, row in enumerate(grid):
        cells = [_unit_key(cell) for cell in row]
        if not cells or "p/p0" not in cells and not any(cell.startswith("pe/") for cell in cells):
            continue
        columns: dict[str, int] = {}
        units: dict[str, str] = {}
        for index, cell in enumerate(cells):
            name, _, unit = cell.partition("/")
            if cell in ("no", "no."):
                columns.setdefault("no", index)
            elif cell == "p/p0":
                columns.setdefault("ratio", index)
            elif name in ("pe", "p0") and unit:
                columns.setdefault(name, index)
                units.setdefault(name, unit)
            elif name in ("va", "na", "v") and unit:
                columns.setdefault("quantity", index)
                units.setdefault("quantity", unit)
        if not {"no", "pe", "p0", "quantity"} <= columns.keys():
            continue
        # A table of this shape is the report only with its ADS marker below.
        if not any(_key(later[columns["no"]] if columns["no"] < len(later) else None) in ("ads", "adsorption")
                   for later in grid[row_index + 1: row_index + 4]):
            continue
        for name in ("pe", "p0"):
            if units[name] not in _PRESSURE_UNITS_KPA:
                raise BELMasterParseError(
                    f"Unsupported pressure unit in BELSORP isotherm table: {_text(row[columns[name]])}")
        if units["quantity"] not in _QUANTITY_UNITS:
            raise BELMasterParseError(
                f"Unsupported adsorbed-quantity unit in BELSORP isotherm table: {_text(row[columns['quantity']])}")
        return (row_index, columns, _QUANTITY_UNITS[units["quantity"]], _text(row[columns["quantity"]]),
                (_PRESSURE_UNITS_KPA[units["pe"]], _PRESSURE_UNITS_KPA[units["p0"]]))
    return None


def _adsdes_labels(rows: Grid) -> dict[str, tuple[Any, str]]:
    """``name -> (value, unit)`` for the label rows above the table (several label/value pairs per row)."""
    labels: dict[str, tuple[Any, str]] = {}
    for row in rows:
        for index, cell in enumerate(row):
            if not isinstance(cell, str):
                continue
            name = _ADSDES_LABEL_INDEX.get(_key(cell).rstrip(":").strip())
            if name is None or name in labels:
                continue
            following = list(row[index + 1: index + 4])
            if name in _FREE_TEXT_LABELS:
                # A comment may contain the separator itself ("COMMENT4,, Vacuum degree ...").
                rest = [_text(value) for value in row[index + 1:]]
                if name.startswith("comment"):
                    labels[name] = (", ".join(part for part in rest if part), "")
                else:
                    labels[name] = (next((part for part in rest if part), ""), "")
                continue
            value, unit = None, ""
            for position, candidate in enumerate(following):
                if _blank(candidate):
                    continue
                if isinstance(candidate, str) and _key(candidate).rstrip(":").strip() in _ADSDES_LABEL_INDEX:
                    break
                value = candidate
                after = following[position + 1] if position + 1 < len(following) else None
                if isinstance(after, str) and after.strip().startswith("["):
                    unit = after.strip()
                break
            labels[name] = (value, unit)
    return labels


# -- BELSORP MAX G measurement record --------------------------------------


def maxg_result(path: Path, grid: Grid, *, source: str, byte_count: int) -> TriStarResult | None:
    cells: dict[str, list[tuple[int, int]]] = {}
    for row_index, row in enumerate(grid):
        for column_index, cell in enumerate(row):
            if isinstance(cell, str):
                text = cell.strip()
                if text in ("Instrument information", "Measurement result", "Instrument name"):
                    cells.setdefault(text, []).append((row_index, column_index))
    if not all(name in cells for name in ("Instrument information", "Measurement result", "Instrument name")):
        return None
    labels = _maxg_labels(grid)
    instrument = _text(labels.get("instrument name"))
    if "belsorp" not in instrument.lower():
        return None
    where = f"{path.name} ({source})"
    start = cells["Measurement result"][0][0]

    blocks = _maxg_blocks(grid, start, where)
    if "adsorption" not in blocks:
        raise BELMasterParseError(f"{where}: the measurement result has no adsorption table (N, Pe, P0, V)")
    rows: list[tuple[str, float, float, float | None, float]] = []
    elapsed: list[int | None] = []
    masks: list[dict[str, Any]] = []
    for branch in ("adsorption", "desorption"):
        block = blocks.get(branch)
        if block is None:
            continue
        for number, pe, p0, quantity, seconds, mask in block["rows"]:
            rows.append((branch, pe, p0, None, quantity))
            elapsed.append(seconds)
            if mask not in (None, ""):
                masks.append({"branch": branch, "number": number, "mask": mask})
    if not rows:
        raise BELMasterParseError(f"{where}: no numbered measurement points in the measurement result")
    points, ratio_note = _points(rows, where, elapsed=elapsed)

    mass = _number(labels.get("sample weight(g)"))
    if mass is not None and not (1e-8 < mass < 100.0):
        mass = None
    version = _text(labels.get("software version"))
    created_raw, created_time = _measurement_date(labels.get("measurement date"))
    duration_text, duration_seconds = _duration(labels.get("measurement time"))
    options: dict[str, Any] = {
        "instrument_manufacturer": INSTRUMENT_MANUFACTURER,
        "instrument_model": instrument,
        # The record names the measurement software of the instrument, not BELMaster.
        "instrument_software": f"{instrument} {version}".strip(),
        "instrument_serial": _text(labels.get("instrument s/n")),
        "belsorp_import_source": f"maxg_measurement_record:{source}",
        "belsorp_quantity_unit": "cm3(STP)/g",
        "belsorp_pressure_unit": blocks["adsorption"]["pressure_unit"],
        "belsorp_relative_pressure_note": ratio_note,
        "belsorp_p0_mode": _text(labels.get("p0 measurement")),
        "belsorp_comments": [_text(labels.get("comments"))],
        "target_pressure_table_source": "measured_isotherm_pressure_sequence",
    }
    if created_time:
        options["test_started_time"] = created_time
        options["test_started_raw"] = created_raw
    if duration_text:
        options["test_duration_time"] = duration_text
        options["test_duration_seconds"] = duration_seconds
        options["test_duration_source"] = "BELSORP Measurement time"
    if masks:
        options["belsorp_mask_flags"] = masks
        options["belsorp_mask_note"] = "Mask column has values whose meaning is not verified; points were kept."
    return _result(path, byte_count, points, options, version=version, created=(created_raw, created_time),
                   sample_name=_text(labels.get("sample name")) or path.stem, operator=_text(labels.get("operator name")),
                   mass=mass, adsorptive=_text(labels.get("adsorptive")),
                   temperature=_number(labels.get("ads. temp(k)")), saturation_kpa=None,
                   cross_section=_number(labels.get("crosssectional area(nm2)")))


def _maxg_labels(grid: Grid) -> dict[str, Any]:
    """First value to the right of each label cell (``Sample name | mof1``)."""
    wanted = {"instrument name", "instrument s/n", "software version", "sample name", "sample weight(g)", "comments",
              "operator name", "measurement date", "measurement time", "adsorptive", "ads. temp(k)",
              "p0 measurement", "crosssectional area(nm2)"}
    labels: dict[str, Any] = {}
    for row in grid:
        for index, cell in enumerate(row):
            if not isinstance(cell, str):
                continue
            key = re.sub(r"\s+", " ", cell.strip()).lower()
            if key in wanted and key not in labels:
                labels[key] = row[index + 1] if index + 1 < len(row) else None
            break  # labels are the first text of their row
    return labels


def _maxg_blocks(grid: Grid, start: int, where: str) -> dict[str, dict[str, Any]]:
    blocks: dict[str, dict[str, Any]] = {}
    row_index = start + 1
    branch = ""
    declared: int | None = None
    while row_index < len(grid):
        row = grid[row_index]
        texts = [cell.strip() for cell in row if isinstance(cell, str)]
        if "Adsorption side" in texts or "Desorption side" in texts:
            branch = "adsorption" if "Adsorption side" in texts else "desorption"
            declared = None
            row_index += 1
            continue
        if branch and declared is None:
            for index, cell in enumerate(row):
                if isinstance(cell, str) and re.match(r"(?i)^no\.? of (ads|des)\. measurement point", cell.strip()):
                    declared_value = _number(row[index + 1] if index + 1 < len(row) else None)
                    declared = int(declared_value) if declared_value is not None else None
        columns = _maxg_columns(row) if branch else None
        if columns is None:
            row_index += 1
            continue
        if branch in blocks:
            raise BELMasterParseError(f"{where}: more than one {branch} table in the measurement result")
        names, pressure_factor, pressure_unit = columns
        rows = []
        row_index += 1
        while row_index < len(grid):
            row = grid[row_index]
            marker = row[names["N"]] if names["N"] < len(row) else None
            if any(isinstance(cell, str) and (cell.strip() in ("Adsorption side", "Desorption side")
                                              or re.fullmatch(r"[-=]{4,}", cell.strip())) for cell in row):
                break
            number = _positive_integer(marker)
            if number is None:
                # Dosing steps carry no number and the initial row is numbered 0.
                if not _blank(marker) and _number(marker) != 0:
                    raise BELMasterParseError(f"{where}: unexpected point number {marker!r} in row {row_index + 1}")
                row_index += 1
                continue
            if number != len(rows) + 1:
                raise BELMasterParseError(
                    f"{where}: {branch} point numbers are not consecutive at row {row_index + 1} "
                    f"(found {number}, expected {len(rows) + 1})")
            values = {}
            for name in ("Pe", "P0", "V"):
                values[name] = _number(row[names[name]]) if names[name] < len(row) else None
                if values[name] is None or not math.isfinite(values[name]):
                    raise BELMasterParseError(f"{where}: {branch} point {number} (row {row_index + 1}) has no {name}")
            seconds = _elapsed_seconds(row[names["ET"]]) if "ET" in names and names["ET"] < len(row) else None
            mask = row[names["Mask"]] if "Mask" in names and names["Mask"] < len(row) else None
            if isinstance(mask, str):
                mask = mask.strip()
            rows.append((number, values["Pe"] * pressure_factor, values["P0"] * pressure_factor, values["V"],
                         seconds, mask))
            row_index += 1
        if declared is not None and declared != len(rows):
            raise BELMasterParseError(
                f"{where}: the file declares {declared} {branch} points but {len(rows)} numbered rows were read")
        blocks[branch] = {"rows": rows, "pressure_unit": pressure_unit}
        branch = ""
    return blocks


def _maxg_columns(row: Sequence[Any]):
    """Columns of a result table by exact name (``Pe`` is not ``Pe2``; ``V`` is not ``Vd`` or ``V1``)."""
    names: dict[str, int] = {}
    units: dict[str, str] = {}
    for index, cell in enumerate(row):
        if not isinstance(cell, str):
            continue
        match = re.fullmatch(r"(N|Pe|P0|V|ET|Mask)\s*(?:[(\[/]\s*([^)\]]+?)\s*[)\]]?)?", cell.strip())
        if match and match.group(1) not in names:
            names[match.group(1)] = index
            units[match.group(1)] = _unit_key(match.group(2) or "")
    if not {"N", "Pe", "P0", "V"} <= names.keys():
        return None
    if units["Pe"] != units["P0"]:
        raise BELMasterParseError("BELSORP measurement record: Pe and P0 are in different units")
    # This record writes bare "Pe"/"P0" in pascal; a unit in the header wins.
    unit = units["Pe"] or "pa"
    if unit not in _PRESSURE_UNITS_KPA:
        raise BELMasterParseError(f"Unsupported pressure unit in BELSORP measurement record: {units['Pe']}")
    if units["V"] and units["V"] not in ("cm3(stp)/g", "cm3(stp)g-1", "ml(stp)/g", "ml(stp)g-1"):
        raise BELMasterParseError(f"Unsupported adsorbed-quantity unit in BELSORP measurement record: {units['V']}")
    return names, _PRESSURE_UNITS_KPA[unit], "Pa" if unit == "pa" else "kPa"


# -- shared builders -------------------------------------------------------


def _points(rows, where: str, *, elapsed: list[int | None] | None = None) -> tuple[list[IsothermPoint], str]:
    """Points in the order of the source; the saturation pressure of every row is its own."""
    points: list[IsothermPoint] = []
    worst = 0.0
    used_reported = 0
    for index, (branch, pe_kpa, p0_kpa, reported, quantity) in enumerate(rows):
        if not (p0_kpa > 0.0) or not math.isfinite(p0_kpa):
            raise BELMasterParseError(
                f"{where}: {branch} point {index + 1} has no positive saturation pressure P0 ({p0_kpa!r}); "
                "the relative pressure cannot be determined")
        relative = pe_kpa / p0_kpa
        if reported is not None and math.isfinite(reported):
            scale = max(abs(relative), abs(reported))
            deviation = abs(relative - reported) / scale if scale > 0.0 else 0.0
            worst = max(worst, deviation)
            # Reports print p/p0 with few digits; beyond rounding, trust the printed value.
            if deviation > 0.02 and abs(relative - reported) > 1e-6:
                relative = reported
                used_reported += 1
        points.append(IsothermPoint(
            index=index + 1,
            phase=branch,
            record_rel_offset=0,
            absolute_pressure_mmHg=pe_kpa / MMHG_TO_KPA,
            relative_pressure=relative,
            raw_internal_cm3_stp=quantity,
            saturation_pressure_mmHg=p0_kpa / MMHG_TO_KPA,
            elapsed_seconds=elapsed[index] if elapsed else None,
            quantity_adsorbed_cm3_g_stp=quantity,
            quantity_adsorbed_mmol_g=quantity / CM3_STP_PER_MMOL,
        ))
    if any(row[3] is not None for row in rows):
        note = f"pe/p0 per row; largest relative difference to the printed p/p0 is {worst:.3g}"
        if used_reported:
            note += f"; the printed p/p0 was used for {used_reported} rows that disagree with pe/p0"
    else:
        note = "pe/p0 per row (no p/p0 column in the source)"
    return points, note


def _result(path: Path, byte_count: int, points: list[IsothermPoint], options: dict[str, Any], *, version: str,
            created: tuple[int, str], sample_name: str, operator: str, mass: float | None, adsorptive: str,
            temperature: float | None, saturation_kpa: float | None, cross_section: float | None) -> TriStarResult:
    modified_raw, modified_time = BELMasterDatParser._file_modified_timestamp(path)
    header = SmpHeader(
        file_path=str(path.resolve()), file_name=path.name, byte_count=byte_count, magic="BELSORP", version=version,
        created_raw=created[0], created_time=created[1], modified_raw=modified_raw, modified_time=modified_time,
        directory_offset=0, directory_size=0)
    sample = SampleInfo(sample_name=sample_name, operator=operator, submitter="", bar_code="", sample_mass_g=mass,
                        sample_density_g_cm3=None)
    run_conditions = RunConditions(
        evacuation_rate_mmHg_s=None, unrestricted_evacuate_from_mmHg=None, evacuation_time_h=None,
        leak_test_time_s=None, equilibration_interval_s=None, free_space_equilibration_time_h=None,
        ambient_free_space_entered_cm3=None, analysis_free_space_entered_cm3=None, desorption_test_time_s=None,
        po_reference_mmHg=None, bath_temperature_K=temperature,
        # Never assume nitrogen: an unnamed adsorptive stays unnamed.
        adsorptive_short=adsorptive, adsorptive_name=adsorptive)
    free_space = FreeSpaceInfo(
        analysis_entered_cm3=None, ambient_entered_cm3=None, nonideality_factor=None, cold_free_space_cm3=None,
        warm_free_space_cm3=None, stem_volume_cm3=None, vbath_cm3=None, vfree_factor_cm3=None,
        vfree_factor_source="belsorp_report_direct")
    properties = None
    if adsorptive or cross_section or saturation_kpa:
        psat = [{"index": 1, "saturation_pressure_mmHg": saturation_kpa / MMHG_TO_KPA}] if saturation_kpa else []
        properties = AdsorptiveProperties(
            adsorptive=adsorptive, mnemonic=adsorptive, max_manifold_pressure_mmHg=None,
            max_manifold_pressure_kPa=None, nonideality_factor=None, density_conversion_factor=None,
            thermal_transpiration_hard_sphere_A=None, thermal_transpiration_hard_sphere_nm=None,
            molecular_cross_sectional_area_nm2=cross_section if cross_section else None, ui_field_rel101=None,
            psat_table=psat)
    return TriStarResult(
        header=header, subsets=[], sample=sample, run_conditions=run_conditions,
        target_pressure_table=BELMasterDatParser._build_target_pressure_table(points), free_space=free_space,
        po_records=[], isotherm=points, adsorptive_properties=properties, log_messages=[], sample_tube_strings=[],
        method_options=options, raw_strings={})


# -- value helpers ---------------------------------------------------------


def _key(value: Any) -> str:
    """Label text for comparison: width-folded, lower case, single spaces. The source text is kept elsewhere."""
    if not isinstance(value, str):
        return ""
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", value)).strip().lower()


def _unit_key(value: Any) -> str:
    """Header or unit text without spaces and exponent marks: ``Va/cm^3(STP) g^-1`` -> ``va/cm3(stp)g-1``."""
    text = _key(value).replace(" ", "").replace("^", "").replace("³", "3").replace("⁻¹", "-1")
    return text.replace("−", "-").replace("·", "")


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        text = unicodedata.normalize("NFKC", value).strip()
        if not re.fullmatch(r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?", text):
            return None
        return float(text)
    return None


def _positive_integer(value: Any) -> int | None:
    number = _number(value)
    if number is None or number < 1 or not float(number).is_integer():
        return None
    return int(number)


def _temperature_k(entry: tuple[Any, str] | None) -> float | None:
    if not entry:
        return None
    number = _number(entry[0])
    if number is None:
        return None
    unit = _key(entry[1]).strip("[]")
    if unit in ("c", "°c", "℃"):
        return number + 273.15
    return number


def _elapsed_seconds(value: Any) -> int | None:
    """Elapsed time of a point, which may exceed 24 hours: text, a day fraction or a spreadsheet time value."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, timedelta):
        return int(round(value.total_seconds()))
    if isinstance(value, datetime):
        # A duration of a day or more read back as a date of January 1900 (day 1 = 1900-01-01).
        origin = datetime(1899, 12, 31) if value < datetime(1900, 3, 1) else datetime(1899, 12, 30)
        return int(round((value - origin).total_seconds()))
    if isinstance(value, time):
        return value.hour * 3600 + value.minute * 60 + value.second
    if isinstance(value, (int, float)):
        return int(round(float(value) * 86400.0))
    match = re.fullmatch(r"\s*(\d+):([0-5]?\d):([0-5]?\d)(?:\.\d+)?\s*", str(value))
    if not match:
        return None
    hours, minutes, seconds = (int(group) for group in match.groups())
    return hours * 3600 + minutes * 60 + seconds


def _duration(value: Any) -> tuple[str, int]:
    seconds = _elapsed_seconds(value)
    if seconds is None or seconds < 0:
        return _text(value), 0
    return f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}", seconds


def _measurement_date(value: Any) -> tuple[int, str]:
    moment: datetime | None = None
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, date):
        moment = datetime(value.year, value.month, value.day)
    elif isinstance(value, (int, float)) and not isinstance(value, bool) and 20000 < value < 80000:
        moment = datetime(1899, 12, 30) + timedelta(days=float(value))  # spreadsheet day number
    elif isinstance(value, str):
        text = value.strip()
        for pattern in ("%m/%d/%Y %I:%M:%S %p", "%Y/%m/%d %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%y/%m/%d", "%y.%m.%d",
                        "%d.%m.%Y", "%Y/%m/%d", "%Y-%m-%d"):
            try:
                moment = datetime.strptime(text, pattern)
                break
            except ValueError:
                continue
    if moment is None:
        return 0, _text(value)
    try:
        raw = int(moment.timestamp())
    except (OverflowError, OSError, ValueError):
        raw = 0
    if moment.time() == time(0, 0):
        return raw, moment.strftime("%Y-%m-%d")
    return raw, moment.strftime("%Y-%m-%d %H:%M:%S")


def _file_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0
