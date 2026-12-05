"""外部 BOM 覆盖单测（零第三方依赖）：python tests/test_bomfile.py

覆盖：patch 换料 / 显式立创编号保留 / remove / add / replace / 错误提示 / 快照清理。
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wish2hw.bomfile import BomFileError, apply_bom_file, finalize_bom, load_bom_file  # noqa: E402
from wish2hw.design import build_bom  # noqa: E402
from wish2hw.lcsc import coverage  # noqa: E402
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


def base():
    return build_bom(parse_wish("12V输入，3.3V/500mA稳压输出"))


def doc(obj: dict) -> dict:
    """把 dict 落成临时 JSON 再读回，确保测的是真实文件解析路径。"""
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
        path = f.name
    try:
        return load_bom_file(path)
    finally:
        Path(path).unlink(missing_ok=True)


def by_ref(bom, ref):
    return next(b for b in bom if b["ref"] == ref)


# 1) patch：换料可复现（真实示例文件）
example = ROOT / "tests" / "bom_tps54302.json"
d = load_bom_file(example)
bom, summary = apply_bom_file(base(), d)
u1 = by_ref(bom, "U1")
check("patch 换 U1 型号", u1["value"] == "TPS54302DDCR", str(u1["value"]))
check("patch 换 U1 封装", u1["package"] == "TSOT-23-6", str(u1["package"]))
check("patch 换 U1 立创编号", u1["lcsc"] == "C316459", str(u1["lcsc"]))
check("换料编号不被内置表覆盖", u1["lcsc_via"] == "external", str(u1.get("lcsc_via")))
check("外围件保持不动", by_ref(bom, "L1")["value"] == "10uH" and by_ref(bom, "R_FB1")["value"] == "100k")
check("idx 连续重排", [b["idx"] for b in bom] == list(range(1, len(bom) + 1)))
check("变更摘要含 U1", any("U1" in c for c in summary["changed"]))
check("locked_lcsc 记录 U1", "U1" in summary["locked_lcsc"])
cov = coverage(bom)
check("覆盖编号计入 exact", cov["by_external"] == 1 and cov["exact"] >= 1, str(cov))

# 2) 快照不泄露内部标记
snap = finalize_bom(bom)
check("快照移除 _locked", all("_locked" not in b for b in snap))
check("快照保留生效编号", by_ref(snap, "U1")["lcsc"] == "C316459")

# 3) remove + add
d2 = doc({"mode": "patch", "remove": ["R_COMP", "C_COMP"],
          "add": [{"ref": "C_NEW", "value": "100nF", "part": "CAP 100nF/16V",
                   "package": "0402", "kind": "capacitor", "rated_v": 16.0, "unit_price": 0.02}]})
bom2, s2 = apply_bom_file(base(), d2)
check("remove 删除 R_COMP", not any(b["ref"] == "R_COMP" for b in bom2))
check("remove 删除 C_COMP", not any(b["ref"] == "C_COMP" for b in bom2))
cnew = by_ref(bom2, "C_NEW")
check("add 新增位号", cnew["value"] == "100nF" and cnew["qty"] == 1)
check("add 走立创推导", cnew["lcsc"] == "C1525", str(cnew.get("lcsc")))

# 4) replace 整份替换
items = [
    {"ref": "U1", "value": "TPS54302DDCR", "part": "TPS54302DDCR", "package": "TSOT-23-6",
     "kind": "ic", "qty": 1, "unit_price": 1.2, "lcsc": "C316459"},
    {"ref": "L1", "value": "10uH", "part": "功率电感 10uH", "package": "CD54",
     "kind": "inductor", "qty": 1, "unit_price": 0.35},
]
d3 = doc({"mode": "replace", "items": items, "note": "最小系统"})
bom3, s3 = apply_bom_file(base(), d3)
check("replace 只剩 2 项", len(bom3) == 2, str(len(bom3)))
check("replace 保留显式编号", by_ref(bom3, "U1")["lcsc"] == "C316459")
check("replace 摘要正确", s3["item_count"] == 2 and any("整份替换" in c for c in s3["changed"]))

# 5) 错误路径
def expect_error(name: str, obj):
    try:
        d = doc(obj) if isinstance(obj, dict) else load_bom_file(str(obj))
        apply_bom_file(base(), d)
    except BomFileError as exc:
        check(name, True)
        return str(exc)
    except Exception as exc:  # 未预期的异常类型也算失败
        check(name, False, f"抛错类型不对：{type(exc).__name__}: {exc}")
        return ""
    check(name, False, "应当报错却没有")
    return ""


msg = expect_error("未知位号报错", {"mode": "patch", "overrides": {"U9": {"value": "X"}}})
check("未知位号提示现有位号", "现有位号" in msg, msg)
msg = expect_error("拼错字段报错", {"mode": "patch", "overrides": {"U1": {"valeu": "X"}}})
check("拼错字段列出可用字段", "可用字段" in msg, msg)
msg = expect_error("remove 不存在位号报错", {"mode": "patch", "remove": ["NOPE"]})
msg = expect_error("replace 缺字段报错", {"mode": "replace", "items": [{"ref": "U1"}]})
check("缺字段报错列出字段名", "缺字段" in msg, msg)
msg = expect_error("非法 mode 报错", {"mode": "patchy", "overrides": {}})
msg = expect_error("文件不存在报错", "/d/ai_work/nonexistent_bom.json")

print("-" * 60)
print(f"结果：{PASS}/{PASS + FAIL} 通过")
sys.exit(0 if FAIL == 0 else 1)
