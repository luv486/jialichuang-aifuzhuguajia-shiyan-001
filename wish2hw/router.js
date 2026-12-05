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

  // 从已逃逸点 a 走到引脚 b（b 保留在折线上），末段必须沿 b 的朝外方向反向进入。
  // 只给"贴着引脚所在行"的三折线是不够的：元件排成一行时，那条直线必然压过
  // 中间所有元件的引脚，整板会被并成一个网络。所以再给一组"垂直绕行"的候选。
  function linkTo(a, bPin, bDir, ctx) {
    var cands = [];
    var offs = [STUB, STUB * 2, -STUB, -STUB * 2, STUB * 3, -STUB * 3];
    if (bDir[0]) {
      // b 水平朝外：末段水平 -> midX 取 b 外侧
      for (var s1 = 1; s1 <= 2; s1++) {
        var mx = snap(bPin.x + bDir[0] * STUB * s1);
        cands.push([[mx, a[1]], [mx, bPin.y]]);
        // 绕行：先垂直挪开，再水平过去，最后竖直到 b 的高度
        for (var o1 = 0; o1 < offs.length; o1++) {
          var oy = snap(a[1] + offs[o1]);
          cands.push([[a[0], oy], [mx, oy], [mx, bPin.y]]);
        }
      }
    } else {
      var my = snap(bPin.y + bDir[1] * STUB);
      cands.push([[a[0], my], [bPin.x, my]]);
      var my2 = snap(bPin.y + bDir[1] * STUB * 2);
      cands.push([[a[0], my2], [bPin.x, my2]]);
      for (var o2 = 0; o2 < offs.length; o2++) {
        var ox = snap(a[0] + offs[o2]);
        cands.push([[ox, a[1]], [ox, my], [bPin.x, my]]);
      }
    }

    var best = null;
    for (var i = 0; i < cands.length; i++) {
      var mid = cands[i];
      // 起终点 y 相同时两个拐点会重合，去重避免零长度段（add 会跳过零长段但白白多一个顶点）
      var raw = [a].concat(mid).concat([[bPin.x, bPin.y]]);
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

  // 正交段是否擦到某个点。导线压在别的网络的引脚上=直接短路，
  // 压在网络符号锚点上=并进那个全局网络，两种都必须重罚。
  function segHitsPoint(a, b, p, tol) {
    if (a[1] === b[1]) {
      if (Math.abs(p[1] - a[1]) > tol) return false;
      var lo = Math.min(a[0], b[0]), hi = Math.max(a[0], b[0]);
      return p[0] > lo - tol && p[0] < hi + tol;
    }
    if (a[0] === b[0]) {
      if (Math.abs(p[0] - a[0]) > tol) return false;
      var lo2 = Math.min(a[1], b[1]), hi2 = Math.max(a[1], b[1]);
      return p[1] > lo2 - tol && p[1] < hi2 + tol;
    }
    return true;
  }

  // 代价：穿元件重罚，压到别的网络的引脚/符号锚点重罚，异网共线重叠重罚，越界中罚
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
      // 别的网络的引脚 / 网络符号锚点：压上就是短路或并网
      for (var pz = 0; pz < (ctx.obstacles || []).length; pz++) {
        var ob = ctx.obstacles[pz];
        if (ob.net === ctx.net) continue;
        if (segHitsPoint(a, b, [ob.x, ob.y], 2)) cost += 1000;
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

  /* ---------------- 电源网络：网络符号（net flag） ---------------- */

  // 人画原理图的习惯：GND / VCC 这类电源网络不拉长线串全部引脚，而是每个引脚
  // 拉一小段短线、末端放一个同名符号（EDA 里同名符号即同一网络）。
  // 这比"一条长线穿过整张图"好看得多，也缩短了走线长度。
  var GND_RE = /^(A?GND|P?GND|D?GND|VSS|VSSA|0V)$/;
  var PWR_RE = /^(VCC|VDD|VDDA|VBUS|VBAT|VIN|VOUT|VREF|AVDD|DVDD|3V3|5V|12V|[0-9]+V[0-9]*)$/;

  function flagKindOf(net) {
    var n = String(net || '').toUpperCase().replace(/\s/g, '');
    if (!n) return null;
    if (GND_RE.test(n) || n.indexOf('GND') === 0) return 'gnd';
    if (PWR_RE.test(n) || /^V(CC|DD|BUS|BAT|IN|OUT)/.test(n)) return 'pwr';
    return null;
  }

  function flagTypeOf(kind, net) {
    if (kind !== 'gnd') return 'Power';
    var n = String(net || '').toUpperCase();
    if (n.indexOf('AGND') === 0) return 'AnalogGround';
    if (n.indexOf('PGND') === 0) return 'ProtectGround';
    return 'Ground';
  }

  // 实测 createNetFlag 的 rotation：0=朝上 90=朝左 180=朝下 270=朝右
  function rotOf(dir) {
    if (dir[1] < 0) return 0;
    if (dir[0] < 0) return 90;
    if (dir[1] > 0) return 180;
    return 270;
  }

  // 符号图形范围：实测 GND 长 19、半宽 10；电源符号长 10、半宽 5。留一点余量。
  var FLAG_SIZE = { gnd: { len: 20, hw: 10 }, pwr: { len: 12, hw: 6 } };

  function flagBox(x, y, rot, kind) {
    var f = FLAG_SIZE[kind] || FLAG_SIZE.gnd;
    if (rot === 0) return { x1: x - f.hw, y1: y - f.len, x2: x + f.hw, y2: y };
    if (rot === 180) return { x1: x - f.hw, y1: y, x2: x + f.hw, y2: y + f.len };
    if (rot === 90) return { x1: x - f.len, y1: y - f.hw, x2: x, y2: y + f.hw };
    return { x1: x, y1: y - f.hw, x2: x + f.len, y2: y + f.hw };
  }

  function boxHit(a, b) {
    return a.x1 < b.x2 && b.x1 < a.x2 && a.y1 < b.y2 && b.y1 < a.y2;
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
    var tips = [];             // 全部引脚端点，用于判断"两端点之间是否夹着别的网络的引脚"
    for (var i = 0; i < comps.length; i++) {
      var c = comps[i];
      if (!c.pins || !c.pins.length) continue;
      c._box = boxOf(c);
      byRef[c.ref] = c;
      boxes.push({ ref: c.ref, x1: c._box.x1, y1: c._box.y1, x2: c._box.x2, y2: c._box.y2 });
      for (var t = 0; t < c.pins.length; t++) {
        tips.push({ ref: c.ref, pinNumber: String(c.pins[t].pinNumber), x: c.pins[t].x, y: c.pins[t].y });
      }
    }
    // 引脚 -> 网络名：判断相邻两个同网引脚之间有没有被别的网络隔开
    var netOfPin = {};
    for (var nn = 0; nn < nets.length; nn++) {
      var np = nets[nn].pins || [];
      for (var pp = 0; pp < np.length; pp++) {
        netOfPin[np[pp].ref + '.' + String(np[pp].pinNumber)] = nets[nn].net;
      }
    }

    var taken = [];
    var routes = [];
    var flags = [];
    var flagBoxes = [];
    var skipped = [];
    var stats = { nets: 0, routed: 0, points: 0, offGridPins: 0, blockedSegs: 0,
                  flagNets: 0, flags: 0, flagWarns: 0 };

    // 同一条边上、同网络、且中间没有别的网络引脚隔开的一串引脚，画成一条短线再收一个符号。
    // 这样 STM32 的 VSS_1/2/3 不会挤三个地符号，而是连成一条竖线后只放一个。
    function chainBlocked(prev, next, horiz, netName) {
      var fixed = horiz ? prev.x : prev.y;
      for (var i2 = 0; i2 < tips.length; i2++) {
        var tp = tips[i2];
        if (horiz) { if (tp.x !== fixed) continue; } else { if (tp.y !== fixed) continue; }
        var val = horiz ? tp.y : tp.x;
        var lo = horiz ? Math.min(prev.y, next.y) : Math.min(prev.x, next.x);
        var hi = horiz ? Math.max(prev.y, next.y) : Math.max(prev.x, next.x);
        if (val <= lo || val >= hi) continue;
        if (netOfPin[tp.ref + '.' + tp.pinNumber] !== netName) return true;
      }
      return false;
    }

    // 把一条规则展开成"引脚 + 朝向 + 逃逸点"，顺带做网格与存在性校验
    function resolveItems(net) {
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
      return items;
    }

    /* ================= 第一遍：电源网络摆符号 ================= */
    // 必须先摆完符号再布信号线：信号线要知道符号占在哪，
    // 否则线压到符号锚点会被 EDA 并进那个全局网络，整板短接成一个网。
    for (var n = 0; n < nets.length; n++) {
      var net = nets[n];
      stats.nets++;
      var kind = flagKindOf(net.net);
      if (!kind) continue;
      var items = resolveItems(net);
      if (!items.length) continue;
      stats.flagNets++;
      var type = flagTypeOf(kind, net.net);
      // 分组：同一元件 + 同一朝向 + 同一贴边线（水平伸出按 x 聚，竖直伸出按 y 聚）
      var groups = {};
      for (var gi = 0; gi < items.length; gi++) {
        var it = items[gi];
        var axis = it.dir[0] !== 0 ? it.pin.x : it.pin.y;
        var key = it.ref + '|' + it.dir[0] + ',' + it.dir[1] + '|' + axis;
        if (!groups[key]) groups[key] = { dir: it.dir, items: [] };
        groups[key].items.push(it);
      }

      // 硬约束：同一个网络只能 add 一次——多次 add 会并进同一个 WIRE 组，
      // 各组首尾相接拼成一条连续折线，把不同位置的引脚短接在一起（实测整板变 GND）。
      // 所以这里只挑一条最长的相邻引脚链画线，其余引脚一律"符号直接落在引脚上"，不画线。
      var best = null;
      for (var gk in groups) {
        var g = groups[gk];
        var horiz = g.dir[0] !== 0;     // 水平伸出的引脚排在竖直边上，按 y 排序
        g.items.sort(function (a, b) { return horiz ? (a.pin.y - b.pin.y) : (a.pin.x - b.pin.x); });
        // 切成一串一串：相邻端点之间不能夹别的网络的引脚，否则连线会把它们短路
        var runs = [];
        var cur = [g.items[0]];
        for (var rj = 1; rj < g.items.length; rj++) {
          var prev = cur[cur.length - 1], next = g.items[rj];
          var gap = horiz ? (next.pin.y - prev.pin.y) : (next.pin.x - prev.pin.x);
          if (gap <= 0 || gap > STUB * 3 || chainBlocked(prev.pin, next.pin, horiz, net.net)) {
            runs.push(cur); cur = [next];
          } else { cur.push(next); }
        }
        runs.push(cur);
        for (var ri = 0; ri < runs.length; ri++) {
          if (runs[ri].length >= 2 && (!best || runs[ri].length > best.run.length)) {
            best = { run: runs[ri], dir: g.dir, kind: kind };
          }
        }
      }

      var wired = {};
      if (best) {
        var last = best.run[best.run.length - 1];
        // 符号放多远：标准逃逸长度起步，被元件挡住就往外挪
        var escX = 0, escY = 0, box = null, rot = rotOf(best.dir), chosen = null;
        for (var step = 1; step <= 3; step++) {
          var st = STUB * step;
          escX = last.pin.x + best.dir[0] * st;
          escY = last.pin.y + best.dir[1] * st;
          box = flagBox(escX, escY, rot, kind);
          var bad = false;
          for (var bi = 0; bi < boxes.length; bi++) { if (boxHit(box, boxes[bi])) { bad = true; break; } }
          if (!bad) {
            for (var fi = 0; fi < flagBoxes.length; fi++) { if (boxHit(box, flagBoxes[fi])) { bad = true; break; } }
          }
          if (!bad) { chosen = st; break; }
        }
        if (chosen === null) {
          chosen = STUB;
          escX = last.pin.x + best.dir[0] * STUB;
          escY = last.pin.y + best.dir[1] * STUB;
          box = flagBox(escX, escY, rot, kind);
          stats.flagWarns++;
          skipped.push(net.net + ':' + last.ref + '/' + String(last.pin.pinNumber) +
            '（符号可能压到别的元件）');
        }

        var pts = [];
        for (var pi = 0; pi < best.run.length; pi++) pts.push([best.run[pi].pin.x, best.run[pi].pin.y]);
        pts.push([escX, escY]);
        if (escX < 20 || escX > PAGE.w - 20 || escY < 20 || escY > PAGE.h - 20) {
          stats.flagWarns++;
          skipped.push(net.net + '（符号位置越出图纸 ' + escX + ',' + escY + '）');
        }
        for (var si = 0; si < pts.length - 1; si++) {
          taken.push({ net: net.net, a: pts[si], b: pts[si + 1] });
        }
        stats.routed++;
        stats.points += pts.length;
        routes.push({ net: net.net, points: pts, pinCount: best.run.length, kind: kind });
        flagBoxes.push(box);
        flags.push({ net: net.net, type: type, x: escX, y: escY, rotation: rot, kind: kind });
        stats.flags++;
        for (var wi = 0; wi < best.run.length; wi++) {
          wired[best.run[wi].ref + '.' + String(best.run[wi].pin.pinNumber)] = 1;
        }
      }

      // 其余引脚：先引出一小段短线，再把符号放在线端。
      // 直接落在引脚上时，符号会压住元件本体的位号/型号文字（实测 MP1584 的 GND 符号
      // 正压在 "MP1584EN-LF-Z" 上）。引出 STUB 之后符号整体离开本体，图面才像人画的。
      // 这里用 create（业务层）而不是源数据层 add，所以不存在"同网络只能 add 一次"
      // 的限制——同名但不相接的线各成一组（probe_same 实测）。
      for (var oi = 0; oi < items.length; oi++) {
        var oit = items[oi];
        if (wired[oit.ref + '.' + String(oit.pin.pinNumber)]) continue;
        var orot = rotOf(oit.dir);
        var oesc = null, obox = null, ost = 0;
        for (var ostep = 1; ostep <= 3; ostep++) {
          var ox = snap(oit.pin.x + oit.dir[0] * STUB * ostep);
          var oy = snap(oit.pin.y + oit.dir[1] * STUB * ostep);
          if (ox < 20 || ox > PAGE.w - 20 || oy < 20 || oy > PAGE.h - 20) continue;
          var ob = flagBox(ox, oy, orot, kind);
          var oc = false;
          for (var cbi2 = 0; cbi2 < boxes.length; cbi2++) { if (boxHit(ob, boxes[cbi2])) { oc = true; break; } }
          if (!oc) { for (var cfi2 = 0; cfi2 < flagBoxes.length; cfi2++) { if (boxHit(ob, flagBoxes[cfi2])) { oc = true; break; } } }
          if (oc) continue;
          oesc = [ox, oy]; obox = ob; ost = ostep; break;
        }
        if (oesc) {
          routes.push({ net: net.net, kind: kind,
                        points: [[oit.pin.x, oit.pin.y], oesc], pinCount: 1 });
          stats.routed++;
          stats.points += 2;
          flagBoxes.push(obox);
          flags.push({ net: net.net, type: type, x: oesc[0], y: oesc[1], rotation: orot, kind: kind });
        } else {
          // 实在没有空位：退回"符号贴在引脚上"。电气上没问题，只是会压到本体文字。
          obox = flagBox(oit.pin.x, oit.pin.y, orot, kind);
          var clash = false;
          for (var cbi = 0; cbi < boxes.length; cbi++) { if (boxHit(obox, boxes[cbi])) { clash = true; break; } }
          for (var cfi = 0; cfi < flagBoxes.length; cfi++) { if (boxHit(obox, flagBoxes[cfi])) { clash = true; break; } }
          if (clash) {
            stats.flagWarns++;
            skipped.push(net.net + ':' + oit.ref + '/' + String(oit.pin.pinNumber) +
              '（符号位置与相邻元件重叠）');
          }
          if (oit.pin.x < 20 || oit.pin.x > PAGE.w - 20 || oit.pin.y < 20 || oit.pin.y > PAGE.h - 20) {
            stats.flagWarns++;
            skipped.push(net.net + ':' + oit.ref + '（符号在图纸边界外）');
          }
          flagBoxes.push(obox);
          flags.push({ net: net.net, type: type, x: oit.pin.x, y: oit.pin.y, rotation: orot, kind: kind });
        }
        stats.flags++;
      }
    }

    /* ================= 第二遍：信号网络（短线 + 网络标签） ================= */
    // 为什么不画引脚到引脚的长线：
    //   实测（降压板）把各网络按引脚顺序连成长折线后，5 条线在同一个 y 通道上互相压线，
    //   被 EDA 并进同一个 WIRE 组，组名继承第一条线的 COMP，整板 26 个引脚有 20 个变成 COMP。
    //   交叉/共线在机器人布线里靠故意走线排布很难保证，而"短线 + 同名标签"没有这个问题。
    // 语义已验证（probe_label2）：两条互不相接的线各挂一个同名标签 XX，
    //   两条线的 net 都变成 XX，且仍是两个独立 primitive——标签即连通，不接触不并组。
    // 所以信号网络一律：引脚伸出一小段短线（不带名）+ 线端挂标签。
    var obstacles = [];
    for (var ob1 = 0; ob1 < tips.length; ob1++) {
      var tp1 = tips[ob1];
      obstacles.push({ x: tp1.x, y: tp1.y, net: netOfPin[tp1.ref + '.' + tp1.pinNumber] || null });
    }
    for (var ob2 = 0; ob2 < flags.length; ob2++) {
      obstacles.push({ x: flags[ob2].x, y: flags[ob2].y, net: flags[ob2].net });
    }
    var labelPts = [];
    // 标签锚点压到别的网络的引脚/符号上 = 把两个网络接在一起，必须避开
    // labelBox：按伸出方向估标签占位。实测（buck7 版）这样估的放置结果 26/26 引脚全对；
    //   改成"一律往右估 + 拉长引出线"反而出现网络串位，所以保留按方向估。
    function labelBox(x, y, w, dir) {
      if (dir && dir[0] < 0) return { x1: x - w, y1: y - 8, x2: x + 2, y2: y + 8 };
      if (dir && dir[0] > 0) return { x1: x - 2, y1: y - 8, x2: x + w, y2: y + 8 };
      return { x1: x - 2, y1: y - 8, x2: x + w, y2: y + 8 };
    }
    function pointFree(x, y, selfNet, dir, w) {
      for (var i3 = 0; i3 < obstacles.length; i3++) {
        var o = obstacles[i3];
        if (o.net === selfNet) continue;
        if (Math.abs(o.x - x) < GRID && Math.abs(o.y - y) < GRID) return false;
      }
      for (var i4 = 0; i4 < labelPts.length; i4++) {
        if (labelPts[i4][0] === x && labelPts[i4][1] === y) return false;
      }
      var probe = labelBox(x, y, w, dir);
      for (var i5 = 0; i5 < boxes.length; i5++) {
        if (boxHit(probe, { x1: boxes[i5].x1, y1: boxes[i5].y1, x2: boxes[i5].x2, y2: boxes[i5].y2 })) return false;
      }
      for (var i6 = 0; i6 < flagBoxes.length; i6++) {
        if (boxHit(probe, flagBoxes[i6])) return false;
      }
      return true;
    }

    for (var n2 = 0; n2 < nets.length; n2++) {
      var net2 = nets[n2];
      if (flagKindOf(net2.net)) continue;
      var items2 = resolveItems(net2);
      if (!items2.length) continue;

      // 同一条边上、同网的相邻引脚先串成一条短线（和电源网络同一套分组规则），
      // 这样一排相同网络的引脚只出一个标签，不会挤一排标签。
      var groups2 = {};
      for (var gi2 = 0; gi2 < items2.length; gi2++) {
        var it2 = items2[gi2];
        var axis2 = it2.dir[0] !== 0 ? it2.pin.x : it2.pin.y;
        var key2 = it2.ref + '|' + it2.dir[0] + ',' + it2.dir[1] + '|' + axis2;
        if (!groups2[key2]) groups2[key2] = { dir: it2.dir, items: [] };
        groups2[key2].items.push(it2);
      }
      for (var gk2 in groups2) {
        var g2 = groups2[gk2];
        var horiz2 = g2.dir[0] !== 0;
        g2.items.sort(function (a, b) { return horiz2 ? (a.pin.y - b.pin.y) : (a.pin.x - b.pin.x); });
        var runs2 = [];
        var cur2 = [g2.items[0]];
        for (var rj2 = 1; rj2 < g2.items.length; rj2++) {
          var prev2 = cur2[cur2.length - 1], next2 = g2.items[rj2];
          var gap2 = horiz2 ? (next2.pin.y - prev2.pin.y) : (next2.pin.x - prev2.pin.x);
          if (gap2 <= 0 || gap2 > STUB * 3 || chainBlocked(prev2.pin, next2.pin, horiz2, net2.net)) {
            runs2.push(cur2); cur2 = [next2];
          } else { cur2.push(next2); }
        }
        runs2.push(cur2);

        for (var ri2 = 0; ri2 < runs2.length; ri2++) {
          var run2 = runs2[ri2];
          var last2 = run2[run2.length - 1];
          var lw = 14 + 7 * String(net2.net || '').length;   // 标签文字估算宽度
          var lx = 0, ly = 0, found = false;
          for (var st2 = 1; st2 <= 5; st2++) {
            lx = snap(last2.pin.x + g2.dir[0] * STUB * st2);
            ly = snap(last2.pin.y + g2.dir[1] * STUB * st2);
            if (lx < 20 || lx > PAGE.w - 20 || ly < 20 || ly > PAGE.h - 20) continue;
            if (pointFree(lx, ly, net2.net, g2.dir, lw)) { found = true; break; }
          }
          var pts2 = [];
          for (var pi2 = 0; pi2 < run2.length; pi2++) pts2.push([run2[pi2].pin.x, run2[pi2].pin.y]);
          if (found) {
            pts2.push([lx, ly]);
          } else {
            // 周边没有空位：只留一格短线，标签挂在短线末端。
            // 不能把标签直接放在引脚坐标上——实测那样 addNetLabel 会静默失败
            // （555 板的 TIMING 有 1 个引脚因此丢了网络名，引脚复核抓到的）。
            // 文字压到相邻文字属于观感问题，丢网络名是电气问题，取前者。
            lx = snap(last2.pin.x + g2.dir[0] * GRID);
            ly = snap(last2.pin.y + g2.dir[1] * GRID);
            pts2.push([lx, ly]);
            stats.labelWarns = (stats.labelWarns || 0) + 1;
            skipped.push(net2.net + ':' + last2.ref + '/' + String(last2.pin.pinNumber) +
              '（周边无空位，只留一格短线挂标签）');
          }
          for (var s2 = 0; s2 < pts2.length - 1; s2++) {
            taken.push({ net: net2.net, a: pts2[s2], b: pts2[s2 + 1] });
          }
          stats.points += pts2.length;
          labelPts.push([lx, ly]);
          stats.routed++;
          // 网络命名一律交给标签：导线用空名创建。
          // 实测对比（同板同布局）：直接给导线写网络名 → 26 个引脚有 6 个被改成别的网络
          // （VOUT 吞掉了整条 SW）；空名导线 + 同名标签 → 26/26 全对。所以这里是标签命名。
          routes.push({ net: net2.net, points: pts2, pinCount: run2.length,
                        kind: 'tag', bare: true, label: [lx, ly] });
        }
      }
    }

    return { routes: routes, flags: flags, skipped: skipped, stats: stats, grid: GRID };
  }

  return { planRoutes: planRoutes, snap: snap, onGrid: onGrid, flagKindOf: flagKindOf,
           rotOf: rotOf, _grid: function () { return GRID; } };
})();
