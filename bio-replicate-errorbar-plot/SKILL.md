---
name: bio-replicate-errorbar-plot
description: Turn a long-format raw table (raw.csv) plus an experimental design file (design.json) into a publication-style dot plot with mean and error bars, figure.svg, figure.png (600 dpi) and an English caption.txt, counting n as biological units, not technical replicates. Handles technical-replicate averaging, paired designs with complete-case exclusion, SD / SEM / 95% CI, and linear or log10 (geometric mean) statistics, all as declared in design.json. Use when a case provides raw.csv and design.json and asks for a statistics figure with per-unit points, n labels, error bars and a caption; run the bundled make_plot.py instead of writing plotting code.
---

# 生物实验样本计数与误差线：从原始记录直接出图

这个 Skill 的全部计算和作图都在 `make_plot.py` 里。你的工作是：找到输入、运行脚本、读它的报告、用 `verify_plot.py` 复核、交付。**不要自己重写作图代码，不要手改图里的数字或图注里的 n。**

## 什么时候用

输入是一张长表 `raw.csv`（一行一个测量）和一份 `design.json`（指明分组列、生物学个体列、技术重复列、测量值列、要画的组及顺序、是否配对、误差线类型、线性或对数口径、纵轴标题、n 的单位、图宽），要求产出带个体散点、均值、误差线、`n = …` 标注的统计图和英文图注。

不适用：需要显著性检验或 p 值、柱状图或箱线图、多面板拼图、design.json 没有给出统计口径而要你自己选方法的任务。遇到这些，说明本 Skill 不处理，不要硬套。

## 怎么跑

```bash
python -X utf8 make_plot.py <raw.csv> <design.json> <输出目录>
```

- 输出目录里恰好写出三个文件：`figure.svg`、`figure.png`、`caption.txt`。
- 标准输出是一份 JSON 报告（每组 n、中心值、误差线上下端、每个个体的值和它用了几个技术重复、被剔除的个体及原因、版面自检结果、全部警告）。加 `--report <路径>` 可另存一份，路径不要放在输出目录里。
- 警告写到标准错误，以 `WARNING:` 开头。退出码 0 表示成功；2 表示输入无法作图（缺列、未知的 `error_bar` 或 `scale`、没有任何有效数据等），此时不写任何文件，错误信息以 `ERROR:` 开头。
- 只依赖 `numpy` 和 `matplotlib`；有 `scipy` 时用它取 t 分位数，没有时用内置算法，结果一致。不联网。单个案例约 1 秒。

平台案例（有 `/input/case.json`）可以直接用包装脚本，它会定位输入、运行、复核并写 `result.json`：

```bash
python /skills/weekly-skill/run_case.py --case /input/case.json
```

`result.json` 的字段名取自 `case.json` 的 `output_contract`，另带 `case_id`、`status`、每组 n、警告和复核结果。运行后打开 `case.json` 对照一遍：`output_contract` 里要求的每个键是否都在、文件名是否一致、`output_root` 是否就是脚本写入的目录。有出入时以 `case.json` 为准手工修正 `result.json`，图和图注不动。

## 脚本按什么规则算（全部来自 design.json，脚本不自选方法）

1. 只保留 `groups` 里的组，按 `groups` 的顺序从左到右画。组名和个体编号去掉两端空白后再比较。表里其他组（质控、预实验）不画。
2. 缺值（空、`NA`、`nan` 等）和不是数字的测量按缺失处理；整行缺失跳过。
3. **技术重复先平均到个体**：同一个体的所有有效测量取均值，得到这个个体的一个值。全部测量都缺失的个体不计入 n。
4. 个体是谁：非配对设计里是「组 + 个体编号」（各组编号可以都从 1 开始）；配对设计里同一个编号跨组是同一个体。
5. **配对设计**（`paired: true`）：只要某个体在任何一个要画的组里没有有效值，就把它从所有组剔除。各组 n 相同，每条连线都完整。
6. **对数口径**（`scale: "log"`）：每个原始测量先取 log10，技术重复平均、组均值、SD/SEM/CI 都在 log10 上算，再换回原单位画在对数纵轴上。中心是几何均值，误差线上下不对称。≤0 的测量无法取对数，按缺失处理并在图注里说明。
7. 线性口径：中心是算术均值，误差线是均值 ± 半宽。
8. 误差线半宽：`SD` 为样本标准差（n−1）；`SEM` 为 SD/√n；`CI95` 为 t(0.975, n−1) × SEM。
9. n 是每组进入统计的生物学个体数，图上的点数、`n = …` 标注、图注里的 n 三者相同。

## 图和图注长什么样

- 每个个体一个点（非配对时只在会互相遮挡时左右错开，最多偏 0.2 个组距；配对时不错开），均值是一条短横线，误差线是一条不带端帽的竖线，配对设计里每个个体在每两个相邻组之间有一条直线段，两端就是这个个体的两个点。
- SVG 元素的 `gid`：点 `pts-<组序>-<点序>`，均值 `mean-<组序>`，误差线 `err-<组序>`，连线 `pair-<个体编号>-<第几段>`。
- 字体 Arial，文字 6–8 pt，`svg.fonttype = 'none'`；图宽等于 `width_cm`，图高不超过 8 cm。组名横排放不下时改竖排；`n = …` 放在坐标区上方每组正上方，窄图放不下时上下两行错开。
- 线性轴刻度写完整数字；对数轴只标 10 的整数次幂，并保证至少有两个带标签的刻度。
- 图注一段英文：图里画的是什么、每个点是什么（含 `unit_name`）、有技术重复时点是 technical replicates 的均值、中心是 mean 还是 geometric mean、误差线是 SD / SEM / 95% CI 中的哪一种、每组 n；配对设计再说明连线和剔除规则。

## 跑完必须核对

```bash
python verify_plot.py <raw.csv> <design.json> <输出目录>
```

`verify_plot.py` 不调用 `make_plot.py` 的任何代码：它用 pandas 和 scipy 重新算一遍期望值，再从 `figure.svg` 的刻度标签反推坐标，量出每个点、均值线、误差线端点的数值，逐项比对，并检查字体、字号、图宽图高、600 dpi、文字是否出界或重叠、图注用词。每项输出 `PASS`、`FAIL` 或 `NOTE`：`FAIL` 是题面要求没满足（退出码 1）；`NOTE` 是比题面更严的自查项没满足，不影响退出码。它需要 `pandas` 和 `scipy`；环境里没有时，改为人工核对下面三件事。

1. 报告里每组 `n` 是否等于你从原始表里数出来的有效个体数（不是行数，不是孔数）。挑一个组手算一下。
2. `excluded_units` 里的每一条是否说得通（配对设计缺某一组、全部测量缺失）。
3. `page_checks` 里 `text_off_page`、`text_overlap` 是否为空，`labelled_y_ticks` 是否 ≥ 2。

有 `FAIL` 或警告时，先判断是不是输入本身的问题（见下表），如实写进交付说明；不要为了让检查通过去改数据或手改 SVG。

## 警告的含义和处理

| 警告 | 含义 | 你该做什么 |
|-|-|-|
| `column … matched table header … after ignoring case/spacing` | design.json 里的列名和表头只差大小写或空格 | 确认匹配到的是对的列 |
| `group … has no exact match in the table; using …` | 组名只差大小写或中间空格 | 确认是同一个组 |
| `… measurement(s) are not finite numbers and were treated as missing` | 测量值里有文字（如 `<LOD`）、无穷大，或 `1,250` 这种分不清千分位还是小数逗号的写法 | 在交付说明里写明被当作缺失的数量和例子；需要使用者先把表改成无歧义的数字 |
| `… measurement(s) <= 0 cannot be log-transformed and were excluded` | 对数口径下有非正值 | 图注已说明；交付时提醒使用者 |
| `columns.technical is null but … unit(s) have several rows per group` | 没声明技术重复，但同一个体有多行 | 脚本已按个体平均；确认这是否符合实验设计 |
| `group … has n = 1; no error bar can be drawn` / `… has no valid unit` | 剔除缺失后个体太少 | 图注已说明；不要补数据 |
| `Arial is not installed here …` | 本机没有 Arial | SVG 里字体名仍是 Arial，PNG 用了替代字体，无需处理 |
| `group names are very long …` / `y_label nearly fills …` / `… wrapped onto two lines` | 标签长到版面放不下 | 交付时说明；可建议使用者加大 `width_cm` 或缩短组名 |
| `text outside the page` / `overlapping text` | 版面自检没过 | 同上，这张图需要人工看一眼 |

## 不要做的事

- 不要把技术重复的行数当 n，不要把被剔除的个体画回去。
- 不要加显著性星号、p 值、柱子，不要换统计方法；design.json 写什么就算什么。
- 不要在输出目录里留别的文件（平台流程要求的 `result.json` 除外）。
- design.json 缺 `error_bar` 或列名时脚本会报错退出，把错误原样报告给使用者，不要猜一个默认值继续画。

## 文件

| 文件 | 作用 |
|-|-|
| `make_plot.py` | 唯一入口：读入、汇总、作图、写图注、版面自检 |
| `verify_plot.py` | 独立复核：从输出文件反查数值和版面 |
| `run_case.py` | 平台包装：按 `case.json` 找输入、运行、复核、写 `result.json` |
| `examples/example/` | 公开示例的输入副本 |
| `examples/example-out/` | 用公开示例跑出的 `figure.svg` 和 `caption.txt`（PNG 不随包提交） |
| `SUBMISSION.md` | 任务、设计和实测效果说明 |
