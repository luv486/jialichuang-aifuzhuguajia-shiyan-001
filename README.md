# 许愿式硬件开发 Agent（wish2hw）

> 一句话需求 → 结构化设计意图 → 自动选型/BOM → 电气规则校验 → EDA 工程与制造文件
>
> 统一参赛话题：`#嘉立创EDA CLI API AI硬件开发工具生态热身赛`
> 赛道：AI Agent 赛道 · 选题：许愿式硬件开发

## 这个项目解决什么问题

硬件开发的起点是"一句话想法"，但从想法到可投板的工程，中间横着 4 道坎：

1. **需求要靠人翻译**：客户说"锂电池供电、Type-C 充电的呼吸灯"，工程师要在脑子里翻译成电压轨、充电拓扑、定时参数。
2. **选型靠经验**：同样 12V→3.3V/0.5A，新手会顺手用 AMS1117，实际热耗 4.35W 直接烧板；老手才改开关降压。
3. **规则靠事后检查**：电容耐压、Type-C CC 下拉、I2C 上拉，漏一个就返板。
4. **改动靠重画**：需求一变，前面三步重来。

`wish2hw` 把这 4 步压缩成一条可复现、可核验的命令行链路：**输入一句中文，输出带证据的设计意图、BOM、校验报告和制造文件清单**。

## 快速开始

零第三方依赖，仅需 Python 3.10+。

```bash
git clone https://github.com/luv486/jialichuang-aifuzhuguajia-shiyan-001.git
cd jialichuang-aifuzhuguajia-shiyan-001

# 1) 一句话生成设计
python -m wish2hw "请做一块锂电池供电的555呼吸灯板，要能Type-C充电，呼吸周期2秒" --out out/demo

# 2) 跑全部测试案例
python tests/run_cases.py

# 3) 查看 EDA 客户端/CLI 状态
python -m wish2hw --probe
```

Windows 下控制台若出现中文乱码，先执行 `chcp 65001`。

## 三个可运行测试案例

全部为纯标准库实现，不联网、不需要 EDA 客户端即可复现。

| 案例 | 输入需求 | 预期结果（可核验） |
|---|---|---|
| `case01_555_breathing_led` | 锂电池供电的 555 呼吸灯板，Type-C 充电，周期 2 秒 | 板型 `timer_led`；识别输入 3.7V、周期 2000ms；BOM 含 NE555 / TP4056 / Type-C-16P；定时周期反算 1.930s（偏差 3.5% ≤ 15%）；校验 `PASS` |
| `case02_boost_5v_to_12v` | 5V 输入转 12V 输出，输出电流 1A 的升压模块 | 板型 `boost`；输入 5V / 输出 12V / 1A；选 MT3608 + SS34 + 22µH；反馈分压按 Vout 反算；校验 `PASS` |
| `case03_buck_sensor_node` | 12V 输入，3.3V/500mA 稳压输出，带 OLED 显示和 I2C 温湿度传感器 | 板型 `buck`；12V→3.3V/0.5A；**规则判定 LDO 热耗 4.35W 不可接受，自动改选 MP1584EN 开关降压**；补齐 I2C 上拉与主控；校验 `PASS` |

运行输出示例：

```
运行 3 个案例
------------------------------------------------------------------------------
[PASS] case01_555_breathing_led  锂电池供电的 555 呼吸灯板（Type-C 充电）
[PASS] case02_boost_5v_to_12v  5V 转 12V / 1A 升压模块
[PASS] case03_buck_sensor_node  12V 转 3.3V/500mA 带 OLED 与 I2C 温湿度传感器
------------------------------------------------------------------------------
结果：3/3 通过
工件：.../out
```

每个案例产物（便于人工复核）：

```
out/caseXX/
├── spec.json            # 结构化设计意图（解析结果）
├── plan.json            # 设计任务 DAG
├── checks.json          # 规则校验报告（每条带证据数值）
├── bom.csv              # BOM（含选型理由列）
├── board_preview.svg    # 板框预览（mock）
└── manufacturing/       # 模拟网表 / Gerber / 钻孔 / 坐标文件
```

## 用外部 BOM 换料（可复现）

换一颗主芯片不必改代码，也不用 monkeypatch：写一个 JSON 文件描述改动，`--bom` 读入即可。
典型场景是降压板把 MP1584EN 换成 TPS54302DDCR（现成示例 `tests/bom_tps54302.json`）：

```bash
python -m wish2hw "12V输入，3.3V/500mA稳压输出" --backend lceda \
  --out out/swap_tps54302 --bom tests/bom_tps54302.json
```

两种模式：

- **patch（默认）**：按位号覆盖默认 BOM 的某些字段，外围件原样保留。适合换料。

```json
{
  "mode": "patch",
  "note": "降压主芯片换成 TPS54302DDCR",
  "overrides": {
    "U1": {"value": "TPS54302DDCR", "part": "TPS54302DDCR 同步降压",
           "package": "TSOT-23-6", "lcsc": "C316459"}
  },
  "remove": ["R_COMP"],
  "add": [{"ref": "C_NEW", "value": "100nF", "part": "CAP 100nF/16V",
           "package": "0402", "kind": "capacitor", "rated_v": 16.0, "unit_price": 0.02}]
}
```

- **replace**：整份 BOM 由 `items` 数组给出，不再使用默认选型。

```json
{"mode": "replace", "items": [
  {"ref": "U1", "value": "TPS54302DDCR", "part": "TPS54302DDCR", "package": "TSOT-23-6",
   "kind": "ic", "qty": 1, "unit_price": 1.2, "lcsc": "C316459"}
]}
```

关键行为（都已单测覆盖）：

- 文件里显式写的 `lcsc` 是用户决定，**不会被内置编号表覆盖**，来源标记为 `external`；
  换料后立创编号仍是你指定的那个，不是被"纠正"回原型号。
- 位号写错、字段名拼错、缺必填字段都会**明确报错并列出可选值**，不静默无效。
- 产物目录落 `bom_effective.json`（实际生效 BOM，去掉内部标记）和 `bom_override.json`
  （变更摘要），同一文件重跑结果一致，便于复现与审计。

## 换器件的事实导出（AI 经验闭环第 1 环）

换一颗规则层没见过的芯片时，先把它的**真实引脚/库字段**导成事实 JSON，
作为 AI 提议"别名补丁 / 新器件归类"的输入。这一步只读器件库，不改工程、
不画线、不碰在线生成链路，纯确定性：

```bash
python -m wish2hw --export-facts TPS563201 --out facts/tps563201.json
python -m wish2hw --export-facts C116592     # 也可用立创编号；默认写到 out/
```

输出含逐脚归类、已知不接线脚（NC/内部 LDO/模式脚，带原因）、真正认不出的脚、
拓扑判定证据、以及给 AI 的结构化 `proposalHints`。**真认不出的脚才会生成别名
提议**，已知不接线脚被排除，避免 AI 把 SS 误并进 COMP。

完整闭环（事实导出 → AI 提议 → 闸门验证 → 沉淀进代码）见
`docs/AI经验闭环方案.md`。核心原则：**在线链路保持确定性，AI 只在离线经验
生产线上提议；补丁进闸门通过后写回 `rules_infer.js` 与单测，才算记住。**

## 增量改版（G14：只重算受影响子图）

已有工程改一句话，不必整板重画。用 `--revise-from` 指向上一次的产物目录：

```bash
# 1) 基线：记录工程 UUID 与选型快照
python -m wish2hw "12V输入，3.3V/500mA稳压输出" --backend lceda --out out/base

# 2) 改输出电压：只换 R_FB2，原位放回，只复核 FB 网络
python -m wish2hw "12V输入，5V/500mA稳压输出" --backend lceda \
  --out out/rev --revise-from out/base
```

真机结果（EDA v4.1.126）：复用 **7/10** 个元件，只改 `R_FB2`（33k→20k、
C25765），新件放回原坐标 `(750,180)`；重开工程复核 **26/26** 引脚网络全对，
其余元件、导线、符号一个没动。

规则与边界：

- 节点是位号、边是**非公共网络**（FB/SW/BST 等）。GND/VIN/VOUT 只记录、不扩散，
  否则改一颗输出电容就会把整板拖成"全量重算"。
- 上一版 `DesignSpec.constraints` 是锁定约束载体：锁定的字段或位号与新需求冲突时
  直接拒绝；外部 BOM 指定的立创编号在合并时原样保留。
- 板型/功能集合变化（降压改升压）属于结构变化，拒绝增量并提示整板重建。
- 产物 `revision_plan.json`（差分、子图、复用率）和 `revision_report.json`
  （真机替换与复核结果）。

```bash
python tests/test_revise.py   # 30 项单测：差分/闭包/冲突/编号保留/结构变化拒绝
```

## 架构

```
自然语言
   │  parser.py      规则解析（词表 + 正则，可解释）
   ▼
DesignSpec           统一的中间表示（板型/功能/接口/电源/约束）
   │
   ├─ design.py      make_plan() 任务 DAG；build_bom() 选型 + 理由
   │                    ├─ e24_nearest() 参数反算并吸附 E24 档位
   │                    └─ lcsc.annotate() 每行补立创编号 / 料号
   ├─ lcsc.py        立创编号定位：值→料号推导、已核验编号表、真实库复验
   ├─ verify.py      10 条电气/可制造性规则，输出证据数值
   └─ backends.py    后端可插拔
                        ├─ MockBackend   离线，产出结构化模拟制造文件
                        └─ LcedaBackend  真实驱动 EDA CLI（建工程/放元件/接线/DRC/导出 BOM）
```

设计要点：

- **中间表示先行**：所有能力围绕 `DesignSpec`，换解析器（规则 → LLM）不影响下游。
- **选型带理由**：每个器件都有 `reason` 字段，写在 BOM 里，评审核验不必猜。
- **校验带证据**：不是"通过/失败"，而是"计算周期 1.930s / 目标 2.000s，偏差 3.5%"。
- **后端不静默降级**：CLI 版本不足时明确报错并给出所需版本，绝不用模拟数据冒充真实产物。

## 规则清单

| 规则 | 检查内容 |
|---|---|
| R01 | 输入电压在 3–24V 常规范围 |
| R02 | 每颗电容耐压 ≥ 1.5 × 所在轨电压（按 rail_v 逐颗判定） |
| R03 | 555 定时周期 `T = 1.44·(R1+2R2)·C1` 与目标偏差 ≤ 15% |
| R04 | LED 限流后电流落在 1–20mA |
| R05 | Type-C 受电端 CC1/CC2 各一个 5.1k 下拉 |
| R06 | 锂电池充电必须存在充电管理 IC（TP4056） |
| R07 | 升压比 ≤ 12×（效率与稳定性） |
| R08 | LDO 压差 ≥ 0.9V 且线性损耗 ≤ 1.0W，否则判失败并建议改开关方案 |
| R09 | I2C 总线需要 SDA/SCL 两个上拉 |
| R10 | BOM 成本估算与约束上限比对 |

## EDA 后端接入（已打通真机链路）

官方 CLI 内置于嘉立创EDA专业版客户端（**v4.1.70+**，推荐 v4.1.118+）。本项目已在本机 **v4.1.126** 上跑通真实链路，不依赖任何记忆中的接口 —— 所有命令与 API 签名均以本机 `--help` / `doc api` 实际输出为准。

```bash
# 探测客户端、版本与 CLI 就绪状态
python -m wish2hw --probe

# 真实驱动 EDA：建工程 → 找原理图 → 激活图页 → 按立创编号放元件 → 自动接线 → DRC → 导出 BOM
python -m wish2hw "锂电池供电的555呼吸灯板，Type-C充电，周期2秒" --backend lceda --out out/eda

# 复验预置的立创编号表（用真实器件库回查编号/封装是否还对得上）
python -m wish2hw --verify-lcsc
```

一次真实运行的实际回报（非示意，2026-12-05 实测）：

```json
{
  "backend": "lceda",
  "simulated": false,
  "project_uuid": "3b607e1d23824ecb96d18b74acbe3ba3",
  "schematic_uuid": "e27c7f97b4f3d8a6",
  "steps": ["createProject", "writeArtifacts", "openProject", "findSchematic",
            "openPage", "placeComponents", "netFlags", "ownRouting",
            "netLabels", "schDrc", "pinCheck", "persist", "getBomFile"],
  "placed_count": 15,
  "planned_count": 15,
  "route_stats": { "lcsc": 15 },
  "net_rules_applied": 42,
  "route_mode": "own",
  "routes_added": 40,
  "routes_planned": 40,
  "route_plan": { "nets": 10, "routed": 40, "points": 82, "flagNets": 3, "flags": 24,
                  "offGridPins": 0, "blockedSegs": 0, "skipped": [] },
  "flags_added": 24,
  "labels_added": 16,
  "wire_ids": 40,
  "flag_anchors": 24,
  "wires_off_grid": 0,
  "wire_nets": ["VBAT", "GND", "VBUS", "CC_1", "CC_2", "TIMING",
                "DISCH", "OUT_A", "LED_A", "PROG"],
  "pin_check": { "total": 42, "matched": 42, "mismatched": [] },
  "drc": { "passed": true, "total": 2,
           "tally": { "fatalError": 0, "error": 0, "warn": 2, "other": 0 },
           "levels": { "blocking": 0, "cosmetic": 0, "review": 2 } },
  "eda_bom": { "name": "wish2hw_bom.csv", "size": 1852 }
}
```

关键结果：**15/15 元件按立创 C 编号精确取件并落地**，位号由 EDA 自动分配；**42 个引脚全部接到设计期望的网络（引脚复核 42/42）**；布线是 **40 条引脚短线（82 顶点，全部吸附 5 网格）+ 24 个网络符号（地 14 / 电源 10）+ 16 个网络标签**，**10/10 网络连通**；**网格外顶点 0 个**；DRC **0 fatal / 0 error / 2 warning**（`USBC1.B8` 悬空 + 1 条匿名网名，均属设计允许）；`getBomFile` 输出 **1852 字节真实内容**。

调用链（全部为编辑器内真实 API）：

| 环节 | API | 说明 |
|---|---|---|
| 起会话 | `lceda-pro open --headless true` | 隐藏窗口，返回 `sessionId` |
| 执行代码 | `lceda-pro invoke --session <id> --code-file <js>` | 源码在编辑器命令空间内运行 |
| 建工程 | `eda.dmt_Project.createProject(友好名, …)` | 返回工程 UUID，`undefined` 即失败 |
| 打开工程 | `eda.dmt_Project.openProject(uuid)` + `waitForReady()` | 未打开工程时原理图接口无上下文 |
| 找原理图 | `eda.dmt_Schematic.getAllSchematicsInfo()` **轮询** | 工程创建后原理图异步出现，立即查为空 |
| 激活图页 | `eda.dmt_EditorControl.openDocument(图页UUID, splitScreenId)` + `waitForDocumentReady` | **必须传图页 UUID**；`splitScreenId` 取自 `getSplitScreenTree().id` |
| 按编号取件 | `eda.lib_Device.getByLcscIds([C编号], 系统库UUID, true)` | 唯一标识取件；官方注明**不依赖库索引就绪**，冷启动可用 |
| 按料号取件 | `eda.lib_Device.search(<精确料号>)` | 如 `0402WGF6202TCE` 唯一命中 62kΩ 0402，覆盖任意算出的阻值 |
| 取符号尺寸 | `eda.lib_Symbol.getGeometry(symbolUuid, 库UUID)` | 返回 `fullBBox`（含引脚，布局占位）与 `bodyBBox`（不含引脚，布线避让） |
| 放元件 | `eda.sch_SourcePrimitiveComponent.add({…})` | 源数据层，不依赖界面渲染；返回 `{primitiveId, designator}` |
| 读引脚坐标 | `eda.sch_SourcePrimitiveComponent.get({projectId, primitiveId})` | detail 里直接带 `pins[{pinNumber, pinName, x, y}]` **绝对坐标** |
| 读网表映射 | `eda.sch_Netlist.getNetlist('JLCEDA')` | **只读**，取 `pinInfoMap` 做"引脚名 → 引脚号"映射；`setNetlist` 已彻底不用（见下） |
| 自己落线 | `eda.sch_PrimitiveWire.create([x1,y1,x2,y2], net)` | 业务层才是持久写入；入参必须是**扁平坐标串**（点对数组抛 `create failed!`）。信号线用空名建、名字交给标签 |
| 电源符号 | `eda.sch_PrimitiveComponent.createNetFlag(type, net, x, y, rot, mirror)` | 6 个**位置参数**；`type ∈ Power/Ground/AnalogGround/ProtectGround`；`rot` 0/90/180/270 = 朝上/左/下/右；符号自带一条零长锚点线 |
| 网络标签 | `eda.sch_SourcePrimitiveAttribute.addNetLabel({projectId, schematicName, pageName, net, x, y})` | 挂在导线上，**同名标签即同一网络**（互不相接也不会并组）；业务层 `createNetLabel` 在 headless 下稳定返回 undefined |
| 引脚复核 | `eda.sch_Netlist.getNetlist('JLCEDA')` 逐脚比对期望网络 | 唯一能证明"真的接对了"的证据。数量对不等于接对：曾出现"覆盖 8/8 但 26 个脚有 20 个变 COMP" |
| 读回导线 | `eda.sch_PrimitiveWire.getAll()` + `w.getState_Net()/getState_Line()` | 业务层接口**只作用于当前活动图页**，不接受 `projectId` |
| 刷新 | `eda.sch_Document.save()` + `waitForAllDocsConsistent()` | 不刷新则网表读到旧缓存（新元件不在、net 全空）；写入后要再等 ~1s |
| 原理图 DRC | `eda.sch_Drc.check(true, false, true)` | `includeVerboseError=true` 返回条目数组，自行按 `type` 归类 |
| 工件落盘 | `eda.sys_FileSystem.saveFileToFileSystem(目录, Blob, 文件名)` | 正斜杠路径；须在建工程前调用 |
| 导出 BOM | `eda.sch_ManufactureData.getBomFile(名, 'csv')` | **元件落地后才有内容** |
| 关闭会话 | `lceda-pro session close --session <id> --destroy` | 避免无界面进程堆积 |

### 踩过的坑（均为实测结论，写进代码注释）

1. **会话刚打开时用户上下文未就绪**：此时调 `createProject` 会抛 `Cannot read properties of undefined (reading 'username')`。解法是先用只读接口预热轮询，再对 `createProject` 做重试；直接把它当致命错误会误判。
2. **`saveFileToFileSystem` 的允许范围会变**：未打开工程时可写任意用户目录；一旦 `openProject`，写入范围收窄到工程工作区，外部目录一律返回 `false`。所以**工件落盘必须排在建工程之前**。
3. **目录串用正斜杠**：同样路径用 `\` 拼接会被判失败，`/` 稳定成功。Windows 上也不例外。
4. **C 盘文档目录默认不可写**：`C:\Users\<user>\Documents\...` 返回 `false`；D 盘可写。本工具所有输出默认落 D 盘。
5. **`getProjectsPaths` 在在线环境下不可用**：报"非半、全离线客户端环境无法调用本接口"。要拿本地工程目录路径需切半离线/全离线模式。
6. **库就绪标志不可信**：`lib_LibrariesList.getLibrariesReadyState()` 立刻返回 `"ready"`，但此时 `lib_Device.search` 仍抛 `DOCUMENT_NOT_READY`。只能**重试搜索**（实测第 5 次、约 3.3 秒才成功）。
7. **业务层放置 API 在 headless 下必超时**：`eda.sch_PrimitiveComponent.create(...)` 30 秒一个都不返回，因为它依赖文档渲染。改用**源数据层** `eda.sch_SourcePrimitiveComponent.add(options)`，不碰 UI。
8. **必须激活图页才能放置**：不调 `openDocument` 会报 `原理图不存在` 或"请先调用 openDocument 激活目标图页"。且 `openDocument` 要传**图页 UUID**（来自 `getAllSchematicsInfo()[i].page[0].uuid`），传原理图 UUID 会拿不到就绪状态。
9. **原理图是异步出现的**：建工程后立刻 `getAllSchematicsInfo()` 得到 `[]`，需轮询（实测 1–2 次、约 1.4 秒）。
10. **`createSchematic(boardName)` 传具体板名会返回 `null`**：不传参才成功。
11. **器件模糊搜索的排序完全不可用于选型**：搜 `5.1k` 前 50 条全是通孔大功率电阻，搜 `10k` 会命中 BGA 芯片和电位器，搜 `LED` 会命中数码管。只靠名字+封装二次筛选只能"尽量对"，必然错配。**解法是改用立创 C 编号**（见下条），不要跟排序较劲。
12. **`searchByProperties({partNumber})` 是坏的**：该版本稳定返回空数组（属性过滤退化）。但 `search(<精确料号>)` 反而唯一命中 —— 所以"值 → JLC 料号 → 精确搜索"是可行路径，而"属性精确检索"不可行。
13. **`getByLcscIds` 返回的对象缺点位**：`footprintName` 为空、`footprint.name` 为空串，封装信息只能从 `otherProperty["Supplier Footprint"]` 读；`Value` / `Voltage Rating` 同理。
14. **网表里的引脚名不等于数据手册**：同一颗 NE555，`C504549` 写 `RESET`，`C7593` 写 `RST`。LED（`NCD0805R1`）的引脚名是符号 `+` / `-`，名字匹配会退化成空串，只能按**引脚号**定位。规则里要支持别名与 `#引脚号` 两种写法。
15. **布局不能硬编码列距**：A4 横向约 1169×826 单位，超界会被 DRC 判 `OBJECTOUTSIDESHEET`。而符号尺寸差异极大——`STM32F103C8T6` 的 `fullBBox` 是 **170×250**，比原来 160 的行高还高 90；OLED 模块、Type-C 16P 同理。固定 4 列 / 270×160 必然重叠或出界（实测 MCU 板 8 条阻塞告警）。解法是先取 `lib_Symbol.getGeometry().fullBBox` 的真实占位，再按行装箱。
16. **`sch_Drc.check` 的 `strict=true` 把 warning 也算不通过**：所以"只有 warning 却返回 false"是设计如此。要区分真错误，必须传 `includeVerboseError=true` 拿条目数组。
17. **两层 API 的签名完全不同，混用会静默失败**：`sch_PrimitiveWire.getAll()` / `get(id)` 是业务层，只看当前活动图页，参数只有 `net` / `primitiveId`；传 `{projectId, schematicName, pageName}` 会被当成网络名或 id 字符串，**稳定返回空数组**。这正是"导线明明写入成功、网络覆盖却显示 0/N"的原因——当时误以为是布线失败。要 `projectId` 的是源数据层 `sch_SourcePrimitiveComponent.get(options)`。
18. **官方 API 类型定义就在安装目录，别猜参数**：`resources/app/assets/pro-api/<版本>/api-types.d.ts`，21 万行，含签名、参数说明和可运行示例。`createNetFlag(type, net, x, y)` 是**位置参数**，传对象字面量会抛"数据不符合规范"——这种错误光看返回值根本查不出来。
19. **`sch_SourcePrimitiveWire.add` 的 `line` 只认两种写法**：点对 `[[x,y],[x,y],…]` 或分段坐标串 `[[x1,y1,x2,y2,…],…]`。扁平 `[x1,y1,x2,y2]` 是过渡别名（首次使用内部告警）。且**相邻两点必须水平或垂直**，斜线直接返回 `WIRE_GEOMETRY_INVALID`。

## 已知限制

- 解析器为规则实现，覆盖常见电源/定时/传感器场景；未覆盖的表述会进入 `unknown_terms`，不臆造。
- 目前只做"直流电源 + 定时 + 数字外设"类板卡，不含射频、电机驱动、高压隔离。
- **工程、原理图、元件均为 EDA 真实对象**：15/15 元件按立创编号精确取件，EDA 侧可导出真实 BOM。
- **自动接线是自研网格对齐布线器**（`wish2hw/router.js`），不是 EDA 的 `autoRouting`。原因：`autoRouting` 自选通道坐标（实测 `105.83` / `286.36` / `280.61` 恰好是两排引脚的中点），5 的倍数取中点必然产生 2.5 偏移，每条走线的端点都落在网格外，DRC 报 `NETOBJECTONGRID`。既然算通道是它自己的事，就不让它算：读回引脚绝对坐标 → 自己生成短线写回 → 自己命名网络。
  - 画法不是"引脚到引脚连线"，而是**人手绘原理图的两件套**：电源网络用**网络符号**（GND/VIN/VOUT，符号落在线端），信号网络用**短线 + 同名标签**（SW/FB/BST/COMP…）。上一版把每个网络连成跨板折线，结果 5 条线在同一个 y 通道互相压线，被 EDA 并成一个 WIRE 组、整板 26 个脚有 20 个被改成 `COMP`。
  - 五种板型实测：**引脚复核 139/139 全对**、**网格外顶点 0 个**、**网络 100% 连通**，警告从合计 40 条降到 7 条，剩下的全是"设计允许的悬空脚"（NC / FREQ / Type-C B8 / 未用 IO）与 1 条匿名网名，一条网格噪声都没有。
  - 命名语义来自 4 个对照实验：同名但**互不相接**的两次 `create` 各成一组、各自保留网络名；两条互不相接的线挂**同名标签**后 `net` 都变成该名字且仍是独立 primitive（标签即连通）；整板直接给导线写网络名反而会串网（降压板 26 个脚错 6 个）；`setNetlist(..., 'Wire')` 会**自己画线**并把板子短接，所以干脆完全不导入网表。
  - 退化路径也踩过坑：周边放不下标签时，**不能把标签直接放在引脚坐标上**——555 板实测 `addNetLabel` 静默失败，`TIMING` 有 1 个脚因此丢名；改成"留一格短线 + 标签挂线端"后 42/42 全对。
  - 布线算法是纯函数，`node tests/test_router.mjs` 不启动 EDA 就能验证：顶点在 5 网格、相邻点水平或垂直、信号线 ≤3 顶点、引脚要么在线上要么有符号、无跨网络共线重叠、标签锚点不落在别的网络引脚上。
  - 引脚朝向按「引脚相对**本体框**的越界量」判定，不能按「相对框中心的方向」：STM32 的 1 号脚在 `(-85,115)`、本体框 `(-75..75, -125..125)`，按中心算会误判成朝下，实际是左侧水平伸出。
- 接线规则按**电源拓扑**分块（`_net_rules` 先判板上有哪颗主芯片，再给网络），不再按位号平铺。平铺的教训：升压板的 `D1`（肖特基）会被 555 的 LED 规则连到 `LED_A`、`C_IN/C_OUT` 被当成去耦接到 `VBAT`，网络连错但数量看起来正常。
- **立创编号覆盖以本机实测为准**：31 条预置编号全部回查通过，`--verify-lcsc` 可随时复验；未预置的器件会退到「料号 → 值+封装+耐压 → 名称模糊」，并在结果里如实标注用了哪条路径。
- **同一 (值,封装) 支持按耐压择优**（`CAP_LCSC_HV`）：0402/100nF 基础库只有 16V，放到 12V 轨上过不了 1.5 倍降额，会自动换 50V 件（C110251）；12V 输入的滤波电容同理会选 25V 件。
- **大容量高压电容的真相**：库里 **1206 封装的 100uF MLCC 只有 6.3V/10V，没有 25V 件**，写 25V 的 `C99` 扩展编号 Value/Voltage 属性为空、来源不明，不能用。所以默认选型改用真实可取的标准件：**10uF/25V/1206**（C3839999）做输入滤波、**22uF/25V/1206**（C2835562）做升压输出滤波；确实要 100uF 时用贴片电解 **100uF/25V**（C970685），50V 场合自动换高压替身（C51139772），封装按库里真实字符串 `SMD,D6.3xL7.7mm` 写。没有同封装高压替身时会在 `lcsc_note` 明确警告，不静默放行。真机降压 26/26、升压 17/17，耐压未核实告警消失。
- **DRC 只判读、不改图，但会分诊**：每条告警都落到具体对象（位号/引脚/网络名），按规则分三级——阻塞（fatal/error 或跑出图纸）、不影响（`NETOBJECTONGRID` 类）、待确认（如 `CHECKFLOATPIN` 引脚悬空）。`--route-mode auto` 可复现旧行为做对照。
- **改图：不是不能改，是只能"删了重画"**。实测（`tmp/probe_live.js`，v4.1.126）：业务层 `sch_PrimitiveWire.modify(id,{line})` 返回新几何但读回仍是原坐标（空转）；而业务层 `sch_PrimitiveWire.delete([id])` 返回 `true`、`getAll` 归零、`save()` 后重开仍为 0——**真的会删**。早前"改不了图"的结论测的是源数据层 `remove`（静默失败），结论已修正。
- **自愈按网络重建，不按单脚修**：在 `U1.1`（SW）上放一个 VOUT 符号，四个 SW 脚会**全部**变成 VOUT——因为信号线是「空名导线 + 同名标签」，同名标签把几条线绑成同一个网络，符号落上去整条网络被改名。所以修复流程是：定位 → 删掉该网络的一切（符号、以它引脚为端点的线、锚在这些点的标签）→ 按规则把该网络每个脚重新铺一遍 → 重新复核，最多 2 轮、没改善就停。`--fault U1.1=VOUT` 可复现：复核 22/26 → 自愈删 18 处、重画 7 处 → **26/26**，重开工程 4 个 SW 脚全对。
- **网格是 5 单位（0.05in），不是 10**。`autoRouting` 没有网格参数（`ISCH_DocumentAutoRoutingOptions` 只有 `uuids/netlist/designatorDeviceTypeMap`），无法从源头要求它对齐网格——这也是自研布线器存在的直接原因。
- **换器件不再静默失败（规则推断层）**：`_net_rules` 是「型号字符串匹配模板」，换一颗同类 DC-DC（TPS5430 / MP2315 / SY8205 / LM317）就返回 0 条规则——元件照放、线一条不画，看到的是"放置 10/10 成功"却没接线的板。现在模板为空时改走 `wish2hw/rules_infer.js`：用**引脚功能别名**（`IN|VIN|VI`、`SW|LX|PH`、`FB|VFB|ADJ`、`BST|BOOT`、`GND|VSS|EP`）+ **引脚结构签名**（有自举脚 ⇒ 高边驱动 ⇒ 降压类）+ **立创库拓扑字段**（`Function=降压型` / `Topology=升压式` / `Description`）推断接线。实测换 TPS54302 → 20 条规则、20/20 引脚全对；换 MP2315（库无描述，且有 `VCC`／`AAM` 脚）→ 20/20，两个脚如实留空并说明原因。2026-12-06 又补测三颗全新芯片：TPS563201（自举脚 `VBST`）、MP2307 / SY8205（自举脚 `BS`、散热焊盘 `EXP`）——它们曾因别名表缺项导致「流程报成功但自举电容没接」的静默错误；现在别名表覆盖 `VBST|BS|EXP|FEEDBACK|ONOFF`，真机换 TPS563201 生成 20 条规则、20/20 引脚全对，回读确认 `VBST→BST`、`C_BST→BST/SW`。非标准命名（如 XL1509 的 `OUTPUT` 开关脚）仍明确拒绝，不猜。
  - 证据不足时**不猜**：分不清升压降压就要求 `--topology buck|boost|linear`；"线性稳压"与 BOM 里的电感矛盾时直接拒绝（LM2596 的开关脚就叫 `OUTPUT`，按名字会被误判成 LDO）。拒绝发生在**放置元件之前**，不留半成品工程。
  - 别名表刻意不含 `VCC/VDD`：MP2315 的 7 脚叫 `VCC`，是内部 LDO 输出，按 VIN 处理会短到输入轨上。
  - 换芯片后留下的孤儿件（如没有补偿脚时的 `R_COMP/C_COMP`）逐条报出，而不是留给 DRC 去报"悬空"。
  - 边界：只覆盖"同类器件换料"，**不覆盖拓扑结构变化**（降压改升降压、加运放做恒流仍需要人给出拓扑意图）。
- **修已有工程**：`--project <UUID> --repair-only` 只做复核与自愈，不重建元件与布局。适合板子在 EDA 里被人改乱后一条命令救回来，也适合"关掉会话重开后接线是否还在"这类回归。实测把 `FB` 的线删掉、又在 `U1.1` 压一个 `VOUT` 符号，跑完 `21/26 → 26/26`。
- **位号可控**：放置时用 `designator` 指定设计位号（`L1` 不再被 EDA 编成 `U2`），所以规则里的 `ref` 与工程里的位号一致；此前只能靠一张 `desigOf` 映射表去追。
- 布线器目前是「分组短线 + 引脚本位避让 + 网格吸附」，不是完整的迷宫布线：不做跨网络拥塞优化。引脚密度高的板子（如 48 脚 MCU 全用满）会出现个别"标签只能压着相邻文字"的位置，但电气 100% 正确。
- 尚未转 PCB 与导出真实 Gerber；`mock` 后端的 `manufacturing/` 为链路验证用模拟文件，**不可直接下单**。
- 成本为小批量估算，不含 PCB 与 SMT 加工费。


## 目录结构

```
wish2hw/          # 主包：parser/spec/design/lcsc/bomfile/revise/facts/router.js/rules_infer.js/verify/backends/cli
  router.js       # 自研网格对齐布线器（纯函数，EDA 模板内联 + node 单测共用）
  rules_infer.js  # 规则推断层 + facts() 事实导出（纯函数，逐脚归类/AI 提议提示）
  bomfile.py      # 外部 BOM 覆盖：按位号换料（patch）/ 整份替换（replace），编号锁定
  revise.py       # 增量改版：需求差分 + 锁定约束 + 非公共网络子图闭包
  facts.py        # 器件事实导出器：按型号/编号取件取几何，输出结构化事实 JSON
tests/cases/      # 3 个案例定义（JSON，run_cases.py 只扫这里）
tests/bom_tps54302.json      # 换料示例（TPS54302，不放在 cases/，避免被案例扫描误读）
tests/bom_tps563201.json     # 换料示例（TPS563201，自举脚名 VBST 的全新器件）
tests/run_cases.py
tests/test_bomfile.py        # 外部 BOM 单测（python，不启动 EDA）
tests/test_revise.py         # 增量改版单测（python，不启动 EDA）
tests/test_lcsc_cap.py       # 高压电容编号与耐压降额单测（python，不启动 EDA）
tests/test_router.mjs        # 布线器几何单测（node，不启动 EDA）
tests/test_rules_infer.mjs   # 规则推断单测（node，喂真实引脚名，不启动 EDA）
tests/test_facts.mjs         # 事实导出单测（node，逐脚归类/提议提示，不启动 EDA）
docs/目标验收表.md
docs/流程复验与优化方案.md
docs/AI经验闭环方案.md
```

## 参赛信息

- 赛事：嘉立创EDA「AI 驱动硬件开发工具生态热身赛」
- 赛道：AI Agent 赛道（选题：许愿式硬件开发）
- 统一参赛话题（必填）：`#嘉立创EDA CLI API AI硬件开发工具生态热身赛`
- 报名立项与作品提交窗口：2026-12-03 至 2027-02-12；评审公示 2027-03-01 至 03-08

## License

MIT
