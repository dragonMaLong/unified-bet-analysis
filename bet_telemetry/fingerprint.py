"""Structural fingerprint of a file that failed to import.

The fingerprint tells which vendor layout a file has without carrying any of
its content.  Free text never leaves the client: every word must come from the
fixed vocabulary below (anything else becomes ``?``), numbers become ``#``, and
vendor/model/version strings are accepted only when they match a fixed pattern
anchored on a known vendor word.  The server re-checks all of it.
"""
from __future__ import annotations

import json
import re
import unicodedata

FINGERPRINT_MAX_JSON_BYTES = 3000
MAX_MARKERS = 8
MAX_SHEETS = 12
MAX_HEADERS = 6
MAX_KEYWORDS = 30
SHEET_TEXT_LIMIT = 40
HEADER_TEXT_LIMIT = 120
HEAD_KINDS = {"binary", "text", "empty", "unreadable"}
# Words marking a pressure table, which is what an isotherm import looks for.
PRESSURE_HINTS = ("p0", "po", "relative", "pressure", "压力")

_WORDS = set("""
a b c d e g h i k l m n p q r s t v w x y z
p0 po ps v0 va vd vm qm dv dd ds dw dp ap map adpv dlogd dlgd dlog dvdd dvdw dvdlogd lg ln log logw logp
stp cm cm3 cc ml mg kg mmol mol umol nm um mm m2 m3 pa kpa mpa hpa bar mbar torr mmhg atm psi psia
hr hrs min mins sec secs ms hh ss
relative absolute pressure pressures saturation saturated vapor vapour quantity adsorbed desorbed adsorption
desorption isotherm isotherms volume volumes amount weight mass sample time elapsed serial no number index point
points id data table report reports summary analysis log plot plots linear tabular graph
bet langmuir bjh dh hk sf dft nldft qsdft gcmc dr da stsa mp fhh
surface area pore pores size width diameter radius distribution cumulative incremental differential micropore
mesopore macropore total single multi multipoint external internal thickness statistical halsey harkins jura
kelvin horvath kawazoe saito foley dubinin radushkevich astakhov dollimore heal original average mean median mode
range from to of and for by at the in on vs per is with free space warm cold ambient bath temp temperature degas
outgas started completed station port unit units gas gastype nitrogen argon krypton carbon dioxide hydrogen helium
oxygen n2 ar kr co2 h2 he o2 adsorptive adsorbate operator submitter file filename comment comments date
instrument model version software method options conditions equilibration interval tolerance dose evacuation leak
test molecular cross sectional density conversion factor correction nonideality thermal transpiration raw uptake
loading wt fit fitting slope intercept correlation coefficient constant monolayer capacity result results header
rel abs press vol ads des sheet sheet1 sheet2 sheet3 page info main detail details parameter parameters settings
micromeritics microactive tristar asap gemini flex 3flex quantachrome autosorb novawin nova quadrasorb asiqwin iq
bel belsorp belmaster microtracbel mini max ii iii plus jwgb jw bk bsd beishide builder kubo vsorb sorb anton paar
surfer thermo sorptomatic ssa ipore hpva pct fwr ps rigaku xrd
""".split())

_PHRASES = set("""
等温线 报告 数据 汇总 表 吸附 脱附 解吸 吸脱附 压力 相对压力 绝对压力 饱和蒸汽压 饱和蒸气压 饱和 蒸汽压 蒸气压
比表面积 比表面 表面积 外 内 微孔 介孔 中孔 大孔 孔 孔径 孔容 孔容积 孔隙 孔直径 孔半径 孔宽 孔体积 孔面积 分布
分析 测试 测量 结果 多点法 单点法 多点 单点 法 累积 累计 微分 积分 增量 平均 最可几 直径 半径 体积 容积 面积 质量
重量 样品 名称 编号 序号 时间 时长 温度 脱气 条件 仪器 型号 软件 版本 设备 制造商 吸附质 吸附量 吸附体积 脱附量 总
厚度 曲线 常数 斜率 截距 相关系数 系数 单层 自诊断 详细 原始 原理 模型 圆筒 狭缝 根据 计算 线 图 的 和 与 及 比 值 量
点 号 第 页 型 氮气 氩气 二氧化碳 氢气 氦气 氪气 静态容量法 容量法 恒温浴 环境 平衡 开始 结束 人员 单位 送样 信息
参数 设置 方法 统计 层 范围 取点 标准 状态 实测 实验 文件 日期 备注 说明 贝士德 精微高博 金埃谱 彼奥德 国仪 麦克
康塔 理化 联合 扣除 常温 实时 百分比 延长 高压 低压 咨询 支持 科技 北京 有限公司 公司
""".split())
_MAX_PHRASE = max(len(phrase) for phrase in _PHRASES)
_SYMBOLS = set(" /()[]{}∑Σ°%.:-_*+=<>|,;'\"~^&#?·×△Δåμ")

# Vendor, model and version strings.  Each is anchored on a fixed vendor word,
# so the free part is a short model/version code and never arbitrary text.
MARKER_PATTERNS = tuple(re.compile(pattern, re.IGNORECASE) for pattern in (
    r"BSD-[0-9A-Z]{1,8}",
    r"FWR-\d{1,3}(?:\.\d{1,3}){0,3}",
    r"V\.\d{1,3}(?:\.\d{1,4}){1,4}",
    r"(?:Version|Ver\.?|Rev\.?)\s?\d{1,4}(?:\.\d{1,4}){0,4}",
    r"TriStar\s?(?:II|3)?(?:\s?Plus|\s?3020|\s?3000)?(?:\s?V?\d{1,2}\.\d{1,2})?",
    r"ASAP\s?\d{4}(?:\s?Plus|\s?HD|\s?MP|\s?C)?(?:\s?V?\d{1,2}\.\d{1,2})?",
    r"Gemini\s?(?:VII|V|\d{4})",
    r"3Flex(?:\s?\d{4})?(?:\s?V?\d{1,2}\.\d{1,2})?",
    r"MicroActive(?:\s?V?\d{1,2}\.\d{1,2})?",
    r"BELSORP[- ]?[0-9A-Z]{0,10}",
    r"BELMaster(?:\s?\d{1,2}(?:\.\d{1,3}){0,3})?",
    r"Autosorb[- ]?[0-9A-Z]{0,8}",
    r"QuadraSorb[- ]?[0-9A-Z]{0,8}",
    r"NOVA[- ]?(?:touch|\d{3,4}[a-z]?)",
    r"(?:NovaWin|ASiQwin|ASWin|QuadraWin)\d{0,2}(?:\s?\d{1,2}(?:\.\d{1,3}){1,3})?",
    r"JW-[0-9A-Z]{1,10}",
    r"V-?Sorb\s?[0-9A-Z]{0,8}",
    r"Kubo[- ]?[0-9A-Z]{0,8}",
    r"SSA-[0-9A-Z]{1,8}",
    r"3H-[0-9A-Z]{1,10}",
    r"(?:Micromeritics|Quantachrome|MicrotracBEL|Anton Paar|Beishide|JWGB|Builder|Rigaku)",
    r"(?:贝士德|精微高博|金埃谱|彼奥德|国仪量子|麦克默瑞提克|康塔|理化联科)",
))
_MARKER_SEARCH = re.compile("|".join(f"(?:{pattern.pattern})" for pattern in MARKER_PATTERNS), re.IGNORECASE)
_SITE = re.compile(r"[a-z_0-9]{1,40}:[A-Za-z_0-9<>]{1,60}:\d{1,6}")
_EXCEPTION = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,47}")
_MAGIC = re.compile(r"(?:[0-9a-f]{2}){1,8}")


def _is_cjk(char: str) -> bool:
    return "一" <= char <= "鿿"


def _is_word_char(char: str) -> bool:
    return char.isascii() and char.isalnum()


def _split_phrases(run: str) -> str:
    """Greedy longest match; characters outside the phrase list become ``?``."""
    pieces: list[str] = []
    index = 0
    while index < len(run):
        for length in range(min(_MAX_PHRASE, len(run) - index), 0, -1):
            if run[index:index + length] in _PHRASES:
                pieces.append(run[index:index + length])
                index += length
                break
        else:
            if not pieces or pieces[-1] != "?":
                pieces.append("?")
            index += 1
    return "".join(pieces)


def _breakable(run: str) -> bool:
    reachable = [True] + [False] * len(run)
    for end in range(1, len(run) + 1):
        reachable[end] = any(
            reachable[start] and run[start:end] in _PHRASES
            for start in range(max(0, end - _MAX_PHRASE), end)
        )
    return reachable[-1]


def _runs(text: str):
    """Yield (kind, run) with kind in {"word", "cjk", "other"}; "other" is one character."""
    index = 0
    while index < len(text):
        char = text[index]
        test = _is_word_char if _is_word_char(char) else _is_cjk if _is_cjk(char) else None
        if test is None:
            yield "other", char
            index += 1
            continue
        end = index
        while end < len(text) and test(text[end]):
            end += 1
        yield ("word" if test is _is_word_char else "cjk"), text[index:end]
        index = end


def sanitize_text(value: object, limit: int) -> str:
    """Reduce arbitrary text to vocabulary words, ``#`` for numbers and ``?`` for the rest."""
    text = unicodedata.normalize("NFKC", str(value)).lower()
    pieces: list[str] = []
    length = 0
    for kind, run in _runs(text):
        if kind == "word":
            piece = run if run in _WORDS else "#" if run.isdigit() else "?"
        elif kind == "cjk":
            piece = _split_phrases(run)
        else:
            piece = " " if run.isspace() else run if run in _SYMBOLS else "?"
        if piece in {"?", " "} and pieces and pieces[-1].endswith(piece):
            continue
        if not pieces and piece == " ":
            continue
        # Cut only between pieces so a shortened result still holds whole words.
        if length + len(piece) > limit:
            break
        pieces.append(piece)
        length += len(piece)
    return "".join(pieces).strip()


def is_clean_text(value: object, limit: int) -> bool:
    """True when ``value`` could have been produced by :func:`sanitize_text`."""
    if type(value) is not str or not value or len(value) > limit:
        return False
    for kind, run in _runs(value):
        if kind == "word" and run not in _WORDS:
            return False
        if kind == "cjk" and not _breakable(run):
            return False
        if kind == "other" and run not in _SYMBOLS:
            return False
    return True


def find_markers(text: str) -> list[str]:
    """Vendor/model/version strings found in ``text``, in order, without duplicates."""
    found: list[str] = []
    for match in _MARKER_SEARCH.finditer(unicodedata.normalize("NFKC", text)):
        marker = re.sub(r"\s+", " ", match.group(0)).strip()
        if marker and marker.lower() not in {item.lower() for item in found}:
            found.append(marker)
            if len(found) >= MAX_MARKERS:
                break
    return found


def keywords_in(text: str) -> list[str]:
    """Vocabulary words present in ``text`` (for text-format files)."""
    lowered = unicodedata.normalize("NFKC", text).lower()
    found = {run for kind, run in _runs(lowered) if kind == "word" and len(run) > 1 and run in _WORDS}
    return sorted(found)[:MAX_KEYWORDS]


def _is_marker(value: object) -> bool:
    return type(value) is str and len(value) <= 40 and any(pattern.fullmatch(value) for pattern in MARKER_PATTERNS)


def _strings(value: object, maximum: int, accept) -> None:
    if type(value) is not list or not 1 <= len(value) <= maximum or not all(accept(item) for item in value):
        raise ValueError("Invalid fingerprint list")
    if len(set(value)) != len(value):
        raise ValueError("Duplicate fingerprint entry")


def validate_fingerprint(value: object) -> dict:
    """Return a fresh, checked fingerprint or raise ``ValueError`` without echoing values."""
    allowed = {"site", "exc", "size_kb", "head", "magic", "markers", "sheet_count", "sheets", "headers", "keywords"}
    if type(value) is not dict or not value or not set(value) <= allowed:
        raise ValueError("Unexpected fingerprint fields")
    if "site" in value and (type(value["site"]) is not str or not _SITE.fullmatch(value["site"])):
        raise ValueError("Invalid fingerprint site")
    if "exc" in value and (type(value["exc"]) is not str or not _EXCEPTION.fullmatch(value["exc"])):
        raise ValueError("Invalid fingerprint exception")
    if "size_kb" in value and (type(value["size_kb"]) is not int or not 0 <= value["size_kb"] <= 100_000_000):
        raise ValueError("Invalid fingerprint size")
    if "head" in value and (type(value["head"]) is not str or value["head"] not in HEAD_KINDS):
        raise ValueError("Invalid fingerprint head")
    if "magic" in value:
        if type(value["magic"]) is not str or not _MAGIC.fullmatch(value["magic"]) or value.get("head") != "binary":
            raise ValueError("Invalid fingerprint magic")
    if "sheet_count" in value and (type(value["sheet_count"]) is not int or not 0 <= value["sheet_count"] <= 10000):
        raise ValueError("Invalid fingerprint sheet count")
    if "markers" in value:
        _strings(value["markers"], MAX_MARKERS, _is_marker)
    if "sheets" in value:
        _strings(value["sheets"], MAX_SHEETS, lambda item: is_clean_text(item, SHEET_TEXT_LIMIT))
    if "headers" in value:
        _strings(value["headers"], MAX_HEADERS, lambda item: is_clean_text(item, HEADER_TEXT_LIMIT))
    if "keywords" in value:
        _strings(value["keywords"], MAX_KEYWORDS, lambda item: type(item) is str and len(item) > 1 and item in _WORDS)
    safe = {key: (list(item) if type(item) is list else item) for key, item in value.items()}
    if fingerprint_json_bytes(safe) > FINGERPRINT_MAX_JSON_BYTES:
        raise ValueError("Fingerprint too large")
    return safe


def fingerprint_json_bytes(value: dict) -> int:
    return len(json.dumps(value, ensure_ascii=True, separators=(",", ":")))


def fit_fingerprint(value: dict) -> dict:
    """Drop list entries from the end until the fingerprint fits its size budget."""
    fitted = {key: (list(item) if type(item) is list else item) for key, item in value.items()}
    for key in ("keywords", "headers", "sheets", "markers"):
        while key in fitted and fingerprint_json_bytes(fitted) > FINGERPRINT_MAX_JSON_BYTES:
            fitted[key].pop()
            if not fitted[key]:
                del fitted[key]
    return fitted
