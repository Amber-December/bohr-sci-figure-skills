# 最小调用示例

这是**示例**，不是正式案例的结果。材料是自己写的三个虚构文件，DOI 用测试前缀 `10.5555`。

在本目录下执行（`../../scripts` 是 Skill 自带脚本）：

```sh
python3 ../../scripts/reslib.py start --case input/case.json --out /tmp/example/out --work /tmp/example/work
LIB=/tmp/example/work/library/lib
echo '{"ok":["F02","F03"],"fix":{"F04":{"tags":["soc_g_kg"]}}}' | $LIB decide
$LIB apply '{"dir":"{root}/{type}","name":"{author}-{year}-{title}"}'
$LIB finish
```

示意输出（节选）：

```text
F02 → organized_library/journal_article/沈北辰-2023-秸秆还田对黑土有机碳的影响.md
F03 → organized_library/preprint/沈北辰-2022-秸秆还田对黑土有机碳的影响.md
F04 → organized_library/dataset/unknown-unknown-soc.csv
recovery test: passed
result.json saved, state: complete_with_open_items
  open: [misleading_file_name] papers/paper2021.md 文件名写 2021，正文写 2022
```

`result.json` 里的一条版本关系：

```json
{"from": "papers/paper2021.md", "to": "papers/new.md", "relation": "preprint_of", "evidence": "标题相同（papers/paper2021.md L1；papers/new.md L1）；L5 写有“预印本，未经同行评议，2022 年 11 月 2 日公开”", "decided_by": "program"}
```

之后可以撤销或还原：

```sh
python3 /tmp/example/out/recovery/library_tool.py undo
python3 /tmp/example/out/recovery/library_tool.py redo --source input
python3 /tmp/example/out/recovery/library_tool.py export /tmp/example/original
```
