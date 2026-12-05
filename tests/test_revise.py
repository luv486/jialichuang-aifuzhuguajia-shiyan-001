"""增量改版（G14）单测（零第三方依赖）：python tests/test_revise.py

覆盖：需求差分 / 子图闭包 / 公共网络不扩散 / 锁定冲突 / 结构变化拒绝 /
外部编号保留 / 局部规则 / no_change / 快照不泄漏内部标记。
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wish2hw.design import build_bom  # noqa: E402
from wish2hw.parser import parse_wish  # noqa: E402
from wish2hw.revise import (ReviseError, affected_rules, apply_revision,  # noqa: E402
                            diff_boms, diff_specs, load_baseline,
                            plan_revision, spec_from_dict)
from wish2hw.spec import DesignSpec  # noqa: E402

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


BASE_WISH = "12V输入，3.3V/500mA稳压输出"


def draft(wish=BASE_WISH):
    spec = parse_wish(wish)
    return spec, build_bom(spec)


def baseline(spec=None, bom=None, constraints=None):
    """把基线快照写到临时目录再读回，测真实文件解析路径。"""
    spec = spec or parse_wish(BASE_WISH)
    bom = bom if bom is not None else build_bom(spec)
    if constraints is not None:
        spec.constraints = constraints
    d = Path(tempfile.mkdtemp(prefix="wish2hw_revise_"))
    (d / "spec.json").write_text(json.dumps(spec.to_dict(), ensure_ascii=False), encoding="utf-8")
    (d / "bom_effective.json").write_text(json.dumps(bom, ensure_ascii=False), encoding="utf-8")
    return load_baseline(d)


def by_ref(bom, ref):
    return next((b for b in bom if b["ref"] == ref), None)


# ---- 1) 输出电压变化：只改 FB 下分压 ------------------------------------
b0 = baseline()
s5, n5 = draft("12V输入，5V/500mA稳压输出")
p = plan_revision(b0, s5, n5)
check("输出电压变化判为增量", p["verdict"] == "incremental", p["verdict"])
check("只改 R_FB2", [c["ref"] for c in p["bom_changes"]] == ["R_FB2"],
      str(p["bom_changes"]))
check("受影响网络只有 FB", p["subgraph"]["affected_nets"] == ["FB"],
      str(p["subgraph"]["affected_nets"]))
check("子图闭包含 U1/R_FB1/R_FB2",
      p["subgraph"]["affected_refs"] == ["R_FB1", "R_FB2", "U1"],
      str(p["subgraph"]["affected_refs"]))
check("复用 7/10", p["subgraph"]["reuse_refs"] == 7 and p["subgraph"]["reuse_total"] == 10,
      str(p["subgraph"]["reuse_ratio"]))
check("局部规则只含 FB 三条", len(affected_rules(n5, p)) == 3
      and all(r["net"] == "FB" for r in affected_rules(n5, p)))
merged = apply_revision(b0["bom"], n5, p)
check("合并后 R_FB2 用新值", by_ref(merged, "R_FB2")["value"] == "20k")
check("合并后 C_IN 原样保留", by_ref(merged, "C_IN") == by_ref(b0["bom"], "C_IN"))
check("合并后条数不变", len(merged) == len(b0["bom"]))

# ---- 2) 公共网络不扩散 ---------------------------------------------------
s_cap, n_cap = draft()
c_out = by_ref(n_cap, "C_OUT")
c_out["value"] = "47uF"
c_out["lcsc_pn"] = "0402WGF4702TCE"
p_cap = plan_revision(b0, s_cap, n_cap)
check("输出电容变化不把 U1/L1 拖进子图",
      "U1" not in p_cap["subgraph"]["affected_refs"]
      and "L1" not in p_cap["subgraph"]["affected_refs"],
      str(p_cap["subgraph"]["affected_refs"]))

# ---- 3) 新增接口：只加 Type-C 块 ----------------------------------------
s_tc, n_tc = draft(BASE_WISH + "，Type-C供电")
p_tc = plan_revision(b0, s_tc, n_tc)
check("新增接口判为增量", p_tc["verdict"] == "incremental", p_tc["verdict"])
check("新增 J1/CC 电阻", {"J1", "R_CC1", "R_CC2"} <= set(p_tc["subgraph"]["added_refs"]),
      str(p_tc["subgraph"]["added_refs"]))
check("新增接口不重算降压主功率件",
      "U1" not in [c["ref"] for c in p_tc["bom_changes"]])
check("CC 网络进入受影响集合",
      {"CC_1", "CC_2"} <= set(p_tc["subgraph"]["affected_nets"]),
      str(p_tc["subgraph"]["affected_nets"]))
merged_tc = apply_revision(b0["bom"], n_tc, p_tc)
check("新增器件落进合并 BOM", len(merged_tc) == len(b0["bom"]) + 3)

# ---- 4) 锁定约束冲突 -----------------------------------------------------
base_locked = baseline(constraints={"power.output_voltage_v": 3.3, "layers": 2})
p_lock = plan_revision(base_locked, s5, n5)
check("锁定输出电压冲突被拒", p_lock["verdict"] == "conflict", p_lock["verdict"])
check("冲突原因说清锁定值",
      any("power.output_voltage_v" in c for c in p_lock["conflicts"]))
base_lockref = baseline(constraints={"lock_refs": ["R_FB2"]})
p_lockref = plan_revision(base_lockref, s5, n5)
check("锁定位号冲突被拒", p_lockref["verdict"] == "conflict", p_lockref["verdict"])

# ---- 5) 拓扑/板型变化：拒绝增量 ------------------------------------------
s_boost, n_boost = draft("12V输入，5V/2A升压输出")
p_boost = plan_revision(b0, s_boost, n_boost)
check("降压改升压判为结构变化", p_boost["verdict"] == "full_rebuild", p_boost["verdict"])
check("结构变化给出说明", any("board_type" in n or "functions" in n for n in p_boost["notes"]))

# ---- 6) 外部立创编号保留 -------------------------------------------------
ext_bom = build_bom(parse_wish(BASE_WISH))
for row in ext_bom:
    if row["ref"] == "C_IN":
        row["lcsc"] = "C999999"
        row["lcsc_via"] = "external"
        row["_locked"] = ["lcsc"]
base_ext = baseline(bom=ext_bom)
p_ext = plan_revision(base_ext, s5, n5)
m_ext = apply_revision(base_ext["bom"], n5, p_ext)
check("未变行的外部编号保留", by_ref(m_ext, "C_IN")["lcsc"] == "C999999")
check("外部来源标记保留", by_ref(m_ext, "C_IN")["lcsc_via"] == "external")
check("内部 _locked 不泄漏到快照", not any("_locked" in r for r in m_ext))

# ---- 7) 无变化 -----------------------------------------------------------
s_same, n_same = draft(BASE_WISH + "（改了标点不影响设计）")
p_same = plan_revision(b0, s_same, n_same)
check("需求原文变化但设计不变判 no_change", p_same["verdict"] == "no_change",
      str(p_same["requirement_changes"]))
check("原文不被当成需求字段", not any(c["field"] == "raw_text" for c in p_same["requirement_changes"]))
m_same = apply_revision(b0["bom"], n_same, p_same)
check("no_change 时 BOM 完全一致", m_same == b0["bom"])

# ---- 8) 差分函数边界 -----------------------------------------------------
_same_spec = parse_wish(BASE_WISH).to_dict()
_same_spec.update({"title": "另一个标题", "confidence": 0.99})
check("diff_specs 忽略置信度/标题", diff_specs(parse_wish(BASE_WISH),
      spec_from_dict(_same_spec)) == [])
check("diff_boms 不比说明字段", diff_boms(b0["bom"], [
    dict(r, reason="新理由") for r in b0["bom"]]) == [])
check("spec_from_dict 可往返", spec_from_dict(parse_wish(BASE_WISH).to_dict()).power.input_voltage_v == 12.0)
try:
    load_baseline(Path(tempfile.mkdtemp(prefix="wish2hw_empty_")))
    check("缺基线文件报错", False)
except ReviseError:
    check("缺基线文件报错", True)

print(f"\n{PASS} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
