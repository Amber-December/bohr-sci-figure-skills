---
name: library-filing
description: 整理科研资料库：清点、分类、打标签、规范命名、识别重复与版本关系、修复别名和索引、核对中断的迁移，并真实归档、可撤销。Use when a task gives a folder of papers, preprints, supplements, datasets, notes or scans and asks to organise, classify, rename, deduplicate, repair, index, recover or hand over a research file library.
---

# 资料库整理

程序负责清点、抽取、归档、核对和恢复演练；你负责判断。原件只读，所有结果写在输出目录。

## 流程

先读 `task.md`，记下它要求的目录、命名、类型词表和字段名。`SK` 是本文件所在目录。

**1. 开始**（写出含全部字段的 `result.json`，并按候选值先归档一版，标为未完成）

```sh
python3 SK/scripts/reslib.py start --case /input/case.json --out /app/output --work /app/work
```

输出里有：短命令的路径（下文写作 `$LIB`）、管理记录原文、别名与迁移日志的核对结果、第一批文件卡片。卡片上每个值都带出处。

**2. 复核** 每批最多 15 张卡片（文件超过 45 个时每批 40 个，没有疑点的只占一行），看完马上交，会自动给出下一批。交过的随时能再用 `fix` 改，不必等看完全部再决定：

```sh
$LIB decide <<'J'
{"ok":["F03-F09"],"fix":{"F10":{"type":"report","year":null,"tags":["hard carbon","FEC"]}},"relations":[["F05","earlier_version_of","F06","version_notes.md L4"]],"aliases":{"旧名":{"resolved_to":"F06","status":"resolved","reason":"版本记录第 4 行"}}}
J
```

- 对的放 `ok`，只有要改的才写 `fix`。没有标签的文件补 2–4 个正文里出现的词；数据表的标签取自列名，太含糊就换。复核完程序会列出全部标签，把中英文、缩写等同义写法用 `{"merge_tags":{"硬碳":["hard carbon"]}}` 合并成一个。
- 值必须在原文里找得到，否则程序拒收。文件没写的作者、年份、DOI 填 `null`；管理表格里的值只作对照，和正文冲突时以正文为准，冲突会自动进清单。
- 要点：`CHECK` 行逐条判断；预印本不是正式版；补充材料和勘误的 `doi` 填它所属正文的 DOI，程序会自动加 `doi_note` 说明，标题保留“Supplementary Material: 正文标题”这种写法，照卡片放 `ok` 即可；同名不等于同一份；程序给的先后顺序若只凭文件夹名，去版本记录里找依据，找不到就保留“待定”。
- 版本说明、备注里的每一条都和实际文件核对一遍。程序没列出的矛盾或结论写进 `"open":[{"kind":"version_note_check","files":["F06"],"detail":"第 4 行说…，实际…","handling":"…"}]`，和 `fix` 一起交。
- 管理记录和资料文件认错了角色时，加 `"roles":{"F02":"library"}`（可取 library、admin、task）。
- 看不清时用 `$LIB show F07 1 60` 读原文。没有实际比对过的，不要写“内容一致”；正文的数量和配套数据表对不上时（例如样本数与表格行数不同），写进 `open`。

**3. 归档**

```sh
$LIB apply '{"dir":"{root}/{type}","name":"{author}-{year}-{title}","unknown":"unknown"}'
```

按题面改模板。可用：`{root} {type} {category} {folder}（原目录） {tag} {year} {author} {title} {doi} {version} {stem} {id}`。题面另有类型名时加 `"types":{"journal_article":"期刊论文"}`；另有字段名时加 `"fields":{"source_path":"原路径"}`；重复副本默认放 `duplicates/` 子目录，`"duplicates":"same"` 或 `"skip"` 可改。
这一步会复制并核对哈希、建检索索引、真实做一次“撤销 → 恢复一半 → 续跑 → 核对”。可以重复执行：已放好的不动，改过决定的自动挪位。

**4. 回答问题**（题面有问题时）

```sh
$LIB find 关键词
$LIB answer <<'J'
[{"id":"Q1","answer":"…","quotes":[["F06","原文逐字摘录"]]},{"id":"Q2","answer":"资料库没有写明","found":false,"note":"查过哪些词、哪些文件"}]
J
```

问的是现行或正式版本时，用版本关系确认来源，并在答案里点明旧版本的不同数值。

**5. 收尾**

```sh
$LIB finish
```

它列出未完成项和空字段。程序不认识的契约字段用 `$LIB set 字段名 <<'J' … J` 填。`state` 由程序判定：`partial` 是有步骤没做完，`complete_with_open_items` 是都做完了但有冲突或读不出的文件，不要手工改。最后用几句话告诉用户：归档了多少、有哪些冲突和没读出的文件、怎样撤销。

## 省时间

- 900 秒和 64 次请求够用，通常 8–15 次请求。每次只判断眼前一批，不要在思考里重抄卡片。
- 不要逐个 `cat` 文件、读脚本源码或翻 `state.json`：第 1 步会给出管理记录原文和每个文件的要点，本文件已写全命令格式。
- 不要自己另写脚本重做清点或归档；要补充字段用 `set`。
- 中断后再次执行第 1 步的命令会接着做。

## 交付物

| 文件 | 内容 |
|-|-|
| `result.json` | 契约规定的全部字段 |
| `README.md`、`catalog.csv` | 给人看的交接说明和逐文件清单 |
| 资料库目录 | 改名归类后的副本，逐个核对过哈希 |
| `recovery/` | 清单、索引、文内引用的新旧路径对照（`references.csv`，有引用时）和独立工具 `library_tool.py`：`verify`、`undo`、`redo`、`export`、`search` |

## 边界与异常

- 加密、损坏、空文件、没有文本层的扫描件：原样归档到 `unreadable`，元数据留空并写明原因。装有 tesseract 时会尝试识别扫描件，结果标 `ocr`。
- 目标位置已有别的内容：不覆盖，报告冲突。没有读取权限：记录失败，继续处理其余文件。
- 依赖 Python 3.9+；读 PDF 需要 pymupdf、pypdf 或 pdftotext 之一。Word、Excel、PPT 和文本只用标准库。
- 程序抽取的是候选。版面特殊的论文可能取错标题或作者，所以卡片必须看。
- 类型只认常见的十来种；按主题或项目分类时，在 `fix` 里给每个文件写 `category`，目录模板用 `{category}`。
