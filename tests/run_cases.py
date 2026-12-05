"""可运行测试用例集：逐个跑通 3 个案例并比对预期结果。

用法（零第三方依赖）：
    python tests/run_cases.py            # 控制台表格
    python tests/run_cases.py --json     # 机器可读结果
退出码：0 = 全部通过，1 = 有失败。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wish2hw.backends import MockBackend          # noqa: E402
from wish2hw.design import bom_total_cost, build_bom, make_plan  # noqa: E402
from wish2hw.parser import parse_wish              # noqa: E402
from wish2hw.verify import run_checks              # noqa: E402

CASES_DIR = ROOT / "tests" / "cases"
OUT_DIR = ROOT / "out"


def _values(bom) -> set[str]:
    return {b["value"] for b in bom}


def check_case(case: dict) -> tuple[bool, list[str]]:
    """执行单个案例，返回 (是否通过, 失败原因列表)。"""
    exp = case["expect"]
    spec = parse_wish(case["wish"])
    bom = build_bom(spec)
    plan = make_plan(spec)
    report = run_checks(spec, bom)

    failures: list[str] = []

    def eq(field: str, actual, expected):
        if actual != expected:
            failures.append(f"{field}: 期望 {expected!r}，实际 {actual!r}")

    if "board_type" in exp:
        eq("board_type", spec.board_type, exp["board_type"])
    if "input_voltage_v" in exp:
        eq("input_voltage_v", spec.power.input_voltage_v, exp["input_voltage_v"])
    if "output_voltage_v" in exp:
        eq("output_voltage_v", spec.power.output_voltage_v, exp["output_voltage_v"])
    if "output_current_a" in exp:
        eq("output_current_a", spec.power.output_current_a, exp["output_current_a"])
    if "period_ms" in exp:
        eq("period_ms", spec.period_ms, exp["period_ms"])
    if "verdict" in exp:
        eq("verdict", report["summary"]["verdict"], exp["verdict"])
    if "min_bom_items" in exp and len(bom) < exp["min_bom_items"]:
        failures.append(f"bom 条目数 {len(bom)} < 期望最少 {exp['min_bom_items']}")
    for fn in exp.get("functions_contains", []):
        if fn not in spec.functions:
            failures.append(f"缺少功能 `{fn}`（实际 {spec.functions}）")
    for val in exp.get("bom_values_contains", []):
        if val not in _values(bom):
            failures.append(f"BOM 缺少器件 `{val}`")
    if exp.get("selected_non_ldo"):
        if any(b["value"].startswith("AMS1117") for b in bom):
            failures.append("压差过大却仍选了 LDO（AMS1117）")

    # 每个案例都产出完整工件，便于人工复核
    case_out = OUT_DIR / case["id"]
    case_out.mkdir(parents=True, exist_ok=True)
    (case_out / "spec.json").write_text(
        json.dumps(spec.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    (case_out / "checks.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    (case_out / "plan.json").write_text(
        json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
    MockBackend().generate(spec, bom, case_out)

    return (not failures), failures


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    cases = sorted(CASES_DIR.glob("*.json"))
    results = []
    for path in cases:
        case = json.loads(path.read_text(encoding="utf-8"))
        ok, failures = check_case(case)
        results.append({"id": case["id"], "name": case["name"], "passed": ok,
                        "failures": failures})

    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
    else:
        print(f"运行 {len(results)} 个案例\n" + "-" * 78)
        for r in results:
            flag = "PASS" if r["passed"] else "FAIL"
            print(f"[{flag}] {r['id']}  {r['name']}")
            for f in r["failures"]:
                print(f"       - {f}")
        print("-" * 78)
        passed = sum(1 for r in results if r["passed"])
        print(f"结果：{passed}/{len(results)} 通过")
        print(f"工件：{OUT_DIR.resolve()}")

    return 0 if all(r["passed"] for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
