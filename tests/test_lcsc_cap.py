"""高压电容编号与耐压降额单测：python tests/test_lcsc_cap.py

覆盖：默认选型的 25V 输入滤波 / 升压输出滤波 / 50V 自举电容 /
100uF 贴片电解的 25V 与 50V 替身 / 无替身时明确警告 / 编号覆盖率。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wish2hw.design import build_bom  # noqa: E402
from wish2hw.lcsc import coverage, resolve  # noqa: E402
from wish2hw.parser import parse_wish  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = ""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"[PASS] {name}")
    else:
        FAIL += 1
        print(f"[FAIL] {name}  {detail}")


def by_ref(bom, ref):
    return next((b for b in bom if b["ref"] == ref), None)


buck = build_bom(parse_wish("12V输入，3.3V/500mA稳压输出"))
boost = build_bom(parse_wish("5V转12V/1A升压"))

# ---- 1) 降压板：12V 输入滤波必须是 25V 标准件 ----------------------------
cin = by_ref(buck, "C_IN")
check("降压 C_IN 改成 10uF/1206", cin["value"] == "10uF" and cin["package"] == "1206")
check("降压 C_IN 有 25V 编号", cin["lcsc"] == "C3839999", str(cin.get("lcsc")))
check("降压 C_IN 耐压下限 25V", cin.get("min_v") == 25.0)
check("降压 C_IN 不再走模糊解析", cin.get("lcsc_via") == "table")
check("降压 C_IN 理由说明为何不用 100uF", "100uF" in cin.get("reason", ""))

bst = by_ref(buck, "C_BST")
check("自举电容用 50V 件", bst["lcsc"] == "C110251" and bst.get("min_v") == 50.0,
      str(bst.get("lcsc")))
check("自举电容标记为高压替身", "高耐压件" in bst.get("lcsc_note", ""))

# ---- 2) 升压板：输入/输出都有明确编号与耐压 ------------------------------
bcin = by_ref(boost, "C_IN")
bcout = by_ref(boost, "C_OUT")
check("升压 C_IN 有 25V 编号", bcin["lcsc"] == "C3839999" and bcin["value"] == "10uF",
      str(bcin.get("lcsc")))
check("升压 C_OUT 改成 22uF/1206", bcout["value"] == "22uF" and bcout["package"] == "1206")
check("升压 C_OUT 有 25V 编号", bcout["lcsc"] == "C2835562", str(bcout.get("lcsc")))
check("升压 C_OUT 耐压下限 25V", bcout.get("min_v") == 25.0)

# ---- 3) 3.3V 轨的 22uF 也有编号了 ---------------------------------------
cout = by_ref(buck, "C_OUT")
check("降压 C_OUT 有 25V 编号", cout["lcsc"] == "C54916823", str(cout.get("lcsc")))
check("降压板无耐压未核实电容",
      all(not (b["kind"] == "capacitor" and b.get("lcsc_via") == "none") for b in buck))
cov = coverage(buck)
check("降压板编号覆盖率提升", cov["unresolved"] <= 1, str(cov))

# ---- 4) 100uF 大容量：真实可取的标准电解件 -------------------------------
r25 = resolve({"kind": "capacitor", "value": "100uF",
               "package": "SMD,D6.3xL7.7mm", "rated_v": 25.0})
r50 = resolve({"kind": "capacitor", "value": "100uF",
               "package": "SMD,D6.3xL7.7mm", "rated_v": 50.0})
check("100uF/25V 贴片电解有编号", r25["lcsc"] == "C970685", str(r25))
check("100uF/50V 换高压替身", r50["lcsc"] == "C51139772", str(r50))
check("50V 替身写明原因", "高耐压件" in r50["lcsc_note"])

# ---- 5) 没有同封装高压替身时，不静默 -------------------------------------
rbad = resolve({"kind": "capacitor", "value": "10uF",
                "package": "0402", "rated_v": 25.0})
check("无高压替身时给出警告", "警告" in rbad.get("lcsc_note", ""), str(rbad))
check("警告里写出需求耐压", "25V" in rbad.get("lcsc_note", ""), str(rbad))

# ---- 6) 耐压够时不误报 ---------------------------------------------------
rok = resolve({"kind": "capacitor", "value": "10uF",
               "package": "1206", "rated_v": 25.0})
check("耐压正好够时不报警告", "警告" not in rok.get("lcsc_note", ""))

print(f"\n{PASS} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
