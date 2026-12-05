/**
 * wish2hw 自研网格对齐布线器（纯函数，无 EDA 依赖）
 *
 * 为什么不用 EDA 的 autoRouting：它自选通道坐标（实测 105.83 / 286.36 / 280.61），
 * 是两排引脚的中点，5 的倍数取中点必然产生 2.5 的偏移，
 * 于是每条走线的端点都落在网格外，DRC 报 NETOBJECTONGRID。
 * 本模块把全部顶点吸附到网格（默认 5 单位 = 0.05in），端点严格等于引脚坐标。
 *
 * 输出约定（对齐 SCH_SourcePrimitiveWire.add 的契约）：
 *   - 一个网络 = 一条连续折线 = 一次 add（= 一个 WIRE 组）
 *   - 相邻两点必须水平或垂直（不接受斜线）
 *   - 每个引脚都作为折线的端点出现且只出现一次（不跑回头路，避免共线重复段）
 *   - 连通性由端点精确重合保证，所以这里不做任何取整容差放水
 */
var WISH2HW_ROUTER = (function () {
  'use strict';

  var GRID = 5;
  var STUB = 20;          // 引脚逃逸段长度，必须 >= 元件半宽，且是 GRID 的倍数
  var MARGIN = 2;         // 元件包围盒外扩，避免导线贴边走
  var PAGE = { w: 1169, h: 826 };

  function snap(v, g) {
    g = g || GRID;
    return Math.round(v / g) * g;
  }
  function onGrid(v, g) {
    return Math.abs(v - snap(v, g || GRID)) < 1e-6;
  }
  function isHoriz(a, b) { return a[1] === b[1]; }
  function isVert(a, b) { return a[0] === b[0]; }

  /* ---------------- 几何：元件外框与引脚朝向 ---------------- */

  // 障碍框优先用符号库给的本体包围盒（bodyBBox 换算成绝对坐标）：
  // 它不含引脚伸出部分，正好是"导线不该穿过"的区域。拿不到时才退回引脚范围。
  function boxOf(comp) {
    if (comp.bbox && isFinite(comp.bbox.x1)) {
      return {
        x1: comp.bbox.x1, y1: comp.bbox.y1,
        x2: comp.bbox.x2, y2: comp.bbox.y2
      };
    }
    var xs = comp.pins.map(function (p) { return p.x; });
    var ys = comp.pins.map(function (p) { return p.y; });
    return {
      x1: Math.min.apply(null, xs) - MARGIN,
      y1: Math.min.apply(null, ys) - MARGIN,
      x2: Math.max.apply(null, xs) + MARGIN,
      y2: Math.max.apply(null, ys) + MARGIN
    };
  }

  // 引脚朝外方向。用"引脚相对本体框的越界量"判定，而不是相对中心的方向：
  // STM32F103C8T6 的 1 号脚在 (-85, 115)，本体框是 (-75..75, -125..125)，
  // 相对中心算出来 |dx|<|dy| 会误判成"朝下"，实际它是左侧水平伸出的。
  // 越界量判据：横向超出 10、纵向超出 0 -> 水平，这个判断对四边出脚的符号也成立。
  function dirOf(pin, comp) {
    var b = comp._box;
    var outX = Math.max(b.x1 - pin.x, pin.x - b.x2, 0);
    var outY = Math.max(b.y1 - pin.y, pin.y - b.y2, 0);
    if (outX > outY) return [pin.x < b.x1 ? -1 : 1, 0];
    if (outY > outX) return [0, pin.y < b.y1 ? -1 : 1];
    // 引脚没越出本体框（无 bodyBBox 时常见）：退回相对框中心的方向
    var cx = (b.x1 + b.x2) / 2, cy = (b.y1 + b.y2) / 2;
    var dx = pin.x - cx, dy = pin.y - cy;
    if (Math.abs(dx) >= Math.abs(dy)) return [dx >= 0 ? 1 : -1, 0];
    return [0, dy >= 0 ? 1 : -1];
  }

  function escapeOf(pin, dir) {
    // 只沿主轴移动，副轴保持引脚原值 -> 逃逸段严格正交
    if (dir[0]) return [snap(pin.x + dir[0] * STUB), pin.y];
    return [pin.x, snap(pin.y + dir[1] * STUB)];
  }

  /* ---------------- 几何：相交判定 ---------------- */

  function segHitsBox(a, b, box) {
    var lo, hi;
    if (a[1] === b[1]) {
      var y = a[1];
      if (y <= box.y1 || y >= box.y2) return false;
      lo = Math.min(a[0], b[0]); hi = Math.max(a[0], b[0]);
      return hi > box.x1 && lo < box.x2;
    }
    if (a[0] === b[0]) {
      var x = a[0];
      if (x <= box.x1 || x >= box.x2) return false;
      lo = Math.min(a[1], b[1]); hi = Math.max(a[1], b[1]);
      return hi > box.y1 && lo < box.y2;
    }
    return true; // 斜线一律视为冲突
  }

  // 两条同向线段是否有正长度重叠（异网络共线重叠是最该避免的脏东西）
  function segOverlap(a, b, c, d) {
    if (isHoriz(a, b) && isHoriz(c, d)) {
      if (a[1] !== c[1]) return 0;
      var lo = Math.max(Math.min(a[0], b[0]), Math.min(c[0], d[0]));
      var hi = Math.min(Math.max(a[0], b[0]), Math.max(c[0], d[0]));
      return hi - lo > 0 ? hi - lo : 0;
    }
    if (isVert(a, b) && isVert(c, d)) {
      if (a[0] !== c[0]) return 0;
      var lo2 = Math.max(Math.min(a[1], b[1]), Math.min(c[1], d[1]));
      var hi2 = Math.min(Math.max(a[1], b[1]), Math.max(c[1], d[1]));
      return hi2 - lo2 > 0 ? hi2 - lo2 : 0;
    }
    return 0;
  }

  /* ---------------- 单段走线：三折线（H-V-H 或 V-H-V） ---------------- */

  // 从已逃逸点 a 走到引脚 b（b 保留在折线上），末段必须沿 b 的朝外方向反向进入
  function linkTo(a, bPin, bDir, ctx) {
    var cands = [];
    if (bDir[0]) {
      // b 水平朝外：末段水平 -> midX 取 b 外侧
      var mx = snap(bPin.x + bDir[0] * STUB);
      cands.push([[mx, a[1]], [mx, bPin.y]]);
    } else {
      var my = snap(bPin.y + bDir[1] * STUB);
      cands.push([[a[0], my], [bPin.x, my]]);
    }
    // 备用形状：先走到对齐位再拐，用于首解被占时换路
    if (bDir[0]) {
      var mx2 = snap(bPin.x + bDir[0] * STUB * 2);
      cands.push([[mx2, a[1]], [mx2, bPin.y]]);
    } else {
      var my2 = snap(bPin.y + bDir[1] * STUB * 2);
      cands.push([[a[0], my2], [bPin.x, my2]]);
    }

    var best = null;
    for (var i = 0; i < cands.length; i++) {
      var mid = cands[i];
      // 起终点 y 相同时两个拐点会重合，去重避免零长度段（add 会跳过零长段但白白多一个顶点）
      var raw = [a, mid[0], mid[1], [bPin.x, bPin.y]];
      var pts = [raw[0]];
      for (var j = 1; j < raw.length; j++) {
        var prev = pts[pts.length - 1];
        if (raw[j][0] === prev[0] && raw[j][1] === prev[1]) continue;
        pts.push(raw[j]);
      }
      var cost = pathCost(pts, ctx, null);
      if (best === null || cost < best.cost) best = { pts: pts, cost: cost };
      if (cost === 0) break;
    }
    return best;
  }

  // 代价：穿元件重罚，异网共线重叠重罚，越界中罚，异网交叉轻罚
  function pathCost(pts, ctx, ownerRef) {
    var cost = 0;
    for (var i = 0; i < pts.length - 1; i++) {
      var a = pts[i], b = pts[i + 1];
      if (a[0] === b[0] && a[1] === b[1]) continue;
      if (!isHoriz(a, b) && !isVert(a, b)) return 1e6;
      for (var k = 0; k < ctx.boxes.length; k++) {
        var bx = ctx.boxes[k];
        if (ownerRef && bx.ref === ownerRef) continue;
        if (segHitsBox(a, b, bx)) cost += 1000;
      }
      for (var m = 0; m < ctx.taken.length; m++) {
        var t = ctx.taken[m];
        if (t.net === ctx.net) continue;
        cost += segOverlap(a, b, t.a, t.b) * 50;
      }
      // 越出图纸：新手的图跑出边框会被 DRC 判 OBJECTOUTSIDESHEET
      if (a[0] < 20 || b[0] < 20 || a[0] > PAGE.w - 20 || b[0] > PAGE.w - 20) cost += 300;
      if (a[1] < 20 || b[1] < 20 || a[1] > PAGE.h - 20 || b[1] > PAGE.h - 20) cost += 300;
    }
    return cost;
  }

  /* ---------------- 网络内定序：蛇形扫描，少跳行 ---------------- */

  function orderPins(items) {
    var rows = [];
    var sorted = items.slice().sort(function (p, q) {
      return p.esc[1] - q.esc[1] || p.esc[0] - q.esc[0];
    });
    for (var i = 0; i < sorted.length; i++) {
      var it = sorted[i];
      var hit = null;
      for (var r = 0; r < rows.length; r++) {
        if (Math.abs(rows[r].y - it.esc[1]) <= 2) { hit = rows[r]; break; }
      }
      if (hit) hit.items.push(it); else rows.push({ y: it.esc[1], items: [it] });
    }
    rows.sort(function (p, q) { return p.y - q.y; });
    var out = [];
    for (var j = 0; j < rows.length; j++) {
      rows[j].items.sort(function (p, q) { return p.esc[0] - q.esc[0]; });
      if (j % 2 === 1) rows[j].items.reverse();  // 蛇形：奇行反向，减少横向回流
      for (var k = 0; k < rows[j].items.length; k++) out.push(rows[j].items[k]);
    }
    return out;
  }

  /* ---------------- 主流程 ---------------- */

  function planRoutes(input) {
    var comps = input.components || [];
    var nets = input.nets || [];
    GRID = input.grid || 5;
    STUB = (input.stub || 20) - ((input.stub || 20) % GRID) || 20;
    if (input.page) PAGE = input.page;

    var byRef = {};
    var boxes = [];
    for (var i = 0; i < comps.length; i++) {
      var c = comps[i];
      if (!c.pins || !c.pins.length) continue;
      c._box = boxOf(c);
      byRef[c.ref] = c;
      boxes.push({ ref: c.ref, x1: c._box.x1, y1: c._box.y1, x2: c._box.x2, y2: c._box.y2 });
    }

    var taken = [];
    var routes = [];
    var skipped = [];
    var stats = { nets: 0, routed: 0, points: 0, offGridPins: 0, blockedSegs: 0 };

    for (var n = 0; n < nets.length; n++) {
      var net = nets[n];
      stats.nets++;
      var items = [];
      for (var p = 0; p < (net.pins || []).length; p++) {
        var want = net.pins[p];
        var comp = byRef[want.ref];
        if (!comp) { skipped.push(net.net + ':' + want.ref + '/' + want.pinNumber + '（元件未放置）'); continue; }
        var pin = null;
        for (var q = 0; q < comp.pins.length; q++) {
          if (String(comp.pins[q].pinNumber) === String(want.pinNumber)) { pin = comp.pins[q]; break; }
        }
        if (!pin) { skipped.push(net.net + ':' + want.ref + '/' + want.pinNumber + '（引脚不存在）'); continue; }
        // 引脚不在网格上就没法既连通又对齐：报出来，交给上层劝用户改布局
        if (!onGrid(pin.x) || !onGrid(pin.y)) {
          stats.offGridPins++;
          skipped.push(net.net + ':' + want.ref + '/' + want.pinNumber +
            '（引脚坐标 ' + pin.x + ',' + pin.y + ' 不在 ' + GRID + ' 网格上）');
          continue;
        }
        var dir = dirOf(pin, comp);
        items.push({ ref: want.ref, pin: pin, dir: dir, esc: escapeOf(pin, dir) });
      }
      if (items.length < 2) { continue; }
      items = orderPins(items);

      var ctx = { boxes: boxes, taken: taken, net: net.net };
      var pts = [items[0].esc.slice()];
      // 第一段：从首个引脚的逃逸点回到该引脚本身（折线起点落在引脚上）
      pts.unshift([items[0].pin.x, items[0].pin.y]);
      var ok = true;
      for (var k = 1; k < items.length; k++) {
        var r = linkTo(pts[pts.length - 1], items[k].pin, items[k].dir, ctx);
        if (!r) { ok = false; break; }
        if (r.cost >= 1000) stats.blockedSegs++;
        for (var z = 1; z < r.pts.length; z++) pts.push(r.pts[z]);
      }
      if (!ok || pts.length < 2) { skipped.push(net.net + '（无可行走线）'); continue; }

      // 记录占用：同网络内部不判重叠，跨网络才判
      for (var s = 0; s < pts.length - 1; s++) {
        var a = pts[s], b = pts[s + 1];
        if (a[0] === b[0] && a[1] === b[1]) continue;
        taken.push({ net: net.net, a: a, b: b });
      }
      stats.routed++;
      stats.points += pts.length;
      routes.push({ net: net.net, points: pts, pinCount: items.length });
    }

    return { routes: routes, skipped: skipped, stats: stats, grid: GRID };
  }

  return { planRoutes: planRoutes, snap: snap, onGrid: onGrid, _grid: function () { return GRID; } };
})();
