---
name: battery-cycle-plot
description: 把电池测试仪导出的原始 CSV 长表和一份作图配置 JSON，画成一张可投稿的“选定圈充放电曲线 + 容量保持率与库仑效率”图（figure.svg）。凡任务涉及充放电曲线、循环性能、比容量、容量保持率、库仑效率作图，或要求运行 plot_cycles.py，使用本 Skill。直接运行随附脚本，不要现写作图代码。
---

# 电池充放电与循环性能作图

一条命令出图。列名、单位、工步识别、指标口径都由脚本按下面的规则处理；你的工作是找对输入、运行、核对、如实汇报。

```bash
python -X utf8 <本 Skill 目录>/plot_cycles.py <数据.csv> <要求.json> <输出目录>
```

只依赖 numpy 和 matplotlib，不联网，几万行数据约 1 秒。退出码 0 表示图已写出；2 表示输入有问题，这时不出图，标准错误里有一行 `error: ...` 说明原因。

## 步骤

1. **找输入。** 从任务说明里确定 CSV 和配置 JSON 的路径、输出目录。配置字段见下表；不要改写用户给的配置文件。
2. **运行脚本。** 参数顺序固定为 数据、配置、输出目录。输出目录不存在会自动创建。
3. **读标准输出和 `plot_report.json`。** 核对下面“核对清单”里的每一项。
4. **回读图面。** 运行 `python -X utf8 <本 Skill 目录>/verify_figure.py --from-output <要求.json> <输出目录>`，它从 `figure.svg` 的坐标反算每个点，和 `cycle_summary.csv` 对比，末行应为 `RESULT: PASS`。
5. **交付。** `figure.svg` 是成图；任务若要求 `result.json` 或其他字段，按任务给的输出约定填写，数值取自 `cycle_summary.csv` 和 `plot_report.json`，不要自己重算。

## 配置字段

| 字段 | 取值 | 作用 |
|-|-|-|
| `active_mass`、`active_mass_unit` | 数值；`mg` 或 `g` | 比容量 = 容量 ÷ 活性物质质量，单位 mAh g⁻¹ |
| `cycles` | 圈号列表 | 画哪些圈的充放电曲线；数据里没有的圈跳过，不留标注 |
| `retention_base_cycle` | 圈号 | 这一圈的保持率为 100% |
| `retention_of` | `discharge` 或 `charge` | 保持率用放电容量还是充电容量 |
| `coulombic_efficiency` | `discharge/charge` 或 `charge/discharge` | 库仑效率的分子/分母 |
| `width_cm` | 8.3 或 17.1 | 成图宽度；8.3 上下排，17.1 左右排 |

`active_mass` 缺失或不是正数时脚本报错退出。其余字段缺失时用默认值（`mg`、全部候选圈、基准圈 1、`discharge`、`discharge/charge`、8.3），并在 `plot_report.json` 的 `warnings` 里注明；汇报时要把用了默认值这件事告诉用户。

## 脚本怎样读数据

- **列**按表头识别，顺序和多余的列不影响。圈号列：表头含 cycle、循环、圈。工步列：内容是 `CC_Chg / CV_Chg / CC_DChg / Rest`、`Charge / Discharge / Rest`、`恒流充电 / 恒流放电 / 静置` 这类文字的列。
- **单位**取自表头的 `(mAh)`、`/mAh`、`[Ah]`、`/mA.h` 写法：电压 V 或 mV，电流 A 或 mA，容量 Ah 或 mAh，统一换成 V 和 mAh。
- **充、放、静置**：有工步列就看工步文字（电流全为正也没关系）；没有工步列看电流，正为充电、负为放电、0 为静置。静置行不进曲线，也不计容量。
- **容量**：一列（每个工步从 0 重计）或充、放两列（每圈清零、圈内累计）都支持。同一圈里的恒流充电和恒压充电接成一条线：计数器回落时，把前一段的终值加到后一段上。
- **每个半圈的容量**是这条累计曲线的终值。曲线上每个采样点都原样画出，不抽稀、不平滑、不补点。

## 缺数据时的规则

| 情况 | 图上怎样 |
|-|-|
| 整圈没有记录 | 这一圈没有任何点；`cycles` 点到它也不画、不标 |
| 这一圈只有充电或只有放电 | 没有库仑效率点；保持率只在 `retention_of` 指定的那一半存在时才有点；`cycles` 点到它时画存在的那一半 |
| 基准圈不存在，或缺 `retention_of` 指定的那一半 | 不画任何保持率点，`warnings` 里说明；不会改用别的圈当基准 |
| 记录在半圈中途中断 | 按已有记录计算和作图；脚本不判断半圈是否完整，需要你提醒用户 |

## 核对清单

`plot_report.json` 里逐项看：

- `data.columns`、`data.units`：每一列认对了吗，单位对吗。
- `data.steps_recognised_by`：按工步列还是按电流正负。
- `missing_cycles`、`cycles_with_charge_only`、`cycles_with_discharge_only`：和你对数据的了解一致吗。
- `figure_content.plotted_cycles` 与 `requested_cycles_not_in_data`：两者合起来应等于配置的 `cycles`。
- `figure_content.retention_points`、`ce_points`：点数应等于满足上表条件的圈数。
- `figure_content.layout_check`：`width_ok`、`font_sizes_ok` 为 true，`text_overlaps`、`cycle_labels_inside_plot_area`、`text_cut_by_figure_edge` 为空。
- `warnings`：每一条都要转告用户。

`cycle_summary.csv` 是每圈的充电比容量、放电比容量、库仑效率、保持率，空格表示这一项按规则不存在。

## 图面约定

- 上（或左）为选定圈的电压–比容量曲线，下（或右）为保持率和库仑效率对圈数，两者共用一个百分数纵轴，用图例和标记形状区分。
- Arial，6–7 pt；`svg.fonttype = 'none'`，文字保留为文字；线性坐标轴，刻度都是普通数字。
- 元素 id：充电曲线 `chg-n`，放电曲线 `dchg-n`，圈号文字 `cyclabel-n`（在坐标区上方的图例里，与曲线同色），保持率点 `retention`，库仑效率点 `ce`。不使用引线。
- 同一圈的充电线和放电线同色，不同圈的颜色差异大。

## 出错时

| 报错 | 处理 |
|-|-|
| `no voltage column` / `no capacity column` | 表头里没有可识别的单位。把报错里列出的表头告诉用户，请他确认哪一列是什么、单位是什么；不要猜 |
| `neither a step-type column nor a current column` | 无法区分充放电，同上 |
| `no charge or discharge rows` | 文件里只有静置数据，或工步文字不在已知范围 |
| `'active_mass' ...`、`'coulombic_efficiency' ...` 等 | 配置有误，把原话转给用户，由用户改配置 |

不要为了让脚本跑通而改数据、改配置里的口径，或另写一段作图代码绕过去。

## 适用范围

支持上面列出的列名、单位、工步写法和两种容量计数方式。当前可行范围不含：没有容量列、需要由电流对时间积分的数据；仪器私有的二进制或多表头格式；按质量比容量（mAh/g）直接给出的列。遇到这些情况，请用户先导出标准长表。

## 文件

- `plot_cycles.py`：作图脚本，单文件。
- `verify_figure.py`：回读 `figure.svg` 的检查脚本，与作图脚本不共用代码。
- `example_output/`：用公开示例数据跑出的 `figure.svg`、`cycle_summary.csv`、`plot_report.json`。
- `SUBMISSION.md`：任务、设计和验证说明。
