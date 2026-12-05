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

from . import lcsc
from .backends import BackendError, LcedaBackend, MockBackend
from .bomfile import BomFileError, apply_bom_file, finalize_bom, load_bom_file
from .design import bom_total_cost, build_bom, make_plan
from .parser import parse_wish
from .revise import (ReviseError, affected_rules, apply_revision,
                     load_baseline, plan_revision)
from .verify import run_checks


def _write_bom_csv(bom, path: Path):
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["序号", "位号", "型号/值", "器件", "封装", "立创编号",
                    "数量", "单价(元)", "小计(元)", "选型理由"])
        for b in bom:
            w.writerow([b["idx"], b["ref"], b["value"], b["part"], b["package"],
                        b.get("lcsc") or "", b["qty"], f"{b['unit_price']:.2f}",
                        f"{b['unit_price']*b['qty']:.2f}", b.get("reason", "")])
        w.writerow(["", "", "合计", "", "", "", "", "", f"{bom_total_cost(bom):.2f}", ""])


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


def _parse_fault(text: str | None) -> dict | None:
    """把 `U1.1=VOUT` 解析成 {ref, pinNumber, net}。自测用，解析失败就当没传。"""
    if not text or "=" not in text or "." not in text:
        return None
    left, net = text.split("=", 1)
    ref, pin = left.split(".", 1)
    ref, pin, net = ref.strip(), pin.strip(), net.strip()
    if not (ref and pin and net):
        return None
    return {"ref": ref, "pinNumber": pin, "net": net}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="wish2hw", description="许愿式硬件开发：一句话生成可校验的电路设计")
    ap.add_argument("wish", nargs="?", help="自然语言需求，例如：锂电池供电的555呼吸灯板，Type-C 充电")
    ap.add_argument("--out", default="out", help="输出目录（默认 out）")
    ap.add_argument("--backend", default="mock", choices=["mock", "lceda"], help="EDA 后端")
    ap.add_argument("--json", action="store_true", help="打印完整 JSON 结果")
    ap.add_argument("--probe", action="store_true", help="仅探测 EDA 客户端与 CLI 状态")
    ap.add_argument("--verify-lcsc", action="store_true",
                    help="用真实器件库回查预置的立创编号表，确认编号与封装仍然对得上")
    ap.add_argument("--export-facts", metavar="型号或立创编号",
                    help="导出一颗真实器件的事实 JSON（引脚/库字段/当前识别情况），作为 AI 提议的经验素材")
    ap.add_argument("--route-mode", default="own", choices=["own", "auto"],
                    help="own=自研网格对齐布线（默认）；auto=EDA 自动布线（仅对照实验）")
    ap.add_argument("--stub", type=int, default=20,
                    help="引脚逃逸段长度（原理图单位，会向下取到 5 的倍数，默认 20）")
    ap.add_argument("--no-repair", action="store_true",
                    help="关闭自愈：引脚复核发现错接时不再自动删除重画（默认开启）")
    ap.add_argument("--topology", choices=["buck", "boost", "linear"],
                    help="模板认不出主芯片时，直接指定电源拓扑（降压/升压/线性），覆盖证据不足的情形")
    ap.add_argument("--no-infer", action="store_true",
                    help="关闭规则推断：模板里没有的型号直接拒绝，不再按引脚签名推断")
    ap.add_argument("--fault", metavar="REF.PIN=NET",
                    help="自测用：在某引脚上注入一个别的网络的符号，制造错接，用来自证自愈有效")
    ap.add_argument("--project", metavar="UUID",
                    help="修一个已存在的 EDA 工程（配 --repair-only）：按同一套规则复核引脚网络，错接就删了重画")
    ap.add_argument("--repair-only", action="store_true",
                    help="只做复核与自愈，不新建工程、不动元件（需要 --project 与需求文本）")
    ap.add_argument("--bom", metavar="FILE.json",
                    help="外部 BOM 覆盖文件：按位号换料（patch）或整份替换（replace），让换料可复现")
    ap.add_argument("--revise-from", metavar="DIR",
                    help="增量改版：以该目录的上次产物为基线，只重算受影响子图（G14）")
    args = ap.parse_args(argv)

    if args.probe:
        print(json.dumps(LcedaBackend().probe(), ensure_ascii=False, indent=2))
        return 0

    if args.export_facts:
        from .facts import export_facts
        dest = args.out
        if not str(dest).lower().endswith(".json"):
            safe = "".join(c if c.isalnum() or c in "-_" else "_"
                           for c in args.export_facts)
            dest = str(Path(dest) / f"facts_{safe}.json")
        try:
            res = export_facts(args.export_facts, out_path=dest)
        except BackendError as e:
            print(f"事实导出失败：{e}")
            return 1
        if not res.get("ok"):
            print(f"事实导出失败：{res.get('error') or '未知原因'}")
            return 1
        dev, facts = res["device"], res["facts"]
        print(f"器件：{dev['name']}（{dev['lcsc'] or '无编号'}，{dev['package'] or '未知封装'}）"
              f"  取件路径：{dev['route']}")
        print(f"引脚：{facts['summary']['totalPins']} 脚，识别 "
              f"{facts['summary']['recognizedPins']} 脚"
              f"（{facts['summary']['coverage']:.0%}），未识别 "
              f"{facts['summary']['unrecognizedCount']} 脚")
        print(f"拓扑：{facts['role']['name'] or '认不出'} —— {facts['role']['evidence'] or '无证据'}")
        if facts["proposalHints"]:
            print(f"给 AI 的提议提示：{len(facts['proposalHints'])} 条"
                  f"（{', '.join(h['type'] for h in facts['proposalHints'][:8])}）")
        else:
            print("给 AI 的提议提示：无（现有别名已覆盖全部引脚）")
        print(f"事实文件：{res['written_to']}")
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.verify_lcsc:
        res = lcsc.verify()
        if not res.get("ok"):
            if res.get("reason"):
                print(f"无法复验：{res['reason']}")
                return 2
        print(f"复验 {res.get('checked', 0)} 条立创编号："
              f"{'全部通过' if res.get('ok') else '存在不符'}")
        for bad in res.get("failed") or []:
            detail = bad.get("value_diff") or bad.get("err") or f"命中 {bad.get('n')} 条"
            print(f"  ! {bad.get('lcsc')}（{bad.get('pn')}）：{detail}")
        return 0 if res.get("ok") else 1

    if not args.wish:
        ap.error("缺少需求文本，例如：python -m wish2hw \"锂电池供电的555呼吸灯板\"")

    spec = parse_wish(args.wish)
    bom = build_bom(spec)

    # 外部 BOM 覆盖：必须在校验和后端生成之前，保证后续全部基于生效 BOM
    bom_note: dict[str, Any] | None = None
    if args.bom:
        try:
            bom, bom_note = apply_bom_file(bom, load_bom_file(args.bom))
        except BomFileError as exc:
            print(f"BOM 文件错误：{exc}")
            return 2

    # 增量改版：读基线 -> 差分 -> 只替换受影响行。必须在校验与后端之前，
    # 保证后续所有环节看到的都是"合并后"的 BOM，而不是整板重算的结果。
    revision: dict[str, Any] | None = None
    baseline: dict[str, Any] | None = None
    if args.revise_from:
        try:
            baseline = load_baseline(args.revise_from)
            if Path(baseline["out_dir"]).resolve() == Path(args.out).resolve():
                raise ReviseError("--out 不能与 --revise-from 相同，会覆盖基线快照")
            revision = plan_revision(baseline, spec, bom)
        except ReviseError as exc:
            print(f"增量改版无法进行：{exc}")
            return 2
        if revision["verdict"] in ("conflict", "full_rebuild"):
            print(f"增量改版被拒绝（{revision['verdict']}）：")
            for n in revision["notes"]:
                print(f"  - {n}")
            print("如需继续，请去掉 --revise-from 整板重建。")
            return 2
        bom = apply_revision(baseline["bom"], bom, revision)
        revision["local_rules"] = affected_rules(bom, revision)

    plan = make_plan(spec)
    report = run_checks(spec, bom)

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "spec.json").write_text(json.dumps(spec.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    (out / "plan.md").write_text("", encoding="utf-8")
    _write_plan_md(spec, plan, out / "plan.md")
    _write_bom_csv(bom, out / "bom.csv")
    (out / "checks.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    # 实际生效的 BOM（含外部覆盖后的立创编号）——复现用的权威快照
    (out / "bom_effective.json").write_text(
        json.dumps(finalize_bom(bom), ensure_ascii=False, indent=2), encoding="utf-8")
    if bom_note:
        (out / "bom_override.json").write_text(
            json.dumps(bom_note, ensure_ascii=False, indent=2), encoding="utf-8")
    if revision:
        (out / "revision_plan.json").write_text(
            json.dumps(revision, ensure_ascii=False, indent=2), encoding="utf-8")

    backend = MockBackend() if args.backend == "mock" else LcedaBackend()
    artifacts = None
    backend_note = None
    try:
        ok, msg = backend.available()
        if not ok:
            backend_note = msg
        elif args.repair_only or args.project:
            if not args.project:
                raise BackendError("--repair-only 需要同时给出 --project <工程 UUID>")
            if args.backend != "lceda":
                raise BackendError("--repair-only 只对 --backend lceda 有效")
            artifacts = backend.repair_existing(args.project, bom, out,
                                                repair=not args.no_repair)
        elif revision and revision["verdict"] == "incremental":
            if args.backend == "lceda" and not baseline.get("project_uuid"):
                backend_note = ("基线目录没有 eda_project.json，无法在已有工程上执行改版；"
                                "已生成数据层改版计划，可用整板重建代替")
            else:
                artifacts = backend.revise_existing(
                    (baseline or {}).get("project_uuid"), bom, out, revision,
                    repair=not args.no_repair)
        else:
            artifacts = backend.generate(spec, bom, out,
                                         route_mode=args.route_mode, stub=args.stub,
                                         repair=not args.no_repair,
                                         fault=_parse_fault(args.fault),
                                         infer=not args.no_infer,
                                         topology=args.topology)
    except BackendError as exc:
        backend_note = str(exc)

    summary = report["summary"]
    cov = lcsc.coverage(bom)
    result = {
        "spec": spec.to_dict(),
        "bom_total_cost_cny": bom_total_cost(bom),
        "lcsc_coverage": cov,
        "checks": report,
        "bom_override": bom_note,
        "revision": revision,
        "artifacts": artifacts,
        "backend_note": backend_note,
        "out_dir": str(out.resolve()),
    }

    # 工程 UUID 只有跑完才知道，但它是"重开工程复核"的唯一入口——
    # 落到 eda_project.json 里，下次可以直接用 audit 脚本重开这个工程逐脚核对网络。
    if artifacts and artifacts.get("project_uuid"):
        proj_json = out / "eda_project.json"
        rec: dict = {}
        if proj_json.exists():
            try:
                rec = json.loads(proj_json.read_text(encoding="utf-8"))
            except Exception:
                rec = {}
        rec["project_uuid"] = artifacts["project_uuid"]
        rec["schematic_uuid"] = artifacts.get("schematic_uuid")
        proj_json.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"需求：{spec.raw_text}")
        print(f"解析：板型={spec.board_type} 功能={','.join(spec.functions) or '—'} "
              f"输入={spec.power.input_voltage_v}V 输出={spec.power.output_voltage_v or '—'}V "
              f"置信度={spec.confidence}")
        print(f"选型：{len(bom)} 项，BOM 估算 ¥{bom_total_cost(bom):.2f}")
        if revision:
            sub = revision["subgraph"]
            print(f"增量改版：{revision['verdict']} · 复用 {sub['reuse_refs']}/{sub['reuse_total']} "
                  f"个元件（{sub['reuse_ratio']:.0%}）· 只重算 {len(sub['changed_refs'])} 处选型")
            chg = ", ".join(sub["changed_refs"]) or "无"
            add = f"；新增 {', '.join(sub['added_refs'])}" if sub["added_refs"] else ""
            rem = f"；移除 {', '.join(sub['removed_refs'])}" if sub["removed_refs"] else ""
            print(f"  变更位号：{chg}{add}{rem}")
            print(f"  受影响子图：{', '.join(sub['affected_refs']) or '无'} · "
                  f"网络 {', '.join(sub['affected_nets']) or '无'}")
            for n in revision["notes"][:3]:
                print(f"  - {n}")
        if bom_note:
            print(f"外部 BOM：{bom_note['mode']} 模式"
                  + (f"（{bom_note['note']}）" if bom_note["note"] else ""))
            for ch in bom_note["changed"]:
                print(f"  · {ch}")
            if bom_note["locked_lcsc"]:
                print(f"  · 保留外部立创编号：{', '.join(bom_note['locked_lcsc'])}（未被内置表覆盖）")
        print(f"立创编号：{cov['exact']}/{cov['total']} 项已定编号"
              + (f"，{cov['by_external']} 项来自外部 BOM" if cov["by_external"] else "")
              + (f"，{cov['by_part_number']} 项按料号精确匹配" if cov["by_part_number"] else "")
              + (f"，{cov['unresolved']} 项待运行时解析" if cov["unresolved"] else ""))
        for b in bom:
            tag = b.get("lcsc") or (f"料号 {b['lcsc_pn']}" if b.get("lcsc_pn") else "运行时解析")
            print(f"  {b['ref']:<8} {b['value']:<10} {str(b['package']):<8} {tag}")
        print(f"校验：{summary['verdict']}（通过 {summary['passed']}/{summary['total']}，"
              f"错误 {summary['errors']}，警告 {summary['warnings']}）")
        for c in report["checks"]:
            if not c["passed"]:
                print(f"  - [{c['level']}] {c['rule']}: {c['detail']}")
        products = "spec.json / bom.csv / checks.json / plan.md / bom_effective.json"
        if revision:
            products += " / revision_plan.json"
        if artifacts and (artifacts.get("backend") == "lceda" or artifacts.get("simulated")):
            products += " / revision_report.json" if revision else ""
        print(f"产物：{out.resolve()}（{products}）")
        if artifacts and args.repair_only:
            # 修已有工程的报告：只有复核与自愈，没有放置/布线那些步骤
            pc = artifacts.get("pin_check") or {}
            if artifacts.get("net_rules_applied") is not None:
                print(f"规则映射：{artifacts.get('net_rules_applied') or 0} 个引脚（"
                      f"读回 {artifacts.get('pin_count') or 0} 个引脚坐标）")
            for m in (artifacts.get("net_rules_missed") or [])[:6]:
                print(f"  - 规则对不上 {m}")
            for m in (artifacts.get("comps_missing") or [])[:6]:
                print(f"  - 读不到几何 {m}")
            if pc.get("total"):
                print(f"引脚复核：{pc.get('matched')}/{pc['total']} 个引脚网络与设计一致"
                      + ("" if not pc.get("mismatched") else f"，{len(pc['mismatched'])} 处不符"))
                for m in (pc.get("mismatched") or [])[:8]:
                    print(f"  ! {m}")
            rp3 = artifacts.get("repair") or {}
            if rp3.get("deleted") or rp3.get("drawn"):
                print(f"自愈：{rp3.get('before')} → {rp3.get('after')} 个引脚对上"
                      f"（{rp3.get('rounds')} 轮；删 {len(rp3.get('deleted') or [])} 处、"
                      f"重画 {len(rp3.get('drawn') or [])} 处）")
                for n in (rp3.get("notes") or [])[:5]:
                    print(f"  - {n}")
            print(f"报告：{(out / 'repair_report.json')}")
        if artifacts and not args.repair_only:
            if artifacts.get("gerber_dir"):
                print(f"制造文件：{artifacts['gerber_dir']}（mock 模拟，不可投产）")
            if artifacts.get("backend") == "lceda":
                steps = ", ".join(artifacts.get("steps") or [])
                print(f"EDA 工程：{artifacts.get('project_uuid')} · 原理图 {artifacts.get('schematic_uuid')}")
                if artifacts.get("kind") == "revision":
                    replaced = artifacts.get("replaced")
                    if replaced is None:  # mock：只规划，不真改图
                        done = len(artifacts.get("changed_refs") or [])
                        tail = "（mock 模拟规划）"
                    else:
                        done = sum(1 for r in replaced
                                   if r.get("action") == "placed" and r.get("ok"))
                        tail = f"（步骤 {steps}）"
                    print(f"元件替换：{done} 处成功{tail}")
                else:
                    print(f"元件放置：{artifacts.get('placed_count')}/{artifacts.get('planned_count')} 成功（步骤 {steps}）")
                lay = artifacts.get("layout") or {}
                if lay.get("items"):
                    print(f"布局装箱：{artifacts.get('symbols_resolved')}/"
                          f"{artifacts.get('symbols_total')} 个元件取到符号真实尺寸，"
                          f"用至 y={lay.get('rowsBottom')}（图纸高 {(lay.get('page') or {}).get('h')}）")
                    for w in (artifacts.get("layout_warn") or [])[:4]:
                        print(f"  ! 布局越界：{w}")
                    if artifacts.get("symbol_geo_error"):
                        print(f"  - 符号几何缺失：{artifacts['symbol_geo_error'][:160]}")
                for f in (artifacts.get("placed_failed") or [])[:8]:
                    print(f"  - 未放置 {f['ref']}（{f['key']}）：{f['err']}")
                for m in (artifacts.get("pkg_mismatch") or [])[:8]:
                    print(f"  ! 封装不符 {m['ref']}（搜 {m['key']}）："
                          f"期望 {m['expected']}，实得 {m['footprint']}")
                rs = artifacts.get("route_stats") or {}
                if rs:
                    label = {"lcsc": "按立创编号", "partNumber": "按料号",
                             "value+package": "按值+封装+耐压", "keyword": "按名称模糊"}
                    print("立创定位：" + "，".join(
                        f"{label.get(k, k)} {v} 项" for k, v in rs.items()))
                resolved = artifacts.get("lcsc_resolved") or []
                if resolved:
                    (out / "bom_lcsc.json").write_text(
                        json.dumps(resolved, ensure_ascii=False, indent=2), encoding="utf-8")
                    for r in resolved[:12]:
                        flag = "" if r.get("pkg_matched") is not False else "  ! 封装待确认"
                        print(f"  {r['ref']:<8} {str(r.get('lcsc') or '—'):<12} "
                              f"{str(r.get('device')):<34} {str(r.get('footprint') or ''):<16}"
                              f"{r.get('part_class') or ''}{flag}")
                for mm in (artifacts.get("lcsc_mismatch") or [])[:5]:
                    print(f"  ! 编号回查不一致：{mm}")
                for mm in (artifacts.get("lcsc_param_miss") or [])[:5]:
                    print(f"  ! 编号参数不合规已跳过：{mm}")
                for vv in (artifacts.get("voltage_unverified") or [])[:6]:
                    print(f"  ! 耐压未核实 {vv['ref']}（{vv.get('lcsc')} {vv.get('device')}）："
                          f"需 ≥{vv.get('need_v')}V，库里未标耐压")
                # 规则推断：模板里没有这颗主芯片时，讲清楚"凭什么这么接、哪些脚没接"
                irep = artifacts.get("infer_report") or []
                if irep:
                    print(f"规则推断：模板无此主芯片，按引脚功能签名 + 库拓扑字段推断，"
                          f"生成 {artifacts.get('inferred_rules') or 0} 条规则")
                    for row in irep[:4]:
                        if row.get("note"):
                            print(f"  · {row.get('evidence')}")
                        elif row.get("role"):
                            strength = "结构证据" if row.get("strong") else "弱证据，请核对"
                            print(f"  {row.get('ref')} → {row['role']}（依据：{row.get('evidence')}）"
                                  f" {strength}")
                        else:
                            print(f"  {row.get('ref')} → 认不出拓扑（{row.get('evidence')}）")
                    for o in (artifacts.get("infer_orphans") or [])[:6]:
                        print(f"  - 孤儿件 {o.get('ref')}：{o.get('reason')}，"
                              f"建议从 BOM 移除或改用途（否则 DRC 会报这些脚悬空）")
                    for g in (artifacts.get("infer_gaps") or [])[:8]:
                        print(f"  - {g}")
                if artifacts.get("infer_error"):
                    print(f"  ! 推断过程出错：{artifacts['infer_error']}")
                if artifacts.get("wire_count") is not None:
                    if artifacts.get("route_mode") == "own":
                        rp = artifacts.get("route_plan") or {}
                        print(f"自动接线：注入 {artifacts.get('net_rules_applied') or 0} 个引脚网络，"
                              f"自研布线器 {artifacts.get('routes_added') or 0}/"
                              f"{artifacts.get('routes_planned') or rp.get('routed') or 0} 条短线写入成功"
                              f"（{rp.get('points') or 0} 个顶点，全部吸附 {rp.get('grid') or 5} 网格）")
                        fadd = artifacts.get("flag_added") or []
                        if fadd or artifacts.get("flags_planned"):
                            gnd = sum(1 for f in fadd if f.get("kind") == "gnd")
                            pwr = len(fadd) - gnd
                            print(f"网络符号：{len(fadd)}/{artifacts.get('flags_planned') or 0} 个创建成功"
                                  f"（地 {gnd} 个 / 电源 {pwr} 个），"
                                  f"覆盖 {rp.get('flagNets') or 0} 个电源网络")
                        ladd = artifacts.get("label_added") or []
                        if ladd:
                            uniq = sorted({l.get("net") for l in ladd if l.get("net")})
                            print(f"网络标签：{len(ladd)} 个创建成功，命名 {len(uniq)} 个信号网络"
                                  f"（{', '.join(uniq[:8])}）")
                        for le in (artifacts.get("label_err") or [])[:4]:
                            print(f"  ! 标签创建失败 {le}")
                        if artifacts.get("route_label_only"):
                            print(f"  - {artifacts['route_label_only']} 处引脚周边无空位，"
                                  f"标签直接贴在引脚上（不画线）")
                        for fe in (artifacts.get("flag_err") or [])[:4]:
                            print(f"  ! 符号创建失败 {fe}")
                        if rp.get("flagWarns"):
                            print(f"  ! {rp['flagWarns']} 处符号位置需人工确认")
                        if rp.get("offGridPins"):
                            print(f"  ! {rp['offGridPins']} 个引脚不在网格上，未参与布线")
                        wog = artifacts.get("wires_off_grid")
                        if wog is not None:
                            anchors = artifacts.get("flag_anchors") or 0
                            print(f"  几何复核：读回 {artifacts.get('wire_ids') or 0} 条导线"
                                  + (f"（另有 {anchors} 条符号自带的零长锚点线，已排除）" if anchors else "")
                                  + f"，网格外顶点 {wog} 个"
                                  + ("（全部在网格上）" if wog == 0 else "（异常）"))
                        for sk in (rp.get("skipped") or [])[:6]:
                            print(f"  - 跳过 {sk}")
                        for ae in (artifacts.get("route_add_err") or [])[:4]:
                            print(f"  ! 写入失败 {ae}")
                        for gm in (artifacts.get("geo_missed") or [])[:4]:
                            print(f"  - 取几何失败 {gm}")
                    else:
                        print(f"自动接线：{artifacts.get('net_rules_applied') or 0} 个引脚注入网络，"
                              f"EDA 自动布线生成 {artifacts['wire_count']} 条导线")
                    want = artifacts.get("rule_nets") or []
                    # 电源网络现在用同名符号表示（可能一条导线都没有），也算覆盖；
                    # 只看导线会把 GND/VOUT 误报成"缺网络"。
                    got = set(artifacts.get("wire_nets") or []) | set(artifacts.get("flag_nets") or [])
                    missing = [n for n in want if n not in got]
                    n_wire = len(set(artifacts.get("wire_nets") or []))
                    n_flag = len(set(artifacts.get("flag_nets") or []) - set(artifacts.get("wire_nets") or []))
                    print(f"网络覆盖：{len(got)}/{len(want)} 个网络已连通"
                          f"（导线 {n_wire} 个 + 纯符号 {n_flag} 个）"
                          + (f"，缺 {', '.join(missing)}" if missing else "，全部连通"))
                    pc = artifacts.get("pin_check") or {}
                    if pc.get("total"):
                        miss = pc.get("mismatched") or []
                        ok_pins = pc.get("matched") or 0
                        if ok_pins == pc["total"]:
                            print(f"引脚复核：{ok_pins}/{pc['total']} 个引脚网络与设计一致")
                        else:
                            print(f"引脚复核：{ok_pins}/{pc['total']} 个引脚网络与设计一致，"
                                  f"{len(miss)} 处不符")
                            for m in miss[:6]:
                                print(f"  ! {m}")
                    rp2 = artifacts.get("repair") or {}
                    if rp2.get("deleted") or rp2.get("drawn"):
                        print(f"自愈：{rp2.get('before')} → {rp2.get('after')} 个引脚对上"
                              f"（{rp2.get('rounds')} 轮；删 {len(rp2.get('deleted') or [])} 处、"
                              f"重画 {len(rp2.get('drawn') or [])} 处）")
                        for n in (rp2.get("notes") or [])[:5]:
                            print(f"  - {n}")
                    if artifacts.get("fault_injected"):
                        print(f"  ! 已注入故障（自测）：{artifacts['fault_injected']}")
                    for miss in (artifacts.get("net_rules_missed") or [])[:6]:
                        print(f"  - 未接入 {miss}")
                    if artifacts.get("auto_route_error"):
                        print(f"  ! 自动布线报错：{artifacts['auto_route_error']}")
                if artifacts.get("eda_bom"):
                    b = artifacts["eda_bom"]
                    print(f"EDA 导出 BOM：{b.get('name')}，{b.get('size')} 字节（真实内容）")
                if artifacts.get("drc") is not None:
                    d = artifacts["drc"]
                    if isinstance(d, dict) and "tally" in d:
                        t = d["tally"]
                        verdict = "通过" if d.get("passed") else "有硬错误"
                        print(f"原理图 DRC：{verdict}（fatal {t.get('fatalError')} / "
                              f"error {t.get('error')} / warn {t.get('warn')} / 其他 {t.get('other')}）")
                        lv = d.get("levels") or {}
                        if lv:
                            print(f"  分诊：共 {d.get('total')} 条 → 阻塞 {lv.get('blocking', 0)} / "
                                  f"不影响 {lv.get('cosmetic', 0)} / 待确认 {lv.get('review', 0)}")
                        # 同类合并：新手不需要看 8 条一模一样的网格告警，只需要知道"有几条、要不要管"
                        groups: dict[tuple[str, str], int] = {}
                        for it in (d.get("items") or []):
                            key = (str(it.get("level")), str(it.get("rule")))
                            groups[key] = groups.get(key, 0) + 1
                        shown: set[tuple[str, str]] = set()
                        for it in (d.get("items") or []):
                            key = (str(it.get("level")), str(it.get("rule")))
                            if it.get("level") == "cosmetic":
                                if key in shown:
                                    continue
                                shown.add(key)
                                print(f"  [不影响] {it.get('rule')} ×{groups[key]}：{it.get('advice')}")
                            elif key not in shown:
                                shown.add(key)
                                obj = it.get("object") or ""
                                pin = f" 引脚 {it['pin']}" if it.get("pin") else ""
                                tag = "阻塞" if it.get("level") == "blocking" else "待确认"
                                print(f"  [{tag}] {it.get('rule')}{' ' + obj if obj else ''}{pin}：{it.get('advice')}")
                        if d.get("auto_fix") == "none":
                            print(f"  自动改图：未执行（{d.get('auto_fix_reason')}）")
                    else:
                        print(f"原理图 DRC 返回：{d}")
        if artifacts and artifacts.get("unwired_refs"):
            print(f"  ! 有 {len(artifacts['unwired_refs'])} 颗器件没有任何网络规则，"
                  f"会悬空在原理图上：{', '.join(artifacts['unwired_refs'])}")
        if backend_note:
            # 诊断类提示是多行的（换器件时给三条出路），逐行缩进才看得清
            first, *rest = str(backend_note).splitlines()
            print(f"后端提示：{first}")
            for line in rest:
                print(f"  {line}")

    return 0 if summary["errors"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
