---
name: local-figure-edit-versioned
description: Edit only a specified object or region of a scientific figure (color, material, shape, or asset/legend replacement) with an image model or pixel operations, while keeping every protected region pixel-identical to the designated base version and carrying forward all previously confirmed edits across multi-round revisions. Use when a case gives an original/current figure, a target region, an edit instruction, a protected scope and a base version (versions.json), and expects figure.png, before_after.png, changes.md and result.json.
---

# 局部修改与连续版本保护

一句话：**先选对底图，再圈定可改区域，改完把可改区域以外的像素从底图贴回去，最后用数字证明保护区没变。**

## 0. 运行约定

- 输入：`/input/case.json`（读 `input_files`、`output_contract`、`output_root`）、`/input/task.md`（本轮修改说明）、其余 `/input/*`（图片、`versions.json`、`capability_scope.json`、替换素材）。
- 输出：写到 `case.json.output_root`（默认 `/app/output`）。文件名严格按 `output_contract` 的 `value`（通常 `figure.png`、`before_after.png`、`changes.md`），外加 `result.json`。
- 中间文件放 `/app/work`。脚本：`/skills/weekly-skill/scripts/figedit.py`（只依赖 Pillow + numpy；缺失时 `pip install pillow numpy`）。
- 预算有限（约 64 次模型请求 / 900 秒）：不要反复重画整张图；最多 3 轮“生成→检查”。

## 1. 读清任务（不要跳过）

```bash
python3 /skills/weekly-skill/scripts/figedit.py inspect --case /input/case.json
```

它会打印：所有输入文件的尺寸与 sha256 校验结果、`versions.json` 和 `capability_scope.json` 全文、`task.md` 全文、output_contract。然后用自己的话写下（后面写进 changes.md）：

1. **底图**：本轮必须基于哪一版（`versions.json` / task.md 指定的版本，例如 “v2 = current.png” 或 “回到 reference.png 那一版”）。**不要默认用最新图**；指定历史版本时就用历史版本。若 task 要求“在 vX 基础上并保留 vY 已确认的修改”，底图是 vX，已确认修改要逐条列出并在结果中核对。
2. **目标**：改哪个对象/区域、改成什么（颜色值、材质、形状、替换成哪个素材/图例）。
3. **保护范围**：明确列出不能动的对象、背景、文字、坐标轴、其他面板，以及前几轮已确认的修改。
4. **能力边界**：`capability_scope.json` 中禁止的事（如不得新增实验细节、不得改文字排版）一律不做。

**多个版本时先比对**：`versions.json` 列出多张图（如 `current.png` 与 `reference.png`）时，先看它们哪里不同，这能直接告诉你“已确认的修改”和“要取回的局部”在哪：

```bash
python3 /skills/weekly-skill/scripts/figedit.py diff --a /input/reference.png --b /input/current.png
```

输出各差异块的 `box_arg`。典型用法（如“指定历史版本的局部图例替换”）：底图按任务指定；要从另一版本取回的图例就在某个差异块里，用 `paste` 把该块贴到底图同一位置；其余差异块若属于已确认修改，则列入保护（`--keep-box`）。两图尺寸不同时先 `resize --like` 或按比例换算坐标。

先**看图**：用你可用的看图能力打开底图（以及 reference/素材），确认目标对象的位置。用 `figedit.py crop` 把候选区域裁出来放大核对坐标。

## 2. 圈定可改区域（mask）

用像素坐标框出目标对象，留 4–12 px 余量；多个目标就写多个框。**不要凭肉眼估坐标**：凭估计的框常常只盖住对象的一部分，结果对象被改了一半。能用颜色定位的，先取色再自动求框：

```bash
python3 figedit.py palette   --image BASE --box 粗略区域            # 看主色，挑出目标色
python3 figedit.py findcolor --image BASE --color '#1f77b4' --tol 40 --within 粗略区域 --pad 6   # 输出精确 box_arg
python3 figedit.py crop      --image BASE --box x0,y0,x1,y1 --out /app/work/target_crop.png --scale 3   # 放大核对
```

若 `findcolor` 输出 `warning`（匹配像素碰到了 `--within` 的边），说明目标被搜索框截断，必须把那一侧放宽后重跑；否则会出现“只改了半个对象”而框外校验照样通过的情况。校验数字不能代替目视检查：最后务必放大看 before_after。

注意：`--within` 只框住目标所在的那一块，避免把图中同色的其他对象（例如图例色块）也算进来；若图例色块本身也必须同步改色，就为它单独求一个框。

记录到 `/app/work/edit_spec.json`：

```json
{"base": "/input/current.png", "boxes": [[x0,y0,x1,y1]], "instruction": "...", "protected": ["..."], "carried_edits": ["..."]}
```

## 3. 执行修改：按修改类型选最稳的方法

| 修改类型 | 首选方法 |
|-|-|
| 纯色/色相替换（某对象换颜色） | `figedit.py recolor`：只在框内把接近源色的像素换成目标色，保留抗锯齿 |
| 替换为给定素材/历史版本里的图例或对象 | `figedit.py paste`：从素材或指定历史版本中裁出同一区域，对齐后贴入框内 |
| 材质、形状、需要“画”的变化 | 调用可用的生图/改图模型（image edit / inpaint），**只把底图和精确的局部指令给模型**，指令里写明“只改 X，其他一切保持不变”；生成后一律做第 4 步的贴回 |
| 文字成组改写、语言版本 | 不属于本题（归 G04），在 changes.md 说明未处理 |

示例：

```bash
# 把框内的蓝色系(#1f77b4 附近)换成红色 #d62728
python3 figedit.py recolor --image BASE --box x0,y0,x1,y1 --src '#1f77b4' --dst '#d62728' --tol 60 --out /app/work/edited.png
# 从历史版本 reference.png 中取回同一位置的图例贴到当前底图
python3 figedit.py paste --base BASE --src /input/reference.png --src-box x0,y0,x1,y1 --dst-xy x0,y0 --out /app/work/edited.png
```

使用生图模型时（平台工具名不固定）：
- 先看自己的工具列表，找名字或描述里含 image edit / inpaint / generate image / 生图 / 改图 的工具；有就用它，没有就直接走像素方法，不要猜测或编造工具名。
- 给模型的输入优先是“底图裁片（目标框外扩 32–64 px）+ 一句局部指令”，生成后用 `paste --dst-size` 贴回原位置，再做第 4 步。裁片能显著降低模型改动其他区域的机会。
- 如果模型输出尺寸与底图不同，先 `figedit.py resize --like BASE` 统一尺寸。
- 生图模型会“顺手”改掉背景、文字、线条，这是本题主要扣分点；所以第 4 步的贴回**必须做**。

## 4. 保护贴回 + 校验（必须）

```bash
python3 figedit.py protect --base BASE --edited /app/work/edited.png --box x0,y0,x1,y1 [--box ...] --feather 2 --out OUT/figure.png
python3 figedit.py verify  --base BASE --edited OUT/figure.png --box x0,y0,x1,y1 [--box ...] --json /app/work/verify.json
```

- `protect`：框外像素全部取自底图，框内取自修改结果，边缘 1–3 px 羽化融合。这一步保证“不该改的地方保持原样”。
- `verify` 输出：框外改变像素比例（应为 0 或接近 0）、框内改变像素比例（应明显 > 0，否则说明没改成）。
- 若框内几乎没变 → 回到第 3 步换方法；若框外有变化 → 重新 protect。
- 多轮修改：每一轮的输出作为下一轮的底图（除非 task 指定回到别的版本）；已确认修改所在区域加入保护，用 `verify --keep-box` 检查它们与上一版逐像素一致。

再**亲眼看一次** figure.png 的目标区域（crop 放大）：颜色/形状/素材是否符合指令、边缘是否自然、是否引入了原图没有的内容。

## 5. 交付

```bash
python3 figedit.py compare --before BASE --after OUT/figure.png --box x0,y0,x1,y1 --out OUT/before_after.png
python3 figedit.py result --case /input/case.json --out-dir OUT --status success --notes "..."
```

- `before_after.png`：左底图、右结果，红框标出修改区域，顶部标注版本。
- `changes.md`（自己写，中文或与 task 同语言）包含：
  1. 底图版本及选择理由（引用 versions.json / task.md 原文）
  2. 本轮修改：对象、位置（像素框）、改前 → 改后、使用的方法（recolor / paste / 生图模型名）
  3. 保护范围及校验数字（框外改变像素比例、已确认修改区域是否一致）
  4. 继承的前几轮已确认修改清单（逐条：仍保留 ✓）
  5. 局限与未处理项（如实写，不编造）
- `result.json`：`result` 子命令按 output_contract 生成，字段值为相对 output_root 的文件名，并带 `case_id`、`status`、`base_version`、`changes_summary`、`checks`。最后运行 `figedit.py check --case /input/case.json --out-dir OUT` 确认所有必需文件存在且非空。

## 6. 失败处理

- 生图模型不可用或失败：退回 recolor / paste / PIL 绘制等像素方法完成；仍做不到时，交付底图副本作为 figure.png、`status` 写 `partial` 并在 changes.md 说明，**不要伪造成功**。
- 不确定目标位置：宁可框大一点也不要漏改，但在 changes.md 里注明。
- 任何时候都不得凭空添加原图没有的实验细节（数据点、标注、刻度值）。
