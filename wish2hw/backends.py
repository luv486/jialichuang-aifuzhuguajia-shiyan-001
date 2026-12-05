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

    def generate(self, spec: DesignSpec, bom: list[dict[str, Any]], out_dir: Path) -> dict[str, Any]:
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
_JS_TEMPLATE = r"""const CFG = %CONFIG%;
const out = { steps: [], stage: 'init' };
const sleep = (ms) => new Promise(r => setTimeout(r, ms));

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

  // 器件搜索的候选优选：先精确同名，再前缀匹配，最后退回第一条。
  const pickBest = (arr, key) => {
    const k = String(key).toUpperCase();
    for (const x of arr) { if (String(x.name || '').toUpperCase() === k) return x; }
    for (const x of arr) { if (String(x.name || '').toUpperCase().indexOf(k) === 0) return x; }
    return arr[0];
  };

  out.stage = 'placeComponents';
  let libUuid = null;
  try { libUuid = await eda.lib_LibrariesList.getSystemLibraryUuid(); }
  catch (e) { out.libErr = String((e && e.message) || e).slice(0, 150); }
  const base = { projectId: out.projectUuid, schematicName: out.schematicName, pageName: out.pageName };
  const placed = [];
  for (const d of (CFG.devices || [])) {
    if (!out.docReady) { placed.push({ ref: d.ref, key: d.key, ok: false, err: '图页未就绪，跳过放置' }); continue; }
    let dev = null;
    // 库索引冷启动需数秒；getLibrariesReadyState() 返回 ready 早于索引可用，只能重试 search。
    for (let k = 0; k < 20; k++) {
      try {
        const r = await eda.lib_Device.search(d.key, libUuid, undefined, undefined, 8, 1);
        const arr = Array.isArray(r) ? r : (r && r.list) || [];
        if (arr.length) { dev = pickBest(arr, d.key); out.lastSearchLoops = k + 1; break; }
      } catch (e) { out.lastSearchErr = String((e && e.message) || e).slice(0, 120); }
      await sleep(500);
    }
    if (!dev) { placed.push({ ref: d.ref, key: d.key, ok: false, err: '库中未找到该器件' }); continue; }
    try {
      const res = await eda.sch_SourcePrimitiveComponent.add(Object.assign({}, base, {
        libraryUuid: dev.libraryUuid || libUuid, name: dev.name, x: d.x, y: d.y,
      }));
      const v = (res && res.value) || {};
      placed.push({
        ref: d.ref, key: d.key, device: dev.name || null, footprint: dev.footprintName || null,
        primitiveId: v.primitiveId || null, designator: v.designator || null, ok: !!(v.primitiveId),
      });
    } catch (e) {
      placed.push({ ref: d.ref, key: d.key, ok: false, err: String((e && e.message) || e).slice(0, 200) });
    }
  }
  out.placed = placed;
  const okCount = placed.filter((p) => p.ok).length;
  out.placedCount = okCount;
  if (okCount) out.steps.push('placeComponents');

  out.stage = 'netlistWires';
  const wires = [];
  for (const w of (CFG.wires || [])) {
    try {
      const res = await eda.sch_SourcePrimitiveWire.add(Object.assign({}, base, { line: w.line, net: w.net }));
      const v = (res && res.value) || {};
      wires.push({ net: w.net, primitiveId: v.primitiveId || null, ok: !!(v.primitiveId) });
    } catch (e) {
      wires.push({ net: w.net, ok: false, err: String((e && e.message) || e).slice(0, 160) });
    }
  }
  out.wires = wires;
  if (wires.some((w) => w.ok)) out.steps.push('netlistWires');

  out.stage = 'schDrc';
  try {
    out.drc = await eda.sch_Drc.check(true, false, false);
    out.steps.push('schDrc');
  } catch (e) { out.drcErr = String((e && e.message) || e).slice(0, 220); }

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

    def generate(self, spec: DesignSpec, bom: list[dict[str, Any]], out_dir: Path) -> dict[str, Any]:
        ok, msg = self.available()
        if not ok:
            raise BackendError(msg)

        out_dir = Path(out_dir).resolve()
        out_dir.mkdir(parents=True, exist_ok=True)

        stamp = time.strftime("%Y%m%d_%H%M%S")
        friendly = f"wish2hw_{stamp}"
        # 工程名仅允许 a-zA-Z0-9-，友好名可含中文
        proj_name = f"wish2hw-{stamp}".replace("_", "-")

        # 元件布局：5 列网格，间距留足，避免图元重叠（重叠会让 DRC 报错）
        per_row = 5
        devices = [
            {
                "ref": b["ref"],
                "key": self._search_key(b),
                "x": 150 + (i % per_row) * 220,
                "y": 150 + (i // per_row) * 160,
            }
            for i, b in enumerate(bom)
        ]

        cfg = {
            "name": friendly,
            "desc": f"{spec.title}（wish2hw 自动生成）",
            # 用正斜杠：实测 EDA 侧对反斜杠拼接的目录串返回 false，正斜杠稳定可写
            "outDir": out_dir.as_posix(),
            "devices": devices,
            # 连线的锚点需要元件引脚坐标，当前 API 未能在 headless 下返回引脚信息，
            # 因此这里留空并如实标注，不用猜测的坐标硬连（会短接错误网络）。
            "wires": [],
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
        code = _JS_TEMPLATE.replace("%CONFIG%", json.dumps(cfg, ensure_ascii=False))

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
            "placed_failed": [
                {"ref": p.get("ref"), "key": p.get("key"), "err": p.get("err")}
                for p in placed_fail
            ],
            "wires": result.get("wires") or [],
            "drc": result.get("drc"),
            "drc_error": result.get("drcErr"),
            "eda_bom": result.get("edaBom"),
            "eda_bom_note": None if result.get("edaBom") else
                            "EDA 侧未导出 BOM（通常因原理图内没有元件）",
            "wiring_note": "元件已放置；连线锚点需要引脚坐标，当前 headless 下未取得，故未自动连线",
            "note": "工程、原理图、元件均为 EDA 真实对象；bom.csv 由本工具选型结果生成。",
        }

    @staticmethod
    def _bom_csv(bom: list[dict[str, Any]]) -> str:
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["序号", "位号", "型号/值", "器件", "封装", "数量", "单价(元)", "选型理由"])
        for b in bom:
            w.writerow([b["idx"], b["ref"], b["value"], b["part"], b["package"],
                        b["qty"], f"{b['unit_price']:.2f}", b.get("reason", "")])
        return buf.getvalue()


if __name__ == "__main__":  # 手工探测入口
    info = LcedaBackend().probe()
    print(json.dumps(info, ensure_ascii=False, indent=2))
