"""外部 BOM 覆盖：让「换料」可复现，不再需要改代码。

为什么需要
----------
换一颗主芯片（如 MP1584EN → TPS54302DDCR）在旧版只能改 `design.build_bom` 里的
硬编码、或在 Python 里 monkeypatch。这既不可复现、也不留痕。本模块支持一个 JSON
文件描述"对默认 BOM 做哪些改动"，命令行 `--bom` 读入后覆盖，并在产物目录落一份
实际生效的 BOM，任何人拿同一份文件都能得到同一块板。

两种模式
--------
1. patch（默认）：按位号覆盖默认 BOM 的某些字段，外围件原样保留。适合换料。
   {
     "mode": "patch",
     "overrides": {
       "U1": {"value": "TPS54302DDCR", "part": "TPS54302DDCR 降压",
              "package": "TSOT-23-6", "lcsc": "C316459"}
     },
     "remove": ["R_COMP"],
     "add": [{"ref": "C_NEW", "value": "100nF", ...}]
   }
2. replace：整份 BOM 由文件给出（不再用默认选型）。
   {"mode": "replace", "items": [ {"ref": "U1", ...}, ... ]}

关键约束
--------
- 显式写在本文件里的 `lcsc` / `value` / `package` 是用户决定，立创编号推导层
  （lcsc.annotate）不得再覆盖它们——换料最关键的立创编号若被冲掉就前功尽弃。
- 字段白名单：只认 BOM 真实字段，拼错字段名要报错，不能静默无效。
- 位号大小写敏感、必须存在（patch 模式），避免写错位号却毫无提示。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from . import lcsc


class BomFileError(ValueError):
    """BOM 文件格式错误或引用了不存在的位号/字段。"""


# 允许覆盖的字段（不含 idx —— 它在末尾统一重排）
_PATCH_FIELDS = {
    "value", "part", "package", "qty", "unit_price", "kind", "reason",
    "rated_v", "rail_v", "purpose", "lcsc", "lcsc_pn",
}
# replace 模式下每个 item 至少要有这些字段，否则没法选型/画板
_REQUIRED_ITEM_FIELDS = {"ref", "value", "part", "package", "qty", "unit_price", "kind"}


def load_bom_file(path: str | Path) -> dict[str, Any]:
    """读 BOM JSON 文件，只做语法与结构校验，不改动内容。"""
    p = Path(path)
    if not p.is_file():
        raise BomFileError(f"BOM 文件不存在：{p}")
    try:
        doc = json.loads(p.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise BomFileError(f"BOM 文件不是合法 JSON：{p}（{exc.msg} 第 {exc.lineno} 行）") from exc
    if not isinstance(doc, dict):
        raise BomFileError("BOM 文件顶层必须是对象（含 mode / overrides 或 items）")
    mode = doc.get("mode", "patch")
    if mode not in ("patch", "replace"):
        raise BomFileError(f"未知 mode={mode!r}，只支持 patch / replace")
    if mode == "patch":
        ov = doc.get("overrides") or {}
        if not isinstance(ov, dict):
            raise BomFileError("overrides 必须是 {位号: {字段: 值}} 对象")
        for ref, fields in ov.items():
            if not isinstance(fields, dict):
                raise BomFileError(f"overrides.{ref} 必须是对象")
            bad = sorted(set(fields) - _PATCH_FIELDS)
            if bad:
                raise BomFileError(
                    f"overrides.{ref} 含未知字段 {', '.join(bad)}；"
                    f"可用字段：{', '.join(sorted(_PATCH_FIELDS))}")
        for key in ("remove", "add"):
            if key in doc and not isinstance(doc[key], list):
                raise BomFileError(f"{key} 必须是数组")
        if doc.get("add"):
            for it in doc["add"]:
                if not isinstance(it, dict) or not it.get("ref"):
                    raise BomFileError(f"add 的每一项必须是带 ref 的对象：{it!r}")
    else:
        items = doc.get("items")
        if not isinstance(items, list) or not items:
            raise BomFileError("replace 模式需要非空的 items 数组")
        for i, it in enumerate(items):
            if not isinstance(it, dict):
                raise BomFileError(f"items[{i}] 必须是对象")
            missing = sorted(_REQUIRED_ITEM_FIELDS - set(it))
            if missing:
                raise BomFileError(f"items[{i}] 缺字段 {', '.join(missing)}")
    return doc


def apply_bom_file(base_bom: list[dict[str, Any]], doc: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """把覆盖文档作用到默认 BOM，返回 (生效 BOM, 变更摘要)。

    外部显式给出的字段会被打上 `_locked` 标记，`lcsc.annotate` 据此不再覆盖。
    为避免污染写入产物的 JSON，摘要里报告锁定的字段，但 `_locked` 本身在
    finalize 时移除。
    """
    mode = doc.get("mode", "patch")
    note = doc.get("note") or ""
    changes: list[str] = []

    if mode == "replace":
        bom = [dict(it) for it in doc["items"]]
        for it in bom:
            it["_locked"] = sorted(set(it) & _PATCH_FIELDS)
        changes.append(f"整份替换：{len(bom)} 项（默认选型 {len(base_bom)} 项全部作废）")
    else:
        bom = [dict(b) for b in base_bom]
        by_ref = {str(b.get("ref")): b for b in bom}

        # 1) 覆盖字段
        for ref, fields in (doc.get("overrides") or {}).items():
            target = by_ref.get(str(ref))
            if target is None:
                raise BomFileError(
                    f"overrides 里的位号 {ref!r} 不在默认 BOM 中；"
                    f"现有位号：{', '.join(sorted(by_ref))}")
            locked = set(target.get("_locked") or [])
            for key, val in fields.items():
                target[key] = val
                locked.add(key)
            target["_locked"] = sorted(locked)
            kv = " ".join(f"{k}={v}" for k, v in fields.items())
            changes.append(f"{ref}：{kv}")

        # 2) 删除位号
        remove = set(str(x) for x in (doc.get("remove") or []))
        if remove:
            unknown = remove - set(by_ref)
            if unknown:
                raise BomFileError(
                    f"remove 里的位号不存在：{', '.join(sorted(unknown))}；"
                    f"现有位号：{', '.join(sorted(by_ref))}")
            bom = [b for b in bom if str(b.get("ref")) not in remove]
            changes.append(f"删除位号：{', '.join(sorted(remove))}")

        # 3) 新增项
        for it in (doc.get("add") or []):
            new = dict(it)
            if str(new.get("ref")) in by_ref:
                raise BomFileError(f"add 的位号 {new['ref']!r} 与默认 BOM 重复，请用 overrides 覆盖")
            new["unit_price"] = float(new.get("unit_price") or 0.0)
            new["qty"] = int(new.get("qty") or 1)
            new.setdefault("reason", "外部 BOM 新增")
            new["_locked"] = sorted(set(new) & _PATCH_FIELDS)
            bom.append(new)
            changes.append(f"新增 {new['ref']}：{new.get('value')}")

    # 重新编号 + 重新解析立创编号（锁定字段保持不动）
    for i, b in enumerate(bom, start=1):
        b["idx"] = i
    lcsc.annotate(bom)

    summary = {
        "mode": mode,
        "note": note,
        "changed": changes,
        "item_count": len(bom),
        "locked_lcsc": [b["ref"] for b in bom if "lcsc" in (b.get("_locked") or [])],
    }
    return bom, summary


def finalize_bom(bom: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """移除内部标记，供写入产物 JSON（不把实现细节暴露给用户）。"""
    return [{k: v for k, v in b.items() if k != "_locked"} for b in bom]
