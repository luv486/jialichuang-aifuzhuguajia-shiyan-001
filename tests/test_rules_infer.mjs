/* 规则推断层单测：不启动 EDA，直接喂真实引脚名。
   引脚数据来源：lib_Symbol.getGeometry(symUuid).pins 实测采集（EDA v4.1.126，2026-12-06）。*/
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
function netOf(rules, ref, pin) {
  const hit = rules.find((x) => x.ref === ref && x.pinName === '#' + String(pin));
  return hit ? hit.net : null;
}

/* ---- 1. TPS54302（模板外，实测引脚）：结构证据 SW+BOOT → 降压 ---- */
{
  const metas = [
    { ref: 'U1', part: 'TPS54302DDCR', desc: '功能类型:降压型;输入电压:4.5V~28V;输出电流(最大值):3A;',
      pins: pins([[1, 'GND'], [2, 'SW'], [3, 'VIN'], [4, 'FB'], [5, 'EN'], [6, 'BOOT']]) },
    { ref: 'L1', pins: pins([[1, '1'], [2, '2']]) },
    { ref: 'D1', pins: pins([[1, 'K'], [2, 'A']]) },
    { ref: 'C_IN', pins: pins([[1, '1'], [2, '2']]) },
    { ref: 'C_OUT', pins: pins([[1, '1'], [2, '2']]) },
    { ref: 'C_BST', pins: pins([[1, '1'], [2, '2']]) },
    { ref: 'R_FB1', pins: pins([[1, '1'], [2, '2']]) },
    { ref: 'R_FB2', pins: pins([[1, '1'], [2, '2']]) },
    // 换芯片时原板的补偿 RC 还留在 BOM 里，新片没有 COMP 脚 → 必须报孤儿件
    { ref: 'R_COMP', pins: pins([[1, '1'], [2, '2']]) },
    { ref: 'C_COMP', pins: pins([[1, '1'], [2, '2']]) },
  ];
  const res = INF.infer(metas, {});
  const R = res.rules;
  console.log(`TPS54302: role=${res.decisions[0].role} 规则 ${R.length} 条 | ${res.decisions[0].evidence}`);
  check(res.ok, 'TPS54302 应推断成功');
  check(res.decisions[0].role === 'buck', 'TPS54302 应判为降压');
  check(netOf(R, 'U1', 2) === 'SW', 'U1.SW(2) 应接 SW');
  check(netOf(R, 'U1', 4) === 'FB', 'U1.FB(4) 应接 FB');
  check(netOf(R, 'U1', 3) === 'VIN', 'U1.VIN(3) 应接 VIN');
  check(netOf(R, 'U1', 1) === 'GND', 'U1.GND(1) 应接 GND');
  check(netOf(R, 'U1', 5) === 'VIN', 'U1.EN(5) 应拉高到 VIN');
  check(netOf(R, 'U1', 6) === 'BST', 'U1.BOOT(6) 应接 BST');
  check(netOf(R, 'L1', 1) === 'SW' && netOf(R, 'L1', 2) === 'VOUT', 'L1 应 SW→VOUT（降压）');
  check(netOf(R, 'D1', 1) === 'SW' && netOf(R, 'D1', 2) === 'GND', 'D1 应 K→SW、A→GND（续流）');
  check(netOf(R, 'C_BST', 1) === 'BST' && netOf(R, 'C_BST', 2) === 'SW', 'C_BST 应跨 BST-SW');
  check(netOf(R, 'R_FB1', 1) === 'VOUT' && netOf(R, 'R_FB1', 2) === 'FB', 'R_FB1 应 VOUT→FB');
  check(netOf(R, 'R_FB2', 1) === 'FB' && netOf(R, 'R_FB2', 2) === 'GND', 'R_FB2 应 FB→GND');
  check(!res.gaps.some((g) => /未接线/.test(g)), 'TPS54302 六个脚应全部有着落，实测 gaps=' + JSON.stringify(res.gaps));
  const orph = (res.orphans || []).map((x) => x.ref).sort().join(',');
  console.log(`  孤儿件: ${orph}`);
  check(orph === 'C_COMP,R_COMP', '无 COMP 脚时 R_COMP/C_COMP 应列为孤儿件，实测=' + orph);
}

/* ---- 2. MP2315（库描述缺失，只能靠引脚签名）：SW+BST → 降压，
        AAM / VCC 必须如实报"没接、需要人工补"，不能硬接成 VIN ---- */
{
  const metas = [
    { ref: 'U1', part: 'MP2315', desc: '',
      pins: pins([[1, 'AAM'], [2, 'IN'], [3, 'SW'], [4, 'GND'],
                  [5, 'BST'], [6, 'EN'], [7, 'VCC'], [8, 'FB']]) },
    { ref: 'L1', pins: pins([[1, '1'], [2, '2']]) },
    { ref: 'C_IN', pins: pins([[1, '1'], [2, '2']]) },
    { ref: 'C_OUT', pins: pins([[1, '1'], [2, '2']]) },
    { ref: 'C_BST', pins: pins([[1, '1'], [2, '2']]) },
    { ref: 'R_FB1', pins: pins([[1, '1'], [2, '2']]) },
    { ref: 'R_FB2', pins: pins([[1, '1'], [2, '2']]) },
  ];
  const res = INF.infer(metas, {});
  const R = res.rules;
  console.log(`MP2315: role=${res.decisions[0].role} 规则 ${R.length} 条 | ${res.decisions[0].evidence}`);
  check(res.decisions[0].role === 'buck', 'MP2315 无描述时靠 SW+BST 判为降压');
  check(netOf(R, 'U1', 2) === 'VIN', 'MP2315.IN(2) 接 VIN');
  check(netOf(R, 'U1', 7) === null, 'MP2315.VCC(7) 不得接任何网络（内部 LDO）');
  check(netOf(R, 'U1', 1) === null, 'MP2315.AAM(1) 不得接任何网络');
  check(res.gaps.some((g) => /VCC/.test(g) && /内部 LDO/.test(g)), 'VCC 应报"内部 LDO 需旁路电容"');
  check(res.gaps.some((g) => /AAM/.test(g)), 'AAM 应报未接线');
}

/* ---- 3. MT3608 无描述、无 BST：必须要求指定拓扑，不猜 ---- */
{
  const mt = { ref: 'U1', part: 'MT3608', desc: '',
    pins: pins([[1, 'SW'], [2, 'GND'], [3, 'FB'], [4, 'EN'], [5, 'IN'], [6, 'NC']]) };
  const a = INF.infer([mt], {});
  console.log(`MT3608(无描述): needsTopology=${a.needsTopology} | ${a.gaps[0]}`);
  check(a.needsTopology, '无描述、无自举脚时必须要求 --topology');
  check(a.rules.length === 0, '证据不足时不能产出规则');

  const skeleton = [
    { ref: 'L1', pins: pins([[1, '1'], [2, '2']]) },
    { ref: 'D1', pins: pins([[1, 'K'], [2, 'A']]) },
    { ref: 'R_FB1', pins: pins([[1, '1'], [2, '2']]) },
    { ref: 'R_FB2', pins: pins([[1, '1'], [2, '2']]) },
  ];
  const b = INF.infer([{ ...mt, desc: '功能类型:升压型;工作电压:2V~24V;' }, ...skeleton], {});
  console.log(`MT3608(带描述): role=${b.decisions[0].role} | ${b.decisions[0].evidence}`);
  check(b.decisions[0].role === 'boost', '描述写了升压型 → 判为升压');
  check(netOf(b.rules, 'D1', 2) === 'VOUT' && netOf(b.rules, 'D1', 1) === 'SW', '升压时 D1 A→SW、K→VOUT');
  check(netOf(b.rules, 'L1', 1) === 'VIN' && netOf(b.rules, 'L1', 2) === 'SW', '升压时 L1 VIN→SW');

  const c = INF.infer([mt].concat(skeleton), { topology: 'boost' });
  check(c.ok && c.decisions[0].role === 'boost', '--topology boost 应能覆盖证据不足');
}

/* ---- 4. LM317（线性，引脚 IN/ADJ/OUT）---- */
{
  const metas = [
    { ref: 'U1', part: 'LM317', desc: '输出类型:可调;输出电流:1.5A;',
      pins: pins([[1, 'ADJ'], [2, 'OUT'], [3, 'IN']]) },
    { ref: 'C_IN', pins: pins([[1, '1'], [2, '2']]) },
    { ref: 'C_OUT', pins: pins([[1, '1'], [2, '2']]) },
    { ref: 'R_FB1', pins: pins([[1, '1'], [2, '2']]) },
    { ref: 'R_FB2', pins: pins([[1, '1'], [2, '2']]) },
  ];
  const res = INF.infer(metas, {});
  console.log(`LM317: role=${res.decisions[0].role} 规则 ${res.rules.length} 条 | ${res.decisions[0].evidence}`);
  check(res.decisions[0].role === 'linear', 'LM317 应判为线性稳压');
  check(netOf(res.rules, 'U1', 3) === 'VIN', 'LM317.IN(3) 接 VIN');
  check(netOf(res.rules, 'U1', 2) === 'VOUT', 'LM317.OUT(2) 接 VOUT');
  check(netOf(res.rules, 'U1', 1) === 'FB', '有分压时 ADJ(1) 应接分压中点 FB');
  check(netOf(res.rules, 'R_FB1', 1) === 'VOUT' && netOf(res.rules, 'R_FB1', 2) === 'FB', 'R_FB1 应 VOUT→FB');
  check(netOf(res.rules, 'R_FB2', 1) === 'FB' && netOf(res.rules, 'R_FB2', 2) === 'GND', 'R_FB2 应 FB→GND');
  // 无分压件时 ADJ 才接地
  const bare = INF.infer([metas[0], metas[1], metas[2]], {});
  check(netOf(bare.rules, 'U1', 1) === 'GND', '无分压件时 ADJ 接 GND');
}

/* ---- 4b. LM2596：开关脚叫 OUTPUT，会被认成线性稳压 —— 必须靠 BOM 自检拦住 ---- */
{
  const metas = [
    { ref: 'U1', part: 'LM2596', desc: '',
      pins: pins([[1, 'VIN'], [2, 'OUTPUT'], [3, 'GND'], [4, 'FB'], [5, 'ON/OFF']]) },
    { ref: 'L1', pins: pins([[1, '1'], [2, '2']]) },
    { ref: 'D1', pins: pins([[1, 'K'], [2, 'A']]) },
    { ref: 'C_IN', pins: pins([[1, '1'], [2, '2']]) },
    { ref: 'C_OUT', pins: pins([[1, '1'], [2, '2']]) },
  ];
  const res = INF.infer(metas, {});
  console.log(`LM2596(无描述): 规则 ${res.rules.length} 条 needsTopology=${res.needsTopology}`);
  console.log(`  ${res.gaps[0] || ''}`);
  check(res.needsTopology, 'LM2596 有电感却被判成线性 → 必须拒绝，不能静默接错');
  check(res.rules.length === 0, '矛盾时不得产出任何规则');
  // 指定 buck 后仍然缺 SW 脚，也要明确说清而不是硬接
  const forced = INF.infer(metas, { topology: 'buck' });
  console.log(`LM2596(--topology buck): ok=${forced.ok} | ${(forced.gaps[0] || '').slice(0, 60)}`);
  check(!forced.ok, '指定 buck 但找不到开关脚时不得假装成功');
}

/* ---- 4c. 降压 BOM 里塞一颗 LDO：电感用不上，也应拒绝 ---- */
{
  const metas = [
    { ref: 'U1', part: 'AMS1117-3.3', desc: '',
      pins: pins([[1, 'GND'], [2, 'VOUT'], [3, 'VIN'], [4, 'VOUT']]) },
    { ref: 'L1', pins: pins([[1, '1'], [2, '2']]) },
    { ref: 'C_IN', pins: pins([[1, '1'], [2, '2']]) },
  ];
  const res = INF.infer(metas, {});
  console.log(`LDO 放进降压 BOM: needsTopology=${res.needsTopology}`);
  check(res.needsTopology, 'LDO + 电感共存时必须拒绝并说明矛盾');
}

/* ---- 5. AMS1117 有两个 VOUT 同名脚：必须两脚都接 ---- */
{
  const metas = [
    { ref: 'U1', part: 'AMS1117-3.3', desc: '',
      pins: pins([[1, 'GND'], [2, 'VOUT'], [3, 'VIN'], [4, 'VOUT']]) },
  ];
  const res = INF.infer(metas, {});
  const outs = res.rules.filter((x) => x.ref === 'U1' && x.net === 'VOUT').map((x) => x.pinName);
  console.log(`AMS1117: role=${res.decisions[0].role} 输出脚=${outs.join(',')}`);
  check(res.decisions[0].role === 'linear', 'AMS1117 判为线性稳压');
  check(outs.length === 2, '两个 VOUT 脚都要接（只接第一个会漏）');
}

/* ---- 6. MP1584 回归：推断结果应与手写模板逐脚一致 ---- */
{
  const metas = [
    { ref: 'U1', part: 'MP1584EN', desc: '',
      pins: pins([[1, 'SW'], [2, 'EN'], [3, 'COMP'], [4, 'FB'], [5, 'GND'],
                  [6, 'FREQ'], [7, 'VIN'], [8, 'BST'], [9, 'EP']]) },
  ];
  const full = metas.concat([
    { ref: 'L1', pins: pins([[1, '1'], [2, '2']]) },
    { ref: 'C_BST', pins: pins([[1, '1'], [2, '2']]) },
    { ref: 'R_COMP', pins: pins([[1, '1'], [2, '2']]) },
    { ref: 'C_COMP', pins: pins([[1, '1'], [2, '2']]) },
  ]);
  const res = INF.infer(full, {});
  const want = { 1: 'SW', 2: 'VIN', 3: 'COMP', 4: 'FB', 5: 'GND', 7: 'VIN', 8: 'BST', 9: 'GND' };
  let bad = [];
  for (const k in want) {
    if (netOf(res.rules, 'U1', k) !== want[k]) bad.push(`#${k} 期望 ${want[k]}，实得 ${netOf(res.rules, 'U1', k)}`);
  }
  console.log(`MP1584 回归: 与手写模板一致 ${Object.keys(want).length - bad.length}/${Object.keys(want).length}`);
  check(bad.length === 0, 'MP1584 推断应与手写模板一致：' + bad.join('; '));
  check(res.gaps.some((g) => /FREQ/.test(g)), 'FREQ 应报未接线');
  // 缺外围件时不能假装接完
  check(res.gaps.some((g) => /C_BST/.test(g)) === false, '给了 C_BST 就不该再报缺失');
  const bare = INF.infer(metas.concat([{ ref: 'L1', pins: pins([[1, '1'], [2, '2']]) }]), {});
  check(bare.gaps.some((g) => /C_BST/.test(g)), '无 C_BST 时应报自举电容缺失');
}

/* ---- 7. 换料实测：三颗模板外新芯片的真实引脚（2026-12-06 库采集）----
   这些引脚名曾漏出「自举脚悬空、C_BST 白放」的静默错误：
   流程报 17 条规则、ok=true，但板子的高边驱动根本不工作。 */
{
  const peri = () => [
    { ref: 'C_IN', pins: pins([[1, '1'], [2, '2']]) },
    { ref: 'C_OUT', pins: pins([[1, '1'], [2, '2']]) },
    { ref: 'L1', pins: pins([[1, '1'], [2, '2']]) },
    { ref: 'D1', pins: pins([[1, '1'], [2, '2']]) },
    { ref: 'C_BST', pins: pins([[1, '1'], [2, '2']]) },
    { ref: 'R_FB1', pins: pins([[1, '1'], [2, '2']]) },
    { ref: 'R_FB2', pins: pins([[1, '1'], [2, '2']]) },
  ];
  // TPS563201DDCR / C116592：自举脚叫 VBST（不是 BST/BOOT）
  const tps = INF.infer([
    { ref: 'U1', part: 'TPS563201DDCR', desc: '功能类型:降压型;', function: '降压型', topology: '降压式',
      pins: pins([[1, 'GND'], [2, 'SW'], [3, 'VIN'], [4, 'VFB'], [5, 'EN'], [6, 'VBST']]) },
    ...peri(),
  ], {});
  console.log(`TPS563201: role=${tps.decisions[0].role} 规则 ${tps.rules.length} 条 | ${tps.decisions[0].evidence}`);
  check(tps.decisions[0].role === 'buck', 'TPS563201 应由 SW+VBST 判为降压');
  check(netOf(tps.rules, 'U1', 6) === 'BST', 'TPS563201.VBST(#6) 必须接 BST 网络');
  check(netOf(tps.rules, 'C_BST', 1) === 'BST' && netOf(tps.rules, 'C_BST', 2) === 'SW',
        'TPS563201 的 C_BST 必须接 BST↔SW');
  check(!tps.gaps.some((g) => /VBST/.test(g)), 'VBST 不应再报未接线');
  check(!tps.orphans.some((o) => o.ref === 'C_BST'), 'C_BST 不应是孤儿件');
  check(netOf(tps.rules, 'U1', 4) === 'FB', 'VFB 应接 FB');

  // MP2307DN-LF-Z / C18921：自举脚 BS、散热焊盘 EXP
  const mp = INF.infer([
    { ref: 'U1', part: 'MP2307DN-LF-Z', desc: '功能类型:降压型;', function: '降压型', topology: '降压式',
      pins: pins([[1, 'BS'], [2, 'IN'], [3, 'SW'], [4, 'GND'], [5, 'FB'],
                  [6, 'COMP'], [7, 'EN'], [8, 'SS'], [9, 'EXP']]) },
    ...peri(),
    { ref: 'R_COMP', pins: pins([[1, '1'], [2, '2']]) },
    { ref: 'C_COMP', pins: pins([[1, '1'], [2, '2']]) },
  ], {});
  console.log(`MP2307: role=${mp.decisions[0].role} 规则 ${mp.rules.length} 条 | ${mp.decisions[0].evidence}`);
  check(netOf(mp.rules, 'U1', 1) === 'BST', 'MP2307.BS(#1) 必须接 BST');
  check(netOf(mp.rules, 'U1', 9) === 'GND', 'MP2307.EXP(#9) 散热焊盘必须接地');
  check(netOf(mp.rules, 'U1', 6) === 'COMP', 'COMP 应接 COMP 网络');
  check(!mp.gaps.some((g) => /BS\)/.test(g)), 'BS 不应再报未接线');

  // SY8205FCC / C111875：LX + BS，双 VIN，内部 LDO VCC 不接
  const sy = INF.infer([
    { ref: 'U1', part: 'SY8205FCC', desc: '功能类型:降压型;', function: '降压型', topology: '降压式',
      pins: pins([[1, 'BS'], [2, 'LX'], [3, 'EN'], [4, 'SS'], [5, 'FB'],
                  [6, 'VCC'], [7, 'VIN'], [8, 'VIN'], [9, 'GND']]) },
    ...peri(),
  ], {});
  console.log(`SY8205: role=${sy.decisions[0].role} 规则 ${sy.rules.length} 条 | ${sy.decisions[0].evidence}`);
  check(netOf(sy.rules, 'U1', 1) === 'BST', 'SY8205.BS(#1) 必须接 BST');
  check(netOf(sy.rules, 'U1', 7) === 'VIN' && netOf(sy.rules, 'U1', 8) === 'VIN', '双 VIN 脚都要接');
  check(netOf(sy.rules, 'U1', 6) === null, 'SY8205.VCC 是内部 LDO，不得接 VIN');

  // XL1509-ADJ：老器件命名非标准，必须拒绝而不是静默出板
  const xl = INF.infer([
    { ref: 'U1', part: 'XL1509-ADJ-EV', desc: '功能类型:降压型;', function: '降压型', topology: '',
      pins: pins([[1, 'VIN'], [2, 'OUTPUT'], [3, 'FEEDBACK'], [4, 'ON/OFF'],
                  [5, 'GND'], [6, 'GND'], [7, 'GND'], [8, 'GND']]) },
    ...peri(),
  ], {});
  console.log(`XL1509-ADJ: ok=${xl.ok} needsTopology=${xl.needsTopology}`);
  check(!xl.ok && xl.needsTopology, '开关脚叫 OUTPUT 的非标准器件必须拒绝，不能猜');
  check(INF.hit('FEEDBACK', 'FB') && INF.hit('ON/OFF', 'EN') && INF.hit('EXP', 'GND'),
        'FEEDBACK/ONOFF/EXP 别名应被识别');
}

console.log(`\n通过 ${pass}，失败 ${fail}`);
if (fail) process.exit(1);
