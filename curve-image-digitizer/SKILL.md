---
name: curve-image-digitizer
description: Recover the data behind a 2-D line or stick plot that only exists as a PNG/JPG, and redraw it as an editable SVG. Use when you are given a plot image plus a meta.json (tick values, axis scale, axis labels, series names/colours/kinds) and must produce data.csv (series,x,y), figure.svg (native text, vector curves, no embedded bitmap) and result.json. Runs one deterministic script, digitize.py <image> <meta.json> <output_dir>; handles linear, log and frame-fraction y axes, several coloured series, sticks, markers, grids, legends over the data, low resolution and JPEG.
---

# 曲线图片的数据恢复与可编辑重绘

只有一张曲线图（PNG/JPG）和一份 `meta.json` 时，用本 Skill 把图里看得见的曲线、竖棒读成数据表，并重绘成可编辑的 SVG。全部工作由 `digitize.py` 完成：不调模型、不联网、同一输入永远得到同一输出，一张图不到 1 秒。

读出来的是对图片的**估读**，精度受图片分辨率限制，它不等于当年的原始测量记录。

## 1. 什么时候用

| 情况 | 做法 |
|-|-|
| 有图片 + `meta.json`，要 `data.csv` / `figure.svg` / `result.json` | 直接按第 2 节运行 |
| 只有图片，没有 `meta.json` | 先看图写一份 `meta.json`（第 5 节），再运行 |
| 三维图、饼图、热图、照片、极坐标、横轴为对数或时间、双 y 轴 | 本 Skill 不处理，直接说明 |

## 2. 运行

```bash
python3 digitize.py <图片> <meta.json> <输出目录>
```

- `digitize.py` 在本 Skill 根目录（平台上通常是 `/skills/weekly-skill/digitize.py`）。输出目录不存在会自动创建。
- 依赖：Python 3.7+、`numpy`、一个读图库（依次尝试 Pillow、OpenCV、matplotlib、imageio，有一个即可）。
- 如果任务给的是 `/input/case.json`：从里面找到图片和 `meta.json` 的路径，输出目录用它指定的 `output_root`（默认 `/app/output`），然后照上面的命令运行。

运行后输出目录里有四个文件：

| 文件 | 内容 |
|-|-|
| `data.csv` | 表头 `series,x,y`。折线：每个像素列一个点，x 升序，尖峰和标记点处补顶点。竖棒：每根一行，`x` 是棒的位置，`y` 是棒顶 |
| `figure.svg` | 与原图同尺寸、同坐标框位置的重绘。刻度、轴名、标题、图例都是 `<text>`；折线是 `<polyline>`，竖棒是 `<line>`，颜色取自 `meta.json`；没有 `<image>` |
| `digitize_report.json` | 标定方法和残差、可视坐标范围、每个系列的点数、哪些区段是插补或推断的、全部警告 |
| `result.json` | `status`（`success` / `partial` / `failed`）、文件名、警告、每个系列的点数 |

## 3. 运行后必须做的自检

读 `result.json` 和脚本打印的 `WARNING:` 行，按下表处理。**不要手改 `data.csv` 去“补”数据。**

| 看到什么 | 含义 | 怎么办 |
|-|-|-|
| `status: success`，没有警告 | 标定和所有系列都正常 | 交付 |
| `N of M meta ticks located ... outside the frame` | `meta.json` 里有刻度落在图的可视范围之外 | 对照图片确认确实如此；若刻度其实都在图内，说明刻度线没认全，检查 `meta.json` 的刻度值是否与图一致 |
| `calibrated from tick-label positions` | 没找到刻度线，改用刻度数字的位置定标，误差约 ±2 像素 | 在交付说明里写明这条轴精度较低 |
| `ASSUMED first/last tick at the frame edges` | 刻度线和刻度数字都没认出来，假定首末刻度在坐标框边上 | 这是低可信结果。看图核对首末刻度是否真在框边；不在就如实报告该轴未能标定 |
| `part of the curve is not visible and was left out` | 某段曲线被完全挡住，脚本没有编造数据，`figure.svg` 在那里断开 | 在交付说明里列出 `digitize_report.json` 中该系列 `gaps` 的 x 区间 |
| `inferred to lie under another series` | 某段曲线没有自己颜色的像素，按“被另一条曲线压住”补出 | 交付时说明这一段是推断 |
| `stick(s) end behind the legend` | 棒顶在图例后面，高度是透过半透明图例读的 | 说明这些棒的高度可信度较低 |
| `the curve runs behind the legend` | 曲线有一段在图例后面，是透过半透明图例读的；正好被图例文字盖住的几个像素靠上下两段拼接 | 说明警告里给出的 x 区间可信度较低；若该区间里有峰，提醒峰高可能偏低 |
| `turning point(s) are hidden behind another series and were ESTIMATED` | 曲线从两侧陡升进一根竖棒（或另一条线）后面，峰顶本身看不见；峰顶是按两侧斜率估的，且不超过遮挡物的边缘 | 明确告诉用户这些峰高是估计值，x 位置见报告的 `turning_points_estimated_behind_other_series_x` |
| `stick(s) end behind another series` | 竖棒顶端钻到曲线下面，是按曲线旁边的混色像素读的 | 说明这些棒的高度可信度较低，x 位置见报告的 `stick_ends_behind_other_series_x` |
| `no ink of colour ... found` | 图里找不到这个颜色 | 核对 `meta.json` 里该系列的 `color` 是否与图一致，改正后重跑 |
| `status: failed`，退出码 1 | 没找到坐标轴线，或 `meta.json` 不可用 | 读 stderr 的最后一行。常见原因：图片不是带左、下轴线的直角坐标图；`x_ticks` 少于 2 个。`data.csv` 此时只有表头，不要补数据 |

再看一眼 `digitize_report.json` 的 `axis_range`：它是坐标框左右、上下边对应的数值，应当与图上刻度数字的范围相符（例如刻度 0–160，范围大约是 −8 到 168）。差得离谱就是标定错了，按上表处理。

## 4. `meta.json` 写法

```json
{"x_ticks": [0, 40, 80, 120, 160],
 "y_ticks": [2.5, 3.0, 3.5, 4.0],
 "y_scale": "linear",
 "xlabel": "Specific capacity (mAh g⁻¹)",
 "ylabel": "Voltage (V)",
 "title": "Optional title",
 "series": [{"name": "0.1 C", "color": "#1f77b4", "kind": "line"},
            {"name": "Reference", "color": "#2ca02c", "kind": "sticks"}]}
```

| 键 | 说明 |
|-|-|
| `x_ticks` | 横轴上标了数字的刻度值，至少 2 个。只给数值，像素位置由脚本在图上找 |
| `y_ticks` | 纵轴刻度值。给空列表 `[]` 表示纵轴没有数值刻度：此时 `y` 是坐标框高度的比例，下边框 0、上边框 1 |
| `y_scale` | `linear` 或 `log` |
| `xlabel` `ylabel` `title` | 原样写进 SVG；`title` 可省 |
| `series[].name` | 写进 CSV 第一列和图例 |
| `series[].color` | 该系列在图上的颜色，`#rrggbb`；也认常见颜色名、`rgb(...)`、`[r,g,b]` |
| `series[].kind` | `line`（曲线，可带标记点、虚线）或 `sticks`（竖棒、细柱、stem） |

脚本也认 `xticks`、`x_label`、嵌套的 `x_axis: {ticks, label, scale}`、`curves` 等写法。

## 5. 没有 `meta.json` 时

看图把上表各项抄下来：刻度数字、轴名、标题逐字抄；每个系列取图例里的名字；颜色优先从图例色块读，读不准时先写近似值跑一遍，若出现 `no ink of colour` 再调整。不确定某个系列是线还是棒时：从同一条水平基线竖直向上的独立短线是 `sticks`，其余是 `line`。

## 6. 脚本怎么做的（判断结果时用得上）

1. **找坐标框**：左轴线和下轴线是在拐角相接的两条长直线；上、右边框有就用，没有也行。
2. **定标**：沿轴线找刻度线（朝外、朝内、网格线三种来源）。matplotlib 这类渲染器会把刻度线、轴线对齐到整像素，线宽为奇数像素时整体偏半个像素，而曲线不偏；脚本从刻度线的横截面判断出这种情况后把半个像素减掉（报告里的 `snap_offset_px`）。刻度值等间隔，所以刻度线的像素位置必须与数值成一条直线：枚举“哪两条线是哪两个刻度”，给每种对法打分（长刻度没被用上、该有刻度处没线、刻度被迫落在框外、用了短的副刻度，都扣分），取最高分再最小二乘。对数轴在 log10 上做同样的事。
3. **分系列**：每个像素按“背景色 + 覆盖率 × 系列色”分解，分给残差最小的系列；灰色的网格、文字归给一个不输出的“中性墨”，不会混进浅色系列。
4. **折线**：逐列找墨迹段，相邻列连成轨迹，再用动态规划选出覆盖最多且连续的一串，图例色块、文字这类孤立短段进不来。标记点处由两侧直线求交得到折线顶点；窄峰在峰顶补点。
5. **遮挡**：检出图例框后，框内全强度像素是图例内容；matplotlib 默认图例底色 80 % 不透明，压在下面的曲线还剩 20 % 对比度，放大后照常提取。被另一条曲线压住且两端都贴着它的区段沿它补；其余看不见的区段留空。
6. **竖棒**：从公共基线向上爬到棒顶，被曲线或图例挡住时继续向上找，重新露出至少 3 个像素才算数。
7. **重绘**：SVG 的每个顶点由 CSV 的数值经同一套标定换算得到，所以图、表、刻度文字三者互相一致。

## 7. 适用范围与限制

- 白色或浅色背景的直角坐标折线图、竖棒图，横轴线性，纵轴线性 / 对数 / 无刻度；`y` 是 `x` 的单值函数。
- 分辨率越低误差越大：宽 250 像素的图，一个像素约是量程的 0.4 %。
- 两个系列颜色接近（如两种橙色）或同色，无法分开。
- 细点线（`:`）在 JPEG 里会被压糊，可能只恢复出一部分。
- 多个竖棒系列在同一位置互相重叠时，被盖住的棒读不到。
- 图例不透明且压住曲线时，被压的部分恢复不了，会留空并报告。
- 两条曲线长距离完全重合时，被压在下面的那条只露出零星边缘或标记点尖角，读出来会抖动，误差可到量程的 1 % 以上。
- 曲线的起点或终点有一小段（不到坐标框宽度的 8 %）被另一条曲线压住时，这一小段不会被补出。
- 对数轴只有 1 个主刻度落在图内时无法标定。

## 8. 示例

`example/` 里是一组真实运行的输入说明和输出：`meta.json`、`data.csv`、`figure.svg`、`digitize_report.json`、`result.json`，见 `example/README.md`。
