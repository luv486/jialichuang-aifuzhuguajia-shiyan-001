"""增量改版：需求差分 + 锁定约束 + 受影响子图闭包（G14）。

设计原则
--------
1. **以约束为准**：上一版 ``DesignSpec.constraints`` 是"已锁定约束"的载体。
   新需求与锁定字段冲突时直接拒绝，不偷偷改回去。
2. **只重算受影响子图**：节点是位号，边是非公共网络。GND/VIN/VOUT 这类公共网络
   会让所有元件互相连通，如果把它们当边，任何改动都会扩散成整板重建——
   所以公共网络只作为"被复核的网络"记录，不用于扩散受影响元件。
3. **不猜拓扑**：板型或电源拓扑变了（buck→boost 等）属于结构变化，不做增量，
   老老实实整板重建。这与规则推断层的边界一致。
4. **保留既有证据**：未受影响的 BOM 行原样保留，包括外部指定的立创编号、
   ``lcsc_via='external'`` 等——增量改版不能把用户上次锁的料冲掉。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .backends import LcedaBackend
from .spec import DesignSpec, PowerSpec

# 公共网络：只记录、不扩散。把 GND 当边会让"改一个 FB 电阻"扩散到全板。
COMMON_NETS = {
    "GND", "VIN", "VOUT", "VBUS", "VBAT", "VCC", "3V3", "5V",
    "VIN_5V", "VBUS_5V", "VOUT_3V3", "VCC_3V3",
}

# 改版时视为"结构变化"的字段：这些变了必须整板重建。
STRUCTURAL_FIELDS = {"board_type", "functions"}

# BOM 里参与"是否要换料"判定的字段。不比 reason/idx/note 这类说明性字段。
BOM_IDENTITY_FIELDS = ("value", "package", "part", "kind", "lcsc", "lcsc_pn", "rated_v")


class ReviseError(Exception):
    """改版无法安全执行（基线缺失、冲突、结构变化等）。"""


def spec_from_dict(data: dict[str, Any]) -> DesignSpec:
    """从 spec.json 还原 DesignSpec（power 是嵌套 dataclass）。"""
    d = dict(data or {})
    power = d.get("power") or {}
    if isinstance(power, dict):
        d["power"] = PowerSpec(**{k: v for k, v in power.items()
                                  if k in PowerSpec.__dataclass_fields__})
    allowed = set(DesignSpec.__dataclass_fields__)
    return DesignSpec(**{k: v for k, v in d.items() if k in allowed})


def load_baseline(out_dir: str | Path) -> dict[str, Any]:
    """读上一次生成的输出目录，拿到 spec / BOM / 工程 UUID。"""
    base = Path(out_dir)
    sp = base / "spec.json"
    bp = base / "bom_effective.json"
    if not sp.exists():
        raise ReviseError(f"基线目录缺少 spec.json：{base}")
    if not bp.exists():
        raise ReviseError(f"基线目录缺少 bom_effective.json（无法复用上次的选型）：{base}")
    try:
        spec = spec_from_dict(json.loads(sp.read_text(encoding="utf-8")))
        bom = json.loads(bp.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ReviseError(f"基线文件解析失败：{exc}") from exc
    if not isinstance(bom, list) or not bom:
        raise ReviseError(f"基线 BOM 为空：{bp}")
    uuid = None
    ep = base / "eda_project.json"
    if ep.exists():
        try:
            uuid = (json.loads(ep.read_text(encoding="utf-8")) or {}).get("project_uuid")
        except Exception:
            uuid = None
    return {"out_dir": str(base.resolve()), "spec": spec, "bom": bom, "project_uuid": uuid}


def _flat_spec(spec: DesignSpec) -> dict[str, Any]:
    """把 spec 摊平成字段路径，便于逐字段比较和锁定。"""
    d = spec.to_dict()
    flat: dict[str, Any] = {}
    for key, val in d.items():
        if key == "power" and isinstance(val, dict):
            for pk, pv in val.items():
                flat[f"power.{pk}"] = pv
        elif key in ("raw_text", "title", "confidence", "unknown_terms"):
            # 需求原文/标题/置信度不是设计约束，只是描述，不参与差分
            continue
        else:
            flat[key] = val
    return flat


def diff_specs(old: DesignSpec, new: DesignSpec) -> list[dict[str, Any]]:
    """逐字段比较需求，返回变化清单。"""
    a, b = _flat_spec(old), _flat_spec(new)
    out = []
    for key in sorted(set(a) | set(b)):
        av, bv = a.get(key), b.get(key)
        if av == bv:
            continue
        out.append({"field": key, "from": av, "to": bv,
                    "structural": key in STRUCTURAL_FIELDS})
    return out


def diff_boms(old_bom: list[dict[str, Any]], new_bom: list[dict[str, Any]],
              locked_fields: dict[str, set[str]] | None = None) -> list[dict[str, Any]]:
    """按位号比较 BOM；只报会影响选型/接线的字段。

    上一版锁定的字段不参与比较：外部 BOM 指定的立创编号（``lcsc_via='external'``）
    在新一轮 build_bom 里会被内置表重新推导，但它不是"用户想换料"，不能把
    这些行判成变化，否则增量改版会把用户锁的料冲掉。
    """
    a = {str(x.get("ref") or ""): x for x in old_bom}
    b = {str(x.get("ref") or ""): x for x in new_bom}
    locked_fields = locked_fields or {}
    changes: list[dict[str, Any]] = []
    for ref in sorted(set(a) | set(b)):
        if ref not in a:
            changes.append({"ref": ref, "kind": "added", "fields": {}})
            continue
        if ref not in b:
            changes.append({"ref": ref, "kind": "removed", "fields": {}})
            continue
        skip = set(locked_fields.get(ref) or set())
        if a[ref].get("lcsc_via") == "external" and b[ref].get("lcsc_via") != "external":
            skip |= {"lcsc", "lcsc_via", "lcsc_note"}
        fields: dict[str, Any] = {}
        for f in BOM_IDENTITY_FIELDS:
            if f in skip:
                continue
            ov, nv = a[ref].get(f), b[ref].get(f)
            if ov != nv:
                fields[f] = {"from": ov, "to": nv}
        if fields:
            changes.append({"ref": ref, "kind": "changed", "fields": fields})
    return changes


def _ref_nets(bom: list[dict[str, Any]]) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """用与生成链路同一份规则，建立 位号↔网络 的双向索引。"""
    rules = LcedaBackend._net_rules(bom)
    ref2net: dict[str, set[str]] = {}
    net2ref: dict[str, set[str]] = {}
    for r in rules:
        ref, net = str(r.get("ref") or ""), str(r.get("net") or "")
        if not ref or not net:
            continue
        ref2net.setdefault(ref, set()).add(net)
        net2ref.setdefault(net, set()).add(ref)
    return ref2net, net2ref


def _locked_fields(spec: DesignSpec) -> dict[str, Any]:
    """constraints 里形如 {'power.output_voltage_v': 3.3} 的条目是锁定字段。

    ``lock_refs`` 是保留字，表示这些位号不允许换料/删除，不当作字段约束。
    """
    locks = dict(spec.constraints or {})
    locks.pop("lock_refs", None)
    locks.pop("note", None)
    return {str(k): v for k, v in locks.items()}


def plan_revision(baseline: dict[str, Any], new_spec: DesignSpec,
                  new_bom: list[dict[str, Any]]) -> dict[str, Any]:
    """生成改版计划。不修改任何输入，返回可审计的 JSON 结构。

    返回的 ``verdict``：
      - ``no_change``：需求与选型都没变；
      - ``incremental``：可只重算受影响子图；
      - ``conflict``：与锁定约束冲突；
      - ``full_rebuild``：拓扑/板型变化，必须整板重建。
    """
    old_spec: DesignSpec = baseline["spec"]
    old_bom: list[dict[str, Any]] = baseline["bom"]

    req_changes = diff_specs(old_spec, new_spec)
    # 基线行里 _locked 记录了上一版被用户显式锁定的字段，差分时必须跳过
    locked_row_fields: dict[str, set[str]] = {}
    for row in old_bom:
        held = row.get("_locked")
        if held:
            locked_row_fields[str(row.get("ref") or "")] = set(held)
    bom_changes = diff_boms(old_bom, new_bom, locked_row_fields)
    notes: list[str] = []
    verdict = "incremental"
    if not req_changes and not bom_changes:
        verdict = "no_change"

    # ---- 锁定约束：字段级 -------------------------------------------------
    locked = _locked_fields(old_spec)
    conflicts: list[str] = []
    flat_new = _flat_spec(new_spec)
    for field, value in locked.items():
        # parser 默认会往 constraints 塞 layers/max_cost_cny 这类"非需求字段"；
        # 它们不在 _flat_spec 里，不参与差分，否则默认值就会被误判成锁定冲突。
        if field not in flat_new:
            continue
        now = flat_new.get(field)
        if now != value:
            conflicts.append(f"锁定字段 {field}={value!r}，新需求为 {now!r}")
    # 位号级：锁定的位号不允许换料或删除
    lock_refs = {str(x) for x in (old_spec.constraints or {}).get("lock_refs", [])}
    for ch in bom_changes:
        if ch["ref"] in lock_refs and ch["kind"] in ("changed", "removed"):
            conflicts.append(f"位号 {ch['ref']} 已锁定，不允许{ch['kind']}")
    if conflicts:
        verdict = "conflict"
        notes.extend(conflicts)

    # ---- 结构变化：不做增量 ----------------------------------------------
    structural = [c["field"] for c in req_changes if c["structural"]]
    if structural:
        verdict = "full_rebuild"
        notes.append("板型/功能集合变化属于结构变化："
                     + ", ".join(sorted(set(structural))) + "，需要整板重建")

    # ---- 子图闭包：只用非公共网络扩散 -----------------------------------
    ref2net, net2ref = _ref_nets(new_bom)
    changed_refs = sorted({c["ref"] for c in bom_changes})
    affected_refs = set(changed_refs)
    affected_nets: set[str] = set()
    for ref in changed_refs:
        for net in ref2net.get(ref, set()):
            if net in COMMON_NETS:
                continue  # 公共网络只复核，不扩散
            affected_nets.add(net)
            affected_refs |= net2ref.get(net, set())
    # 新件即使暂时没有规则（例如外部 BOM 新增的冷门器件）也要进入受影响子图
    for ch in bom_changes:
        if ch["kind"] == "added":
            affected_nets |= ref2net.get(ch["ref"], set()) - COMMON_NETS

    all_new_refs = {str(x.get("ref") or "") for x in new_bom}
    preserved_refs = sorted(all_new_refs - affected_refs)
    old_refs = {str(x.get("ref") or "") for x in old_bom}
    added_refs = sorted(all_new_refs - old_refs)
    removed_refs = sorted(old_refs - all_new_refs)
    total = max(len(old_refs), 1)
    reuse_ratio = round(len(preserved_refs) / total, 3)

    if verdict == "incremental" and not bom_changes:
        notes.append("需求描述有变化，但选型与接线规则未变，无需改图")

    return {
        "verdict": verdict,
        "baseline": {
            "out_dir": baseline["out_dir"],
            "project_uuid": baseline.get("project_uuid"),
            "spec": old_spec.to_dict(),
            "bom_refs": sorted(old_refs),
        },
        "requested": {
            "raw_text": new_spec.raw_text,
            "spec": new_spec.to_dict(),
        },
        "requirement_changes": req_changes,
        "bom_changes": bom_changes,
        "locked": {"fields": locked, "refs": sorted(lock_refs)},
        "conflicts": conflicts,
        "notes": notes,
        "subgraph": {
            "changed_refs": changed_refs,
            "added_refs": added_refs,
            "removed_refs": removed_refs,
            "affected_refs": sorted(affected_refs & all_new_refs),
            "affected_nets": sorted(affected_nets),
            "preserved_refs": preserved_refs,
            "reuse_refs": len(preserved_refs),
            "reuse_total": total,
            "reuse_ratio": reuse_ratio,
        },
    }


def apply_revision(baseline_bom: list[dict[str, Any]], new_bom: list[dict[str, Any]],
                   plan: dict[str, Any]) -> list[dict[str, Any]]:
    """按计划合并 BOM：未受影响的行原样保留，只替换变化行。

    这是"只重算受影响子图"在数据层的落地——基线里外部指定的立创编号、
    选型理由等都会留着，不会因为重新跑一遍 build_bom 被冲掉。
    """
    sub = plan.get("subgraph") or {}
    changed = set(sub.get("changed_refs") or [])
    added = set(sub.get("added_refs") or [])
    removed = set(sub.get("removed_refs") or [])
    new_by_ref = {str(x.get("ref") or ""): x for x in new_bom}

    merged: list[dict[str, Any]] = []
    for row in baseline_bom:
        ref = str(row.get("ref") or "")
        if ref in removed:
            continue
        if ref in changed or ref in added:
            merged.append(dict(new_by_ref[ref]))
        else:
            merged.append(dict(row))
    for ref in sorted(added):
        if ref in new_by_ref and not any(str(x.get("ref") or "") == ref for x in merged):
            merged.append(dict(new_by_ref[ref]))

    for i, row in enumerate(merged, start=1):
        row["idx"] = i
        # _locked 是内部标记，不写进落盘快照
        row.pop("_locked", None)
    return merged


def affected_rules(new_bom: list[dict[str, Any]], plan: dict[str, Any]) -> list[dict[str, Any]]:
    """只取受影响网络的接线规则，供后端局部重建。"""
    nets = set((plan.get("subgraph") or {}).get("affected_nets") or [])
    if not nets:
        return []
    return [r for r in LcedaBackend._net_rules(new_bom) if str(r.get("net") or "") in nets]
