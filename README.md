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

## 架构

```
自然语言
   │  parser.py      规则解析（词表 + 正则，可解释）
   ▼
DesignSpec           统一的中间表示（板型/功能/接口/电源/约束）
   │
   ├─ design.py      make_plan() 任务 DAG；build_bom() 选型 + 理由
   │                    └─ e24_nearest() 参数反算并吸附 E24 档位
   ├─ verify.py      10 条电气/可制造性规则，输出证据数值
   └─ backends.py    后端可插拔
                        ├─ MockBackend   离线，产出结构化模拟制造文件
                        └─ LcedaBackend  真实驱动 EDA CLI（建工程/建原理图/落盘）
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

# 真实驱动 EDA：建工程 → 建原理图 → 工件落盘
python -m wish2hw "锂电池供电的555呼吸灯板，Type-C充电，周期2秒" --backend lceda --out out/eda
```

一次真实运行的实际回报（非示意）：

```json
{
  "backend": "lceda",
  "simulated": false,
  "project_uuid": "e51dfc9e7983480eab3e7da6a2b965da",
  "schematic_uuid": "34e010ba35eecd6d",
  "steps": ["createProject", "writeArtifacts", "openProject", "createSchematic"],
  "written": [
    { "name": "bom.csv", "ok": true },
    { "name": "eda_project.json", "ok": true }
  ]
}
```

调用链（全部为编辑器内真实 API）：

| 环节 | API | 说明 |
|---|---|---|
| 起会话 | `lceda-pro open --headless true` | 隐藏窗口，返回 `sessionId` |
| 执行代码 | `lceda-pro invoke --session <id> --code-file <js>` | 源码在编辑器命令空间内运行 |
| 建工程 | `eda.dmt_Project.createProject(友好名, …)` | 返回工程 UUID，`undefined` 即失败 |
| 打开工程 | `eda.dmt_Project.openProject(uuid)` + `waitForReady()` | 未打开工程时原理图接口无上下文 |
| 建原理图 | `eda.dmt_Schematic.createSchematic()` | 返回原理图 UUID |
| 工件落盘 | `eda.sys_FileSystem.saveFileToFileSystem(目录, Blob, 文件名)` | 端反斜杠识别为目录 |
| 导出 BOM | `eda.sch_ManufactureData.getBomFile(名, 'csv')` | 原理图无元件时为空 |
| 关闭会话 | `lceda-pro session close --session <id> --destroy` | 避免无界面进程堆积 |

### 踩过的坑（均为实测结论，写进代码注释）

1. **会话刚打开时用户上下文未就绪**：此时调 `createProject` 会抛 `Cannot read properties of undefined (reading 'username')`。解法是先用只读接口预热轮询，再对 `createProject` 做重试；直接把它当致命错误会误判。
2. **`saveFileToFileSystem` 的允许范围会变**：未打开工程时可写任意用户目录；一旦 `openProject`，写入范围收窄到工程工作区，外部目录一律返回 `false`。所以**工件落盘必须排在建工程之前**。
3. **目录串用正斜杠**：同样路径用 `\` 拼接会被判失败，`/` 稳定成功。Windows 上也不例外。
4. **C 盘文档目录默认不可写**：`C:\Users\<user>\Documents\...` 返回 `false`；D 盘可写。本工具所有输出默认落 D 盘。
5. **`getProjectsPaths` 在在线环境下不可用**：报"非半、全离线客户端环境无法调用本接口"。要拿本地工程目录路径需切半离线/全离线模式。

## 已知限制

- 解析器为规则实现，覆盖常见电源/定时/传感器场景；未覆盖的表述会进入 `unknown_terms`，不臆造。
- 目前只做"直流电源 + 定时 + 数字外设"类板卡，不含射频、电机驱动、高压隔离。
- **工程与原理图为 EDA 真实对象**；`bom.csv` 由本工具选型结果生成（非 EDA 导出）。原理图尚无元件放置，因此 `getBomFile` 为空 —— 元件自动放置是下一阶段目标。
- `mock` 后端的 `manufacturing/` 为链路验证用模拟文件，**不可直接下单**；真实 Gerber 需在元件与布线完成后由 `pcb_ManufactureData` 导出。
- 成本为小批量估算，不含 PCB 与 SMT 加工费。


## 目录结构

```
wish2hw/          # 主包：parser/spec/design/verify/backends/cli
tests/cases/      # 3 个案例定义（JSON）
tests/run_cases.py
docs/目标验收表.md
```

## 参赛信息

- 赛事：嘉立创EDA「AI 驱动硬件开发工具生态热身赛」
- 赛道：AI Agent 赛道（选题：许愿式硬件开发）
- 统一参赛话题（必填）：`#嘉立创EDA CLI API AI硬件开发工具生态热身赛`
- 报名立项与作品提交窗口：2026-12-03 至 2027-02-12；评审公示 2027-03-01 至 03-08

## License

MIT
