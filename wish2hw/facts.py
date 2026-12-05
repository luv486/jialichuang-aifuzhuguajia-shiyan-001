"""器件事实导出器：把一颗真实器件导出成 AI 可读的结构化事实 JSON。

用途（AI 经验闭环的第 1 环）：
    新人换了一颗规则层没见过的芯片时，不要凭印象猜引脚。先用本模块把
    器件库里的**真实引脚名 + 库字段 + 符号几何**导成一份事实文件；这份
    文件是喂给 AI 提议"别名补丁 / 新器件归类"的唯一输入。

设计边界（很重要）：
    - 本模块只读器件库，**不改工程、不画线、不动在线生成链路**；
    - 导出的是事实（引脚、库字段、当前识别情况），不含任何接线决策；
    - 纯确定性：同一颗器件两次导出的引脚/字段完全一致。

CLI：
    python -m wish2hw --export-facts TPS563201
    python -m wish2hw --export-facts C116592 --out facts/tps563201.json
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .backends import BackendError, LcedaBackend

# 与在线链路共用同一份 rules_infer.js，避免两份逻辑漂移。
_RULES_JS = (Path(__file__).with_name("rules_infer.js")).read_text(encoding="utf-8")


# JS 侧脚本：取件 -> 读库字段 -> 读符号几何引脚 -> 调 WISH2HW_INFER.facts()
# 只读取件，不创建/打开工程，也不需要图页就绪，所以比生成链路轻得多。
_EXPORT_JS = r"""
const CFG = %CFG%;
const out = { ok:false, query: CFG.query, device:null, facts:null };
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const S = (v) => String(v === undefined || v === null ? '' : v);

%RULES%

try {
  let libUuid = null;
  try { libUuid = await eda.lib_LibrariesList.getSystemLibraryUuid(); }
  catch (e) { out.libErr = String((e && e.message) || e).slice(0, 150); }

  const searchRetry = async (kw, size) => {
    for (let k = 0; k < 6; k++) {
      let r = [];
      try { r = peelVal(await eda.lib_Device.search(kw, libUuid, undefined, undefined, size, 1)); }
      catch (e) { out.searchErr = String((e && e.message) || e).slice(0, 120); }
      const arr = Array.isArray(r) ? r : ((r && (r.list || r.devices)) || []);
      if (arr.length) return arr;
      await sleep(600);
    }
    return [];
  };

  const q = S(CFG.query).trim();
  let dev = null, route = null;
  // 立创编号优先：确定性最高
  if (/^C\d{4,}$/i.test(q)) {
    try {
      const r = peelVal(await eda.lib_Device.getByLcscIds([q.toUpperCase()], libUuid, true));
      const arr = Array.isArray(r) ? r : ((r && (r.list || r.devices)) || []);
      if (arr.length) { dev = arr[0]; route = 'lcsc'; }
    } catch (e) { out.lcscErr = String((e && e.message) || e).slice(0, 120); }
  }
  // 型号/关键词：搜索后挑名字最贴近的
  if (!dev && q) {
    const all = await searchRetry(q, 50);
    const want = q.toUpperCase();
    const exact = all.find((x) => S(x.name).toUpperCase() === want);
    const prefix = all.find((x) => S(x.name).toUpperCase().indexOf(want) === 0);
    dev = exact || prefix || all[0] || null;
    route = dev ? 'keyword' : null;
  }
  if (!dev) { out.error = '器件库里没有找到：' + q; return out; }

  const op = dev.otherProperty || {};
  const symUuid = S(op['Symbol']) || S(dev.symbolUuid) || S((dev.basic || {}).symbolUuid);
  let pins = [];
  let geoErr = null;
  if (symUuid) {
    try {
      const g = peelVal(await eda.lib_Symbol.getGeometry(symUuid, dev.libraryUuid || libUuid));
      pins = ((g && Array.isArray(g.pins)) ? g.pins : []).map((p) => ({
        pinNumber: S(p.pinNumber), pinName: S(p.pinName)
      }));
    } catch (e) { geoErr = String((e && e.message) || e).slice(0, 120); }
  } else {
    geoErr = '器件没有符号 UUID，无法读取真实引脚';
  }

  const meta = {
    ref: 'U1',
    part: S(dev.name),
    name: S(dev.name),
    lcsc: S(op['Supplier Part']),
    package: S(op['Supplier Footprint'] || dev.footprintName),
    manufacturerPart: S(op['Manufacturer Part']),
    function: S(op['Function']),
    topology: S(op['Topology']),
    desc: S(op['Description']),
    pins: pins
  };
  out.device = {
    name: meta.part, lcsc: meta.lcsc, package: meta.package,
    manufacturerPart: meta.manufacturerPart,
    symbolUuid: symUuid, libraryUuid: dev.libraryUuid || libUuid || null,
    class: S(op['JLCPCB Part Class']) || null,
    route: route, pinCount: pins.length
  };
  out.geometryError = geoErr;
  if (pins.length) {
    out.facts = WISH2HW_INFER.facts(meta);
    out.ok = true;
  } else {
    out.error = '取到了器件但读不到引脚几何，无法导出事实' + (geoErr ? '：' + geoErr : '');
  }
} catch (e) {
  out.error = String((e && e.message) || e).slice(0, 300);
}
return out;
"""


def export_facts(query: str, out_path: str | Path | None = None,
                 backend: LcedaBackend | None = None) -> dict[str, Any]:
    """导出一颗器件的事实 JSON。

    Args:
        query: 型号（TPS563201）或立创编号（C116592）。
        out_path: 落盘路径；不传则只返回字典不写文件。
        backend: 可注入的会话桥（便于测试）；默认新建一个 LcedaBackend。

    Returns:
        事实字典，含 device / facts / error 等字段。
    """
    if not query or not str(query).strip():
        raise BackendError("--export-facts 需要一个型号或立创编号")

    js = (_EXPORT_JS.replace("%CFG%", json.dumps({"query": str(query).strip()}, ensure_ascii=False))
                    .replace("%RULES%", _RULES_JS))

    be = backend or LcedaBackend()
    sid = be.open_session(headless=True)
    try:
        raw = be.invoke(sid, js, timeout=180)
    finally:
        be.close_session(sid)

    result: dict[str, Any] = dict(raw or {})
    result["query"] = str(query).strip()
    if out_path:
        p = Path(out_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        result["written_to"] = str(p.resolve())
    return result
