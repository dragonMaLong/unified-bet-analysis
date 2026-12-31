"""Lossless reader for the observed PAS 10.06 JWGBP project container.

Derived from public research files (DOI 10.1039/D4RA05672H, Micro200B; DOI 10.5281/zenodo.17634315,
Micro300C with same-run vendor exports). The container is either plain XML or lowercase ASCII hex
with (byte index modulo 48) subtracted from each hex character. Decoding exposes XML pressure/calibration records,
not evaluated uptake. ``load_jwgb_project`` rebuilds it from the gas balance. Five Micro300C projects
match their vendor Excel exports on all 359 rows to five decimals; any other profile is labelled as not
checked against a vendor result.
"""
from __future__ import annotations

from tristar_bet.i18n import tr

from dataclasses import dataclass, replace
from datetime import datetime
import hashlib
import math
from pathlib import Path
import xml.etree.ElementTree as ET

MAX_PROJECT_BYTES = 16 * 1024 * 1024
_HEX = frozenset(b"0123456789abcdef")


@dataclass(frozen=True)
class JwgbProjectDocument:
    xml: bytes
    root: ET.Element
    source_sha256: str
    source_bytes: int


def decode_jwgb_project(data: bytes) -> JwgbProjectDocument:
    """Strictly decode the observed envelope, then validate the whole XML.

    No lossy character replacement, whitespace skipping, or wrapped byte
    arithmetic: every encoded byte must map to a lowercase hex character.
    Unknown formats fail rather than being guessed into an isotherm.
    """
    if not data or len(data) > MAX_PROJECT_BYTES:
        raise ValueError(tr("JWGBP 编码长度无效或超过 16 MiB"))
    if data.lstrip(b"\xef\xbb\xbf \t\r\n").startswith(b"<"):
        # PAS 10.06.08.07 also saves the same document as plain XML (seen beside encoded files
        # from the same station and version), so the envelope is chosen by content.
        xml = data
    else:
        if len(data) % 2:
            raise ValueError(tr("JWGBP 编码长度无效或超过 16 MiB"))
        hexadecimal = bytearray(len(data))
        for index, value in enumerate(data):
            character = value + index % 48
            if character not in _HEX:
                raise ValueError(tr('JWGBP 编码在字节 {0} 处无效', index))
            hexadecimal[index] = character
        xml = bytes.fromhex(hexadecimal.decode("ascii"))
    try:
        text = xml.decode("utf-8-sig")
        if "<!DOCTYPE" in text.upper() or "<!ENTITY" in text.upper():
            raise ValueError(tr("JWGBP 不支持 DTD 或实体声明"))
        root = ET.fromstring(text)
    except (UnicodeError, ET.ParseError) as exc:
        raise ValueError(tr("JWGBP 解码后不是完整的 UTF-8 XML")) from exc
    if root.tag != "doc" or root.get("Ver") != "1":
        raise ValueError(tr("尚未验证此 JWGBP 文档版本"))
    for name in ("Config", "Data"):
        section = root.find(name)
        if section is None or section.get("Ver") != "1":
            raise ValueError(tr('JWGBP 缺少或不支持 {0} 数据块', name))
    return JwgbProjectDocument(xml, root, hashlib.sha256(data).hexdigest(), len(data))


def read_jwgb_project(path: str | Path) -> JwgbProjectDocument:
    with Path(path).open("rb") as stream:
        data = stream.read(MAX_PROJECT_BYTES + 1)
    return decode_jwgb_project(data)
class JwgbProjectParseError(ValueError):
    """A decoded JWGBP project whose records cannot be read as an isotherm."""


PROJECT_NOTE = ("重建吸附量：按文件内氦气校准和压力/温度记录计算。该算法已与 5 份 Micro300C 同次测试的原厂导出"
                "逐点吻合（359/359，五位小数），但未与本文件的原厂结果核验。")
PROJECT_UNTESTED_NOTE = "本文件的机型或测试配置不在已核对范围内，数值仅供参考。"
PROJECT_OPEN_LOOP_NOTE = "脱附支未按原厂规则闭合（{0}），显示的是未修正的累计气量。"
PROJECT_BET_RANGE_NOTE = "文件保存的 BET 区间 {0}–{1} 内只有 {2} 个吸附点，不足以拟合，已改用自动选区。"
PROJECT_LOW_SIGNAL_NOTE = "重建吸附量有 {0} 个点为零或负值，样品信号低于仪器分辨，相应区间不能用于比表面积计算。"
PROJECT_PRESSURE_ONLY_NOTE = ("仅导入原始压力记录；吸附量尚未还原，暂不能计算比表面积和孔径。"
                              "请使用原厂导出的等温线 Excel 或 RAW 进行定量分析。")
_REFERENCE_PD = -0.00001


def _project_number(value, field):
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise JwgbProjectParseError(tr('JWGBP 字段 {0} 缺失或不是数字', field)) from exc
    if not math.isfinite(number):
        raise JwgbProjectParseError(tr('JWGBP 字段 {0} 缺失或不是数字', field))
    return number


def _project_time(value, field):
    try:
        return datetime.strptime((value or "").strip(), "%Y-%m-%d %H:%M:%S")
    except ValueError as exc:
        raise JwgbProjectParseError(tr('JWGBP 字段 {0} 时间格式无效', field)) from exc


# Settings of the five Micro300C projects whose vendor exports the reconstruction reproduces.
_TESTED_PROFILE = {
    "Config/Station/Model": ("Micro300C",), "Config/TestMethod": ("0x8",),
    "Config/Base/Version": ("10.06.00.79", "10.06.08.07"), "Config/Base/DoseGasType": ("1",),
    "Config/LabParamBae/AdsorbGas": ("N2",), "Config/LabParamEx/AutoTestQ": ("1",),
    "Config/LabParamEx/FastTestQ": ("0",), "Config/LabParamEx/AfterDesorbTestQ": ("1",),
    "Config/LabParamEx/IsMicropore": ("1",), "Config/LabParamEx/DynamicP0": ("1",),
}


def _close_project_desorption(rows):
    """Vendor export rule for the desorption branch, inferred from five Micro300C pairs.

    With A(x) the adsorption branch interpolated in acquisition order and D the running gas balance,
    g = A(x_last) - D_last and V(j) = max(D(j) + g*j/(n-1), A(x_j)), j counted from the shared turning
    row.  Only a negative g was observed; anything else is returned unchanged with the reason.
    """
    ads = [row for row in rows if row["phase"] == "adsorption" and not row["is_reference"]]
    des = [row for row in rows if row["phase"] == "desorption"]
    info = {"applied": False, "gap_cm3_g": None, "floor_points": 0, "reason": None, "rule": "jwgbp_linear_shift"}
    if len(ads) < 2 or len(des) < 2 or not des[0]["is_reference"]:
        info["reason"] = "incomplete_branches"
        return rows, info

    def adsorption_at(x):
        brackets = [(a, b) for a, b in zip(ads, ads[1:]) if a["relative_pressure"] <= x < b["relative_pressure"]]
        if len(brackets) != 1:
            raise LookupError
        a, b = brackets[0]
        return a["candidate_cm3_g"] + (x - a["relative_pressure"]) / (b["relative_pressure"] - a["relative_pressure"]) * (
            b["candidate_cm3_g"] - a["candidate_cm3_g"])

    try:
        gap = adsorption_at(des[-1]["relative_pressure"]) - des[-1]["candidate_cm3_g"]
        floors = [adsorption_at(row["relative_pressure"]) for row in des[1:]]
    except LookupError:
        info["reason"] = "desorption_pressure_without_unique_adsorption_bracket"
        return rows, info
    info["gap_cm3_g"] = gap
    if gap >= 0:
        info["reason"] = "nonnegative_gap_not_observed"
        return rows, info
    last = len(des) - 1
    closed = {}
    for ordinal, (row, floor) in enumerate(zip(des[1:], floors), start=1):
        raw = row["candidate_cm3_g"]
        shifted = raw + gap * ordinal / last
        info["floor_points"] += floor > shifted + 1e-10
        closed[row["record_id"]] = {**row, "candidate_cm3_g": max(floor, shifted), "raw_candidate_cm3_g": raw,
                                    "closure_shift_cm3_g": gap * ordinal / last, "adsorption_floor_cm3_g": floor}
    info["applied"] = True
    return [closed.get(row["record_id"], row) if row["phase"] == "desorption" else row for row in rows], info


def _project_reconstruction(root, records, points, sources, mass):
    """Gas balance of the PAS project; raises ValueError when the file is outside what it covers."""
    from .jwgb_reconstruction import calibrated_q, reconstruct

    text = lambda key: (root.findtext(key) or "").strip()
    if any(record.get("IsBalance") != "1" for record in records):
        raise ValueError(tr("JWGBP 含未平衡记录，尚未覆盖其吸附量重建"))
    vd = _project_number(text("Config/LabParamBae/Vd"), "Vd")
    stored_q = _project_number(text("Config/LabParamEx/QValue"), "QValue")
    factor = _project_number(text("Config/LabParamBae/NonIdealityFactor") or "0", "NonIdealityFactor")
    automatic = text("Config/LabParamEx/AutoTestQ")
    q_records = [dict(row.attrib) for row in root.findall("Data/Q/Item")]
    if automatic == "1":
        if abs(calibrated_q(q_records) - stored_q) > 5.00001e-7:
            raise ValueError(tr("氦气校准复算 Q 与文件六位小数 Q 不一致"))
    elif automatic != "0":
        raise ValueError(tr("未知的自动 Q 模式"))
    # The vendor export applies the dose non-ideality multiplier (1 + c*Pcd): 211/211 adsorption and
    # turning rows of the Micro300C pairs match with it on.
    calculated = reconstruct(
        {"records": [{**record, "Balance": record["IsBalance"]} for record in records], "vd_cm3": vd,
         "mass_g": mass, "stored_q": stored_q, "q_records": q_records, "nonideality_factor": factor},
        rounded_q=automatic == "0", nonideal=True)
    rows, closure = _close_project_desorption(calculated["rows"])
    measured = [row for row in rows if not row["is_reference"]]
    if [(row["phase"], row["record_id"]) for row in measured] != sources:
        raise ValueError(tr("重建记录与压力点不对应"))
    rebuilt = []
    for point, row in zip(points, measured):
        value = row["candidate_cm3_g"]
        if not math.isfinite(value):
            raise ValueError(tr("重建气量溢出"))
        rebuilt.append(replace(point, raw_internal_cm3_stp=value * mass, quantity_adsorbed_cm3_g_stp=value,
                               quantity_adsorbed_mmol_g=value / 22.414))
    tested = (all(text(key) in allowed for key, allowed in _TESTED_PROFILE.items())
              and _project_number(text("Config/LabParamBae/AdsorbTemp").replace(",", "."), "AdsorbTemp") == 77.35)
    nonpositive = sum(1 for point in rebuilt if point.phase == "adsorption" and point.quantity_adsorbed_cm3_g_stp <= 0)
    notice = tr(PROJECT_NOTE)
    if not tested:
        notice += tr(PROJECT_UNTESTED_NOTE)
    if nonpositive:
        notice += tr(PROJECT_LOW_SIGNAL_NOTE, nonpositive)
    if not closure["applied"] and any(point.phase == "desorption" for point in rebuilt):
        notice += tr(PROJECT_OPEN_LOOP_NOTE, closure["reason"])
    metadata = {
        "quantity_status": "reconstructed_unvalidated", "jwgb_reconstructed": True, "import_notice": notice,
        "jwgb_reconstruction_profile": f"{text('Config/Station/Model')}-{text('Config/Base/Version')}-JWGBP",
        "jwgb_reconstruction_q": calculated["q_used"], "jwgb_reconstruction_q_stored": stored_q,
        "jwgb_reconstruction_vd_cm3": vd, "jwgb_reconstruction_nonideality": factor,
        "jwgb_reconstruction_nonideality_applied": True,
        "jwgb_reconstruction_validation": ("micro300c_profile_five_same_run_exports_match" if tested
                                           else "jwgbp_profile_without_vendor_reference"),
        "jwgb_reconstruction_calibration_source": ("helium_calibration_records" if automatic == "1"
                                                   else "manual_file_QValue"),
        "jwgb_reconstruction_nonpositive_adsorption_points": nonpositive,
        "jwgb_reconstruction_closure_applied": closure["applied"], "jwgb_reconstruction_closure": closure,
        "jwgb_reconstruction_rows": rows,
    }
    try:
        low = float(text("Config/MultiBETReport/MinRange"))
        high = float(text("Config/MultiBETReport/MaxRange"))
    except ValueError:
        low = high = 0.0
    if 0 < low < high < 1:
        metadata.update(stored_bet_pressure_min=low, stored_bet_pressure_max=high)
        inside = sum(1 for point in rebuilt if point.phase == "adsorption" and low <= point.relative_pressure <= high)
        if inside >= 3:
            metadata["use_stored_fit_ranges"] = True
        else:
            # The range saved in a project is the method setting, not always what the report used
            # (two of the five Micro300C workbooks fit other points). With fewer than three points
            # inside it no line can be checked, so the automatic selection is used and said so.
            metadata["jwgb_stored_bet_range_unused_points"] = inside
            metadata["import_notice"] += tr(PROJECT_BET_RANGE_NOTE, f"{low:g}", f"{high:g}", inside)
    return rebuilt, metadata


def load_jwgb_project(path: str | Path, *, reconstruct_uptake: bool = True):
    """Read a PAS ``.jwgbp`` project: pressure records plus an explicitly unvalidated uptake reconstruction."""
    from .models import FreeSpaceInfo, IsothermPoint, MicString, RunConditions, SampleInfo, SmpHeader, TriStarResult

    path = Path(path)
    document = read_jwgb_project(path)
    root = document.root
    text = lambda key: (root.findtext(key) or "").strip()
    if text("Config/Base/PressUnits") != "0":
        raise JwgbProjectParseError(tr("尚未验证此 JWGBP 压力单位，仅支持 PressUnits=0（kPa）"))
    start = _project_time(text("Config/Base/StartTime"), "StartTime")
    end = _project_time(text("Config/Base/CompletedTime"), "CompletedTime")
    mass = _project_number(text("Config/SampleInfo/SampleWeight"), "SampleWeight")
    temperature = _project_number(text("Config/LabParamBae/AdsorbTemp").replace(",", "."), "AdsorbTemp")
    if mass <= 0 or temperature <= 0:
        raise JwgbProjectParseError(tr("JWGBP 样品质量及浴温必须大于零"))
    points, sources, records = [], [], []
    for branch, phase in (("Adsorb", "adsorption"), ("Doff", "desorption")):
        for position, row in enumerate(root.findall(f"Data/{branch}/Item"), start=1):
            record = {"phase": phase, **row.attrib}
            records.append(record)
            if record.get("ID") != str(position):
                raise JwgbProjectParseError(tr("JWGBP 压力记录编号不连续"))
            pd = _project_number(record.get("Pd"), "Pd")
            pressure = _project_number(record.get("Pcd"), "Pcd")
            p0 = _project_number(record.get("P0"), "P0")
            for field in ("PdT", "PcdT"):
                _project_number(record.get(field), field)
            if p0 <= 0 or pressure < 0:
                raise JwgbProjectParseError(tr("JWGBP 平衡压力或饱和压力无效"))
            when = _project_time(f"{record.get('Day', '')} {record.get('Time', '')}", "Item/Time")
            # Each branch opens with a reference row (no dose); it is kept in the raw records only.
            if (position == 1) != (pd == _REFERENCE_PD) or (pd < 0 and pd != _REFERENCE_PD):
                raise JwgbProjectParseError(tr("JWGBP 分支参考行位置无效"))
            if position == 1 or record.get("IsBalance", "1") != "1":
                continue
            sources.append((phase, record["ID"]))
            points.append(IsothermPoint(
                index=position, phase=phase, record_rel_offset=0,
                absolute_pressure_mmHg=pressure * 760 / 101.325, relative_pressure=pressure / p0,
                raw_internal_cm3_stp=None, saturation_pressure_mmHg=p0 * 760 / 101.325,
                elapsed_seconds=max(0, int((when - start).total_seconds())),
                quantity_adsorbed_cm3_g_stp=None, quantity_adsorbed_mmol_g=None,
            ))
    if not points:
        raise JwgbProjectParseError(tr("JWGBP 中没有可读取的压力记录"))
    saved = datetime.fromtimestamp(path.stat().st_mtime).replace(microsecond=0)
    duration = max(0, int((end - start).total_seconds()))
    gas = text("Config/LabParamBae/AdsorbGas")
    options = {
        "instrument_manufacturer": "JWGB", "instrument_model": text("Config/Station/Model"),
        "instrument_software": text("Config/Base/Version"), "format_family": "JWGB PAS project (JWGBP)",
        "jwgb_native_import": True, "jwgb_project_import": True,
        "quantity_status": "unavailable_native_pressure_only", "import_notice": tr(PROJECT_PRESSURE_ONLY_NOTE),
        "jwgb_native_point_sources": [{"phase": point.phase, "index": point.index, "record_id": source[1]}
                                      for point, source in zip(points, sources)],
        "jwgb_native_auto_q": text("Config/LabParamEx/AutoTestQ") == "1",
        "jwgb_native_pressure_records": records,
        "jwgb_native_config_xml": ET.tostring(root.find("Config"), encoding="unicode"),
        "jwgb_native_sha256": document.source_sha256,
        "test_started_time": str(start), "test_started_raw": int(start.timestamp()),
        "test_completed_time": str(end), "test_completed_raw": int(end.timestamp()),
        "test_duration_seconds": duration,
        "test_duration_time": f"{duration // 3600:02}:{duration // 60 % 60:02}:{duration % 60:02}",
        "sample_saved_time": str(saved), "sample_saved_raw": int(saved.timestamp()),
        "test_time_source": "JWGBP instrument local time (no timezone supplied)",
    }
    try:
        target = float(text("Config/SingleBETReport/Pressure"))
    except ValueError:
        target = 0.0
    if 0 < target < 1:
        options["jwgb_single_point_bet_pressure"] = target
    if reconstruct_uptake:
        try:
            points, metadata = _project_reconstruction(root, records, points, sources, mass)
        except (ValueError, KeyError, OverflowError) as exc:
            options["jwgb_reconstruction_unavailable_reason"] = str(exc)
        else:
            options.update(metadata)
    sample_name = text("Config/SampleInfo/SampleName") or text("Config/SampleInfo/SampleNum") or path.stem
    return TriStarResult(
        header=SmpHeader(str(path.resolve()), path.name, document.source_bytes, "JWGB_PROJECT", "1",
                         int(start.timestamp()), str(start), int(saved.timestamp()), str(saved), 0, 0),
        subsets=[],
        sample=SampleInfo(sample_name, text("Config/SampleInfo/Operator"), "", "", mass, None),
        run_conditions=RunConditions(None, None, None, None, None, None, None, None, None,
                                     points[-1].saturation_pressure_mmHg, temperature, gas,
                                     "Nitrogen" if gas == "N2" else gas),
        target_pressure_table=[],
        free_space=FreeSpaceInfo(None, None, None, None, None, None, None, None, tr("未验证原厂自由空间换算")),
        po_records=[], isotherm=points, adsorptive_properties=None,
        log_messages=[MicString(i, f"{row.get('Date', '')} {row.get('Log', '')}")
                      for i, row in enumerate(root.findall("Log/Log/Item"))],
        sample_tube_strings=[], method_options=options, raw_strings={},
    )
