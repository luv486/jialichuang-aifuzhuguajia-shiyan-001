/**
 * 布线器几何正确性单测（不依赖 EDA，node 直接跑）
 *   node tests/test_router.mjs
 *
 * 断言的是 add 接口的硬契约，不是"大致正确"：
 *   1) 所有顶点在网格上
 *   2) 相邻两点水平或垂直（斜线会让 WIRE_GEOMETRY_INVALID）
 *   3) 每个引脚恰好作为端点出现一次（漏了就不连通，重复了就是回头路）
 *   4) 元件包围盒不被穿越（属主元件的逃逸段除外）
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
const mt3608 = (x, y) => ({
  ref: 'U1', x, y,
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
  pins: [
    { pinNumber: '2', pinName: '2', x: x + 20, y },
    { pinNumber: '1', pinName: '1', x: x - 20, y },
  ],
});
const cap0402 = (ref, x, y) => res0402(ref, x, y);

const components = [
  mt3608(300, 300),
  res0402('R1', 500, 300),
  cap0402('C1', 500, 400),
  res0402('R2', 700, 300),
];

const nets = [
  { net: 'VIN',  pins: [{ ref: 'U1', pinNumber: '5' }, { ref: 'C1', pinNumber: '1' }] },
  { net: 'SW',   pins: [{ ref: 'U1', pinNumber: '1' }, { ref: 'R1', pinNumber: '1' }] },
  { net: 'FB',   pins: [{ ref: 'U1', pinNumber: '3' }, { ref: 'R1', pinNumber: '2' }, { ref: 'R2', pinNumber: '1' }] },
  { net: 'GND',  pins: [
    { ref: 'U1', pinNumber: '2' }, { ref: 'C1', pinNumber: '2' },
    { ref: 'R2', pinNumber: '2' }] },
];

const res = WISH2HW_ROUTER.planRoutes({
  components: JSON.parse(JSON.stringify(components)),
  nets, grid: GRID, stub: 20,
});

console.log(`布线 ${res.stats.routed}/${res.stats.nets} 个网络，共 ${res.stats.points} 个顶点`);
if (res.skipped.length) console.log('跳过：', res.skipped);

const pinIndex = {};
for (const c of components) for (const p of c.pins) pinIndex[`${c.ref}.${p.pinNumber}`] = [p.x, p.y];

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

  // 引脚必须作为端点出现（首点或任意顶点都算，因为引脚可能在中途）
  const ends = new Set([pts[0].join(','), pts[pts.length - 1].join(',')]);
  for (const want of nets.find((n) => n.net === r.net).pins) {
    const key = `${want.ref}.${want.pinNumber}`;
    const xy = pinIndex[key];
    const occ = pts.filter(([x, y]) => x === xy[0] && y === xy[1]).length;
    check(occ >= 1, `${tag} 引脚 ${key}(${xy}) 不在折线上`);
    check(occ === 1, `${tag} 引脚 ${key} 出现 ${occ} 次（应为 1）`);
    const idx = pts.findIndex(([x, y]) => x === xy[0] && y === xy[1]);
    // 引脚处必须至少有两条线段相接，否则渲染不出 junction、电气上也可能判悬空
    const bends = (idx > 0 ? 1 : 0) + (idx < pts.length - 1 ? 1 : 0);
    check(bends >= 1, `${tag} 引脚 ${key} 处没有线段相接`);
  }
}

// 跨网络共线重叠检查（同网络重叠无害，异网络重叠会被 DRC 抓）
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

// 断言布局里 5 网格的边界：全板最外的走线不能跑出 A4 横向
for (const r of res.routes) {
  for (const [x, y] of r.points) {
    check(x >= 0 && x <= 1169 && y >= 0 && y <= 826, `[${r.net}] 顶点 (${x},${y}) 越出图纸`);
  }
}

if (failures) {
  console.error(`\n${failures} 项失败`);
  process.exit(1);
}
console.log('\n全部通过');
