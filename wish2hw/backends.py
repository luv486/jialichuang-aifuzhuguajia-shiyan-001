"""EDA 后端适配层。

- MockBackend：离线可跑，产出结构化的模拟制造文件，用于测试与演示链路。
- LcedaBackend：驱动嘉立创EDA专业版内置 CLI（4.1.70+），真实创建工程、原理图，
  并把工件落盘到指定目录。所有命令以本机 `--help` 实际输出为准，不靠文档臆测。

设计原则：
1. 不静默降级。客户端缺失/版本不足时明确报错，绝不假装成功。
2. 不虚构产物。写到磁盘的文件内容由本工具计算，EDA 侧只负责建工程与落盘，
   返回值里如实标注每个环节的真实结果（包括失败原因）。
"""
from __future__ import annotations

import csv
import glob as _glob
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from .spec import DesignSpec

MIN_CLI_VERSION = (4, 1, 70)
RECOMMENDED_VERSION = (4, 1, 118)

# 自研布线器源码：纯函数，同时被 node 单测（tests/test_router.mjs）和 EDA 模板内联复用。
# 保持单文件，避免两份实现漂移。
_ROUTER_JS = (Path(__file__).with_name("router.js")).read_text(encoding="utf-8")
_INFER_JS = (Path(__file__).with_name("rules_infer.js")).read_text(encoding="utf-8")

# ---------------------------------------------------------------------------
# 复核 + 自愈（生成链路与"修已有工程"链路共用同一份实现）
#   一旦写成两份就会漂移：生成时按 ref 找位号，修工程时按 designator 找元件，
#   两边判断"哪个引脚该接什么"的逻辑必须完全一致，否则同一条 bug 要修两遍。
#   调用方负责提供上下文（网表映射、引脚坐标、规则表），这里只管判断和动手。
# ---------------------------------------------------------------------------
_REPAIR_JS = r"""
var WISH2HW_REPAIR = (function () {
  var sleep = function (ms) { return new Promise(function (r) { setTimeout(r, ms); }); };

  function makeKit(ctx) {
    var eda = ctx.eda, base = ctx.base, CFG = ctx.cfg, out = ctx.out;
    var pinNetList = ctx.pinNetList || [];
    var PINS = ctx.PINS || [];
    var ruleNet = ctx.ruleNet || {};
    // desigOf 在生成链路里是 {ref: designator} 映射表，在"修已有工程"链路里是函数；
    // 两种都接受，别假设调用方可调用——这里踩过一次（is not a function 导致复核静默失败）。
    var desigOfFn = (typeof ctx.desigOf === 'function')
      ? ctx.desigOf
      : function (r) { return (ctx.desigOf || {})[r] || r; };
    function desigOf(r) { return desigOfFn(r) || r; }
    var G = (CFG && CFG.grid) || 5;
    var PW = (CFG && CFG.page && CFG.page.w) || 1169;
    var PH = (CFG && CFG.page && CFG.page.h) || 826;
    var kindOf = (ctx.router && ctx.router.flagKindOf) || function () { return null; };
    var rotOf = (ctx.router && ctx.router.rotOf) || function () { return 270; };
    function peelVal(r) { return (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r; }
    function errStr(e) { return String((e && e.message) || e).slice(0, 90); }
    var flags = ctx.flagAdded || (out.flagAdded = out.flagAdded || []);
    var labels = ctx.labelAdded || (out.labelAdded = out.labelAdded || []);

    function ruleNetOf(ref, pin) { return ruleNet[ref + '.' + pin] || null; }

    function pinAt(x, y) {
      for (var i = 0; i < PINS.length; i++) { if (PINS[i].x === x && PINS[i].y === y) return PINS[i]; }
      return null;
    }

    // 引脚复核：唯一能证明"真的接对了"的证据。数量对不等于接对。
    async function check() {
      await ctx.refreshDocs();
      await sleep(800);
      var nlRaw = peelVal(await eda.sch_Netlist.getNetlist('JLCEDA'));
      var nl = typeof nlRaw === 'string' ? JSON.parse(nlRaw) : nlRaw;
      var byDesig = {};
      var comps = (nl && nl.components) || {};
      for (var ck in comps) {
        var cc = comps[ck] || {};
        var dg = (cc.props && cc.props.Designator) || null;
        if (!dg) continue;
        var m = {};
        var pm = cc.pinInfoMap || {};
        for (var pn in pm) m[String(pn)] = String((pm[pn] || {}).net || '');
        byDesig[dg] = m;
      }
      var hit = 0, bad = [], items = [], actual = {};
      for (var i = 0; i < pinNetList.length; i++) {
        var ent = pinNetList[i];
        var dgk = desigOf(ent.ref) || ent.ref;
        var kk = ent.ref + '.' + ent.pinNumber;
        if (!byDesig[dgk]) { bad.push(kk + '（网表里没有这个器件）'); continue; }
        var got = byDesig[dgk][String(ent.pinNumber)];
        actual[kk] = got === undefined ? null : got;
        if (got === undefined) { bad.push(kk + '（网表里没有这个引脚）'); continue; }
        if (String(got) === String(ent.net)) { hit++; continue; }
        bad.push(kk + ' 期望 ' + ent.net + '，实得 ' + (got || '空'));
        items.push({ ref: ent.ref, pinNumber: String(ent.pinNumber),
                     expect: String(ent.net), actual: String(got || '') });
      }
      return { total: pinNetList.length, matched: hit, mismatched: bad, items: items, actual: actual };
    }

    // 读一遍现存接线对象。不依赖自己的记账——注入的、EDA 自己补的对象也要能认出来。
    async function readWorld() {
      var wires = [], flagsNow = [], labelsNow = [];
      try {
        var wl = await eda.sch_PrimitiveWire.getAll();
        var arr = Array.isArray(wl) ? wl : [];
        for (var i = 0; i < arr.length; i++) {
          var w = arr[i];
          var id = w.getState_PrimitiveId ? w.getState_PrimitiveId() : null;
          var net = w.getState_Net ? w.getState_Net() : null;
          var line = w.getState_Line ? w.getState_Line() : [];
          if (!Array.isArray(line)) line = [];
          var pts = [];
          for (var k = 0; k + 1 < line.length; k += 2) pts.push([line[k], line[k + 1]]);
          wires.push({ id: id, net: net || '', pts: pts });
        }
      } catch (e) {}
      try {
        var els = peelVal(await eda.sch_Document.getElementsInRegion(Object.assign({}, base, {
          region: { minX: 10, minY: 10, maxX: PW - 10, maxY: PH - 10 } })));
        var arr2 = Array.isArray(els) ? els : ((els && (els.elements || els.items)) || []);
        for (var j = 0; j < arr2.length; j++) {
          var e = arr2[j];
          var t = String(e.type || e.kind || '');
          var eid = e.primitiveId || e.id || null;
          if (/NetFlag/i.test(t)) flagsNow.push({ id: eid, net: e.net || '', x: e.x, y: e.y });
          else if (/NetLabel/i.test(t)) labelsNow.push({ id: eid, net: e.net || '', x: e.x, y: e.y });
        }
      } catch (e) {}
      return { wires: wires, flags: flagsNow, labels: labelsNow };
    }

    // 画一段「引脚 -> 空位」的短线并命名：电源网用同名符号，信号网用同名标签。
    async function coverPin(pin, net, note) {
      var kind = kindOf(net);
      var dirs = [[-1, 0], [1, 0], [0, -1], [0, 1]];
      for (var di = 0; di < dirs.length; di++) {
        var d = dirs[di];
        for (var step = 1; step <= 3; step++) {
          var x = pin.x + d[0] * G * step;
          var y = pin.y + d[1] * G * step;
          if (x < 20 || x > PW - 20 || y < 20 || y > PH - 20) continue;
          var busy = false;
          for (var i = 0; i < PINS.length; i++) { if (PINS[i].x === x && PINS[i].y === y) { busy = true; break; } }
          if (busy) continue;
          try { await eda.sch_PrimitiveWire.create([pin.x, pin.y, x, y], kind ? net : ''); }
          catch (e) { if (note) note.push(net + ' 画线失败：' + errStr(e)); continue; }
          if (kind) {
            try {
              var fl = await eda.sch_PrimitiveComponent.createNetFlag(
                kind === 'gnd' ? 'Ground' : 'Power', net, x, y, rotOf(d), false);
              flags.push({ net: net, kind: kind, x: x, y: y, rotation: rotOf(d),
                primitiveId: (fl && fl.getState_PrimitiveId) ? fl.getState_PrimitiveId() : null });
            } catch (e) { if (note) note.push(net + ' 符号重建失败'); }
          } else {
            try {
              var lr = peelVal(await eda.sch_SourcePrimitiveAttribute.addNetLabel(
                Object.assign({}, base, { net: net, x: x, y: y })));
              labels.push({ net: net, x: x, y: y, primitiveId: (lr && lr.primitiveId) || null });
            } catch (e) { if (note) note.push(net + ' 标签重建失败'); }
          }
          return { ok: true, x: x, y: y };
        }
      }
      if (note) note.push(net + ':' + pin.ref + '/' + pin.pinNumber + ' 四周无空位，无法重画');
      return { ok: false };
    }

    // 自愈：按**网络**重建，不按单脚修。
    // 实测（v4.1.126）：信号线是「空名导线 + 同名标签」，同名标签把几条线绑成同一个网络；
    // 在 U1.1(SW) 上放一个 VOUT 符号，4 个 SW 脚会全部变成 VOUT。所以局部修补无效。
    async function repair(pc, maxRounds) {
      var rep = { rounds: 0, before: pc.matched, after: pc.matched, deleted: [], drawn: [], notes: [] };
      var rounds = maxRounds || 2;
      var cur = pc;
      for (var round = 1; round <= rounds; round++) {
        rep.rounds = round;
        if (!cur.items.length) break;
        await ctx.refreshDocs();
        await sleep(500);
        var world = await readWorld();
        var netsFix = {};
        for (var i = 0; i < cur.items.length; i++) {
          netsFix[cur.items[i].expect] = 1;
          if (cur.items[i].actual) netsFix[cur.items[i].actual] = 1;
        }
        var fixed = 0;
        for (var net in netsFix) {
          var pins = [];
          for (var pi = 0; pi < PINS.length; pi++) {
            if (ruleNetOf(PINS[pi].ref, PINS[pi].pinNumber) === net) pins.push(PINS[pi]);
          }
          if (!pins.length) continue;
          var pinKeys = {};
          for (var q = 0; q < pins.length; q++) pinKeys[pins[q].x + ',' + pins[q].y] = 1;
          var touches = function (w) {
            for (var t = 0; t < (w.pts || []).length; t++) {
              if (pinKeys[w.pts[t][0] + ',' + w.pts[t][1]]) return true;
            }
            return false;
          };
          for (var fi = 0; fi < world.flags.length; fi++) {
            var f = world.flags[fi];
            if (String(f.net) !== net || !f.id) continue;
            try { await eda.sch_PrimitiveComponent.delete([f.id]); rep.deleted.push('符号 ' + net + '@' + f.x + ',' + f.y); }
            catch (e) { rep.notes.push('删符号失败 ' + net); }
          }
          for (var wi = 0; wi < world.wires.length; wi++) {
            var w = world.wires[wi];
            if (!(String(w.net) === net || touches(w))) continue;
            if (!w.id) continue;
            try { await eda.sch_PrimitiveWire.delete([w.id]); rep.deleted.push('导线 ' + (w.net || '无名')); }
            catch (e) { rep.notes.push('删线失败 ' + net); }
          }
          // 符号自带一个同名标签（实测 NetLabel 数量恰好是"手建标签 + 符号"之和）；
          // 那个标签跟着符号走，只能由删符号带走，单独删会让符号变成无名锚点。
          var flagXY = {};
          for (var fk2 = 0; fk2 < world.flags.length; fk2++) {
            flagXY[world.flags[fk2].x + ',' + world.flags[fk2].y] = 1;
          }
          for (var li = 0; li < world.labels.length; li++) {
            var l = world.labels[li];
            if (flagXY[l.x + ',' + l.y]) continue;
            var onPin = !!pinKeys[l.x + ',' + l.y];
            if (!(String(l.net) === net || onPin) || !l.id) continue;
            var done = false;
            try { await eda.sch_PrimitiveAttribute.delete([l.id]); done = true; } catch (e) {}
            if (!done) { try { await eda.sch_PrimitiveAttribute.delete(l.id); done = true; } catch (e) {} }
            if (done) rep.deleted.push('标签 ' + net + '@' + l.x + ',' + l.y);
            else rep.notes.push('标签删除接口不接受 primitiveId（' + net + '）');
          }
          for (var r = 0; r < pins.length; r++) {
            var got2 = await coverPin(pins[r], net, rep.notes);
            if (got2.ok) { rep.drawn.push(net + '@' + pins[r].ref + '.' + pins[r].pinNumber); fixed++; }
          }
        }
        if (!fixed) { rep.notes.push('第 ' + round + ' 轮没有可修复项，停止'); break; }
        await ctx.refreshDocs();
        await sleep(1200);
        var next = null;
        try { next = await check(); } catch (e) { rep.notes.push('复核失败'); break; }
        rep.after = next.matched;
        cur = next;
        if (!next.items.length) break;
        if (next.matched <= rep.before) { rep.notes.push('引脚复核没有改善，停止（不再盲目删改）'); break; }
        rep.before = next.matched;
      }
      var nFlags = flags.length, nLabels = labels.length;
      return { rep: rep, pc: cur, flags: nFlags, labels: nLabels };
    }

    return { check: check, repair: repair, coverPin: coverPin, readWorld: readWorld };
  }

  return { makeKit: makeKit };
})();
"""


# Electron 打包应用会对 NODE_OPTIONS 报一条无害告警，统一过滤，避免污染解析
_NOISE = re.compile(r"node_bindings\.cc")

CANDIDATE_EXES = [
    os.path.expandvars(r"%LCEDA_PRO_EXE%"),
    r"D:/jialichuang_lcedapro4.1.126/lceda-pro/lceda-pro.exe",
    r"C:/Program Files/LCEDA Pro/lceda-pro.exe",
    r"C:/Program Files/easyeda-pro/easyeda-pro.exe",
    os.path.expandvars(r"%LOCALAPPDATA%/Programs/lceda-pro/lceda-pro.exe"),
]

# 客户端允许用户装到任意盘，用通配兜底，避免硬编码单一版本号
SEARCH_GLOBS = [
    "D:/jialichuang_lcedapro*/lceda-pro/lceda-pro.exe",
    "D:/PCBruanjian/lceda-pro*/lceda-pro.exe",
    "D:/lceda*/lceda-pro.exe",
    "C:/Program Files/*/lceda-pro.exe",
    "C:/Program Files (x86)/*/lceda-pro.exe",
]


class BackendError(RuntimeError):
    """后端不可用或调用失败。"""


def _clean(text: str) -> str:
    return "\n".join(ln for ln in (text or "").splitlines() if not _NOISE.search(ln))


class MockBackend:
    """离线后端：不依赖 EDA 客户端，产出可校验的结构化文件。"""

    name = "mock"

    def available(self) -> tuple[bool, str]:
        return True, "mock 后端始终可用（离线模拟，不生成真实 Gerber）"

    def generate(self, spec: DesignSpec, bom: list[dict[str, Any]], out_dir: Path,
                 **_kw: Any) -> dict[str, Any]:
        out_dir.mkdir(parents=True, exist_ok=True)
        mfg = out_dir / "manufacturing"
        mfg.mkdir(exist_ok=True)

        netlist = ["# 模拟网表（mock 后端，仅用于链路验证）", f"# project: {spec.title}"]
        for item in bom:
            netlist.append(f"COMP {item['ref']} {item['value']} {item['package']}")
        netlist.append("NET VCC U1.8 C1.1")
        netlist.append("NET GND U1.1 C1.2")
        (mfg / "netlist.net").write_text("\n".join(netlist) + "\n", encoding="utf-8")

        layers = ["F_Cu", "B_Cu", "F_Mask", "B_Mask", "F_Silkscreen", "Edge_Cuts"]
        for layer in layers:
            (mfg / f"{layer}.gbr").write_text(f"# simulated {layer}\n", encoding="utf-8")

        (mfg / "drill.txt").write_text("# simulated drill\n", encoding="utf-8")
        (mfg / "pick_and_place.csv").write_text(
            "ref,value,package,x_mm,y_mm\n" + "\n".join(
                f"{b['ref']},{b['value']},{b['package']},0,0" for b in bom
            ) + "\n", encoding="utf-8")

        svg = self._board_svg(spec, len(bom))
        (out_dir / "board_preview.svg").write_text(svg, encoding="utf-8")

        return {
            "backend": "mock",
            "simulated": True,
            "netlist": str(mfg / "netlist.net"),
            "gerber_dir": str(mfg),
            "gerber_layers": layers,
            "board_preview": str(out_dir / "board_preview.svg"),
            "note": "mock 后端产物仅用于验证数据链路，不可直接投产。",
        }

    def revise_existing(self, project_uuid: str | None, bom: list[dict[str, Any]],
                        out_dir: Path, revision: dict[str, Any],
                        repair: bool = True) -> dict[str, Any]:
        """Mock 的增量改版：只产出变更报告，证明数据链路正确。"""
        out_dir = Path(out_dir).resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        sub = revision.get("subgraph") or {}
        report = {
            "backend": "mock",
            "simulated": True,
            "kind": "revision",
            "verdict": revision.get("verdict"),
            "project_uuid": project_uuid,
            "changed_refs": sub.get("changed_refs") or [],
            "reused_refs": sub.get("preserved_refs") or [],
            "affected_refs": sub.get("affected_refs") or [],
            "affected_nets": sub.get("affected_nets") or [],
            "reuse_ratio": sub.get("reuse_ratio"),
            "note": "mock 后端只验证增量规划与产物，未在真实工程上改图。",
        }
        (out_dir / "revision_report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        return report

    @staticmethod
    def _board_svg(spec: DesignSpec, parts: int) -> str:
        w, h = 90, 60
        return (
            f'<svg xmlns="http://www.w3.org/2000/svg" width="360" height="240" '
            f'viewBox="0 0 {w} {h}">'
            f'<rect x="2" y="2" width="{w-4}" height="{h-4}" rx="3" '
            f'fill="#0b6b3a" stroke="#f5c542" stroke-width="0.8"/>'
            f'<text x="{w/2}" y="8" font-size="3" fill="#fff" text-anchor="middle">'
            f'{spec.board_type}</text>'
            f'<text x="{w/2}" y="{h-6}" font-size="2.4" fill="#d9f2e3" text-anchor="middle">'
            f'{parts} parts · simulated layout</text>'
            '</svg>'
        )


# --------------------------------------------------------------------------
# LcedaBackend：真实驱动 EDA 客户端
# --------------------------------------------------------------------------

# invoke 的源码在编辑器命令空间里执行；返回值原样回报。
# 每一步都单独 try，任何一个环节失败都保留已完成步骤，便于定位。
# ---------------------------------------------------------------------------
# "修已有工程"链路：不生成新板，只打开一个已存在的工程，按同一套规则复核并把错接救回来。
# 与生成链路的区别只有"对象从哪来"：这边从工程里读元件几何与网表，那边从放置返回值拿。
# 复核与自愈本身走 _REPAIR_JS，同一份实现。
# ---------------------------------------------------------------------------
_REPAIR_ONLY_JS = r"""const CFG = %CONFIG%;

const out = { steps: [], stage: 'openProject' };
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;
const errStr = (e) => String((e && e.message) || e).slice(0, 200);

// 需要 router 的 flagKindOf / rotOf 来决定"用符号还是用标签"命名
%ROUTER%

%REPAIR%

const pid = CFG.projectId;
const PW = (CFG.page && CFG.page.w) || 1169;
const PH = (CFG.page && CFG.page.h) || 826;

// 打开工程：刚起来的会话里第一次 openProject 常返回 false，必须重试
let opened = false;
for (let a = 0; a < 5 && !opened; a++) {
  try { await eda.dmt_Project.openProject(pid); } catch (e) { out.openErr = errStr(e); }
  for (let i = 0; i < 10; i++) {
    try { if (await eda.dmt_Project.waitForReady()) { opened = true; break; } } catch (e) {}
    await sleep(800);
  }
  if (!opened) await sleep(1500);
}
out.ready = opened;
if (!opened) { out.error = '工程打不开（openProject/waitForReady 都没成功）'; return out; }

let schList = [];
for (let i = 0; i < 20; i++) {
  try {
    const si = await eda.dmt_Schematic.getAllSchematicsInfo();
    if (si && si.length && si[0].page && si[0].page[0]) { schList = si; break; }
  } catch (e) { out.schErr = errStr(e); }
  await sleep(800);
}
if (!schList.length) { out.error = '工程里没有原理图图页'; return out; }
const sch0 = schList[0], page0 = sch0.page[0];
out.schematicName = sch0.name;
out.pageName = page0.name;
try {
  const tree = await eda.dmt_EditorControl.getSplitScreenTree();
  await eda.dmt_EditorControl.openDocument(page0.uuid, tree && tree.id);
  await eda.dmt_EditorControl.waitForDocumentReady(page0.uuid, 25000);
} catch (e) { out.docErr = errStr(e); }
await sleep(1200);
const base = { projectId: pid, schematicName: sch0.name, pageName: page0.name };

// ---- 1) 读网表：位号 -> {引脚号: {名, 网}} ----
out.stage = 'readNetlist';
let byDesig = {};
try {
  const nlRaw = peelVal(await eda.sch_Netlist.getNetlist('JLCEDA'));
  const nl = typeof nlRaw === 'string' ? JSON.parse(nlRaw) : nlRaw;
  const comps = (nl && nl.components) || {};
  for (const k in comps) {
    const c = comps[k] || {};
    const dg = (c.props && c.props.Designator) || null;
    if (!dg) continue;
    const m = {};
    const pm = c.pinInfoMap || {};
    for (const pn in pm) m[String(pn)] = { name: (pm[pn] || {}).name || '', net: (pm[pn] || {}).net || '' };
    byDesig[dg] = m;
  }
  out.designators = Object.keys(byDesig).sort();
} catch (e) { out.error = '读网表失败：' + errStr(e); return out; }

// ---- 2) 规则 -> 引脚号（位号已固定成设计位号，所以 ref 直接就是 designator）----
out.stage = 'mapRules';
const NORM = (s) => String(s || '').toUpperCase().replace(/[^A-Z0-9]/g, '');
const ruleNet = {};
const pinNetList = [];
const missed = [];
for (const r of (CFG.netRules || [])) {
  const dg = r.ref;
  const info = byDesig[dg];
  if (!info) { missed.push(dg + '（工程里没有这个位号）'); continue; }
  const want = String(r.pinName || '');
  let key = null;
  if (want.charAt(0) === '#') {
    const num = want.slice(1);
    if (info[num]) key = num;
  } else {
    const cands = want.split('|').map((x) => String(x).toUpperCase()).filter(Boolean);
    for (const c of cands) {
      for (const pn in info) {
        if (String(info[pn].name || '').toUpperCase() === c) { key = pn; break; }
      }
      if (key) break;
    }
    if (!key) {
      for (const c of cands) {
        const nc = NORM(c);
        for (const pn in info) {
          const nm = NORM(info[pn].name);
          if (nc && nm && (nm.indexOf(nc) === 0 || nc.indexOf(nm) === 0)) { key = pn; break; }
        }
        if (key) break;
      }
    }
  }
  if (!key) { missed.push(dg + ':' + want + '（引脚名对不上）'); continue; }
  ruleNet[dg + '.' + key] = r.net;
  pinNetList.push({ ref: dg, pinNumber: String(key), net: r.net });
}
out.netRulesApplied = pinNetList.length;
out.netRulesMissed = missed;

// ---- 3) 读元件几何：每个引脚的绝对坐标 ----
out.stage = 'readGeometry';
const PINS = [];
const compMissing = [];
try {
  const els = peelVal(await eda.sch_Document.getElementsInRegion(Object.assign({}, base, {
    region: { minX: 10, minY: 10, maxX: PW - 10, maxY: PH - 10 },
  })));
  const arr = Array.isArray(els) ? els : ((els && (els.elements || els.items)) || []);
  for (const e of arr) {
    if (!/Component/i.test(String(e.type || e.kind || ''))) continue;
    const id = e.primitiveId || e.id;
    if (!id) continue;
    try {
      const det = peelVal(await eda.sch_SourcePrimitiveComponent.get(
        Object.assign({}, base, { primitiveId: id })));
      if (!det || !Array.isArray(det.pins)) { compMissing.push((e.designator || id) + '（无引脚数据）'); continue; }
      const dg = det.designator || e.designator || null;
      for (const p of det.pins) {
        const k = String(p.pinNumber);
        PINS.push({ ref: dg, pinNumber: k, x: p.x, y: p.y, net: ruleNet[dg + '.' + k] || null });
      }
    } catch (err) { compMissing.push((e.designator || id) + '（' + errStr(err).slice(0, 40) + '）'); }
  }
} catch (e) { out.error = '读元件几何失败：' + errStr(e); return out; }
out.pinCount = PINS.length;
out.compsMissing = compMissing;

// ---- 4) 复核 + 自愈（同一份实现）----
out.stage = 'pinCheck';
const kitRefresh = async () => {
  try { await eda.sch_Document.save(); } catch (e) {}
  try { await eda.sch_Document.waitForAllDocsConsistent(); } catch (e) {}
  await sleep(400);
};
const kit2 = WISH2HW_REPAIR.makeKit({
  eda: eda, base: base, cfg: CFG, out: out,
  pinNetList: pinNetList, ruleNet: ruleNet, PINS: PINS,
  desigOf: function (r) { return r; },
  flagAdded: out.flagAdded, labelAdded: out.labelAdded,
  router: WISH2HW_ROUTER, refreshDocs: kitRefresh,
});
let pc = null;
try { pc = await kit2.check(); }
catch (e) { out.error = '引脚复核失败：' + errStr(e); pc = null; }
if (pc) {
  out.pinCheck = { total: pc.total, matched: pc.matched, mismatched: pc.mismatched.slice(0, 30) };
  out.pinNets = pc.actual;
  out.steps.push('pinCheck');
  if (pc.items.length && CFG.repair !== false) {
    out.stage = 'repair';
    try {
      const rr = await kit2.repair(pc, 2);
      out.repair = rr.rep;
      out.pinCheck = { total: rr.pc.total, matched: rr.pc.matched,
                       mismatched: rr.pc.mismatched.slice(0, 30) };
      out.pinNets = rr.pc.actual;
      if (rr.rep.deleted.length || rr.rep.drawn.length) out.steps.push('repair');
    } catch (e) { out.repairErr = errStr(e); }
  }
}

// ---- 5) 落盘 ----
out.stage = 'persist';
try {
  await kitRefresh();
  const pr = peelVal(await eda.sch_SourceDocument.waitForPersistReady(
    { projectId: pid, timeoutMs: 60000 }));
  out.persist = pr && pr.notApplicable ? 'notApplicable' : ((pr && pr.waitedMs) || 0);
  out.steps.push('persist');
} catch (e) { out.persistErr = errStr(e); }

out.stage = 'done';
return out;
"""

# ---------------------------------------------------------------------------
# 增量改版（G14）：在已有工程上只替换变化元件、只重建受影响网络。
# 复用「修已有工程」模板的全部复核/自愈实现，只在读网表之前插入一个替换阶段，
# 并把自愈限制在 affectedNets 之内——否则改一个 FB 电阻会把整板都重画一遍。
# ---------------------------------------------------------------------------
_REVISE_STEP0_JS = r"""
// ---- 0) 增量改版：只替换变化元件，未变的元件/导线/符号一律不碰 ----
out.stage = 'replaceComponents';
const kitRefreshGlobal = async () => {
  try { await eda.sch_Document.save(); } catch (e) {}
  try { await eda.sch_Document.waitForAllDocsConsistent(); } catch (e) {}
  await sleep(600);
};
const rev = CFG.revision || {};
const changedRefs = (rev.changedRefs || []).filter((r) => (rev.removedRefs || []).indexOf(r) < 0);
const removedRefs = rev.removedRefs || [];
const affectedNets = {};
for (const n of (rev.affectedNets || [])) affectedNets[n] = 1;
out.replaced = [];
out.replaceErrors = [];
out.replaceMissed = [];
let libUuid = null;
try { libUuid = await eda.lib_LibrariesList.getSystemLibraryUuid(); }
catch (e) { out.libErr = errStr(e); }

// 读已有元件：designator -> primitiveId + 原坐标。位号在生成时已固定（G23），可直接对。
const oldComp = {};
try {
  const elsRaw = peelVal(await eda.sch_Document.getElementsInRegion(Object.assign({}, base, {
    region: { minX: 10, minY: 10, maxX: PW - 10, maxY: PH - 10 },
  })));
  const els = Array.isArray(elsRaw) ? elsRaw : ((elsRaw && (elsRaw.elements || elsRaw.items)) || []);
  for (const e of els) {
    if (!/Component/i.test(String(e.type || e.kind || ''))) continue;
    const id = e.primitiveId || e.id;
    if (!id) continue;
    try {
      const det = peelVal(await eda.sch_SourcePrimitiveComponent.get(
        Object.assign({}, base, { primitiveId: id })));
      const dg = (det && det.designator) || e.designator || null;
      if (!dg) continue;
      oldComp[dg] = { id: id,
        x: (det && det.x !== undefined) ? det.x : e.x,
        y: (det && det.y !== undefined) ? det.y : e.y };
    } catch (e2) { out.replaceErrors.push('读元件 ' + (e.designator || id) + ' 失败：' + errStr(e2)); }
  }
} catch (e) { out.replaceErrors.push('读元件列表失败：' + errStr(e)); }

// 器件定位的精简版：编号 > 料号 > 值+封装。增量只动一两个件，不必复制主模板全套模糊兜底。
const findDev = async (d) => {
  if (d.lcsc) {
    try {
      const rr = peelVal(await eda.lib_Device.getByLcscIds([d.lcsc], libUuid, true));
      const a = Array.isArray(rr) ? rr : ((rr && (rr.list || rr.devices)) || []);
      if (a.length) return a[0];
    } catch (e) {}
  }
  if (d.pin) {
    try {
      const rr = peelVal(await eda.lib_Device.search(d.pin, libUuid, undefined, undefined, 10, 1));
      const a = Array.isArray(rr) ? rr : ((rr && (rr.list || rr.devices)) || []);
      const hit = a.find((x) => String(x.name || '').toUpperCase() === String(d.pin).toUpperCase());
      if (hit) return hit;
    } catch (e) {}
  }
  if (d.value) {
    try {
      const rr = peelVal(await eda.lib_Device.search(String(d.value), libUuid, undefined, undefined, 30, 1));
      const a = Array.isArray(rr) ? rr : ((rr && (rr.list || rr.devices)) || []);
      const norm = (s) => String(s || '').toUpperCase().replace(/\s/g, '');
      const hit = a.find((x) => norm((x.otherProperty || {})['Value']) === norm(d.value));
      if (hit) return hit;
    } catch (e) {}
  }
  return null;
};

// 先删旧件（含被移除的位号），再在原坐标放回新件——布局保持不变。
for (const ref of changedRefs.concat(removedRefs)) {
  const c = oldComp[ref];
  if (!c) { out.replaceMissed.push(ref); continue; }
  try {
    await eda.sch_PrimitiveComponent.delete([c.id]);
    out.replaced.push({ ref: ref, action: 'deleted' });
  } catch (e) { out.replaceErrors.push('删除 ' + ref + ' 失败：' + errStr(e)); }
}
const newByRef = {};
for (const d of (CFG.devices || [])) newByRef[d.ref] = d;
for (const ref of changedRefs) {
  const d = newByRef[ref], c = oldComp[ref];
  if (!d || !c) continue;
  const dev = await findDev(d);
  if (!dev) { out.replaceErrors.push('库里找不到新器件：' + ref + '/' + (d.value || d.lcsc)); continue; }
  try {
    const r = await eda.sch_SourcePrimitiveComponent.add(Object.assign({}, base, {
      libraryUuid: dev.libraryUuid || libUuid, name: dev.name,
      x: c.x, y: c.y, designator: ref,
    }));
    const v = (r && r.value) || {};
    out.replaced.push({ ref: ref, action: 'placed', ok: !!v.primitiveId,
      device: dev.name, lcsc: d.lcsc, x: c.x, y: c.y });
  } catch (e) { out.replaceErrors.push('放置 ' + ref + ' 失败：' + errStr(e)); }
}
if (out.replaced.length) out.steps.push('replaceComponents');
await kitRefreshGlobal();

"""

_REVISE_ONLY_JS = (_REPAIR_ONLY_JS
    .replace("// ---- 1) 读网表：位号 -> {引脚号: {名, 网}} ----",
             _REVISE_STEP0_JS + "\n// ---- 1) 读网表：位号 -> {引脚号: {名, 网}} ----")
    # kitRefresh 在步骤 4 才定义，替换阶段先用同名全局函数（下面补定义）
    .replace("out.stage = 'readNetlist';", "out.stage = 'readNetlist';")
    .replace("  if (pc.items.length && CFG.repair !== false) {",
             "  const localItems = pc.items.filter((it) => "
             "affectedNets[it.expect] || (it.actual && affectedNets[it.actual]));\n"
             "  out.localPinCount = localItems.length;\n"
             "  if (localItems.length && CFG.repair !== false) {")
    .replace("      const rr = await kit2.repair(pc, 2);",
             "      const rr = await kit2.repair(Object.assign({}, pc, { items: localItems }), 2);"))

_JS_TEMPLATE = r"""const CFG = %CONFIG%;

const out = { steps: [], stage: 'init' };
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
// 接口返回值可能是 {ok, value} 信封，也可能直接是值；统一在这里剥一层
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;

// === 自研布线器（源码见 wish2hw/router.js，与 node 单测共用同一份实现）===
%ROUTER%

// === 规则推断层（模板认不出的主芯片，按引脚签名 + 库拓扑字段推断）===
%INFER%

// === 复核 + 自愈（与"修已有工程"链路共用同一份实现）===
%REPAIR%

// 刚打开的无界面会话里，用户上下文可能尚未就绪（createProject 会读 username）。
// 先轮询读接口做预热，最多等 ~24s；预热失败不直接判死，交给 createProject 的重试兜底。
out.stage = 'warmup';
let warmed = false;
for (let i = 0; i < 30; i++) {
  try {
    await eda.dmt_Project.getAllProjectsUuid();
    await eda.dmt_Project.getCurrentProjectInfo().catch(() => null);
    warmed = true; out.warmupAttempts = i + 1; break;
  } catch (e) {
    out.warmupLastErr = String((e && e.message) || e).slice(0, 150);
    await sleep(800);
  }
}
out.warmed = warmed;

// 创建工程：上下文未就绪时的报错是瞬态的，重试而非直接失败。
out.stage = 'createProject';
let uuid = null; let createErr = null;
for (let i = 0; i < 20; i++) {
  try {
    uuid = await eda.dmt_Project.createProject(CFG.name, undefined, undefined, undefined, CFG.desc);
    if (uuid) { out.createAttempts = i + 1; break; }
  } catch (e) {
    createErr = String((e && e.message) || e).slice(0, 200);
    await sleep(1000);
  }
}
out.projectUuid = (uuid === undefined || uuid === null) ? null : String(uuid);
if (!out.projectUuid) { out.error = 'createProject 重试后仍失败：' + (createErr || '返回 undefined'); return out; }
out.steps.push('createProject');

// 实测约束：saveFileToFileSystem 的允许范围随"是否已打开工程"变化。
// 未打开工程时可写任意用户目录（D 盘可用，C 盘文档目录被拒）；
// 一旦 openProject，写入范围收窄到工程工作区，外部目录返回 false。
// 因此工件落盘必须排在建工程之前。
out.stage = 'writeArtifacts';
const written = [];
try { await eda.sys_FileSystem.createDirectoryInFileSystem(CFG.outDir); }
catch (e) { out.mkdirErr = String((e && e.message) || e).slice(0, 200); }
for (const f of CFG.files) {
  try {
    const blob = new Blob([f.text], { type: 'text/plain;charset=utf-8' });
    const ok = await eda.sys_FileSystem.saveFileToFileSystem(CFG.outDir + '/', blob, f.name);
    written.push({ name: f.name, bytes: f.text.length, ok: ok === true });
  } catch (e) {
    written.push({ name: f.name, ok: false, err: String((e && e.message) || e).slice(0, 200) });
  }
}
out.written = written;
if (written.some((w) => w.ok)) out.steps.push('writeArtifacts');

try {
  out.stage = 'openProject';
  out.opened = await eda.dmt_Project.openProject(out.projectUuid);
  out.ready = await eda.dmt_Project.waitForReady();
  out.steps.push('openProject');

  out.stage = 'findSchematic';
  // 工程创建后原理图是异步出现的：立即查通常返回空数组，必须轮询。
  let schList = [];
  for (let i = 0; i < 18; i++) {
    try {
      const si = await eda.dmt_Schematic.getAllSchematicsInfo();
      if (si && si.length) { schList = si; out.schPollCount = i + 1; break; }
    } catch (e) { out.schPollErr = String((e && e.message) || e).slice(0, 150); }
    await sleep(700);
  }
  if (!schList.length) { out.error = '工程内没有可用原理图'; out.stage = 'findSchematic'; return out; }
  const sch0 = schList[0];
  const page0 = (sch0.page && sch0.page[0]) || null;
  out.schematicUuid = sch0.uuid || null;
  out.schematicName = sch0.name || null;
  out.pageName = page0 ? page0.name : null;
  out.pageUuid = page0 ? page0.uuid : null;
  out.steps.push('findSchematic');

  // 实测：放置类 API 要求目标图页已激活。openDocument 必须传「图页 UUID」而不是原理图 UUID；
  // splitScreenId 取自 getSplitScreenTree().id（headless 下为 editor-window-main）。
  out.stage = 'openPage';
  try {
    const tree = await eda.dmt_EditorControl.getSplitScreenTree();
    out.splitScreenId = (tree && tree.id) || null;
    if (out.pageUuid && out.splitScreenId) {
      out.openRet = await eda.dmt_EditorControl.openDocument(out.pageUuid, out.splitScreenId);
      out.docReady = await eda.dmt_EditorControl.waitForDocumentReady(out.pageUuid, 25000);
      out.steps.push('openPage');
    }
  } catch (e) { out.openPageErr = String((e && e.message) || e).slice(0, 200); }

  // --- 器件定位：立创编号 > 料号 > 值+封装+耐压 > 名称模糊 -------------------
  // 实测（v4.1.126）库里 search 的排序对选型极不友好：搜 "5.1k" 前 50 条全是通孔大功率电阻，
  // 搜 "10k" 会命中 BGA 芯片，搜 "LED" 会命中数码管。只靠名字+封装二次筛选只能"尽量对"。
  // 立创 C 编号是唯一标识，按编号取件才是确定性的；getByLcscIds 官方明确说明不依赖库索引
  // 就绪状态，正好绕开冷启动。无编号时退到 JLC 料号（0402WGF6202TCE 这类精确词可唯一命中），
  // 再退「值+封装+耐压」三重约束，最后才用名称模糊并如实标注 pkg_matched=false。
  const normCode = (s) => String(s || '').toUpperCase().replace(/[^A-Z0-9]/g, '');
  const normVal = (s) => String(s || '').toUpperCase().replace(/Ω|OHM/g, '').replace(/\s/g, '');
  const parseVolt = (s) => {
    const m = String(s || '').match(/([0-9]+(?:\.[0-9]+)?)\s*V/i);
    return m ? parseFloat(m[1]) : null;
  };
  // 很多贴片电容把耐压编进料号（C1206X5R107K6R3NT 的 6R3 就是 6.3V）。
  // 属性里没标耐压时用它兜底，否则 6.3V 的件会被当成"耐压未知"放过，放到 12V 轨上是真会炸。
  const voltFromName = (s) => {
    const t = String(s || '').toUpperCase();
    let m = t.match(/(^|[^0-9])([0-9]{1,2})R([0-9])(?![0-9])/);
    if (m) {
      const v = parseFloat(m[2] + '.' + m[3]);
      if (v >= 1 && v <= 100) return v;
    }
    m = t.match(/(^|[^0-9])([0-9]{1,3}(?:\.[0-9]+)?)V(?![A-Z0-9])/);
    if (m) {
      const v = parseFloat(m[2]);
      if (v >= 1 && v <= 100) return v;
    }
    return null;
  };
  const devProps = (x) => {
    const op = (x && x.otherProperty) || {};
    const declared = parseVolt(op['Voltage Rating']);
    return {
      lcsc: x.supplierId || op['Supplier Part'] || null,
      val: op['Value'] || null,
      fp: op['Supplier Footprint'] || x.footprintName || '',
      volt: declared !== null ? declared : voltFromName(x.name),
      volt_declared: declared !== null,
      cls: op['JLCPCB Part Class'] || null,
      // 符号 UUID：布局要按 lib_Symbol.getGeometry(symbol).fullBBox 的真实占位装箱
      symbol: op['Symbol'] || x.symbolUuid || null,
    };
  };
  // THT / SMD / MODULE 是通用描述，不做封装过滤
  const PKG_ALIAS = { 'CD54': ['5X5'], 'CD75': ['7X7'], 'CD43': ['4X4'] };
  const expectPkg = (p) => {
    const raw = String(p || '').toUpperCase();
    if (['', 'THT', 'SMD', 'MODULE'].indexOf(raw) >= 0) return [];
    // CD54 是功率电感的口头叫法，库里写作 "SMD,5x5mm"，归一到同一组可接受写法
    return [normCode(raw)].concat(PKG_ALIAS[raw] || []).map(normCode);
  };
  const fpOk = (props, wants) => {
    if (!wants || !wants.length) return true;
    const fp = normCode(props.fp);
    return wants.some((w) => w && fp.indexOf(w) >= 0);
  };
  // strict=true 时不允许"库里没写值"蒙混过关：值+封装检索阶段必须能读出 Value 才算数，
  // 否则会抓到名字就叫 "0402" 的伪编号件（实测：C99 开头的社区编号封装写成 R0402）
  const valOk = (props, want, strict) => {
    if (!want) return true;
    if (props.val === null || props.val === undefined) return !strict;
    return normVal(props.val) === normVal(want);
  };
  // 耐压是硬约束：库里没标耐压时放行并如实记录，标了就必须够
  const voltOk = (props, minV) => !minV || props.volt === null || props.volt + 0.001 >= Number(minV);

  const searchRetry = async (kw, size, pages) => {
    for (let k = 0; k < 20; k++) {
      try {
        const all = [];
        for (let pg = 1; pg <= (pages || 1); pg++) {
          const r = peelVal(await eda.lib_Device.search(kw, libUuid, undefined, undefined, size || 20, pg));
          const arr = Array.isArray(r) ? r : (r && r.list) || [];
          if (!arr.length) break;
          all.push(...arr);
        }
        if (all.length) return all;
      } catch (e) { out.lastSearchErr = String((e && e.message) || e).slice(0, 120); }
      await sleep(600);
    }
    return [];
  };

  // 名称模糊时的候选优选（仅作最后兜底）
  const pickBest = (arr, key, pkg) => {
    const k = String(key).toUpperCase();
    const want = expectPkg(pkg);
    const nameOf = (x) => String(x.name || '').toUpperCase();
    const fpHas = (x) => fpOk(devProps(x), want);
    if (want) {
      for (const x of arr) { if (nameOf(x) === k && fpHas(x)) return { dev: x, pkgOk: true }; }
      for (const x of arr) { if (nameOf(x).indexOf(k) === 0 && fpHas(x)) return { dev: x, pkgOk: true }; }
      for (const x of arr) { if (fpHas(x)) return { dev: x, pkgOk: true }; }
    }
    for (const x of arr) { if (nameOf(x) === k) return { dev: x, pkgOk: !want }; }
    for (const x of arr) { if (nameOf(x).indexOf(k) === 0) return { dev: x, pkgOk: !want }; }
    return { dev: arr[0], pkgOk: !want };
  };

  out.stage = 'placeComponents';
  let libUuid = null;
  try { libUuid = await eda.lib_LibrariesList.getSystemLibraryUuid(); }
  catch (e) { out.libErr = String((e && e.message) || e).slice(0, 150); }

  const resolveDevice = async (d) => {
    const wantPkg = expectPkg(d.pkg);
    // 1) 立创编号
    if (d.lcsc) {
      try {
        const r = peelVal(await eda.lib_Device.getByLcscIds([d.lcsc], libUuid, true));
        const arr = Array.isArray(r) ? r : (r && (r.list || r.devices)) || [];
        if (arr.length) {
          const props = devProps(arr[0]);
          if (props.lcsc && props.lcsc !== d.lcsc) {
            out.lcscMismatch = (out.lcscMismatch || []).concat([d.ref + ':' + d.lcsc + '->' + props.lcsc]);
          }
          // 编号命中的器件仍要过一遍值/耐压校验，编号对但参数不合规要拦下来
          if (valOk(props, d.value) && voltOk(props, d.minV)) {
            return { dev: arr[0], route: 'lcsc', props };
          }
          out.lcscParamMiss = (out.lcscParamMiss || []).concat([
            d.ref + ':' + d.lcsc + '(val=' + props.val + ',volt=' + props.volt + ')']);
        }
      } catch (e) {
        out.lcscErr = (out.lcscErr || '') + d.lcsc + ':' + String((e && e.message) || e).slice(0, 80) + ' ';
      }
    }
    // 2) JLC 料号（阻值 -> 料号 可确定性推导，覆盖任意动态阻值）
    if (d.pin) {
      const arr = await searchRetry(d.pin, 10, 1);
      const hit = arr.find((x) => String(x.name || '').toUpperCase() === String(d.pin).toUpperCase());
      if (hit) {
        const props = devProps(hit);
        if (fpOk(props, wantPkg) && valOk(props, d.value)) {
          return { dev: hit, route: 'partNumber', props };
        }
      }
    }
    // 3) 值 + 封装 + 耐压 三重约束（电容没有规律料号，走这条）
    if (d.value) {
      const arr = await searchRetry(String(d.value) + (d.pkg ? ' ' + d.pkg : ''), 50, 2);
      const good = arr.filter((x) => {
        const p = devProps(x);
        return fpOk(p, wantPkg) && valOk(p, d.value, true) && voltOk(p, d.minV);
      });
      if (good.length) {
        // 结果排序必须可复现：基础库件优先（贴片免费、成本低），同档按编号升序定序。
        // 否则同样的需求两次运行可能选到不同 C 编号，BOM 不可复现。
        const lcscNum = (x) => {
          const p = devProps(x);
          const m = String(p.lcsc || '').match(/C(\d+)/);
          return m ? parseInt(m[1], 10) : 1e15;
        };
        good.sort((a, b) => {
          const ba = devProps(a).cls === 'Basic Part' ? 0 : 1;
          const bb = devProps(b).cls === 'Basic Part' ? 0 : 1;
          return ba !== bb ? ba - bb : lcscNum(a) - lcscNum(b);
        });
        return { dev: good[0], route: 'value+package', props: devProps(good[0]) };
      }
    }
    // 4) 名称模糊兜底
    for (const kw of [d.key, d.part].filter(Boolean)) {
      const arr = await searchRetry(kw, 20, 3);
      if (arr.length) {
        const pk = pickBest(arr, kw, d.pkg);
        if (pk.dev) return { dev: pk.dev, route: 'keyword', props: devProps(pk.dev), pkgOk: pk.pkgOk };
      }
    }
    return { dev: null, route: null, props: null };
  };

  const base = { projectId: out.projectUuid, schematicName: out.schematicName, pageName: out.pageName };
  const placed = [];

  // === 阶段 1：解析器件 + 取符号几何 ===
  // 为什么要先取几何：固定 4 列布局（270 宽 × 160 高）对宽体符号是失效的。
  // 实测 STM32F103C8T6 的符号包围盒是 170×250，比行高还高 90 单位，放在 y=110 时
  // 上沿直接跑到 y=-15，DRC 判 OBJECTOUTSIDESHEET；OLED 模块、Type-C 16P 同理。
  // 只有拿到 lib_Symbol.getGeometry 的 fullBBox 才能按真实占位装箱。
  out.stage = 'resolveSymbols';
  const pending = [];
  for (const d of (CFG.devices || [])) {
    if (!out.docReady) { placed.push({ ref: d.ref, key: d.key, ok: false, err: '图页未就绪，跳过放置' }); continue; }
    const res = await resolveDevice(d);
    if (!res.dev) {
      placed.push({ ref: d.ref, key: d.key, ok: false,
        err: '库里没有匹配器件（编号/料号/值+封装均未命中）' });
      continue;
    }
    const symUuid = (res.props && res.props.symbol) || null;
    let geo = null;
    if (symUuid) {
      try {
        geo = peelVal(await eda.lib_Symbol.getGeometry(symUuid, res.dev.libraryUuid || libUuid));
      } catch (e) { out.symbolGeoErr = (out.symbolGeoErr || '') + d.ref + ' ' + String((e && e.message) || e).slice(0, 60) + '; '; }
    }
    const fb = geo && geo.fullBBox;
    const bb = geo && geo.bodyBBox;
    // 取不到几何就按 160×100 保守估计，宁可多占地方也不要叠在一起
    const w = fb ? (fb.maxX - fb.minX) : 160;
    const h = fb ? (fb.maxY - fb.minY) : 100;
    pending.push({
      d, res,
      // 推断层要用真实引脚名判功能（SW/FB/BST/GND…），几何这边顺手带出来
      pins: (geo && Array.isArray(geo.pins)) ? geo.pins : [],
      w, h,
      minX: fb ? fb.minX : -w / 2,
      minY: fb ? fb.minY : -h / 2,
      body: bb ? { dx1: bb.minX, dy1: bb.minY, dx2: bb.maxX, dy2: bb.maxY } : null,
      full: fb ? { dx1: fb.minX, dy1: fb.minY, dx2: fb.maxX, dy2: fb.maxY } : null,
      hasGeo: !!fb,
    });
  }
  out.symbolsResolved = pending.filter((p) => p.hasGeo).length;
  out.symbolsTotal = pending.length;

  // === 规则推断（模板认不出主芯片时）===
  // 放在放置元件之前：推断不出来就直接停下，不留一个"元件放好但一条线没有"的工程。
  // 证据 = 真实引脚名（getGeometry().pins）+ 立创库拓扑字段（Function/Topology/Description）。
  if (CFG.infer && CFG.infer.enabled && !((CFG.netRules || []).length)) {
    out.stage = 'inferRules';
    const metas = [];
    for (const it of pending) {
      const op = (it.res.dev && it.res.dev.otherProperty) || {};
      metas.push({
        ref: String(it.d.ref || ''),
        part: String(it.d.part || ''),
        desc: String(op['Description'] || ''),
        function: String(op['Function'] || ''),
        topology: String(op['Topology'] || ''),
        partName: String(op['LCSC Part Name'] || ''),
        name: String((it.res.dev && it.res.dev.name) || ''),
        pins: (it.pins || []).map((q) => ({
          pinNumber: String(q.pinNumber), pinName: String(q.pinName || ''),
        })),
      });
    }
    let ir = null;
    try {
      ir = WISH2HW_INFER.infer(metas, { topology: (CFG.infer && CFG.infer.topology) || null });
    } catch (e) { out.inferErr = errStr(e); }
    if (!ir) {
      out.error = '规则推断过程抛错：' + (out.inferErr || '未知');
      return out;
    }
    out.inferReport = ir.decisions || [];
    out.inferOrphans = ir.orphans || [];
    out.inferGaps = (ir.gaps || []).slice(0, 30);
    out.inferredRules = (ir.rules || []).length;
    if (!ir.ok) {
      // 不猜：把"缺什么证据"讲清楚，交给用户 --topology 或换回模板型号
      // 提示语本身已经讲了怎么处理，这里不再叠一句重复的
      out.error = '规则推断失败（未放置任何元件）：' + (ir.gaps || []).join('；');
      out.stage = 'inferRules';
      return out;
    }
    // 覆盖式写入：后面 injectNetlist 读的就是 CFG.netRules
    CFG.netRules = ir.rules;
    out.steps.push('inferRules');
  }

  // === 阶段 2：按真实尺寸装箱 ===
  // 行内水平排布、同一行元件的外框垂直居中对齐、行高取该行最高者。
  // 上下各留 150 单位：原理图 Y 轴方向在 API 层是黑盒，两侧都留边就不怕算反。
  const PG = CFG.page || { w: 1169, h: 826 };
  const MARGIN_X = 70, MARGIN_TOP = 150, MARGIN_BOTTOM = 150;
  // GAP_X 是元件"含引脚外框"之间的净空：要同时放得下引脚的引出短线和网络标签文字
  // （标签文字约 7px/字，压在引脚上会看不清），70 太挤，实测有 4 处只能把标签贴到引脚上。
  const GAP_X = 110, GAP_Y = 60;
  const snapG = CFG.grid || 5;
  const snapTo = (v, g) => Math.round(v / g) * g;
  let curX = MARGIN_X, rowTop = MARGIN_TOP, rowH = 0;
  const layoutWarn = [];
  for (const it of pending) {
    if (curX + it.w > PG.w - MARGIN_X && curX > MARGIN_X) {
      curX = MARGIN_X;
      rowTop += rowH + GAP_Y;
      rowH = 0;
    }
    // 外框垂直居中于行，元件原点 = 外框左边界 - minX
    const boxCy = rowTop + Math.max(rowH, it.h) / 2;
    const originX = snapTo(curX - it.minX, snapG);
    const originY = snapTo(boxCy - (it.minY + it.h / 2), snapG);
    it.x = originX;
    it.y = originY;
    it.box = {
      x1: originX + it.minX, y1: originY + it.minY,
      x2: originX + it.minX + it.w, y2: originY + it.minY + it.h,
    };
    curX += it.w + GAP_X;
    rowH = Math.max(rowH, it.h);
    if (it.box.x1 < 0 || it.box.x2 > PG.w) layoutWarn.push(it.d.ref + ' 横向超出图纸');
    if (it.box.y1 < 0 || it.box.y2 > PG.h) layoutWarn.push(it.d.ref + ' 纵向超出图纸');
  }
  const usedBottom = rowTop + rowH;
  out.layout = {
    items: pending.map((p) => ({ ref: p.d.ref, w: Math.round(p.w), h: Math.round(p.h),
                                  x: p.x, y: p.y, box: p.box, geo: p.hasGeo })),
    rowsBottom: usedBottom,
    page: PG,
    warn: layoutWarn,
  };
  if (layoutWarn.length) out.layoutWarn = layoutWarn;

  // === 阶段 3：落图 ===
  out.stage = 'placeComponents';
  for (const it of pending) {
    const d = it.d, res = it.res, p = res.props;
    const pkgMatched = (res.pkgOk !== undefined) ? res.pkgOk : fpOk(p, expectPkg(d.pkg));
    try {
      // designator 传我们的设计位号：否则 EDA 按自己的规则重排（电感 L1 被编成 U2、
      // 电容 C_OUT 被编成 C2），后面的"期望网络"就只能靠 desigOf 这张映射表去追。
      // 实测 add 支持指定位号（ISCH_SourcePrimitiveComponentAddOptions.designator），
      // 指定位号后 ref == designator，修已有工程时也能直接对上规则。
      const r = await eda.sch_SourcePrimitiveComponent.add(Object.assign({}, base, {
        libraryUuid: res.dev.libraryUuid || libUuid, name: res.dev.name,
        x: it.x, y: it.y, designator: d.ref,
      }));
      const v = (r && r.value) || {};
      placed.push({
        ref: d.ref, key: d.key, route: res.route, device: res.dev.name || null,
        lcsc: p.lcsc, value_expected: d.value || null, value_found: p.val,
        footprint: p.fp || null, part_class: p.cls, voltage: p.volt,
        // 库里没写耐压时 voltOk 会放行，但必须显式标注"耐压未核实"，不能当已校验
        min_v: d.minV || null, volt_unverified: !!(d.minV && p.volt === null),
        pkg_expected: d.pkg || null, pkg_matched: pkgMatched,
        x: it.x, y: it.y, symW: Math.round(it.w), symH: Math.round(it.h),
        // 本体绝对框（不含引脚伸出部分），布线器用它做避让障碍
        body: it.body ? {
          x1: it.x + it.body.dx1, y1: it.y + it.body.dy1,
          x2: it.x + it.body.dx2, y2: it.y + it.body.dy2,
        } : null,
        primitiveId: v.primitiveId || null, designator: v.designator || null, ok: !!(v.primitiveId),
      });
    } catch (e) {
      placed.push({ ref: d.ref, key: d.key, route: res.route, lcsc: p.lcsc,
        ok: false, err: String((e && e.message) || e).slice(0, 200) });
    }
  }
  out.placed = placed;
  const okCount = placed.filter((p) => p.ok).length;
  out.placedCount = okCount;
  // 定位路线统计，便于判断有多少是真靠编号拿到的
  out.routeStats = {};
  for (const p of placed) { if (p.ok && p.route) out.routeStats[p.route] = (out.routeStats[p.route] || 0) + 1; }
  if (okCount) out.steps.push('placeComponents');

  // === 自动接线：注入网表 -> EDA 自动布线 ===
  // 实测链路（v4.1.126）：save + waitForAllDocsConsistent 让网表重算，
  // 再 setNetlist('JLCEDA', json, 'Ratline') 写入引脚网络归属（不生成导线！见下方注释），
  // 最后 sch_Document.autoRouting() 生成带避让折点的真实走线。
  // 注意：枚举要传值（'Wire'）而非成员名（'WIRE'）；getNetlist 读的是缓存，刷新前不含新放置的元件。
  out.stage = 'injectNetlist';
  const wires = [];
  const refreshDocs = async () => {
    try { await eda.sch_Document.save(); } catch (e) { out.saveErr = String((e && e.message) || e).slice(0, 120); }
    try { await eda.sch_Document.waitForAllDocsConsistent(); } catch (e) { out.consistentErr = String((e && e.message) || e).slice(0, 120); }
  };
  // BOM 位号与 EDA 自动分配位号不一致（EDA 按器件类型重排），必须先建映射
  const desigOf = {};
  for (const p of placed) { if (p.ok && p.designator) desigOf[p.ref] = p.designator; }
  out.designatorMap = desigOf;

  const rules = CFG.netRules || [];
  // 引脚落点清单：{ref, pinNumber, net}。布线器按网络聚合这些落点算走线，
  // 位号必须用 ref（BOM 位号）而不是 designator，因为元件几何也是按 ref 索引的。
  const pinNetList = [];
  // 引脚 -> 期望网络：自愈阶段靠它判断"这个脚本来该接什么"，也是复核的唯一标准
  const ruleNet = {};
  // 引脚绝对坐标（自愈用；只在路由阶段取得到，所以先存一份）
  let geoKeep = null;
  if (rules.length && okCount) {
    await refreshDocs();
    try {
      const nlRaw = peelVal(await eda.sch_Netlist.getNetlist('JLCEDA'));
      let nlObj = nlRaw;
      if (typeof nlObj === 'string') nlObj = JSON.parse(nlObj);
      if (!nlObj || !nlObj.components) throw new Error('网表结构异常');

      let applied = 0;
      const missed = [];
      for (const r of rules) {
        const target = desigOf[r.ref];
        if (!target) { missed.push(r.ref + ':' + r.pinName + '（位号未映射）'); continue; }
        let cid = null;
        for (const k in nlObj.components) {
          const c = nlObj.components[k] || {};
          if (c.props && c.props.Designator === target) { cid = k; break; }
        }
        if (!cid) { missed.push(r.ref + '->' + target + '（网表中无此器件）'); continue; }
        const pinMap = nlObj.components[cid].pinInfoMap || {};
        let key = null;
        const normPin = (s) => String(s || '').toUpperCase().replace(/[^A-Z0-9]/g, '');
        // "#2" 表示按引脚号定位：LED 这类符号的引脚名是 "+" / "-"，名字匹配会退化成空串
        const want = String(r.pinName || '');
        if (want.charAt(0) === '#') {
          const num = want.slice(1);
          if (pinMap[num] !== undefined) key = num;
        } else {
          const cands = want.split('|').map((s) => String(s).toUpperCase()).filter(Boolean);
          // 先精确名
          for (const c of cands) {
            for (const pn in pinMap) { if (String((pinMap[pn] || {}).name || '').toUpperCase() === c) { key = pn; break; } }
            if (key !== null) break;
          }
          // 再忽略符号（"~RESET" / 上划线写法）
          if (key === null) {
            for (const c of cands) {
              const nc = normPin(c);
              for (const pn in pinMap) { if (nc && normPin((pinMap[pn] || {}).name) === nc) { key = pn; break; } }
              if (key !== null) break;
            }
          }
          // 最后前缀包含
          if (key === null) {
            for (const c of cands) {
              const nc = normPin(c);
              for (const pn in pinMap) {
                const nm = normPin((pinMap[pn] || {}).name);
                if (nc && nm && (nm.indexOf(nc) === 0 || nc.indexOf(nm) === 0)) { key = pn; break; }
              }
              if (key !== null) break;
            }
          }
        }
        if (key === null) { missed.push(target + ':' + r.pinName + '（引脚名不存在）'); continue; }
        pinMap[key].net = r.net;
        // key 是引脚号（网表 pinInfoMap 的键），布线器按引脚号定位几何坐标
        pinNetList.push({ ref: r.ref, pinNumber: String(key), net: r.net });
        applied++;
      }
      out.netRulesApplied = applied;
      out.netRulesMissed = missed;

      if (applied) {
        // 这里**不能**调 setNetlist。实测（v4.1.126，三个模式各跑一次）：
        //   setNetlist(..., 'Ratline') → 返回 true 但什么都不做：不写网络名、不画线
        //   setNetlist(..., 'None')    → 同上
        //   setNetlist(..., 'Wire')    → 真正写入网络名，同时**自己生成导线**把同网引脚连起来
        // 也就是说：想写网络名就必然被迫接受 EDA 画的线，而那些线是它自己选的通道
        // （端点常落在网格外），会和我们自研布线器的线并进同一个 WIRE 组、首尾拼接，
        // 实测整板被短接成一个网络（所有引脚变成 GND 或 VIN）。
        // 所以走另一条路：网络归属完全由我们画的导线（line + net）和网络符号命名，
        // 不再导入网表。下面读网表只是为了拿到"引脚名 -> 引脚号"的映射。
        out.netlistImportType = 'none';
        out.setNetlistOk = null;
        await refreshDocs();

        const routeMode = CFG.routeMode || 'own';
        out.routeMode = routeMode;
        // 布线计划要留到后面建网络标签时用（plan 是块级作用域）
        let plan0 = null;

        if (routeMode === 'own') {
          // ---- 自研网格对齐布线 ----
          // 引脚坐标只能运行时取：sch_SourcePrimitiveComponent.get 直接返回每个引脚的绝对坐标，
          // 这是布线器的地基。别拿元件 x/y 加符号偏移自己算——库里符号尺寸各不相同，算不准。
          const geoComps = [];
          const geoMissed = [];
          for (const p of placed) {
            if (!p.ok || !p.primitiveId) { geoMissed.push(p.ref + '（未放置）'); continue; }
            try {
              const det = peelVal(await eda.sch_SourcePrimitiveComponent.get(
                Object.assign({}, base, { primitiveId: p.primitiveId })));
              if (det && Array.isArray(det.pins) && det.pins.length) {
                geoComps.push({
                  ref: p.ref, designator: det.designator || p.designator,
                  x: det.x, y: det.y, pins: det.pins,
                  bbox: p.body || null,
                });
              } else { geoMissed.push(p.ref + '（无引脚数据）'); }
            } catch (e) {
              geoMissed.push(p.ref + '（' + String((e && e.message) || e).slice(0, 60) + '）');
            }
          }
          out.geoComps = geoComps.length;
          out.geoMissed = geoMissed;

          // 自愈用：引脚绝对坐标 + 期望网络（规则里没有就记 null，重画时跳过）
          for (const e2 of pinNetList) ruleNet[e2.ref + '.' + e2.pinNumber] = e2.net;
          const pinsNeed = [];
          for (const c of geoComps) {
            for (const pz of (c.pins || [])) {
              const kz = String(pz.pinNumber);
              pinsNeed.push({ ref: c.ref, pinNumber: kz, x: pz.x, y: pz.y,
                              net: ruleNet[c.ref + '.' + kz] || null });
            }
          }
          geoKeep = pinsNeed;

          const byNet = {};
          for (const it of pinNetList) {
            if (!byNet[it.net]) byNet[it.net] = [];
            byNet[it.net].push({ ref: it.ref, pinNumber: it.pinNumber });
          }
          const netsIn = Object.keys(byNet).map((n) => ({ net: n, pins: byNet[n] }));
          const plan = WISH2HW_ROUTER.planRoutes({
            components: geoComps, nets: netsIn,
            grid: CFG.grid || 5, stub: CFG.stub || 20,
            page: CFG.page || { w: 1169, h: 826 },
          });
          plan0 = plan;
          out.routePlan = {
            nets: plan.stats.nets, routed: plan.stats.routed,
            points: plan.stats.points, offGridPins: plan.stats.offGridPins,
            blockedSegs: plan.stats.blockedSegs,
            flagNets: plan.stats.flagNets, flags: plan.stats.flags,
            flagWarns: plan.stats.flagWarns,
            skipped: plan.skipped.slice(0, 24),
          };

          // 一个网络一条折线：逐段 create、全部传同一个网络名。
          // 实测（probe_chain.js）：同名且端点相接的多次 create **不会**产生多条线，
          //   EDA 会把它们并进同一个 WIRE 组、拼成一条 6 端点折线，三次返回同一个 primitiveId，
          //   网络名与随后 addNetLabel 挂的标签都保留。
          // 反过来，一次性传整条扁平坐标串 [x1,y1,x2,y2,...] 只有**第一段**拿到网络名
          //   （降压板实测 wires:4 nets:['COMP','FB','BST','COMP_RC']，SW 丢失），
          //   所以这里必须按段循环，不能图省事传整串。
          const added = [];
          const addErr = [];
          const labelOnly = [];
          for (const rt of plan.routes) {
            // 兜底：规划器若判定"连一格短线都画不出"，只挂标签、不落线（当前版本已不会产生）
            if (rt.noWire) { labelOnly.push(rt.net + ':' + (rt.label || []).join(',')); continue; }
            try {
              let wid = null;
              let segs = 0;
              for (let si = 0; si + 1 < rt.points.length; si++) {
                const seg = [rt.points[si][0], rt.points[si][1],
                             rt.points[si + 1][0], rt.points[si + 1][1]];
                if (seg[0] === seg[2] && seg[1] === seg[3]) continue; // 零长段跳过
                // 信号线用空名建（rt.bare），名字全部由标签给：直接写名字实测会把相邻引脚
                // 的网络改掉（VOUT 吞掉整条 SW，26 个引脚错 6 个）；空名 + 同名标签 26/26 全对。
                const w = await eda.sch_PrimitiveWire.create(seg, rt.bare ? '' : rt.net);
                const id = w && typeof w.getState_PrimitiveId === 'function' ? w.getState_PrimitiveId() : null;
                if (!id) { addErr.push(rt.net + '：第 ' + (si + 1) + ' 段 create 返回空'); break; }
                wid = wid || id;
                segs++;
              }
              if (wid) {
                added.push({ net: rt.net, primitiveId: wid, segments: segs,
                             points: rt.points.length, pins: rt.pinCount,
                             label: rt.label || null, pts: rt.points });
              } else if (!segs) {
                addErr.push(rt.net + '：没有可落线的段');
              }
            } catch (e) {
              addErr.push(rt.net + '：' + String((e && e.message) || e).slice(0, 140));
            }
          }
          out.routesAdded = added.length;
          out.routesPlanned = plan.routes.length;
          out.routeLabelOnly = labelOnly.length;
          out.routeAdded = added;
          out.routeAddErr = addErr.slice(0, 10);

          // ---- 网络符号（net flag）----
          // 电源/地网络不再拉长线串全部引脚，而是每个引脚收一个同名符号。
          // 实测：createNetFlag(type, net, x, y, rotation, mirror) 是位置参数，
          // (x,y) 就是符号的电气锚点（detail.pins[0] 与它完全重合），
          // rotation 0/90/180/270 = 符号朝 上/左/下/右。
          // 符号自己会补一条零长度锚点导线（我们手动 add 零长度线会 WIRE_GEOMETRY_INVALID）。
          const addedFlags = [];
          const flagErr = [];
          for (const f of (plan.flags || [])) {
            try {
              const fl = await eda.sch_PrimitiveComponent.createNetFlag(
                f.type, f.net, f.x, f.y, f.rotation, false);
              if (!fl) { flagErr.push(f.net + '@' + f.x + ',' + f.y + '：createNetFlag 返回空'); continue; }
              addedFlags.push({
                net: f.net, type: f.type, kind: f.kind, x: f.x, y: f.y, rotation: f.rotation,
                primitiveId: (typeof fl.getState_PrimitiveId === 'function') ? fl.getState_PrimitiveId() : null,
              });
            } catch (e) {
              flagErr.push(f.net + '：' + String((e && e.message) || e).slice(0, 140));
            }
          }
          out.flagsAdded = addedFlags.length;
          out.flagsPlanned = (plan.flags || []).length;
          out.flagAdded = addedFlags;
          out.flagErr = flagErr.slice(0, 10);
          if (addedFlags.length) out.steps.push('netFlags');

          out.autoRouted = added.length > 0 || addedFlags.length > 0;
          if (added.length) out.steps.push('ownRouting');
        } else {
          try {
            const ar = await eda.sch_Document.autoRouting();
            out.autoRouted = (ar === undefined) || (ar === true) || (ar && ar.ok !== false);
            if (out.autoRouted) out.steps.push('autoRouting');
          } catch (e) { out.autoRouteErr = String((e && e.message) || e).slice(0, 200); }
        }

        // 写入异步生效：add 返回 ok 只代表写进了 Source 数据，
        // 网表 / DRC / 区域查询要等约 1 秒才刷新（文档明确写了，实测也如此）。
        await refreshDocs();
        await sleep(1200);

        // ---- 网络标签：给信号网络正式命名 ----
        // 时机很关键：createNetLabel 的锚点要落在**已写入 AST 的导线上**才生效，
        // 紧跟 add 之后调用会返回 undefined（实测）。所以放在保存刷新之后。
        // 只给 add 传 net 也不行：保存后名字被清空（网络不存在时不留名）。
        if (CFG.routeMode !== 'auto') {
          const labeled = [];
          const labelErr = [];
          for (const rt of ((plan0 && plan0.routes) || [])) {
            // 电源网由符号本身命名（kind=gnd/pwr）；信号网的 kind='tag'，正是要挂标签的那批
            if (!rt.label || rt.kind === 'gnd' || rt.kind === 'pwr') continue;
            try {
              // 走源数据层：官方标注为 CLI 推荐路径，且不依赖前端已打开图页。
              // 业务层 sch_PrimitiveAttribute.createNetLabel 在 headless 下稳定返回 undefined（实测）。
              const lr = peelVal(await eda.sch_SourcePrimitiveAttribute.addNetLabel(
                Object.assign({}, base, { net: rt.net, x: rt.label[0], y: rt.label[1] })));
              if (lr && lr.ok !== false && (lr.primitiveId || lr.net)) {
                labeled.push({ net: rt.net, x: rt.label[0], y: rt.label[1],
                               primitiveId: lr.primitiveId || null });
              } else { labelErr.push(rt.net + '：' + JSON.stringify(lr).slice(0, 140)); }
            } catch (e) {
              labelErr.push(rt.net + '：' + String((e && e.message) || e).slice(0, 140));
            }
          }
          out.labelsAdded = labeled.length;
          out.labelAdded = labeled;
          out.labelErr = labelErr.slice(0, 10);
          if (labeled.length) out.steps.push('netLabels');
          if (labeled.length) { await refreshDocs(); await sleep(1000); }
        }

        // 读回导线。注意两层 API 的签名完全不同：
        //   业务层 sch_PrimitiveWire.getAll()/get(id) 作用于当前活动图页，参数只有 net / primitiveId，
        //     传 {projectId, schematicName, pageName} 会被当成 net 名或 id 字符串，稳定返回空——
        //     这就是"写入成功但网络覆盖 0/5"的原因。
        //   源数据层 sch_SourcePrimitiveComponent.get(options) 才需要 projectId。
        try {
          const wl = await eda.sch_PrimitiveWire.getAll();
          const arr = Array.isArray(wl) ? wl : ((wl && Array.isArray(wl.value)) ? wl.value : []);
          out.wireIds = arr.length;
          const grid = CFG.grid || 5;
          let offGrid = 0;
          let zeroAnchors = 0;
          const netSeen = {};
          for (const w of arr) {
            try {
              const net = (typeof w.getState_Net === 'function') ? w.getState_Net() : (w.net || null);
              const line = (typeof w.getState_Line === 'function') ? w.getState_Line() : (w.line || []);
              const id = (typeof w.getState_PrimitiveId === 'function') ? w.getState_PrimitiveId() : (w.primitiveId || null);
              const flat = Array.isArray(line) ? line : [];
              // line 可能是点对数组 [[x,y],...] 或扁平坐标串 [x1,y1,x2,y2,...]
              const pts = [];
              if (flat.length && Array.isArray(flat[0])) {
                for (const p of flat) pts.push([p[0], p[1]]);
              } else {
                for (let i = 0; i + 1 < flat.length; i += 2) pts.push([flat[i], flat[i + 1]]);
              }
              // 网络符号会自带一条零长度锚点导线（实测 net 为空），它不是我们布的线：
              // 单独计数后跳过，否则"读回导线数"会被符号数量虚增，网格检查也会掺水。
              if (pts.length === 2 && pts[0][0] === pts[1][0] && pts[0][1] === pts[1][1]) {
                zeroAnchors++;
                continue;
              }
              for (const p of pts) {
                if (Math.abs(p[0] - Math.round(p[0] / grid) * grid) > 1e-6 ||
                    Math.abs(p[1] - Math.round(p[1] / grid) * grid) > 1e-6) offGrid++;
              }
              if (net) netSeen[net] = (netSeen[net] || 0) + 1;
              wires.push({
                net: net || null, points: pts.length, primitiveId: id,
                line: pts.slice(0, 8), onGrid: offGrid === 0, ok: true,
              });
            } catch (e) { out.wireReadErr = String((e && e.message) || e).slice(0, 160); }
          }
          out.wiresOffGridPoints = offGrid;
          out.flagAnchors = zeroAnchors;
          out.wireIds = arr.length - zeroAnchors;
          out.wiresByNet = netSeen;
        } catch (e) { out.wireReadErr = String((e && e.message) || e).slice(0, 200); }
      }
    } catch (e) {
      out.netlistErr = String((e && e.message) || e).slice(0, 300);
    }
  }
  out.wires = wires;
  out.wireCount = wires.length;
  // 导线数量不等于连通性：按网络名去重，才能对上"该连的网络是否都连上了"
  out.wireNets = Array.from(new Set(wires.map((w) => w.net).filter(Boolean)));
  out.ruleNets = Array.from(new Set((CFG.netRules || []).map((r) => r.net)));

  // ---- 复核 + 自愈（实现见 _REPAIR_JS，与"修已有工程"共用）----
  const kit = WISH2HW_REPAIR.makeKit({
    eda: eda, base: base, cfg: CFG, out: out,
    pinNetList: pinNetList, ruleNet: ruleNet, PINS: geoKeep, desigOf: desigOf,
    flagAdded: out.flagAdded, labelAdded: out.labelAdded,
    router: WISH2HW_ROUTER, refreshDocs: refreshDocs,
  });

  // 故障注入（自测用，正常运行为 null）：人为在某引脚上放一个别的网络的符号，
  // 制造错接，再让自愈救回来。没有这条，"自愈"永远没有失败样本可验。
  if (CFG.fault && CFG.fault.ref && CFG.fault.net) {
    try {
      const fp = (geoKeep || []).find((q) => q.ref === CFG.fault.ref &&
        String(q.pinNumber) === String(CFG.fault.pinNumber));
      if (fp) {
        const fk = WISH2HW_ROUTER.flagKindOf(CFG.fault.net) || 'pwr';
        await eda.sch_PrimitiveComponent.createNetFlag(
          fk === 'gnd' ? 'Ground' : 'Power', CFG.fault.net, fp.x, fp.y, 270, false);
        out.faultInjected = CFG.fault.ref + '.' + CFG.fault.pinNumber + ' <- ' + CFG.fault.net;
        await refreshDocs();
        await sleep(1000);
      }
    } catch (e) { out.faultErr = String((e && e.message) || e).slice(0, 120); }
  }

  out.stage = 'pinCheck';
  let pc0 = null;
  if ((CFG.routeMode || 'own') !== 'auto' && pinNetList.length) {
    try {
      pc0 = await kit.check();
      out.pinCheck = { total: pc0.total, matched: pc0.matched, mismatched: pc0.mismatched.slice(0, 20) };
      out.pinNets = pc0.actual;
      out.steps.push('pinCheck');
    } catch (e) { out.pinCheckErr = String((e && e.message) || e).slice(0, 200); }
  }

  if (CFG.repair !== false && pc0 && pc0.items.length) {
    out.stage = 'repair';
    try {
      const rr = await kit.repair(pc0, 2);
      out.repair = rr.rep;
      out.pinCheck = { total: rr.pc.total, matched: rr.pc.matched,
                       mismatched: rr.pc.mismatched.slice(0, 20) };
      out.pinNets = rr.pc.actual;
      // 自愈会删并重建对象，计数口径跟着刷新，否则会打出"16/13 个符号"这种自相矛盾的数
      out.flagsAdded = (out.flagAdded || []).length;
      out.labelsAdded = (out.labelAdded || []).length;
      out.wireIds = null;
      if (rr.rep.deleted.length || rr.rep.drawn.length) {
        out.steps.push('repair');
        try { await eda.sch_Document.save(); } catch (e) {}
      }
    } catch (e) { out.repairErr = String((e && e.message) || e).slice(0, 200); }
  }

  out.stage = 'schDrc';
  // DRC 只判读、不改图。这不是偷懒，是实测后没有安全可行的改图接口：
  //   - 业务层 sch_PrimitiveWire.modify(id, {line}) 在 headless 下是空转：不报错，
  //     等到 1.5s 再读几何仍是原坐标（同一页画四条线做对照实验确认）。
  //   - 源数据层 sch_SourcePrimitiveWire.remove 静默失败（返回 ok:false），
  //     紧接着的 add 会把新线**加在旧线旁边**，一个网络出现两根线，引脚接网数从 26 掉到 6。
  //   - 回滚同样依赖 modify/remove，因此一旦破坏就撤不回来。
  // 所以这里只做「判读 + 归因 + 分诊」，把每条告警落到具体对象并分级，
  // 让新手知道哪条必须改、哪条可以放过。改图交给人在 EDA 里做。
  const RULE_CLASS = {
    NETOBJECTONGRID: { level: 'cosmetic', advice: '导线端点不在网格上，来自 EDA 自动布线自选的通道坐标；不影响电气连接，也不影响下单' },
    SHOWFLOATING: { level: 'cosmetic', advice: '该网络没连到任何引脚，属自动布线残留；若整块板只有一个网络都没接上才需要查' },
    CHECKFLOATPIN: { level: 'review', advice: '有引脚没接网络：确认是设计允许悬空（如频率设定脚），还是漏接' },
    OBJECTOUTSIDESHEET: { level: 'blocking', advice: '元件或导线跑出图纸边界，必须调整布局' },
  };
  const classify = (rule) => RULE_CLASS[rule] || { level: 'review', advice: '未知规则，需人工确认' };
  try {
    const dr = peelVal(await eda.sch_Drc.check(true, false, true));
    const list = Array.isArray(dr) ? dr : (dr && dr.errors) || [];
    if (Array.isArray(dr) || (dr && dr.errors)) {
      const tally = { fatalError: 0, error: 0, warn: 0, other: 0 };
      const levels = { blocking: 0, cosmetic: 0, review: 0 };
      const rules = {};
      const items = [];
      for (const e of list) {
        const t = (e && e.type) || 'other';
        if (tally[t] === undefined) tally.other++; else tally[t]++;
        const rule = (e && (e.rule || e.code)) || 'unknown';
        rules[rule] = (rules[rule] || 0) + 1;
        const k = classify(rule);
        // fatalError / error 是硬错误，无论规则是什么都按阻塞处理
        const level = (t === 'fatalError' || t === 'error') ? 'blocking' : k.level;
        levels[level]++;
        if (items.length < 40) {
          const pr = (e.primitives || [])[0] || {};
          items.push({
            type: t, rule,
            level,
            object: pr.designator || pr.name || null,
            pin: pr.name && pr.designator ? pr.name : null,
            advice: k.advice,
          });
        }
      }
      out.drc = {
        passed: tally.fatalError === 0 && tally.error === 0,
        total: list.length, tally, levels, rules, items,
        auto_fix: 'none',
        // 改图走「删了重画」：delete 可用（modify 空转），修复由 repair 阶段按网络重建，
        // 这里只是 DRC 自身的复核结果，不做自动改图
        auto_fix_reason: 'DRC 只判读；错接由 repair 阶段按网络删除后重建（--no-repair 可关）',
      };
      out.drcRaw = list.slice(0, 20);
    } else {
      out.drc = { passed: dr === true, total: null, note: '接口只回了布尔门禁值' };
    }
    out.steps.push('schDrc');
  } catch (e) { out.drcErr = String((e && e.message) || e).slice(0, 220); }

  out.stage = 'persist';
  // 源数据层写入是异步落盘的：不等它，关闭会话后导线/标签会丢（实测重开工程只剩符号锚点线）。
  // 两条链路要分开等：waitForPersistReady = 磁盘文件最新，waitForAllDocsConsistent = 画布重建完成。
  try {
    const pr = peelVal(await eda.sch_SourceDocument.waitForPersistReady(
      { projectId: out.projectUuid, timeoutMs: 60000 }));
    out.persist = pr && (pr.notApplicable === true ? 'notApplicable' : pr.waitedMs);
    if (pr && pr.notApplicable) out.persist = 'notApplicable';
    if (pr && Array.isArray(pr.pendingDocs) && pr.pendingDocs.length) out.persistPending = pr.pendingDocs.length;
    out.steps.push('persist');
  } catch (e) { out.persistErr = String((e && e.message) || e).slice(0, 200); }

  out.stage = 'getBomFile';
  try {
    const bf = await eda.sch_ManufactureData.getBomFile('wish2hw_bom', 'csv');
    out.edaBom = bf ? { name: bf.name || null, size: (typeof bf.size === 'number' ? bf.size : null) } : null;
    if (out.edaBom) out.steps.push('getBomFile');
  } catch (e) { out.edaBomErr = String((e && e.message) || e).slice(0, 200); }

  out.stage = 'done';

} catch (e) {
  out.error = String((e && e.message) || e).slice(0, 400);
}
return out;
"""


class LcedaBackend:
    """嘉立创EDA专业版 CLI 后端（真实调用）。"""

    name = "lceda"

    def __init__(self, exe: str | None = None):
        self.exe = exe or self._locate()

    # ---- 定位与探测 ------------------------------------------------------
    @staticmethod
    def _locate() -> str | None:
        env = os.environ.get("LCEDA_PRO_EXE")
        if env and Path(env).exists():
            return env
        for cand in CANDIDATE_EXES:
            if cand and os.path.sep in cand and Path(cand).exists():
                return cand
        # 客户端可装在任意盘，用通配兜底（glob 支持绝对路径模式）
        for pattern in SEARCH_GLOBS:
            hits = sorted(_glob.glob(pattern))
            if hits:
                return hits[0]
        which = shutil.which("lceda-pro") or shutil.which("easyeda-pro")
        return which

    def _run(self, args: list[str], timeout: int = 90) -> str:
        if not self.exe:
            raise BackendError("未找到 lceda-pro.exe，可用环境变量 LCEDA_PRO_EXE 指定")
        try:
            p = subprocess.run([self.exe, *args], capture_output=True, text=True,
                               timeout=timeout, encoding="utf-8", errors="replace")
        except subprocess.TimeoutExpired as exc:
            raise BackendError(f"命令超时（{timeout}s）：{' '.join(args)}") from exc
        except OSError as exc:
            raise BackendError(f"无法执行 EDA CLI：{exc}") from exc
        return _clean((p.stdout or "") + (p.stderr or ""))

    @staticmethod
    def _extract_json(raw: str) -> dict[str, Any]:
        """CLI 的 JSON 信封可能被日志行包裹，取最后一个合法 JSON 对象。"""
        for line in reversed([ln for ln in raw.splitlines() if ln.strip()]):
            line = line.strip()
            if not (line.startswith("{") and line.endswith("}")):
                continue
            try:
                return json.loads(line)
            except json.JSONDecodeError:
                continue
        raise BackendError(f"CLI 输出中没有可解析的 JSON 信封：{raw.strip()[:300]}")

    def probe(self) -> dict[str, Any]:
        if not self.exe:
            return {"found": False, "exe": None, "version": None,
                    "reason": "未找到 lceda-pro.exe，可用环境变量 LCEDA_PRO_EXE 指定"}
        raw = ""
        version = None
        for flag in ("--help", "--version", "-v"):
            try:
                raw = self._run([flag], timeout=60)
            except BackendError:
                continue
            m = re.search(r"(\d+)\.(\d+)\.(\d+)", raw)
            if m:
                version = tuple(int(x) for x in m.groups())
                break
        ok = bool(version) and version >= MIN_CLI_VERSION
        return {
            "found": True,
            "exe": self.exe,
            "version": ".".join(map(str, version)) if version else None,
            "min_required": ".".join(map(str, MIN_CLI_VERSION)),
            "recommended": ".".join(map(str, RECOMMENDED_VERSION)),
            "cli_ready": ok,
        }

    def available(self) -> tuple[bool, str]:
        info = self.probe()
        if not info["found"]:
            return False, info["reason"]
        if not info["cli_ready"]:
            return False, (f"客户端版本 {info['version']} 低于 CLI 要求 {info['min_required']}；"
                           f"请升级到 {info['recommended']} 或更高")
        return True, f"EDA CLI 就绪：{info['version']}"

    def doctor(self) -> dict[str, Any]:
        """桥接健康检查：connected=false 仅表示编辑器未启动，不是错误。"""
        return self._extract_json(self._run(["doctor"], timeout=60))

    # ---- 会话 ------------------------------------------------------------
    def open_session(self, headless: bool = True) -> str:
        payload = self._extract_json(self._run(["open", "--headless", "true" if headless else "false"], timeout=180))
        sid = (payload.get("value") or {}).get("sessionId")
        if not sid:
            raise BackendError(f"未能取得会话 id：{json.dumps(payload, ensure_ascii=False)[:300]}")
        return str(sid)

    def close_session(self, sid: str) -> None:
        try:
            self._run(["session", "close", "--session", sid, "--destroy"], timeout=60)
        except BackendError:
            pass

    def invoke(self, sid: str, code: str, timeout: int = 120) -> dict[str, Any]:
        """用 --code-file 传源码，规避 Windows ~32KB 命令行长度限制。"""
        tmp = Path(tempfile.mkdtemp(prefix="wish2hw_js_"))
        js_path = tmp / "invoke.js"
        js_path.write_text(code, encoding="utf-8")
        try:
            raw = self._run(["invoke", "--session", sid, "--code-file", str(js_path),
                             "--timeout", str(timeout * 1000)], timeout=timeout + 30)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        envelope = self._extract_json(raw)
        if not envelope.get("ok"):
            raise BackendError(f"invoke 失败：{json.dumps(envelope, ensure_ascii=False)[:400]}")
        return envelope.get("value") or {}

    # ---- 生成 ------------------------------------------------------------
    @staticmethod
    def _search_key(item: dict[str, Any]) -> str:
        """把 BOM 行映射成元件库搜索关键词。

        库里搜的是器件名/型号，不是我们的功能描述。规则：
        - 阻容（RES / CAP 开头）用「型号/值」，如 5.1k、10uF
        - LED 统一搜 LED（BOM 里写的是颜色+封装，库名不含"红色"）
        - 其余取器件名第一段，如「NE555 定时器」→ NE555
        """
        part = str(item.get("part") or "").strip()
        value = str(item.get("value") or "").strip()
        head = part.split()[0] if part.split() else ""
        if head.upper() in {"RES", "CAP", "电阻", "电容"}:
            return value
        if "LED" in part.upper():
            return "LED"
        return head or value

    @staticmethod
    def _net_rules(bom: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """生成「位号 + 引脚名 -> 网络名」规则，供 EDA 侧注入网表。

        引脚名取自元件库真实数据（本机 v4.1.126 实测采集），不是照数据手册猜的：
        - MT3608   SOT23-6：1=SW 2=GND 3=FB 4=EN 5=IN 6=NC
        - MP1584EN SOIC-8-EP：1=SW 2=EN 3=COMP 4=FB 5=GND 6=FREQ 7=VIN 8=BST 9=EP
        - AMS1117  SOT-223：1=ADJ(GND) 2=VOUT 3=VIN 4=VOUT
        - SS34     SMA：1=K 2=A；功率电感：1/2；NE555：RST/RESET 两种写法都有
        - LED 0805：引脚名是符号 "+"/"-"，名字匹配会退化，只能按引脚号（#1/#2）
        位号用 BOM 的设计位号；EDA 会自动重排（电阻常被编成 U3），
        故注入前必须用放置返回的 designator 映射，不能拿 ref 直接比。

        规则按「电源拓扑」分块：先看板上有哪颗主芯片，再决定接线。
        曾经按位号平铺，导致升压板的 D1（肖特基）被 555 的 LED 规则连到 LED_A、
        C_IN/C_OUT 被当成去耦电容接到 VBAT——所以拓扑判定必须是显式的 if 块。
        """
        refs = {str(b.get("ref") or "") for b in bom}
        parts = " ".join(str(b.get("part") or "") for b in bom).upper()
        rules: list[tuple[str, str, str]] = []

        VBAT, VBUS, GND = "VBAT", "VBUS", "GND"
        VIN, VOUT = "VIN", "VOUT"
        SW, FB, BST, COMP, COMP_MID = "SW", "FB", "BST", "COMP", "COMP_RC"
        TIMING, DISCH, OUT_A, LED_A, PROG = "TIMING", "DISCH", "OUT_A", "LED_A", "PROG"
        CC1, CC2 = "CC_1", "CC_2"
        SDA, SCL, VCC3 = "SDA", "SCL", "3V3"

        # ---- 555 呼吸灯 ----
        if "555" in parts:
            for b in bom:
                ref = str(b.get("ref") or "")
                if "555" in str(b.get("part") or "").upper():
                    # 不同 555 符号的复位脚名不一致（C504549 写 RESET，C7593 写 RST）
                    rules += [
                        (ref, "VCC", VBAT), (ref, "GND", GND), (ref, "RST|RESET", VBAT),
                        (ref, "CONT", GND), (ref, "OUT", OUT_A),
                        (ref, "TRIG", TIMING), (ref, "THRES", TIMING), (ref, "DISCH", DISCH),
                    ]
            for ref in ("BT1", "R1", "R2", "R3", "R_PROG", "C1"):
                if ref not in refs or ref == "R_PROG":
                    # R_PROG 属于充电块（见下），这里跳过，避免同一引脚被两条规则重复注入
                    continue
                if ref == "BT1":
                    rules += [(ref, "1", VBAT), (ref, "2", GND)]
                elif ref == "R1":
                    rules += [(ref, "1", VBAT), (ref, "2", DISCH)]
                elif ref == "R2":
                    rules += [(ref, "1", DISCH), (ref, "2", TIMING)]
                elif ref == "R3":
                    rules += [(ref, "1", OUT_A), (ref, "2", LED_A)]
                elif ref == "R_PROG":
                    rules += [(ref, "1", PROG), (ref, "2", GND)]
                elif ref == "C1":
                    rules += [(ref, "1", TIMING), (ref, "2", GND)]
            # 该板的其余电容都是电源去耦：一端在轨上、一端地
            # （C4 在充电输入侧，由下面的充电块统一处理，不在这里重复注入）
            for b in bom:
                ref = str(b.get("ref") or "")
                if ref.startswith("C") and ref not in ("C1", "C4"):
                    rules += [(ref, "1", VBAT), (ref, "2", GND)]
            if "D1" in refs:
                # 实测（NCD0805R1 / C84256）：引脚名是 "+"/"-"，只能按引脚号：1=k、2=a
                rules += [("D1", "#2", LED_A), ("D1", "#1", GND)]

        # ---- Type-C 受电 + 锂电充电 ----
        if "J1" in refs:
            # Type-C 16P 的引脚名实测为 VBUS / GND / CC1 / CC2
            rules += [("J1", "VBUS", VBUS), ("J1", "GND", GND),
                      ("J1", "CC1", CC1), ("J1", "CC2", CC2),
                      ("R_CC1", "1", CC1), ("R_CC1", "2", GND),
                      ("R_CC2", "1", CC2), ("R_CC2", "2", GND)]
        if "TP4056" in parts:
            for b in bom:
                ref = str(b.get("ref") or "")
                if "TP4056" in str(b.get("part") or "").upper():
                    rules += [
                        (ref, "VCC", VBUS), (ref, "BAT", VBAT), (ref, "GND", GND),
                        (ref, "PROG", PROG), (ref, "CE", VBUS), (ref, "TEMP", GND),
                    ]
            rules += [("R_PROG", "1", PROG), ("R_PROG", "2", GND)]
            if "C4" in refs:
                rules += [("C4", "1", VBUS), ("C4", "2", GND)]

        # ---- 升压（MT3608）----
        # 拓扑：VIN -> L1 -> SW，SW 经 D1 整流到 VOUT，FB 分压取自 VOUT，EN 拉高到 VIN
        if "MT3608" in parts:
            rules += [
                ("U1", "IN", VIN), ("U1", "GND", GND), ("U1", "SW", SW),
                ("U1", "EN", VIN), ("U1", "FB", FB),
                ("L1", "1", VIN), ("L1", "2", SW),
                ("D1", "A", SW), ("D1", "K", VOUT),
                ("R_FB1", "1", VOUT), ("R_FB1", "2", FB),
                ("R_FB2", "1", FB), ("R_FB2", "2", GND),
                ("C_IN", "1", VIN), ("C_IN", "2", GND),
                ("C_OUT", "1", VOUT), ("C_OUT", "2", GND),
            ]

        # ---- 降压（MP1584，非同步）----
        # 拓扑：VIN -> SW，SW -> L1 -> VOUT，D1 续流（K 接 SW、A 接地），
        # BST 自举电容跨在 BST-SW 之间，COMP 外接 RC 补偿。EP 焊盘必须接地。
        elif "MP1584" in parts:
            rules += [
                ("U1", "VIN", VIN), ("U1", "GND", GND), ("U1", "SW", SW),
                ("U1", "EN", VIN), ("U1", "FB", FB), ("U1", "BST", BST),
                ("U1", "COMP", COMP),
                ("U1", "#9", GND),
                ("L1", "1", SW), ("L1", "2", VOUT),
                ("D1", "K", SW), ("D1", "A", GND),
                ("R_FB1", "1", VOUT), ("R_FB1", "2", FB),
                ("R_FB2", "1", FB), ("R_FB2", "2", GND),
                ("C_BST", "1", BST), ("C_BST", "2", SW),
                ("R_COMP", "1", COMP), ("R_COMP", "2", COMP_MID),
                ("C_COMP", "1", COMP_MID), ("C_COMP", "2", GND),
                ("C_IN", "1", VIN), ("C_IN", "2", GND),
                ("C_OUT", "1", VOUT), ("C_OUT", "2", GND),
            ]

        # ---- 降压（AMS1117 LDO）----
        # SOT-223 有两个 VOUT 脚，靠名字只会匹配到第一个，所以四个脚全按引脚号定位
        elif "AMS1117" in parts:
            rules += [
                ("U1", "#3", VIN), ("U1", "#2", VOUT), ("U1", "#4", VOUT), ("U1", "#1", GND),
                ("C_IN", "1", VIN), ("C_IN", "2", GND),
                ("C_OUT", "1", VOUT), ("C_OUT", "2", GND),
            ]

        # ---- 主控 / 传感器 / I2C ----
        # 引脚名实测：STM32F103C8T6 是 VDD_1/2/3、VSS_1/2/3、VDDA/VSSA、PB6/PB7；
        # SHT30 是 1=SDA 4=SCL 5=VDD 8=VSS
        for b in bom:
            ref = str(b.get("ref") or "")
            part = str(b.get("part") or "").upper()
            if "STM32" in part:
                rules += [
                    (ref, "VDD_1", VCC3), (ref, "VDD_2", VCC3), (ref, "VDD_3", VCC3),
                    (ref, "VDDA", VCC3),
                    (ref, "VSS_1", GND), (ref, "VSS_2", GND), (ref, "VSS_3", GND),
                    (ref, "VSSA", GND),
                    (ref, "BOOT0", GND), (ref, "NRST", VCC3),
                    (ref, "PB6", SCL), (ref, "PB7", SDA),
                ]
            elif "SHT30" in part:
                rules += [(ref, "SDA", SDA), (ref, "SCL", SCL),
                          (ref, "VDD", VCC3), (ref, "VSS", GND)]
        if "R_PU1" in refs:
            rules += [("R_PU1", "1", SDA), ("R_PU1", "2", VCC3),
                      ("R_PU2", "1", SCL), ("R_PU2", "2", VCC3)]

        return [{"ref": r, "pinName": p, "net": n} for (r, p, n) in rules]

    @staticmethod
    def _known_templates() -> list[tuple[str, str]]:
        """已内置接线模板的器件 → 拓扑名。新人换器件时把这张表直接摊给他看。"""
        return [
            ("NE555 / LM555", "定时（呼吸灯）"),
            ("TP4056", "锂电充电 + Type-C 受电"),
            ("MT3608", "升压"),
            ("MP1584", "非同步降压"),
            ("AMS1117", "LDO 线性稳压"),
            ("STM32 / SSD1306 / AHT20", "MCU + OLED + I2C 传感器"),
        ]

    @classmethod
    def _rules_diagnosis(cls, bom: list[dict[str, Any]]) -> str:
        """规则为空时的可执行诊断。

        实测：只要 BOM 里没有模板认得的主芯片型号，`_net_rules` 返回 0 条，
        元件照样放上去、线一条不画——新人看到的是一块"放置 10/10 全成功"却没接线的板。
        这比直接报错更坑，所以这里在启动 EDA 之前就拒绝，并说清楚下一步能做什么。
        """
        parts = sorted({str(b.get("part") or b.get("value") or "").strip()
                        for b in bom if (b.get("part") or b.get("value"))})
        # 必须按"型号开头"判，不能用子串：substring 匹配会让 CAP 100nF 因为含 "AP" 被当成电源芯片
        chips = [p for p in parts
                 if re.match(r"^(MP|TPS|SY|LM|AMS|MT|RT|XL|AP|SGM|JW)\d", p.upper())]
        lines = [
            "无法生成接线规则：没有一颗器件能匹配到内置的电源拓扑模板。",
            "（默认会先试一次「规则推断」：按引脚功能签名 + 立创库拓扑字段判断；"
            "看到这段说明是推断也失败了，或你加了 --no-infer）",
            f"这块板的器件：{'、'.join(parts[:8])}" + ("…" if len(parts) > 8 else ""),
        ]
        if chips:
            lines.append(f"其中疑似电源芯片：{'、'.join(chips[:4])} —— 型号不在模板里。")
        lines.append("已内置模板：" + "；".join(f"{k}（{v}）" for k, v in cls._known_templates()))
        lines.append("三条可选的路：")
        lines.append("  1) 换回模板内的型号（参数、封装、引脚名都已真机验证过，最稳）")
        lines.append("  2) 给推断层一个拓扑：--topology buck|boost|linear（引脚签名认得出、只是分不清升压降压时有用），"
                     "或为该型号补一段引脚映射：_net_rules() 里按拓扑加一个 if 块，"
                     "引脚名照器件库里的真实名字写（同名芯片不同符号也可能写成 IN/VIN、RST/RESET）")
        lines.append("  3) 先看选型与参数对不对：加 --backend mock，它会跑完整流水线但不碰原理图")
        return "\n".join(lines)

    @staticmethod
    def _unwired_refs(bom: list[dict[str, Any]], rules: list[dict[str, Any]]) -> list[str]:
        """有规则但整颗器件没被覆盖的位号。换电感/二极管时最容易出现：板子能跑，但某颗件悬空。"""
        covered = {str(r.get("ref") or "") for r in rules}
        return sorted({str(b.get("ref") or "") for b in bom} - covered)

    def repair_existing(self, project_uuid: str, bom: list[dict[str, Any]],
                        out_dir: Path, repair: bool = True) -> dict[str, Any]:
        """修一个**已存在**的工程：按同一套规则复核引脚网络，错接就删掉重画。

        只做复核与修复，不重建元件、不改布局。用途有两个：
          1. 板子在 EDA 里被人改乱了（挪了线、删了符号），一条命令救回来；
          2. 生成后关掉会话再打开，确认"接线落盘后仍然正确"——这是最容易被忽略的回归。
        期望网络来自同一份 `_net_rules(bom)`，所以要求同时给出原始需求文本。
        """
        ok, msg = self.available()
        if not ok:
            raise BackendError(msg)

        out_dir = Path(out_dir).resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        net_rules = self._net_rules(bom)
        if not net_rules:
            raise BackendError(self._rules_diagnosis(bom))

        cfg = {
            "projectId": project_uuid,
            "netRules": net_rules,
            "repair": bool(repair),
            "grid": 5,
            "page": {"w": 1169, "h": 826},
        }
        code = (_REPAIR_ONLY_JS
                .replace("%CONFIG%", json.dumps(cfg, ensure_ascii=False))
                .replace("%ROUTER%", _ROUTER_JS)
                .replace("%REPAIR%", _REPAIR_JS))

        sid = self.open_session(headless=True)
        try:
            time.sleep(3)
            result = self.invoke(sid, code, timeout=240)
        finally:
            self.close_session(sid)

        if result.get("error"):
            raise BackendError(f"修复失败（stage={result.get('stage')}）：{result['error']}")

        pc = result.get("pinCheck") or {}
        rep = result.get("repair") or {}
        out = {
            "backend": "lceda",
            "project_uuid": project_uuid,
            "steps": result.get("steps"),
            "net_rules_applied": result.get("netRulesApplied"),
            "net_rules_missed": result.get("netRulesMissed") or [],
            "pin_count": result.get("pinCount"),
            "comps_missing": result.get("compsMissing") or [],
            "pin_check": pc,
            "pin_nets": result.get("pinNets") or {},
            "repair": rep or None,
            "persist": result.get("persist"),
        }
        (out_dir / "repair_report.json").write_text(
            json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
        return out

    def revise_existing(self, project_uuid: str | None, bom: list[dict[str, Any]],
                        out_dir: Path, revision: dict[str, Any],
                        repair: bool = True) -> dict[str, Any]:
        """在**已有工程**上做增量改版：只换变化的元件、只重建受影响网络。

        未变的元件、导线、网络符号都不碰——这是 G14 与"整板重建"的本质区别。
        元件按原坐标放回（布局锁定），因此改版不会打乱用户已经调好的位置。
        """
        ok, msg = self.available()
        if not ok:
            raise BackendError(msg)
        if not project_uuid:
            raise BackendError("增量改版需要 --revise-from 基线目录里的 eda_project.json（工程 UUID）")
        sub = revision.get("subgraph") or {}
        if revision.get("verdict") != "incremental":
            raise BackendError(f"非增量计划（{revision.get('verdict')}）不能在已有工程上执行")

        net_rules = self._net_rules(bom)
        if not net_rules:
            raise BackendError(self._rules_diagnosis(bom))
        devices = [
            {"ref": b["ref"], "key": self._search_key(b), "pkg": b.get("package"),
             "lcsc": b.get("lcsc"), "pin": b.get("lcsc_pn"),
             "value": b.get("value"), "minV": b.get("min_v")}
            for b in bom if str(b.get("ref") or "") in set(sub.get("changed_refs") or [])
        ]
        cfg = {
            "projectId": project_uuid,
            "netRules": net_rules,
            "repair": bool(repair),
            "grid": 5,
            "page": {"w": 1169, "h": 826},
            "revision": {
                "changedRefs": sub.get("changed_refs") or [],
                "removedRefs": sub.get("removed_refs") or [],
                "affectedNets": sub.get("affected_nets") or [],
            },
            "devices": devices,
        }
        code = (_REVISE_ONLY_JS
                .replace("%CONFIG%", json.dumps(cfg, ensure_ascii=False))
                .replace("%ROUTER%", _ROUTER_JS)
                .replace("%REPAIR%", _REPAIR_JS))

        sid = self.open_session(headless=True)
        try:
            time.sleep(3)
            result = self.invoke(sid, code, timeout=240)
        finally:
            self.close_session(sid)

        if result.get("error"):
            raise BackendError(f"增量改版失败（stage={result.get('stage')}）：{result['error']}")

        out_dir = Path(out_dir).resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        pc = result.get("pinCheck") or {}
        rp = result.get("repair") or {}
        # 把计划摘要并进执行报告，单看一个文件就能还原"改了什么、波及哪些网络"
        dev_by_ref = {d["ref"]: d for d in devices}
        replaced = result.get("replaced") or []
        for act in replaced:
            if act.get("action") != "placed":
                continue  # deleted 记录保留 JS 原样，不塞入新值造成误读
            d = dev_by_ref.get(act.get("ref")) or {}
            if not act.get("part_number") and d.get("pin"):
                act["part_number"] = d["pin"]  # 多数电阻是"按料号命中"，不是按立创编号
            if not act.get("lcsc") and d.get("lcsc"):
                act["lcsc"] = d["lcsc"]
            if not act.get("value") and d.get("value"):
                act["value"] = d["value"]
        out = {
            "backend": "lceda",
            "kind": "revision",
            "verdict": revision.get("verdict"),
            "project_uuid": project_uuid,
            "requirement_changes": revision.get("requirement_changes") or [],
            "bom_changes": revision.get("bom_changes") or [],
            "changed_refs": sub.get("changed_refs") or [],
            "affected_nets": sub.get("affected_nets") or [],
            "notes": revision.get("notes") or [],
            "steps": result.get("steps"),
            "replaced": replaced,
            "replace_errors": result.get("replaceErrors") or [],
            "replace_missed": result.get("replaceMissed") or [],
            "pin_check": pc,
            "repair": rp or None,
            "reuse_ratio": sub.get("reuse_ratio"),
            "persist": result.get("persist"),
            "persist_note": ("改版路径不显式等待落盘；以重开工程后的 pin_check 为准"
                             if result.get("persist") == "notApplicable" else None),
        }
        (out_dir / "revision_report.json").write_text(
            json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
        return out

    def generate(self, spec: DesignSpec, bom: list[dict[str, Any]], out_dir: Path,
                 route_mode: str = "own", stub: int = 20,
                 repair: bool = True, fault: dict[str, Any] | None = None,
                 infer: bool = True, topology: str | None = None) -> dict[str, Any]:
        """route_mode: 'own' 走自研网格对齐布线；'auto' 退回 EDA autoRouting（仅对照实验用）。

        infer/topology: 模板认不出主芯片时，按「引脚功能签名 + 库拓扑字段」推断接线。
        证据不足时不会猜——在 EDA 侧放置元件之前就停下并说明缺什么。
        """
        ok, msg = self.available()
        if not ok:
            raise BackendError(msg)

        out_dir = Path(out_dir).resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        route_mode = "auto" if route_mode == "auto" else "own"
        import_stub = int(stub) - int(stub) % 5 or 20

        net_rules = self._net_rules(bom)
        # 模板为空时不再直接拒绝：交给 EDA 侧的推断层试一次（那时才拿得到真实引脚名）。
        # 关掉推断（--no-infer）则立刻拒绝，避免白开一次 EDA。
        if not net_rules and not infer:
            raise BackendError(self._rules_diagnosis(bom))
        unwired = self._unwired_refs(bom, net_rules) if net_rules else []

        stamp = time.strftime("%Y%m%d_%H%M%S")
        friendly = f"wish2hw_{stamp}"
        # 工程名仅允许 a-zA-Z0-9-，友好名可含中文
        proj_name = f"wish2hw-{stamp}".replace("_", "-")

        # 元件布局不再在这里定坐标：固定列距对宽体符号是失效的
        # （STM32F103C8T6 符号 170×250、OLED 模块更宽，270×160 的格子装不下，
        #   放上去直接触发 OBJECTOUTSIDESHEET）。改由 EDA 侧先取 lib_Symbol.getGeometry
        # 的 fullBBox 真实占位，再按行装箱，见模板的「阶段 2：按真实尺寸装箱」。
        devices = [
            {
                "ref": b["ref"],
                "key": self._search_key(b),
                # 封装必须一起传：只按名字搜会把电位器当电阻、把直插灯珠当 0805
                "pkg": b.get("package"),
                # 立创定位三件套：编号优先，料号次之，值和耐压用于落地前自校验
                "lcsc": b.get("lcsc"),
                "pin": b.get("lcsc_pn"),
                "value": b.get("value"),
                "minV": b.get("min_v"),
            }
            for b in bom
        ]

        cfg = {
            "name": friendly,
            "desc": f"{spec.title}（wish2hw 自动生成）",
            # 用正斜杠：实测 EDA 侧对反斜杠拼接的目录串返回 false，正斜杠稳定可写
            "outDir": out_dir.as_posix(),
            "devices": devices,
            # 接线走「网表注入 + 自研网格对齐布线」：先注入 位号+引脚名 -> 网络名 定住网络归属，
            # 再读回每个引脚的绝对坐标，由 wish2hw/router.js 算正交折线并逐网络写回。
            # routeMode='auto' 时退回 EDA 的 autoRouting（只用于对照实验）。
            "netRules": net_rules,
            # 推断层：模板规则为空时启用。topology 用来覆盖"证据不足"的情形（buck|boost|linear）
            "infer": {"enabled": bool(infer), "topology": topology or None,
                      "templateRules": len(net_rules)},
            "routeMode": route_mode,
            # 自愈开关：引脚复核发现错接后，删掉污染源并重画（--no-repair 可关）
            "repair": bool(repair),
            # 故障注入（自测用）：{"ref":"U1","pinNumber":"1","net":"VOUT"}
            "fault": fault or None,
            # 原理图网格 5 单位（0.05in）；A4 横向约 1169×826
            "grid": 5,
            "stub": import_stub,
            "page": {"w": 1169, "h": 826},
            "files": [
                {"name": "bom.csv", "text": self._bom_csv(bom)},
                {"name": "eda_project.json", "text": json.dumps({
                    "generated_at": stamp,
                    "generator": "wish2hw",
                    "friendly_name": friendly,
                    "project_name": proj_name,
                    "board_type": spec.board_type,
                    "bom_items": len(bom),
                    "devices_to_place": len(devices),
                }, ensure_ascii=False, indent=2)},
            ],
        }
        code = (_JS_TEMPLATE
                .replace("%CONFIG%", json.dumps(cfg, ensure_ascii=False))
                .replace("%ROUTER%", _ROUTER_JS)
                .replace("%INFER%", _INFER_JS)
                .replace("%REPAIR%", _REPAIR_JS))

        sid = self.open_session(headless=True)
        try:
            # 无界面会话打开后需要一小段初始化时间（渲染进程与用户上下文）
            time.sleep(3)
            result = self.invoke(sid, code, timeout=180)
        finally:
            self.close_session(sid)

        if result.get("error"):
            raise BackendError(f"EDA 侧执行失败（stage={result.get('stage')}）：{result['error']}")

        written = result.get("written") or []
        failed = [w for w in written if not w.get("ok")]
        if failed and len(failed) == len(written):
            # EDA 侧全数写失败不影响本工具交付（Python 已写入同目录），如实标注即可
            pass

        placed = result.get("placed") or []
        placed_ok = [p for p in placed if p.get("ok")]
        placed_fail = [p for p in placed if not p.get("ok")]
        return {
            "backend": "lceda",
            "simulated": False,
            "session": sid,
            "project_uuid": result.get("projectUuid"),
            "project_name": proj_name,
            "friendly_name": friendly,
            "schematic_uuid": result.get("schematicUuid"),
            "schematic_name": result.get("schematicName"),
            "page_name": result.get("pageName"),
            "steps": result.get("steps"),
            "written": written,
            "placed_count": len(placed_ok),
            "planned_count": len(devices),
            "placed": placed,
            "layout": result.get("layout"),
            "layout_warn": result.get("layoutWarn") or [],
            "symbols_resolved": result.get("symbolsResolved"),
            "symbols_total": result.get("symbolsTotal"),
            "symbol_geo_error": result.get("symbolGeoErr"),
            "lcsc_resolved": [
                {"ref": p.get("ref"), "lcsc": p.get("lcsc"), "route": p.get("route"),
                 "device": p.get("device"), "value_found": p.get("value_found"),
                 "footprint": p.get("footprint"), "part_class": p.get("part_class"),
                 "voltage": p.get("voltage"), "pkg_matched": p.get("pkg_matched")}
                for p in placed_ok
            ],
            "route_stats": result.get("routeStats") or {},
            "lcsc_mismatch": result.get("lcscMismatch") or [],
            "lcsc_param_miss": result.get("lcscParamMiss") or [],
            "lcsc_error": result.get("lcscErr"),
            "voltage_unverified": [
                {"ref": p.get("ref"), "lcsc": p.get("lcsc"), "device": p.get("device"),
                 "need_v": p.get("min_v")}
                for p in placed_ok if p.get("volt_unverified")
            ],
            "placed_failed": [
                {"ref": p.get("ref"), "key": p.get("key"), "err": p.get("err")}
                for p in placed_fail
            ],
            "wires": result.get("wires") or [],
            "wire_count": result.get("wireCount"),
            "wire_ids": result.get("wireIds"),
            "wires_off_grid": result.get("wiresOffGridPoints"),
            "wires_by_net": result.get("wiresByNet") or {},
            "wire_nets": result.get("wireNets") or [],
            "rule_nets": result.get("ruleNets") or [],
            "unwired_refs": unwired,
            "net_rules_applied": result.get("netRulesApplied"),
            "net_rules_missed": result.get("netRulesMissed") or [],
            "route_mode": result.get("routeMode") or route_mode,
            "route_plan": result.get("routePlan"),
            "routes_added": result.get("routesAdded"),
            "routes_planned": result.get("routesPlanned"),
            "route_label_only": result.get("routeLabelOnly"),
            "route_add_err": result.get("routeAddErr") or [],
            "repair": result.get("repair"),
            "fault_injected": result.get("faultInjected"),
            # 规则推断（模板认不出主芯片时才有内容）
            "inferred_rules": result.get("inferredRules"),
            "infer_report": result.get("inferReport") or [],
            "infer_orphans": result.get("inferOrphans") or [],
            "infer_gaps": result.get("inferGaps") or [],
            "infer_error": result.get("inferErr"),
            "pin_check": result.get("pinCheck"),
            "pin_check_error": result.get("pinCheckErr"),
            "pin_nets": result.get("pinNets") or {},
            "flags_added": result.get("flagsAdded"),
            "flags_planned": result.get("flagsPlanned"),
            "flag_added": result.get("flagAdded") or [],
            "flag_err": result.get("flagErr") or [],
            "flag_anchors": result.get("flagAnchors"),
            "flag_nets": sorted({f.get("net") for f in (result.get("flagAdded") or []) if f.get("net")}),
            "labels_added": result.get("labelsAdded"),
            "label_added": result.get("labelAdded") or [],
            "label_err": result.get("labelErr") or [],
            "geo_comps": result.get("geoComps"),
            "geo_missed": result.get("geoMissed") or [],
            "auto_routed": result.get("autoRouted"),
            "auto_route_error": result.get("autoRouteErr"),
            "netlist_error": result.get("netlistErr"),
            "designator_map": result.get("designatorMap") or {},
            "pkg_mismatch": [
                {"ref": p.get("ref"), "key": p.get("key"),
                 "device": p.get("device"), "footprint": p.get("footprint"),
                 "expected": p.get("pkg_expected")}
                for p in placed_ok if p.get("pkg_matched") is False
            ],            "drc": result.get("drc"),
            "drc_raw": result.get("drcRaw") or [],
            "drc_error": result.get("drcErr"),
            "eda_bom": result.get("edaBom"),
            "eda_bom_note": None if result.get("edaBom") else
                            "EDA 侧未导出 BOM（通常因原理图内没有元件）",
            "wiring_note": (
                f"注入 {result.get('netRulesApplied') or 0} 个引脚网络后，"
                + (f"自研布线器画 {result.get('routesAdded') or 0} 条短线"
                   f"（计划 {result.get('routesPlanned') or 0} 条，全部顶点吸附 5 网格）、"
                   + (f"{result.get('routeLabelOnly')} 处就地贴标签、"
                      if result.get("routeLabelOnly") else "")
                   + f"网络符号 {result.get('flagsAdded') or 0} 个、"
                   f"网络标签 {result.get('labelsAdded') or 0} 个"
                   if (result.get("routeMode") or "own") == "own" else
                   f"EDA 自动布线生成 {result.get('wireCount') or 0} 条导线")
            ) if result.get("autoRouted") else
            "网表注入或布线未生效，详见 netlist_error / auto_route_error / route_add_err",
            "note": "工程、原理图、元件均为 EDA 真实对象；bom.csv 由本工具选型结果生成。",
        }

    @staticmethod
    def _bom_csv(bom: list[dict[str, Any]]) -> str:
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["序号", "位号", "型号/值", "器件", "封装", "立创编号",
                    "数量", "单价(元)", "选型理由"])
        for b in bom:
            w.writerow([b["idx"], b["ref"], b["value"], b["part"], b["package"],
                        b.get("lcsc") or "", b["qty"], f"{b['unit_price']:.2f}",
                        b.get("reason", "")])
        return buf.getvalue()


if __name__ == "__main__":  # 手工探测入口
    info = LcedaBackend().probe()
    print(json.dumps(info, ensure_ascii=False, indent=2))
