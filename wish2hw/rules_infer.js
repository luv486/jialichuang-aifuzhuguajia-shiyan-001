/* =============================================================================
 * 规则推断层：给"模板里没有的器件"生成接线规则
 * -----------------------------------------------------------------------------
 * 背景：`_net_rules` 是「型号字符串匹配现成模板表」。换一颗同类的 DC-DC
 * （TPS5430 / MP2315 / SY8205 …）就返回 0 条规则，元件照放、线一条不画，
 * 新人看到的是一块"放置 10/10 成功"却没接线的板——比直接报错更坑。
 *
 * 这一层用三条**确定性**证据替代型号字符串：
 *   1) 引脚功能别名（IN|VIN|VI、SW|LX|PH、FB|VFB|ADJ、BST|BOOT、GND|VSS|EP …）
 *      ——有限集合，可枚举，不需要模型。
 *   2) 引脚功能签名（有没有 SW、有没有 BST/BOOT）
 *      —— SW + BST 在结构上就是高边驱动的降压，这是电路事实，不是猜。
 *   3) 立创库的拓扑字段（Function=降压型 / Topology=升压式 / Description）
 *      —— 实测这三者在 TPS54302、MT3608 上都能读到。
 *
 * 拿不到足够证据时**不猜**：返回 needsTopology，由调用方要求用户给 --topology。
 * 猜错的代价是一块"引脚复核 100% 通过但电感接反"的板——这正是要避免的静默失败。
 *
 * 纯函数、零 EDA 依赖：EDA 模板内联执行与 tests/test_rules_infer.mjs 共用同一份。
 * ========================================================================== */
var WISH2HW_INFER = (function () {
  var VIN = 'VIN', GND = 'GND', VOUT = 'VOUT', SW = 'SW', FB = 'FB',
      BST = 'BST', COMP = 'COMP', COMP_MID = 'COMP_RC', EN = 'EN';

  /* 引脚功能别名。刻意**不含** VCC / VDD：
     MP2315 的 7 脚就叫 VCC，那是内部 LDO 的输出，要外挂小电容到地，
     按 VIN 处理会直接把内部稳压管短到输入轨上（实测符号引脚名确认存在）。*/
  var ALIAS = {
    VIN:  ['VIN', 'VI', 'IN', 'PVIN', 'AVIN', 'DCIN', 'VINP'],
    // EXP 是 SOIC-8-EP 的散热焊盘（MP2307/SY8205 实测），必须落地，不能当"未接线"
    GND:  ['GND', 'VSS', 'EP', 'EXP', 'PAD', 'EPAD', 'GNDPAD', 'PGND', 'AGND', 'SGND'],
    SW:   ['SW', 'LX', 'PH', 'PHASE', 'SWITCH', 'SWO'],
    // FEEDBACK 是 XL1509 等老器件的完整写法；'FB' 前缀匹配认不出它
    FB:   ['FB', 'VFB', 'ADJ', 'VSENSE', 'SENSE', 'TRIM', 'VOS', 'FEEDBACK'],
    // ON/OFF 归一化后是 ONOFF（XL1509 实测）
    EN:   ['EN', 'ENABLE', 'SHDN', 'RUN', 'UVLO', 'CE', 'ONOFF'],
    // VBST(TPS563201) / BS(MP2307,SY8205) 是自举脚的常见别名。
    // 漏掉它们会让"自举电容没接"被当成"未接线"如实标注——板子能通过引脚复核却无法工作。
    BST:  ['BST', 'VBST', 'BS', 'BOOT', 'CB', 'BOOTSTRAP'],
    COMP: ['COMP', 'ITH', 'VC'],
    VOUT: ['VOUT', 'VO', 'OUT', 'VOUTP']
  };

  /* 拓扑关键词。中文在前（立创库实测就是中文），英文兜底。 */
  var KW = {
    buck:  ['降压', 'BUCK', 'STEP-DOWN', 'STEPDOWN', 'STEP DOWN', '降壓'],
    boost: ['升压', 'BOOST', 'STEP-UP', 'STEPUP', 'STEP UP', '升壓'],
    linear: ['LDO', '线性', 'LINEAR', '三端稳压', '線性']
  };

  function norm(s) {
    return String(s === undefined || s === null ? '' : s).toUpperCase().replace(/[^A-Z0-9]/g, '');
  }

  /* 精确名 + 「别名后接数字/pad」两种形态都认：
     VIN_1 -> VIN1、GND_2 -> GND2、EPAD -> EP+AD? 不认，EPAD 单独列在表里。 */
  function hit(name, group) {
    var n = norm(name);
    if (!n) return false;
    var list = ALIAS[group] || [];
    for (var i = 0; i < list.length; i++) {
      var a = list[i];
      if (n === a) return true;
      if (n.indexOf(a) === 0) {
        var rest = n.slice(a.length);
        if (/^\d+$/.test(rest)) return true;            // VIN_1 / GND2
        if (rest === 'PAD') return true;                 // GNDPAD
      }
    }
    return false;
  }

  function groupsOf(pins) {
    var g = { VIN: [], GND: [], SW: [], FB: [], EN: [], BST: [], COMP: [], VOUT: [] };
    for (var i = 0; i < pins.length; i++) {
      var p = pins[i] || {};
      for (var k in ALIAS) {
        if (hit(p.pinName, k)) { g[k].push(p); break; }
      }
    }
    return g;
  }

  function textOf(meta) {
    var s = [meta.desc, meta.function, meta.topology, meta.partName, meta.name]
      .map(function (x) { return String(x === undefined || x === null ? '' : x); })
      .join(' ').toUpperCase();
    return s;
  }

  function hasKw(text, list) {
    for (var i = 0; i < list.length; i++) { if (text.indexOf(list[i].toUpperCase()) >= 0) return list[i]; }
    return null;
  }

  /* 判定主芯片是什么样的电源器件。返回 {role, evidence, strong} */
  function roleOf(meta) {
    var g = groupsOf(meta.pins || []);
    var text = textOf(meta);
    var kwBuck = hasKw(text, KW.buck), kwBoost = hasKw(text, KW.boost), kwLin = hasKw(text, KW.linear);
    var ev = [];

    if (g.SW.length) {
      if (g.BST.length) {
        ev.push('引脚 ' + g.SW[0].pinName + '/' + g.BST[0].pinName + '（开关 + 自举）');
        // 结构证据优先于描述：有自举脚就是高边驱动，只能是降压类
        return { role: 'buck', evidence: ev.join('，'), strong: true, groups: g };
      }
      if (kwBoost) return { role: 'boost', evidence: '库描述「' + kwBoost + '」', strong: true, groups: g };
      if (kwBuck) return { role: 'buck', evidence: '库描述「' + kwBuck + '」', strong: true, groups: g };
      ev.push('引脚 ' + g.SW[0].pinName + '（开关）但无自举脚，库描述也没写拓扑');
      return { role: null, evidence: ev.join('，'), strong: false, groups: g };
    }

    if (g.VOUT.length && g.VIN.length) {
      if (kwLin) return { role: 'linear', evidence: '库描述「' + kwLin + '」', strong: true, groups: g };
      ev.push('引脚 ' + g.VIN[0].pinName + '/' + g.VOUT[0].pinName + '（无开关脚）');
      return { role: 'linear', evidence: ev.join('，'), strong: true, groups: g };
    }

    return { role: null, evidence: '引脚功能认不出电源拓扑', strong: false, groups: g };
  }

  /* 一次性判断 BOM 里哪些位号是「骨架外围件」。
     refs 由本项目的规格规划给出语义位号（C_IN / C_OUT / L1 / D1 …），
     没有语义位号的板子只接主芯片，其余如实报告"没接、需要人工补"。 */
  function pick(refs, names) {
    var out = {};
    for (var i = 0; i < names.length; i++) {
      if (refs.indexOf(names[i]) >= 0) out[names[i]] = true;
    }
    return out;
  }

  function r(ref, pinNumber, net) { return { ref: ref, pinName: '#' + String(pinNumber), net: net }; }

  function mainRef(metas) {
    // 主芯片 = 位号 U 开头、引脚数最多、且认得出电源角色的那颗
    var best = null;
    for (var i = 0; i < metas.length; i++) {
      var m = metas[i];
      if (!/^U/i.test(String(m.ref || ''))) continue;
      if (!best || (m.pins || []).length > (best.pins || []).length) best = m;
    }
    return best;
  }

  /* 主入口。
     metas: [{ref, part, desc, function, topology, partName, pins:[{pinNumber,pinName}]}]
     opts:  {topology: 'buck'|'boost'|'linear'|null, mainRef: 'U1'} */
  function infer(metas, opts) {
    opts = opts || {};
    var refs = metas.map(function (m) { return String(m.ref || ''); });
    var res = { rules: [], decisions: [], gaps: [], orphans: [], ok: false, needsTopology: false };
    var ic = null;
    for (var i = 0; i < metas.length; i++) {
      if (String(metas[i].ref) === String(opts.mainRef || '')) { ic = metas[i]; break; }
    }
    if (!ic) ic = mainRef(metas);
    if (!ic) { res.gaps.push('BOM 里没有 U 开头的主芯片，无法推断拓扑'); return res; }

    var d = roleOf(ic);
    var role = d.role;
    if (opts.topology) {
      role = String(opts.topology).toLowerCase();
      d.evidence = '命令行指定 --topology ' + role;
      d.strong = true;
    }
    if (!role) {
      res.needsTopology = true;
      res.decisions.push({ ref: ic.ref, role: null, evidence: d.evidence, strong: false });
      var hint = '';
      if (refs.indexOf('L1') >= 0) {
        hint = '；BOM 里有电感，说明是开关拓扑，开关脚可能不叫 SW（例如 LM2596 叫 OUTPUT）';
      }
      res.gaps.push(ic.ref + ' 认不出是降压还是升压：' + d.evidence + hint +
        '。请用 --topology buck|boost|linear 指定，不猜');
      return res;
    }

    var g = d.groups;
    // 结构自检：BOM 外围件与推断出的角色必须自洽。
    // 反例（真实存在）：LM2596 的开关节点脚名就叫 OUTPUT，按引脚名会被认成"线性稳压"
    // （有 OUT、有 VIN、没有 SW），于是把电感二极管全当孤儿、输出脚直连 VOUT ——
    // 这是块能通过引脚复核但电气上完全错的板。有电感 = 一定是开关拓扑，直接拒绝。
    var bomHasL = refs.indexOf('L1') >= 0;
    var bomHasD = refs.indexOf('D1') >= 0;
    if (role === 'linear' && (bomHasL || bomHasD)) {
      res.needsTopology = true;
      var parts = [];
      if (bomHasL) parts.push('电感 L1');
      if (bomHasD) parts.push('二极管 D1');
      res.gaps.push('主芯片引脚是线性稳压（有 IN/OUT、没有开关脚），但 BOM 里有 ' +
        parts.join(' 和 ') + '，两者矛盾。两种可能：① 这颗是 LDO，应把 ' +
        parts.join('/') + ' 从 BOM 去掉；② 它其实是开关器件，只是开关脚不叫 SW' +
        '（例如 LM2596 的脚名是 OUTPUT）。请按实际拓扑用 --topology 指定，或人工确认引脚定义');
      return res;
    }
    if ((role === 'buck' || role === 'boost') && !bomHasL) {
      res.gaps.push(role + ' 拓扑必须有储能电感，但 BOM 里没有 L1');
      return res;
    }
    var R = res.rules;
    var ex = pick(refs, ['L1', 'D1', 'C_IN', 'C_OUT', 'C_BST', 'C_EN',
                         'R_FB1', 'R_FB2', 'R_COMP', 'C_COMP']);
    var used = {};

    function pinOf(arr) { return arr && arr.length ? arr[0] : null; }

    // 主芯片自身：每个功能脚都给出明确归属
    var v = pinOf(g.VIN), w = pinOf(g.GND), o = pinOf(g.VOUT);
    var swp = pinOf(g.SW), fbp = pinOf(g.FB), bstp = pinOf(g.BST),
        cmpp = pinOf(g.COMP), enp = pinOf(g.EN);

    if (role === 'buck' || role === 'boost') {
      if (!swp) { res.gaps.push(ic.ref + ' 缺开关脚（SW/LX/PH），' + role + ' 拓扑不成立'); return res; }
      if (!fbp) { res.gaps.push(ic.ref + ' 缺反馈脚（FB/ADJ），无法闭环'); return res; }
      // 同名多脚全接：MP1584 的 GND(#5) 与 EP(#9) 都要落地，只认第一个会把散热焊盘悬空；
      // 双输入（PVIN/AVIN）同理。
      for (var iv = 0; iv < g.VIN.length; iv++) R.push(r(ic.ref, g.VIN[iv].pinNumber, VIN));
      for (var ig = 0; ig < g.GND.length; ig++) R.push(r(ic.ref, g.GND[ig].pinNumber, GND));
      R.push(r(ic.ref, swp.pinNumber, SW));
      R.push(r(ic.ref, fbp.pinNumber, FB));
      if (enp) {
        R.push(r(ic.ref, enp.pinNumber, VIN));
        res.decisions.push({ ref: ic.ref, role: null, note: true,
                             evidence: '使能脚 ' + enp.pinName + ' 直接拉高到 VIN（未检测到分压）', strong: false });
      }
    } else if (role === 'linear') {
      if (!v) { res.gaps.push(ic.ref + ' 缺输入脚（IN/VIN），线性稳压不成立'); return res; }
      if (!o) { res.gaps.push(ic.ref + ' 缺输出脚（OUT/VOUT），线性稳压不成立'); return res; }
      // 同名多脚（AMS1117 有两个 VOUT）全部接上，只认第一个就会漏
      for (var a = 0; a < g.VIN.length; a++) R.push(r(ic.ref, g.VIN[a].pinNumber, VIN));
      for (var b = 0; b < g.GND.length; b++) R.push(r(ic.ref, g.GND[b].pinNumber, GND));
      for (var c = 0; c < g.VOUT.length; c++) R.push(r(ic.ref, g.VOUT[c].pinNumber, VOUT));
      if (fbp) {
        if (ex['R_FB1'] && ex['R_FB2']) {
          // 可调型（LM317 / AMS1117-ADJ）：ADJ 必须接分压中点，直接接地会把输出钉死在最低档
          R.push(r(ic.ref, fbp.pinNumber, FB));
          R.push(r('R_FB1', 1, VOUT)); R.push(r('R_FB1', 2, FB));
          R.push(r('R_FB2', 1, FB)); R.push(r('R_FB2', 2, GND));
          used.R_FB1 = used.R_FB2 = 1;
        } else {
          // 无分压件：固定输出版本的 ADJ/GND 脚，落到地
          R.push(r(ic.ref, fbp.pinNumber, GND));
        }
      }
    }

    // 外围件：只在"位号语义明确"时接
    if (role === 'buck' || role === 'boost') {
      if (ex['L1']) {
        if (role === 'buck') { R.push(r('L1', 1, SW)); R.push(r('L1', 2, VOUT)); }
        else { R.push(r('L1', 1, VIN)); R.push(r('L1', 2, SW)); }
        used.L1 = 1;
      } else {
        res.gaps.push('缺电感 L1：' + role + ' 拓扑必须有储能电感');
      }
      if (ex['D1']) {
        if (role === 'buck') { R.push(r('D1', 1, SW)); R.push(r('D1', 2, GND)); }
        else { R.push(r('D1', 1, SW)); R.push(r('D1', 2, VOUT)); }
        used.D1 = 1;
      }
      if (ex['C_BST'] && bstp) {
        R.push(r(ic.ref, bstp.pinNumber, BST));
        R.push(r('C_BST', 1, BST)); R.push(r('C_BST', 2, SW));
        used.C_BST = 1;
      }
      else if (bstp) res.gaps.push(ic.ref + ' 有自举脚 ' + bstp.pinName + ' 但 BOM 里没有 C_BST，自举电容缺失');
      if (ex['R_FB1'] && ex['R_FB2']) {
        R.push(r('R_FB1', 1, VOUT)); R.push(r('R_FB1', 2, FB));
        R.push(r('R_FB2', 1, FB)); R.push(r('R_FB2', 2, GND));
        used.R_FB1 = used.R_FB2 = 1;
      } else {
        res.gaps.push('缺反馈分压 R_FB1/R_FB2：FB 悬空，输出无法稳压');
      }
      if (cmpp) {
        if (ex['R_COMP'] && ex['C_COMP']) {
          R.push(r(ic.ref, cmpp.pinNumber, COMP));
          R.push(r('R_COMP', 1, COMP)); R.push(r('R_COMP', 2, COMP_MID));
          R.push(r('C_COMP', 1, COMP_MID)); R.push(r('C_COMP', 2, GND));
          used.R_COMP = used.C_COMP = 1;
        } else {
          res.gaps.push('有补偿脚 ' + cmpp.pinName + ' 但 BOM 里没有 R_COMP/C_COMP，环路补偿缺失');
        }
      }
    }
    if (ex['C_IN']) { R.push(r('C_IN', 1, VIN)); R.push(r('C_IN', 2, GND)); used.C_IN = 1; }
    if (ex['C_OUT']) { R.push(r('C_OUT', 1, VOUT)); R.push(r('C_OUT', 2, GND)); used.C_OUT = 1; }

    // 没被任何规则引用的引脚，逐条说明原因（避免"看着接完了"）
    var covered = {};
    for (var q = 0; q < R.length; q++) {
      if (R[q].ref === ic.ref) covered[R[q].pinName] = 1;
    }
    for (var p2 = 0; p2 < (ic.pins || []).length; p2++) {
      var pp = ic.pins[p2];
      if (covered['#' + pp.pinNumber]) continue;
      var nm = String(pp.pinName || '');
      var why = '未接线（不是电源拓扑必需脚）';
      if (/^(NC|DNC|RSVD|N\/C)$/i.test(nm)) why = '悬空（符号标注 NC）';
      else if (/^(VCC|VDD|LDO|VREG|INTVCC)$/i.test(nm)) why = '未接线：内部 LDO 输出，需外挂旁路电容，请人工补';
      else if (/^(AAM|MODE|SYNC|SS|FREQ|RT|CLK|PG|PGOOD|FLAG)$/i.test(nm)) why = '未接线：模式/频率/状态脚，按需人工补';
      res.gaps.push(ic.ref + '.' + pp.pinNumber + '(' + (nm || '无引脚名') + ') ' + why);
    }

    // 孤儿件：BOM 里有、但新芯片根本用不上的外围件。
    // 换芯片时最容易踩——原板的补偿 RC 留在 BOM 里，新片没有 COMP 脚，
    // 两颗器件就白放着并让 DRC 报悬空（实测 TPS54302 板上 R_COMP.2）。
    var usedRef = {};
    for (var u = 0; u < R.length; u++) usedRef[R[u].ref] = 1;
    usedRef[ic.ref] = 1;
    var orphanNote = {
      'R_COMP': '新主芯片没有补偿脚（COMP/ITH）', 'C_COMP': '新主芯片没有补偿脚（COMP/ITH）',
      'C_BST': '新主芯片没有自举脚（BST/BOOT）', 'C_EN': '未检测到使能分压'
    };
    res.orphans = [];
    for (var oi = 0; oi < refs.length; oi++) {
      var rr = refs[oi];
      if (usedRef[rr]) continue;
      res.orphans.push({ ref: rr,
        reason: orphanNote[rr] || '未被任何规则引用（这颗新芯片用不上）' });
    }
    // 孤儿件由 res.orphans 单独给出（每条带原因），不再往 gaps 里塞汇总，避免重复打印

    res.decisions.unshift({ ref: ic.ref, role: role, evidence: d.evidence, strong: !!d.strong,
                            rules: R.length });
    res.ok = R.length >= 4;
    if (!res.ok) res.gaps.push('推断出的规则太少（' + R.length + ' 条），不足以成板');
    return res;
  }

  /* =========================================================================
   * facts(meta)：AI 经验闭环的"事实导出"入口。
   * -------------------------------------------------------------------------
   * 纯函数、零 EDA 依赖。输入一份从真实器件库导出的 meta（引脚 + 库字段），
   * 输出**逐脚的事实**：每个引脚被归到哪个功能组、哪些脚当前别名认不出、
   * 拓扑判定靠的什么证据、以及给 AI 的结构化提议提示。
   *
   * 设计要点：这一层只陈述事实、不做任何接线决策，也不修改在线链路。
   * AI 读这份 JSON 提议"别名补丁 / 新器件归类"，补丁进闸门（单测+真机+
   * 电气自检）通过后才能写回 ALIAS 与 tests——经验因此变成可审计的代码。
   * ======================================================================= */
  function facts(meta) {
    meta = meta || {};
    var pins = meta.pins || [];
    // 已知"如实标注、不接线"的脚：NC/内部 LDO/模式/频率/状态脚。
    // 这些不是"别名没认出"，而是认得出、按设计就该悬空——不应生成 alias 提议，
    // 否则 AI 会把 SS 误并进 COMP、VREG5 误并进 VIN，制造电气错误。
    var KNOWN_UNUSED = /^(NC|DNC|RSVD|N\/C|VCC|VDD|LDO|VREG\d*|INTVCC|AAM|MODE|SYNC|SS|FREQ|RT|CLK|PG|PGOOD|FLAG)$/i;
    var knownNote = function (nm) {
      if (/^(NC|DNC|RSVD|N\/C)$/i.test(nm)) return '符号标注 NC，悬空';
      if (/^(VCC|VDD|LDO|VREG\d*|INTVCC)$/i.test(nm)) return '内部 LDO 输出，需外挂旁路电容';
      return '模式/频率/状态脚，按设计不接线';
    };
    var perPin = [];
    var recognized = {};
    var unrecognized = [];
    var knownUnused = [];
    for (var i = 0; i < pins.length; i++) {
      var p = pins[i] || {};
      var pn = String(p.pinNumber === undefined || p.pinNumber === null ? '' : p.pinNumber);
      var nm = String(p.pinName === undefined || p.pinName === null ? '' : p.pinName);
      var group = null;
      for (var k in ALIAS) {
        if (hit(nm, k)) { group = k; break; }
      }
      var row = { pinNumber: pn, pinName: nm, group: group };
      if (group) {
        recognized[group] = (recognized[group] || []).concat([{ pinNumber: pn, pinName: nm }]);
      } else if (KNOWN_UNUSED.test(nm)) {
        row.status = 'known-unused';
        row.note = knownNote(nm);
        knownUnused.push({ pinNumber: pn, pinName: nm, note: row.note });
      } else {
        row.status = 'unrecognized';
        unrecognized.push({ pinNumber: pn, pinName: nm });
      }
      perPin.push(row);
    }

    var d = roleOf(meta);
    var groups = d.groups || groupsOf(pins);

    // 给 AI 的提议提示：把"哪些脚没认出"翻译成结构化任务，而不是让模型自由发挥。
    // 每条提示都带引脚真实名字，AI 据此提议把哪个别名加进哪个功能组。
    var hints = [];
    if (!d.role) {
      hints.push({
        type: 'topology',
        reason: d.evidence,
        ask: '该器件拓扑认不出。提议 Function/Topology/Description 的关键字归类，' +
             '或说明为何必须人工指定 --topology'
      });
    }
    for (var u = 0; u < unrecognized.length; u++) {
      var up = unrecognized[u];
      var nm2 = up.pinName;
      // NC / 电源内部脚 / 模式脚：这些是"如实标注"类，不需要补别名
      if (/^(NC|DNC|RSVD|N\/C)$/i.test(nm2)) continue;
      hints.push({
        type: 'alias',
        pinName: nm2,
        pinNumber: up.pinNumber,
        ask: '引脚 ' + nm2 + ' 未被任何功能组识别。若它属于 ' +
             'VIN/GND/SW/FB/EN/BST/COMP/VOUT 之一，提议把别名加入对应组；' +
             '若是器件特有脚（内部 LDO/模式/状态），说明应继续保持未接线'
      });
    }

    return {
      identity: {
        part: String(meta.part || ''),
        name: String(meta.name || ''),
        lcsc: String(meta.lcsc || ''),
        package: String(meta.package || ''),
        manufacturerPart: String(meta.manufacturerPart || '')
      },
      library: {
        function: String(meta.function || ''),
        topology: String(meta.topology || ''),
        description: String(meta.desc || '')
      },
      pins: perPin,
      recognized: recognized,
      unrecognizedPins: unrecognized,
      knownUnusedPins: knownUnused,
      role: { name: d.role, evidence: d.evidence, strong: !!d.strong },
      summary: {
        totalPins: pins.length,
        recognizedPins: Object.keys(recognized).reduce(function (n, k) {
          return n + recognized[k].length;
        }, 0),
        knownUnusedCount: knownUnused.length,
        unrecognizedCount: unrecognized.length,
        // 覆盖率 = 已归类 + 已知不接线（都算"已解释"），只剩真陌生脚算缺口
        coverage: pins.length ? (pins.length - unrecognized.length) / pins.length : 0
      },
      proposalHints: hints,
      // 单颗器件自身的判定快照。注意：整机能否成板还取决于外围件（L1/C_BST 等），
      // 那是 BOM 级别的事；这里只陈述"这颗芯片的引脚能支撑什么角色"。
      verdict: {
        roleDetected: !!d.role,
        role: d.role,
        hasSwitchPin: groups.SW.length > 0,
        hasBootstrapPin: groups.BST.length > 0,
        hasFeedbackPin: groups.FB.length > 0,
        powerPinCount: groups.VIN.length + groups.GND.length
      }
    };
  }

  return { infer: infer, roleOf: roleOf, hit: hit, ALIAS: ALIAS, _norm: norm, facts: facts };
})();

if (typeof module !== 'undefined' && module.exports) module.exports = WISH2HW_INFER;
