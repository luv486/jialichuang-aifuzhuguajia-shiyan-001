/**
 * 布线器几何正确性单测（不依赖 EDA，node 直接跑）
 *   node tests/test_router.mjs
 *
 * 断言的是 add / createNetFlag 接口的硬契约，不是"大致正确"：
 *   1) 所有顶点在网格上
 *   2) 相邻两点水平或垂直（斜线会让 WIRE_GEOMETRY_INVALID）
 *   3) 每个引脚恰好落在折线上一次
 *   4) 元件包围盒不被穿越（属主元件的逃逸段除外）
 *   5) 电源网络（GND/VCC 类）不长线串联，而是短线 + 网络符号；符号锚点严格等于短线端点
 *   6) 符号朝向必须朝外（rotation 0/90/180/270 = 上/左/下/右），且不压到元件本体
 */
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const src = fs.readFileSync(path.join(here, '..', 'wish2hw', 'router.js'), 'utf8');
const WISH2HW_ROUTER = (new Function(src + '\nreturn WISH2HW_ROUTER;'))();

const GRID = 5;
let failures = 0;
const check = (cond, msg) => {
  if (!cond) { console.error('  FAIL ' + msg); failures++; }
};

// 真实引脚几何（v4.1.126 实测采集）：MT3608 放 (300,300)、0402 电阻放 (500,300)
// bbox 是符号库给的 bodyBBox 绝对坐标（不含引脚），真实链路由 lib_Symbol.getGeometry 提供；
// 少了它 dirOf 只能退回"相对中心"，四边出脚的符号会判错朝向。
const mt3608 = (x, y) => ({
  ref: 'U1', x, y,
  bbox: { x1: x - 25, y1: y - 12, x2: x + 25, y2: y + 12 },
  pins: [
    { pinNumber: '1', pinName: 'SW',  x: x - 40, y: y + 10 },
    { pinNumber: '2', pinName: 'GND', x: x - 40, y: y },
    { pinNumber: '3', pinName: 'FB',  x: x - 40, y: y - 10 },
    { pinNumber: '4', pinName: 'EN',  x: x + 40, y: y - 10 },
    { pinNumber: '5', pinName: 'IN',  x: x + 40, y: y },
    { pinNumber: '6', pinName: 'NC',  x: x + 40, y: y + 10 },
  ],
});
const res0402 = (ref, x, y) => ({
  ref, x, y,
  bbox: { x1: x - 15, y1: y - 5, x2: x + 15, y2: y + 5 },
  pins: [
    { pinNumber: '2', pinName: '2', x: x + 20, y },
    { pinNumber: '1', pinName: '1', x: x - 20, y },
  ],
});
const cap0402 = (ref, x, y) => res0402(ref, x, y);

// 相邻三脚同网络：模拟 STM32 的 VSS_1/2/3，验证会连成一条短线只收一个符号
const mcu = (x, y) => ({
  ref: 'U2', x, y,
  bbox: { x1: x - 30, y1: y - 15, x2: x + 30, y2: y + 25 },
  pins: [
    { pinNumber: '1', pinName: 'VSS_1', x: x - 40, y: y - 10 },
    { pinNumber: '2', pinName: 'VSS_2', x: x - 40, y: y },
    { pinNumber: '3', pinName: 'VSS_3', x: x - 40, y: y + 10 },
    { pinNumber: '4', pinName: 'VDD',   x: x - 40, y: y + 20 },
  ],
});

const components = [
  mt3608(300, 300),
  res0402('R1', 500, 300),
  cap0402('C1', 500, 400),
  res0402('R2', 700, 300),
  mcu(900, 400),
];

const nets = [
  { net: 'VIN',  pins: [{ ref: 'U1', pinNumber: '5' }, { ref: 'C1', pinNumber: '1' }] },
  { net: 'SW',   pins: [{ ref: 'U1', pinNumber: '1' }, { ref: 'R1', pinNumber: '1' }] },
  { net: 'FB',   pins: [{ ref: 'U1', pinNumber: '3' }, { ref: 'R1', pinNumber: '2' }, { ref: 'R2', pinNumber: '1' }] },
  // GND 跨四个元件：U2 的相邻三脚连成一条线收一个符号，其余引脚符号直接落在引脚上
  { net: 'GND',  pins: [
    { ref: 'U1', pinNumber: '2' }, { ref: 'C1', pinNumber: '2' }, { ref: 'R2', pinNumber: '2' },
    { ref: 'U2', pinNumber: '1' }, { ref: 'U2', pinNumber: '2' }, { ref: 'U2', pinNumber: '3' }] },
  // 电源轨：单脚也要有符号（以前单脚网络会因为 <2 被跳过，等于没接线）
  { net: '3V3',  pins: [{ ref: 'U2', pinNumber: '4' }] },
];

const res = WISH2HW_ROUTER.planRoutes({
  components: JSON.parse(JSON.stringify(components)),
  nets, grid: GRID, stub: 20,
});

const flagStats = res.stats;
console.log(`布线 ${res.stats.routed} 条折线 / ${res.stats.points} 个顶点；` +
            `电源网 ${flagStats.flagNets} 个 → 网络符号 ${flagStats.flags} 个`);
if (res.skipped.length) console.log('提示：', res.skipped);

const pinIndex = {};
for (const c of components) for (const p of c.pins) pinIndex[`${c.ref}.${p.pinNumber}`] = [p.x, p.y];

// ---- 1. 折线几何 ----
for (const r of res.routes) {
  const pts = r.points;
  const tag = `[${r.net}]`;
  check(pts.length >= 2, `${tag} 折线至少两个点`);

  for (const [x, y] of pts) {
    check(Number.isFinite(x) && Number.isFinite(y), `${tag} 坐标是有限数`);
    check(Math.abs(x - Math.round(x / GRID) * GRID) < 1e-9, `${tag} x=${x} 在网格上`);
    check(Math.abs(y - Math.round(y / GRID) * GRID) < 1e-9, `${tag} y=${y} 在网格上`);
  }
  for (let i = 0; i < pts.length - 1; i++) {
    const [x1, y1] = pts[i], [x2, y2] = pts[i + 1];
    check(x1 === x2 || y1 === y2, `${tag} 第${i}段 (${x1},${y1})->(${x2},${y2}) 不是正交段`);
    check(!(x1 === x2 && y1 === y2), `${tag} 第${i}段 零长度`);
  }
}

// ---- 2. 引脚覆盖 ----
// 信号网络：每条折线自己覆盖全部引脚；电源网络：允许"引脚上直接放符号"而不画线
const isFlagNet = (net) => !!WISH2HW_ROUTER.flagKindOf(net);
for (const n of nets) {
  if (isFlagNet(n.net)) continue;
  for (const want of n.pins) {
    const key = `${want.ref}.${want.pinNumber}`;
    const xy = pinIndex[key];
    const rs = res.routes.filter((r) => r.net === n.net);
    let occ = 0;
    for (const r of rs) occ += r.points.filter(([x, y]) => x === xy[0] && y === xy[1]).length;
    check(occ === 1, `[${n.net}] 引脚 ${key}(${xy}) 在折线上出现 ${occ} 次（应为 1）`);
  }
}

// ---- 3. 电源网络：每个引脚一段短线，符号必须落在线端 ----
// "同网络只能 add 一次"是**源数据层 add** 的限制；现在走业务层 create，
// 同名但不相接的线各成一组（probe_same 实测），所以可以每个引脚都引一段。
for (const n of nets) {
  if (!isFlagNet(n.net)) continue;
  const rs = res.routes.filter((r) => r.net === n.net);
  for (const r of rs) {
    check(r.points.length <= 8, `[${n.net}] 电源折线有 ${r.points.length} 个顶点（应是一串相邻脚 + 一段引出）`);
    const last = r.points[r.points.length - 1];
    const has = res.flags.some((f) => f.net === n.net && f.x === last[0] && f.y === last[1]);
    check(has, `[${n.net}] 折线末端 (${last}) 没有对应的网络符号`);
  }
  // 每个引脚要么在折线上，要么脚上正好有一个符号
  for (const want of n.pins) {
    const key = `${want.ref}.${want.pinNumber}`;
    const xy = pinIndex[key];
    const onRoute = rs.some((r) => r.points.some(([x, y]) => x === xy[0] && y === xy[1]));
    const hasFlag = res.flags.some((f) => f.net === n.net && f.x === xy[0] && f.y === xy[1]);
    check(onRoute || hasFlag, `[${n.net}] 引脚 ${key}(${xy}) 既不在折线上也没有符号`);
  }
}
for (const f of res.flags) {
  check([0, 90, 180, 270].includes(f.rotation), `[${f.net}] rotation=${f.rotation} 非法`);
  const anchored = res.routes.some((r) => {
    if (r.net !== f.net) return false;
    const last = r.points[r.points.length - 1];
    return last[0] === f.x && last[1] === f.y;
  }) || Object.values(pinIndex).some(([x, y]) => x === f.x && y === f.y);
  check(anchored, `[${f.net}] 符号 (${f.x},${f.y}) 既不在折线末端也不在引脚上`);
}

// ---- 4. 符号朝向朝外，且不压元件本体 ----
// 用本体框（bbox）判定，不能用"引脚范围+2"——引脚本身在体外，符号贴在引脚上必然与之相交
const boxOfComp = (c) => c.bbox || (() => {
  const xs = c.pins.map((p) => p.x), ys = c.pins.map((p) => p.y);
  return { x1: Math.min(...xs) - 2, y1: Math.min(...ys) - 2, x2: Math.max(...xs) + 2, y2: Math.max(...ys) + 2 };
})();
const compBoxes = components.map((c) => ({ ref: c.ref, ...boxOfComp(c) }));
for (const f of res.flags) {
  const size = f.kind === 'pwr' ? { len: 12, hw: 6 } : { len: 20, hw: 10 };
  let b;
  if (f.rotation === 0) b = { x1: f.x - size.hw, y1: f.y - size.len, x2: f.x + size.hw, y2: f.y };
  else if (f.rotation === 180) b = { x1: f.x - size.hw, y1: f.y, x2: f.x + size.hw, y2: f.y + size.len };
  else if (f.rotation === 90) b = { x1: f.x - size.len, y1: f.y - size.hw, x2: f.x, y2: f.y + size.hw };
  else b = { x1: f.x, y1: f.y - size.hw, x2: f.x + size.len, y2: f.y + size.hw };

  for (const cb of compBoxes) {
    const hit = b.x1 < cb.x2 && cb.x1 < b.x2 && b.y1 < cb.y2 && cb.y1 < b.y2;
    check(!hit, `[${f.net}] 符号矩形压到了 ${cb.ref} 本体`);
  }
  check(b.x1 >= 0 && b.x2 <= 1169 && b.y1 >= 0 && b.y2 <= 826,
    `[${f.net}] 符号矩形越出图纸 (${b.x1},${b.y1})-(${b.x2},${b.y2})`);
}

// ---- 5. 相邻三脚同网络只收一个符号 ----
const u2gnd = res.routes.filter((r) => r.net === 'GND' && r.points.some(([x]) => x === 860));
check(u2gnd.length === 1, `U2 相邻三脚应连成 1 条短线，实际 ${u2gnd.length} 条`);
const u2flags = res.flags.filter((f) => f.net === 'GND' && f.x < 880 && f.x > 800);
check(u2flags.length === 1, `U2 相邻三脚应只收 1 个地符号，实际 ${u2flags.length} 个`);

// ---- 6. 跨网络共线重叠 ----
const segs = [];
for (const r of res.routes) {
  for (let i = 0; i < r.points.length - 1; i++) {
    segs.push({ net: r.net, a: r.points[i], b: r.points[i + 1] });
  }
}
let overlap = 0;
for (let i = 0; i < segs.length; i++) {
  for (let j = i + 1; j < segs.length; j++) {
    const s = segs[i], t = segs[j];
    if (s.net === t.net) continue;
    const hor = s.a[1] === s.b[1] && t.a[1] === t.b[1] && s.a[1] === t.a[1];
    const ver = s.a[0] === s.b[0] && t.a[0] === t.b[0] && s.a[0] === t.a[0];
    if (!hor && !ver) continue;
    const axis = hor ? 1 : 0;
    const lo = Math.max(Math.min(s.a[axis], s.b[axis]), Math.min(t.a[axis], t.b[axis]));
    const hi = Math.min(Math.max(s.a[axis], s.b[axis]), Math.max(t.a[axis], t.b[axis]));
    if (hi - lo > 0) overlap++;
  }
}
console.log(`跨网络共线重叠：${overlap} 处`);
check(overlap === 0, '不应存在跨网络共线重叠');

// ---- 7. 信号网络：一律"短线 + 同名标签"，不画引脚到引脚的长线 ----
// 起因：长线会互相压线并被 EDA 并组，整板网络名串成一个（实测 26 个引脚 20 个变成 COMP）。
// 标签即连通（probe_label2 验证）：两条互不相接的线挂同名标签后 net 都变成那个名字。
const labelOf = (r) => r.label;
for (const n of nets) {
  if (isFlagNet(n.net)) continue;
  const rs = res.routes.filter((r) => r.net === n.net);
  check(rs.length >= 1, `[${n.net}] 信号网一条短线都没有`);
  for (const r of rs) {
    check(r.kind === 'tag', `[${n.net}] 信号线 kind=${r.kind}（应为 tag）`);
    check(r.points.length <= 3, `[${n.net}] 信号线有 ${r.points.length} 个顶点（短线应 ≤3）`);
    const lab = labelOf(r);
    // 标签可以因"周边无空位"缺失，但只要有，就必须落在网格上并与线端重合
    if (Array.isArray(lab)) {
      const last = r.points[r.points.length - 1];
      check(lab[0] === last[0] && lab[1] === last[1], `[${n.net}] 标签锚点应与线端重合`);
      check(Math.abs(lab[0] - Math.round(lab[0] / GRID) * GRID) < 1e-9 &&
            Math.abs(lab[1] - Math.round(lab[1] / GRID) * GRID) < 1e-9, `[${n.net}] 标签锚点不在网格上`);
      // 锚点压到别的网络的引脚 = 直接把两个网络接一起
      for (const other of nets) {
        if (other.net === n.net) continue;
        for (const w of other.pins) {
          const xy = pinIndex[`${w.ref}.${w.pinNumber}`];
          check(!(xy[0] === lab[0] && xy[1] === lab[1]),
            `[${n.net}] 标签锚点落在别的网络 [${other.net}] 引脚 ${w.ref}.${w.pinNumber} 上`);
        }
      }
    }
  }
}
// 不同网络的标签锚点不能重合（同名才是同一网，异名重合会把两个网接起来）
const anchors = [];
for (const r of res.routes) if (r.label) anchors.push({ net: r.net, xy: r.label });
for (let i = 0; i < anchors.length; i++) {
  for (let j = i + 1; j < anchors.length; j++) {
    if (anchors[i].net === anchors[j].net) continue;
    check(!(anchors[i].xy[0] === anchors[j].xy[0] && anchors[i].xy[1] === anchors[j].xy[1]),
      `[${anchors[i].net}] 与 [${anchors[j].net}] 的标签锚点重合于 (${anchors[i].xy})`);
  }
}

if (failures) {
  console.error(`\n${failures} 项失败`);
  process.exit(1);
}
console.log('\n全部通过');
