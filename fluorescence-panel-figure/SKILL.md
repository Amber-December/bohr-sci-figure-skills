---
name: fluorescence-panel-figure
description: Build a submission-ready multi-channel fluorescence microscopy panel figure (one row per sample, one grayscale column per channel ordered by emission wavelength, plus a Merge column) from multi-page 16-bit TIFFs and a figure.json, with a shared linear display range per channel, colour-blind-safe pseudocolour merge, and a per-sample scale bar computed from each image's own pixel size. Use when the input directory has figure.json plus OME-TIFF or TIFF + sidecar JSON metadata and the expected outputs are figure.svg, figure.pdf, figure.png (300 dpi) and figure_info.json. Runs a bundled script (no model calls, no network) and ships an independent checker that re-measures the result.
---

# 荧光显微组图与比例尺

把“每个样品一个多页灰度 TIFF + 一份版面说明”变成可投稿的组图。全部工作由包内脚本完成，运行时不调用模型、不联网、不重绘图像。

- `make_figure.py`：组图。`python -X utf8 make_figure.py <输入目录> <输出目录>`
- `check_figure.py`：独立核对。`python -X utf8 check_figure.py <输入目录> <输出目录>`（不引用 `make_figure.py` 的代码，从输出文件反查）
- 依赖：`numpy`、`Pillow`、`matplotlib`。不需要 `tifffile`、`scikit-image`。

## 什么时候用

输入目录里有 `figure.json`（`width_cm` 和 `samples` 列表，每项 `name`、`file`），每个样品一个多页灰度 TIFF（每页一个通道），像素尺寸、位深、通道名和发射波长写在 TIFF 内嵌的 OME-XML 或同名 `.json` 里；要的是 `figure.svg`、`figure.pdf`、`figure.png`、`figure_info.json`。

不适用：Z 堆叠或时间序列（页数多于通道数）、RGB 彩色 TIFF、需要裁剪局部视野或加箭头、标注、插图的图、需要定量分析（计数、分割）的任务。

## 步骤

1. **看输入**。列出输入目录，读 `figure.json`。平台任务若给了 `/input/case.json`，以其中的输入、输出目录为准。
2. **运行**（脚本与本文件同目录；下面用 `SKILL_DIR` 代表该目录）：
   ```
   python -X utf8 SKILL_DIR/make_figure.py <输入目录> <输出目录>
   ```
   成功时退出码 0，输出目录里有 `figure.svg`、`figure.pdf`、`figure.png`、`figure_info.json`、`figure_log.txt`。
3. **读 `figure_log.txt`**。里面逐条写着：每个样品的元数据来源和单位换算、每页对应哪个通道、每个通道的显示范围及依据、每个样品的比例尺取值与换算、版面尺寸，最后是“提醒”和一段图注草稿。“提醒”不为“无”时，把内容原样转告用户。
4. **核对**：
   ```
   python -X utf8 SKILL_DIR/check_figure.py <输入目录> <输出目录>
   ```
   全部 `PASS` 且退出码 0 才算完成。出现 `FAIL` 时把该行原样报告，不要手改 SVG 或 `figure_info.json` 去凑。
5. **看图**。打开 `figure.png` 确认：行是样品、列是通道、末列是 Merge；每行第 1 列里有白色比例尺和标注；没有图被拉伸。
6. **`result.json`**（仅平台任务）。输入目录里有 `case.json`，或用 `--case <路径>` 指定时，脚本会顺手写出 `result.json`（`case_id`、`status`、输出文件名）。请对照 `case.json` 的 `output_contract` 核对字段名，缺的补上。

## 脚本遵守的规则

| 项目 | 做法 |
|-|-|
| 行、列 | 行按 `figure.json` 的样品顺序自上而下；列按发射波长从短到长；通道数 ≥ 2 时末列是 Merge，只有 1 个通道时不画 Merge |
| 通道对应 | 各文件页顺序可以不同，按通道名对应（先逐字比对，再忽略大小写和首尾空白）；OME-XML 里有 `TiffData` 时按它给出的通道→页对应 |
| 元数据 | OME-XML（TIFF tag 270）或同名 `.json`（去掉 `.ome`、`.tif`）；JSON 键名不分大小写；单位认 `nm`、`µm`、`μm`、`um`，省略按 µm；`SignificantBits` 省略按 16 |
| 显示范围 | 灰度、线性，无伽马；同一通道在所有样品里用同一组 `[display_min, display_max]`：下限取各样品第 1 百分位的最小值（向下取整），上限取各样品第 99.9 百分位的最大值（向上取整），因此下限 ≤ 合并中位数、上限 ≥ 合并 99 百分位 |
| Merge 颜色 | 发射波长 < 490 nm 蓝 (0,0,1)；490–560 绿 (0,1,0)；560–640 品红 (1,0,1)；≥ 640 灰白 (1,1,1)；各通道按灰度图的同一显示范围归一后相加，超过 1 截断。区间左闭右开（490 归绿，560 归品红，640 归灰白） |
| 比例尺 | 每个样品按自己的像素尺寸算；取 1/2/5×10ⁿ 中占图宽 10%–32%、最接近 20% 的值；无描边白色实心矩形，画在该行第 1 列图内，左下、右下两角里挑更暗的一角；标注写 `10 µm` 或 `500 nm` |
| 图像 | 只等比缩放，不裁剪、不翻转、不旋转；SVG、PDF 里嵌入的位图不少于原图像素，也不少于成品 300 dpi |
| 文字 | 7 pt（放不下时最小 6.3 pt），SVG 中保留为文字；列标题放不下时上下错开两层；样品名默认竖排，放不下时改横排 |
| 元素 id | `img-<i>-<k>`、`merge-<i>`、`chlabel-<k>`、`chlabel-merge`、`name-<i>`、`scalebar-<i>`、`scalelabel-<i>`（i 按样品顺序、k 按波长顺序，都从 1 起） |
| `figure_info.json` | `{"samples":[{"name","pixel_size_um","bit_depth","channels":[{"name","display_min","display_max"}]}]}`，样品顺序同 `figure.json`，通道顺序同列 |

## 报错时怎么办

脚本遇到下面的情况会在标准错误里写 `ERROR: 原因`，退出码 2，不写任何图（原因也写进 `figure_log.txt`）：

- 找不到 `figure.json` 或某个样品的 TIFF；
- 既没有 OME-XML 也没有同名 `.json`，或元数据里没有 `PhysicalSizeX`、单位认不出；
- 某个通道没有发射波长；TIFF 页数与通道数不一致；
- 某个样品缺少别的样品有的通道。

这时把原因告诉用户，请对方补齐元数据。**不要**自己估一个像素尺寸、删掉通道或改 `figure.json` 让它跑通：比例尺和通道归属必须来自元数据。

同一个文件既有内嵌 OME-XML 又有同名 `.json` 且像素尺寸不一致时，默认采用内嵌 OME-XML 并在“提醒”里写明；加 `--strict` 则直接报错退出。

## 不要做的事

- 不要对单个样品或单个面板另调对比度；想换显示范围只能整通道一起换。
- 不要用图像生成或修复类模型处理显微图。
- 不要为了排版裁剪视野或改变宽高比。
- 不要把比例尺标注写成 `um`。

## 已知限制

- 标签字体用 matplotlib 自带的 DejaVu Sans；样品名含中文时会尝试系统里的中文字体，找不到则 PNG、PDF 里显示成方框（SVG 文字内容仍正确），并在“提醒”里写明。
- 图很扁（如 1024×256）又排在 8.3 cm、5 列里，且样品名很长时，行距会按样品名撑开，版面会留白。
- 比例尺是白色的；该行第 1 列图的左下、右下两角都很亮时对比度有限，会在“提醒”里写明。
- 整图高度上限 23 cm，超过时只把最高的行等比缩小。
