"""立创 C 编号（LCSC）定位层：把 BOM 行映射成「可精确取件」的立创编号。

为什么必须有这一层
------------------
器件库的模糊搜索（`lib_Device.search`）排序不可控：搜 "5.1k" 前 50 条全是通孔大功率电阻，
搜 "10k" 会抓到 BGA 芯片和电位器，搜 "LED" 会抓到数码管。靠名字+封装做二次筛选只能
"尽量对"，无法保证对。立创 C 编号是全局唯一标识，拿编号取件才是确定性的。

本机实测（JLCEDA Pro 4.1.126）结论
----------------------------------
1. `lib_Device.getByLcscIds([id], libraryUuid, allowMultiMatch)` 可用，且官方明确说明
   "不依赖尚未就绪的库列表，冷启动期间即可调用" —— 正好绕开 search 的库索引冷启动问题。
   返回对象带 `otherProperty["Supplier Footprint"]` 与 `otherProperty["Value"]`，
   可以拿来做落地前的自校验（编号对不对、值和封装对不对）。
2. `lib_Device.searchByProperties({partNumber: ...})` 在该版本返回空数组（属性过滤退化失效），
   不能用于料号精确检索。
3. `lib_Device.search(<精确料号>)` 能唯一命中：搜 `0402WGF6202TCE` 只回 1 条 62kΩ 0402。
   于是「值 → 料号 → 唯一命中」成为覆盖任意动态阻值的确定性路径。

因此定位优先级：已知 C 编号 > 精确料号 > 值+封装双约束 > 名称模糊（兜底，会标注风险）。
"""
from __future__ import annotations

import json
import math
import re
from typing import Any

# --------------------------------------------------------------------------
# 1. 阻容「值」解析与 JLC 料号推导
# --------------------------------------------------------------------------

_MULT = {"": 1.0, "r": 1.0, "k": 1e3, "K": 1e3, "m": 1e-3, "M": 1e6, "u": 1e-6, "U": 1e-6,
         "n": 1e-9, "N": 1e-9, "p": 1e-12, "P": 1e-12}


def parse_value(text: str) -> float | None:
    """把 "10k" / "5.1k" / "220" / "100nF" / "10uF" / "4.7kΩ" 解析成 SI 数值。

    电阻返回欧姆，电容返回法拉。解析不了返回 None（不猜）。
    """
    s = str(text or "").strip()
    if not s:
        return None
    s = s.replace("Ω", "").replace("Ω", "").replace("ohm", "").replace("Ohm", "").replace("OHM", "")
    s = s.replace("F", "").replace("f", "")  # 100nF -> 100n
    m = re.match(r"^([0-9]+(?:\.[0-9]+)?)\s*([a-zA-Z]?)$", s.strip())
    if not m:
        return None
    num, unit = m.group(1), m.group(2)
    if unit not in _MULT:
        return None
    try:
        return float(num) * _MULT[unit]
    except ValueError:
        return None


def _norm_pkg(pkg: str | None) -> str:
    """封装归一化：'0402' / 'R0402' / 'C0402' / '0402 (1608)' -> '0402'。"""
    s = str(pkg or "").upper().replace(" ", "")
    m = re.search(r"(0201|0402|0603|0805|1206|1210|1812|2010|2512)", s)
    return m.group(1) if m else s


# JLC 基础库贴片电阻的料号命名规则（实测校验通过）
#   0402 1% -> 0402WGF<code>TCE
#   0603 1% -> 0603WAF<code>T5E
_RES_SERIES = {
    "0402": ("0402WGF", "TCE"),
    "0603": ("0603WAF", "T5E"),
    "0805": ("0805WAF", "T5E"),
    "1206": ("1206WAF", "T5E"),
}


def resistor_code(value: str) -> str | None:
    """阻值 -> 4 位码（3 位有效数字 + 1 位十次幂）。220Ω->2200，62k->6202，5.1k->5101。"""
    ohms = parse_value(value)
    if not ohms or ohms <= 0:
        return None
    exp = int(math.floor(math.log10(ohms))) - 2
    mant = int(round(ohms / (10 ** exp)))
    if mant >= 1000:           # 进位，例如 999.6 -> 1000
        mant //= 10
        exp += 1
    if mant < 100 or exp < 0 or exp > 9:
        return None
    return f"{mant}{exp}"


def resistor_part_number(value: str, package: str | None) -> str | None:
    """阻值 + 封装 -> JLC 基础件料号（可作为唯一命中的搜索词）。"""
    code = resistor_code(value)
    series = _RES_SERIES.get(_norm_pkg(package))
    if not code or not series:
        return None
    return f"{series[0]}{code}{series[1]}"


# --------------------------------------------------------------------------
# 2. 已核验的编号表
# --------------------------------------------------------------------------
# 全部经 lib_Device.getByLcscIds 回查确认存在，并核对过 Value / Supplier Footprint。
# 标注 Basic 的是嘉立创基础库件（贴片免费、成本更低），优先选。
# 维护方式：改完跑 `python -m wish2hw.lcsc --verify` 复验，避免表与库漂移。

RES_LCSC = {
    "0402WGF1002TCE": "C25744",   # 10kΩ 0402 1%   Basic
    "0402WGF5101TCE": "C25905",   # 5.1kΩ 0402 1%  Basic
    "0402WGF4701TCE": "C25900",   # 4.7kΩ 0402 1%  Basic
    "0402WGF1003TCE": "C25741",   # 100kΩ 0402 1%  Basic
    "0402WGF2200TCE": "C25091",   # 220Ω 0402 1%   Basic
    "0402WGF1201TCE": "C25862",   # 1.2kΩ 0402 1%
    "0402WGF3900TCE": "C25109",   # 390Ω 0402 1%
    "0402WGF6202TCE": "C37825",   # 62kΩ 0402 1%
}

# 电容没有规律性料号，只能列表维护；键为 (值, 封装)
CAP_LCSC = {
    ("100nF", "0402"): ("C1525", 16.0),    # CL05B104KO5NNNC  16V  Basic
    ("10uF", "0805"): ("C15850", 25.0),    # CL21A106KAYNNNE  25V  Basic
    ("10uF", "0402"): ("C962143", 10.0),   # CC0402MRX5R6BB106 10V
    ("10nF", "0402"): ("C327415", 50.0),   # CC0402KRX7R9BB103P 50V
    # 12V 输入滤波的降额件（2026-12-06 库核验）：
    # 1206 封装的 100uF MLCC 库里全是 6.3V/10V，过不了 2 倍降额；
    # 10uF/22uF 的 25V 1206 是真实可取的标准件，用它们做输入/输出滤波。
    ("10uF", "1206"): ("C3839999", 25.0),  # CGA5L1X8L1E106K160AE 10uF 25V
    ("22uF", "1206"): ("C2835562", 25.0),  # C1206X6S226M250NT 22uF 25V
    # 真需要 100uF 且要 25V 降额时，只能用贴片电解（体积更大、有极性）。
    # 键用库里真实的 Supplier Footprint 字符串，不用"1206"冒充。
    # 注意键要与 _norm_pkg 的归一化结果一致（库里写作 SMD,D6.3xL7.7mm）
    ("100uF", "SMD,D6.3XL7.7MM"): ("C970685", 25.0),    # RVT1E101M0607 100uF 25V
    ("22uF", "0805"): ("C54916823", 25.0),             # CC0805X5R25V226MN 22uF 25V
}

# 高耐压替身：同一 (值, 封装) 下耐压更高的件。基础库 0402/100nF 只有 16V，
# 放到 12V 轨上过不了 2 倍降额（自举电容跨在 VIN 上），这时必须换 50V 件。
CAP_LCSC_HV = {
    ("100nF", "0402"): ("C110251", 50.0),  # 0402B104K500NT 100nF 50V X7R
    ("10uF", "1206"): ("C2835506", 35.0),  # C1206X7R106K350NT 10uF 35V
    ("22uF", "1206"): ("C2835503", 35.0),  # C1206X5R226M350NT 22uF 35V
    ("100uF", "SMD,D6.3XL7.7MM"): ("C51139772", 50.0),  # SVC1H101M0607 100uF 50V
}

# 有源件/连接器/磁性件：按器件名关键字匹配（顺序敏感，先匹配先返回）
PART_LCSC: list[tuple[str, str, str]] = [
    ("NE555",       "C7593",   "NE555DR SOIC-8"),
    ("TP4056",      "C191323", "TP4056X SOP-8-EP"),
    ("MT3608",      "C84817",  "MT3608 SOT-23-6"),
    ("MP1584",      "C15051",  "MP1584EN-LF-Z SOIC-8-EP"),
    ("AMS1117-3.3", "C6186",   "AMS1117-3.3 SOT-223 Basic"),
    ("SS34",        "C8678",   "SS34 SMA Basic"),
    ("TYPE-C",      "C165948", "TYPE-C-31-M-12 16P"),
    ("JST",         "C20504437", "B2B-PH-K-S 2P P=2mm"),
    ("22uH",        "C2879700", "CYN5040-22UH"),
]

LED_LCSC = {
    "0805": ("C84256", "NCD0805R1 红色 0805 Basic"),
    "0603": ("C2286", "KT-0603R 红色 0603 Basic"),
}


def _match_part(part: str, value: str) -> tuple[str, str] | None:
    """按器件名/型号关键字命中已核验编号。"""
    hay = f"{part} {value}".upper()
    for token, lcsc, note in PART_LCSC:
        if token.upper() in hay:
            return lcsc, note
    return None


def resolve(item: dict[str, Any]) -> dict[str, Any]:
    """为一条 BOM 行推导立创定位信息。

    返回字段：
    - lcsc      : 立创 C 编号（已知则填，未知为 None，交给后端按料号/值解析）
    - lcsc_pn   : JLC 料号（阻容可确定性推导，作为精确搜索词）
    - lcsc_via  : 本次编号的来源（table / led / pn / none），便于回溯为什么选它
    - lcsc_note : 人话说明
    - min_v     : 电容耐压下限（供后端做耐压校验）
    """
    kind = str(item.get("kind") or "")
    value = str(item.get("value") or "")
    package = item.get("package")
    pkg_n = _norm_pkg(package)
    part = str(item.get("part") or "")
    out: dict[str, Any] = {"lcsc": None, "lcsc_pn": None, "lcsc_via": "none", "lcsc_note": ""}

    if "resistor" in kind or part.upper().startswith("RES"):
        pn = resistor_part_number(value, package)
        out["lcsc_pn"] = pn
        if pn and pn in RES_LCSC:
            out["lcsc"] = RES_LCSC[pn]
            out["lcsc_via"] = "table"
            out["lcsc_note"] = f"基础库电阻 {pn}"
        elif pn:
            out["lcsc_via"] = "pn"
            out["lcsc_note"] = f"未预置，按料号 {pn} 精确命中"
        return out

    if "capacitor" in kind or part.upper().startswith("CAP"):
        hit = CAP_LCSC.get((value, pkg_n))
        need = item.get("rated_v")
        hv = CAP_LCSC_HV.get((value, pkg_n))
        note = ""
        # 耐压是硬约束：表内默认件耐压不够时，换同封装的高耐压件
        if hit and need and hit[1] < need:
            if hv and hv[1] >= need:
                hit = hv
                note = f"{value} {pkg_n}，需 ≥{need:g}V，选高耐压件 {hv[1]:g}V"
            else:
                # 不静默放行：没有同封装高压替身时把风险写进 lcsc_note，
                # 后端还会按耐压门槛再拦一次（voltOk），但人必须能看到缺什么。
                note = (f"警告：{value} {pkg_n} 表内件仅 {hit[1]:g}V，低于需求 {need:g}V，"
                        "且无同封装高压替身；请换封装或人工确认耐压")
        if hit:
            out["lcsc"], rated = hit
            out["lcsc_via"] = "table"
            out["lcsc_note"] = note or f"{value} {pkg_n}，耐压 {rated:g}V"
        # 耐压是硬约束：低于所在轨电压的电容不能用
        out["min_v"] = need
        return out

    if "led" in kind or "LED" in part.upper():
        hit = LED_LCSC.get(pkg_n)
        if hit:
            out["lcsc"], out["lcsc_note"] = hit
            out["lcsc_via"] = "led"
        return out

    hit = _match_part(part, value)
    if hit:
        out["lcsc"], out["lcsc_note"] = hit
        out["lcsc_via"] = "table"
    return out


def annotate(bom: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """就地给 BOM 每行补上立创定位信息（不改变原有字段语义）。

    外部 BOM 覆盖（bomfile）显式指定的字段记在 ``_locked`` 里，属于用户决定：
    立创编号推导不得用内置表把它们冲掉（换料时 C 编号被覆盖 = 换错料）。
    """
    for b in bom:
        resolved = resolve(b)
        locked = set(b.get("_locked") or [])
        for key, val in resolved.items():
            if key not in locked:
                b[key] = val
        # 若用户锁定了立创编号，把推导来源如实标成外部指定，便于审计
        if "lcsc" in locked:
            b["lcsc_via"] = "external"
            b["lcsc_note"] = "外部 BOM 显式指定，未经内置表核验"
    return bom


def coverage(bom: list[dict[str, Any]]) -> dict[str, int]:
    """统计编号覆盖率，用于 CLI 如实回报。"""
    total = len(bom)
    by_table = sum(1 for b in bom if b.get("lcsc_via") in ("table", "led"))
    by_pn = sum(1 for b in bom if b.get("lcsc_via") == "pn")
    by_ext = sum(1 for b in bom if b.get("lcsc_via") == "external")
    return {"total": total, "exact": by_table + by_ext, "by_part_number": by_pn,
            "by_external": by_ext,
            "unresolved": total - by_table - by_pn - by_ext}


# --------------------------------------------------------------------------
# 3. 复验入口：表与真实库是否仍然一致
# --------------------------------------------------------------------------

_VERIFY_JS = r"""const out = { items: [] };
const peel = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;
let lib = null; try { lib = await eda.lib_LibrariesList.getSystemLibraryUuid(); } catch (e) {}
out.lib = lib;
for (const it of CFG_ITEMS) {
  const rec = { lcsc: it.lcsc, expect: it.expect, pn: it.pn, kind: it.kind };
  try {
    const r = peel(await eda.lib_Device.getByLcscIds([it.lcsc], lib, true));
    const arr = Array.isArray(r) ? r : (r && (r.list || r.devices)) || [];
    rec.n = arr.length;
    if (arr.length) {
      const op = arr[0].otherProperty || {};
      rec.name = arr[0].name;
      rec.fp = op['Supplier Footprint'] || arr[0].footprintName || null;
      rec.val = op['Value'] || null;
      rec.cls = op['JLCPCB Part Class'] || null;
    }
  } catch (e) { rec.err = String(e && e.message || e).slice(0, 160); }
  out.items.push(rec);
}
return out;"""


def verify() -> dict[str, Any]:
    """用真实库回查表和料号，输出核对结果（不通过就说不过，不静默）。"""
    from .backends import LcedaBackend

    be = LcedaBackend()
    ok, msg = be.available()
    if not ok:
        return {"ok": False, "reason": msg, "items": []}

    expect: list[dict[str, Any]] = []
    for pn, lcsc in RES_LCSC.items():
        # 电阻按料号核对：器件名应等于料号本身
        expect.append({"lcsc": lcsc, "pn": pn, "kind": "pn", "expect": pn})
    for (val, pkg), (lcsc, _v) in CAP_LCSC.items():
        expect.append({"lcsc": lcsc, "pn": f"{val}/{pkg}", "kind": "val", "expect": val})
    for (val, pkg), (lcsc, _v) in CAP_LCSC_HV.items():
        expect.append({"lcsc": lcsc, "pn": f"{val}/{pkg}/HV", "kind": "val", "expect": val})
    for token, lcsc, note in PART_LCSC:
        expect.append({"lcsc": lcsc, "pn": token, "kind": "name", "expect": lcsc})
    for pkg, (lcsc, note) in LED_LCSC.items():
        expect.append({"lcsc": lcsc, "pn": f"LED {pkg}", "kind": "name", "expect": lcsc})

    code = "const CFG_ITEMS = " + json.dumps(expect, ensure_ascii=False) + ";\n" + _VERIFY_JS
    sid = be.open_session(headless=True)
    try:
        import time as _t
        _t.sleep(3)
        res = be.invoke(sid, code, timeout=120)
    finally:
        be.close_session(sid)

    items = res.get("items") or []
    # 判定标准：编号必须唯一命中；并按类型核对（电阻看器件名=料号，电容看 Value，其余只看命中）
    bad = []
    for it in items:
        if it.get("n") != 1 or it.get("err"):
            bad.append(it)
            continue
        kind = it.get("kind")
        if kind == "pn":
            if str(it.get("name") or "").upper() != str(it.get("pn") or "").upper():
                it["value_diff"] = f"期望料号 {it.get('pn')} 实得 {it.get('name')}"
                bad.append(it)
        elif kind == "val":
            want, got = str(it.get("expect") or ""), str(it.get("val") or "")
            if not got or (want not in got and got not in want):
                it["value_diff"] = f"期望 {want} 实得 {got or '（库里没标值）'}"
                bad.append(it)
    return {"ok": not bad, "checked": len(items), "failed": bad, "items": items}
