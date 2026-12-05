/* 事实导出器单测：验证 facts() 只陈述事实、正确归类引脚、生成 AI 提议提示。
   不启动 EDA（facts 是纯函数），引脚数据来自真实器件库实测采集。*/
import { createRequire } from 'node:module';
const require = createRequire(import.meta.url);
const INF = require('../wish2hw/rules_infer.js');

let pass = 0, fail = 0;
function check(cond, msg) {
  if (cond) { pass++; } else { fail++; console.log('  ✗ ' + msg); }
}
function pins(list) {
  return list.map(([n, name]) => ({ pinNumber: String(n), pinName: name }));
}

/* ---- 1. TPS563201（实测引脚，VBST 已补别名）：全部识别，无提示 ---- */
{
  const f = INF.facts({ ref: 'U1', part: 'TPS563201', function: '降压型',
    pins: pins([[1, 'VIN'], [2, 'GND'], [3, 'SW'], [4, 'VIN'],
                [5, 'FB'], [6, 'VBST'], [7, 'EN'], [8, 'EXP']]) });
  check(f.role.name === 'buck', 'TPS563201 判为降压');
  check(f.verdict.hasBootstrapPin, 'VBST 归为自举脚');
  check(f.summary.unrecognizedCount === 0, 'TPS563201 无未识别脚');
  check(f.proposalHints.length === 0, '已覆盖器件不产生提议提示');
  check(f.summary.coverage === 1, 'TPS563201 覆盖率 100%');
}

/* ---- 2. MP2307（实测 BS + EXP）：别名命中，散热焊盘归 GND ---- */
{
  const f = INF.facts({ ref: 'U1', part: 'MP2307',
    pins: pins([[1, 'BS'], [2, 'VIN'], [3, 'SW'], [4, 'GND'],
                [5, 'FB'], [6, 'EN'], [7, 'COMP'], [8, 'EXP']]) });
  check(f.verdict.hasBootstrapPin, 'BS 归为自举脚');
  const gnd = f.recognized.GND || [];
  check(gnd.some((p) => p.pinName === 'EXP'), 'EXP 散热焊盘归为 GND');
  check(f.summary.unrecognizedCount === 0, 'MP2307 无未识别脚');
}

/* ---- 3. 含陌生脚的虚构芯片：逐脚归类 + 精确提议提示 ---- */
{
  const f = INF.facts({ ref: 'U1', part: '新芯片', function: '降压型',
    pins: pins([[1, 'VIN'], [2, 'EN'], [3, 'SW'], [4, 'PGND'], [5, 'FB'],
                [6, 'VREG5'], [7, 'SS'], [8, 'BOOT'], [9, 'NC'],
                [10, 'MODE'], [11, 'PGOOD'], [12, 'AGND']]) });
  const unrec = f.unrecognizedPins.map((p) => p.pinName);
  const known = f.knownUnusedPins.map((p) => p.pinName);
  check(known.indexOf('NC') >= 0, 'NC 归为已知不接线');
  check(known.indexOf('SS') >= 0, 'SS 归为已知不接线');
  check(known.indexOf('MODE') >= 0, 'MODE 归为已知不接线');
  check(known.indexOf('PGOOD') >= 0, 'PGOOD 归为已知不接线');
  check(known.indexOf('VREG5') >= 0, 'VREG5 归为已知不接线（内部 LDO）');
  check(unrec.length === 0, '没有真正认不出的脚');
  const hintPins = f.proposalHints.filter((h) => h.type === 'alias').map((h) => h.pinName);
  check(hintPins.length === 0, '已知不接线脚不生成别名提议（避免误导 AI）');
  check(f.summary.coverage === 1, '已知脚也算已解释，覆盖率 100%');
  check(f.summary.knownUnusedCount === 5, '已知不接线脚计数正确');
  check((f.recognized.GND || []).length === 2, 'PGND/AGND 都归 GND');
}

/* ---- 3b. 真正陌生的脚：仍生成 alias 提议（与已知不接线脚区分） ---- */
{
  const f = INF.facts({ ref: 'U1', part: '全新芯片', function: '降压型',
    pins: pins([[1, 'VIN'], [2, 'SW'], [3, 'FB'], [4, 'GND'],
                [5, 'BOOT'], [6, 'XYZCTL']]) });
  check(f.unrecognizedPins.length === 1 && f.unrecognizedPins[0].pinName === 'XYZCTL',
    '真正陌生的脚进入 unrecognizedPins');
  check(f.proposalHints.some((h) => h.type === 'alias' && h.pinName === 'XYZCTL'),
    '陌生脚生成 alias 提议');
  check(f.summary.coverage < 1, '有陌生脚时覆盖率 < 100%');
}

/* ---- 4. 拓扑认不出：生成 topology 提示，不猜 ---- */
{
  const f = INF.facts({ ref: 'U1', part: 'LM2596-ish',
    pins: pins([[1, 'VIN'], [2, 'OUTPUT'], [3, 'FEEDBACK'], [4, 'GND']]) });
  check(f.verdict.roleDetected === false, '无 SW 脚时拓扑认不出');
  check(f.proposalHints.some((h) => h.type === 'topology'), '生成 topology 提议提示');
  check(f.verdict.hasSwitchPin === false, 'verdict 如实报告无开关脚');
}

/* ---- 5. 事实层不改在线引擎：调用 facts 前后 ALIAS 表不变 ---- */
{
  const before = JSON.stringify(INF.ALIAS);
  INF.facts({ ref: 'U1', pins: pins([[1, 'MYSTERY_PIN']]) });
  check(JSON.stringify(INF.ALIAS) === before, 'facts() 只读，不修改别名表');
}

console.log(`\n通过 ${pass}，失败 ${fail}`);
if (fail) process.exit(1);
