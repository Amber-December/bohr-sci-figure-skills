# 科研绘图 Skills（玻尔 AI 产品挑战赛 2026 年 12 月赛）

五个用于科研绘图的 Skill，每个目录都是一个可直接使用的 Skill 包：`SKILL.md` 说明何时用、怎么用，`SUBMISSION.md` 说明任务、做法和做过的验证，其余是脚本与示例。前四个的脚本不调用模型，同样的输入得到同样的输出；最后一个由 Agent 配合改图模型使用，脚本负责定位、贴回和像素核对。

| 目录 | 做什么 |
|-|-|
| `bio-replicate-errorbar-plot/` | 生物实验原始长表 + 实验设计 → 带样本数、均值线和误差线的统计图，先按生物学重复合并技术重复再统计 |
| `battery-cycle-plot/` | 电池测试仪导出的 CSV → 充放电曲线与循环性能图 |
| `fluorescence-panel-figure/` | 多通道荧光显微图 → 带比例尺的组图 |
| `xrd-figure-selfcheck/` | XRD 图稿包的投稿前自查与修复，逐条报告问题并给出修好的图 |
| `local-figure-edit-versioned/` | 只改科研图中指定的对象或区域，其余像素不变，并保留连续版本 |

用法见各目录的 `SKILL.md`，做过的验证见 `SUBMISSION.md`。
