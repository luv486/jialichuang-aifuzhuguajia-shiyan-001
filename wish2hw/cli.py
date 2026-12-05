"""命令行入口：一句话需求 -> 设计意图 + 选型 + 校验 + 制造文件。

用法：
    python -m wish2hw "请做一块锂电池供电的555呼吸灯板，要能Type-C充电，呼吸周期2秒"
    python -m wish2hw "<需求>" --out out/case01 --backend mock --json
    python -m wish2hw --probe
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path

from .backends import BackendError, LcedaBackend, MockBackend
from .design import bom_total_cost, build_bom, make_plan
from .parser import parse_wish
from .verify import run_checks


def _write_bom_csv(bom, path: Path):
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["序号", "位号", "型号/值", "器件", "封装", "数量", "单价(元)", "小计(元)", "选型理由"])
        for b in bom:
            w.writerow([b["idx"], b["ref"], b["value"], b["part"], b["package"],
                        b["qty"], f"{b['unit_price']:.2f}",
                        f"{b['unit_price']*b['qty']:.2f}", b.get("reason", "")])
        w.writerow(["", "", "合计", "", "", "", "", f"{bom_total_cost(bom):.2f}", ""])


def _write_plan_md(spec, plan, path: Path):
    lines = [f"# 设计计划：{spec.title}", "",
             f"- 板型：`{spec.board_type}`",
             f"- 功能：{', '.join(spec.functions) or '通用'}",
             f"- 接口：{', '.join(spec.interfaces) or '无'}",
             f"- 输入：{spec.power.input_voltage_v}V / 输出：{spec.power.output_voltage_v or '—'}V", "",
             "| 步骤 | 任务 | 依赖 | 产出 |", "|---|---|---|---|"]
    for s in plan:
        dep = ", ".join(s["depends_on"]) or "—"
        lines.append(f"| {s['id']} | {s['title']} | {dep} | `{s['output']}` |")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="wish2hw", description="许愿式硬件开发：一句话生成可校验的电路设计")
    ap.add_argument("wish", nargs="?", help="自然语言需求，例如：锂电池供电的555呼吸灯板，Type-C 充电")
    ap.add_argument("--out", default="out", help="输出目录（默认 out）")
    ap.add_argument("--backend", default="mock", choices=["mock", "lceda"], help="EDA 后端")
    ap.add_argument("--json", action="store_true", help="打印完整 JSON 结果")
    ap.add_argument("--probe", action="store_true", help="仅探测 EDA 客户端与 CLI 状态")
    args = ap.parse_args(argv)

    if args.probe:
        print(json.dumps(LcedaBackend().probe(), ensure_ascii=False, indent=2))
        return 0

    if not args.wish:
        ap.error("缺少需求文本，例如：python -m wish2hw \"锂电池供电的555呼吸灯板\"")

    spec = parse_wish(args.wish)
    bom = build_bom(spec)
    plan = make_plan(spec)
    report = run_checks(spec, bom)

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "spec.json").write_text(json.dumps(spec.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    (out / "plan.md").write_text("", encoding="utf-8")
    _write_plan_md(spec, plan, out / "plan.md")
    _write_bom_csv(bom, out / "bom.csv")
    (out / "checks.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    backend = MockBackend() if args.backend == "mock" else LcedaBackend()
    artifacts = None
    backend_note = None
    try:
        ok, msg = backend.available()
        if not ok:
            backend_note = msg
        else:
            artifacts = backend.generate(spec, bom, out)
    except BackendError as exc:
        backend_note = str(exc)

    summary = report["summary"]
    result = {
        "spec": spec.to_dict(),
        "bom_total_cost_cny": bom_total_cost(bom),
        "checks": report,
        "artifacts": artifacts,
        "backend_note": backend_note,
        "out_dir": str(out.resolve()),
    }

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"需求：{spec.raw_text}")
        print(f"解析：板型={spec.board_type} 功能={','.join(spec.functions) or '—'} "
              f"输入={spec.power.input_voltage_v}V 输出={spec.power.output_voltage_v or '—'}V "
              f"置信度={spec.confidence}")
        print(f"选型：{len(bom)} 项，BOM 估算 ¥{bom_total_cost(bom):.2f}")
        print(f"校验：{summary['verdict']}（通过 {summary['passed']}/{summary['total']}，"
              f"错误 {summary['errors']}，警告 {summary['warnings']}）")
        for c in report["checks"]:
            if not c["passed"]:
                print(f"  - [{c['level']}] {c['rule']}: {c['detail']}")
        print(f"产物：{out.resolve()}（spec.json / bom.csv / checks.json / plan.md）")
        if artifacts:
            if artifacts.get("gerber_dir"):
                print(f"制造文件：{artifacts['gerber_dir']}（mock 模拟，不可投产）")
            if artifacts.get("backend") == "lceda":
                steps = ", ".join(artifacts.get("steps") or [])
                print(f"EDA 工程：{artifacts.get('project_uuid')} · 原理图 {artifacts.get('schematic_uuid')}")
                print(f"元件放置：{artifacts.get('placed_count')}/{artifacts.get('planned_count')} 成功（步骤 {steps}）")
                for f in (artifacts.get("placed_failed") or [])[:8]:
                    print(f"  - 未放置 {f['ref']}（{f['key']}）：{f['err']}")
                if artifacts.get("eda_bom"):
                    b = artifacts["eda_bom"]
                    print(f"EDA 导出 BOM：{b.get('name')}，{b.get('size')} 字节（真实内容）")
                if artifacts.get("drc") is not None:
                    print(f"原理图 DRC 返回：{artifacts['drc']}")
        if backend_note:
            print(f"后端提示：{backend_note}")

    return 0 if summary["errors"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
