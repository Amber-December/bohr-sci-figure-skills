---
name: export-artwork
description: 按期刊或出版社的技术要求，把 matplotlib 作图脚本导出成 TIFF、PDF 或 EPS，并从导出的文件里实测尺寸、分辨率、颜色模式、压缩、字体、线宽、透明度和文件大小，写出 preflight.json。当用户要投稿用图、要改图的毫米宽度或 dpi、要嵌入字体或转曲、要去掉半透明、要检查一张图是否符合投稿规范时使用。
---

# 规范导出与文件检查

给一份要求（JSON）和一个作图脚本（含 `make_figure()`，返回 matplotlib Figure），得到一张符合要求的图和一份实测报告。

## 用法

```bash
python -X utf8 export_artwork.py <要求.json> <作图脚本.py> <输出目录>
```

输出目录里会有 `file_name` 指定的图和 `preflight.json`。只需要 matplotlib、numpy、Pillow、pymupdf、pypdf，不联网，也不需要 Ghostscript。

## 步骤

1. **整理要求。** 用户给的是期刊网页或口头说明时，先写成下面的 JSON。原文没写的项不要自己编，问用户。
2. **运行上面的命令。** 不要改作图脚本，也不要另写导出代码；尺寸、字体、线宽、半透明都由脚本处理。
3. **看退出码和报告。**

   | 退出码 | 含义 | 下一步 |
   |-|-|-|
   | 0 | 图和报告已写出 | 读 `preflight.json` 的 `all_pass`，它可能是 `false` |
   | 2 | 要求或脚本不合法 | 按终端提示改 JSON 或脚本路径 |
   | 1 | 作图脚本自己报错，或导出失败 | 看终端的报错信息 |

4. **独立复查，并看一眼图。**

   ```bash
   python check_artwork.py <要求.json> <图文件> --report <输出目录>/preflight.json --preview <预览.png>
   ```

   它换一套方法重新量，再与报告核对。打开预览图，确认文字没有挤在一起、没有缺字。预览图放在输出目录之外。
5. **如实告诉用户。** 不合格的项照实说，并给出能做的选择（见下表）。没有在 Illustrator、期刊投稿系统等软件里打开过，就不要说“已兼容”。

| 不合格的项 | 可以建议 |
|-|-|
| `file_size_mb` | 改用 LZW 压缩、放宽大小上限，或与期刊确认能否降低 dpi。脚本不会自行降低分辨率 |
| `completeness` | 有字符在本机找不到字体，或有内容贴到图边。安装含该字符的字体后重跑 |
| 文字太小 | 作图脚本里的标签过长。请用户缩短标签或加大图宽 |

## 要求文件

```json
{"journal": "示例", "file_name": "Fig2.pdf", "format": "PDF", "width_mm": 89, "max_height_mm": 240,
 "dpi": 600, "color_mode": "RGB", "compression": null, "fonts": "embed",
 "transparency_allowed": false, "min_line_width_pt": 0.5, "max_file_size_mb": 5}
```

| 字段 | 取值与含义 |
|-|-|
| `format` | `TIFF`、`PDF`、`EPS` |
| `width_mm` / `max_height_mm` | 成品宽度 / 高度上限。高度按原图比例算，超过上限才压低 |
| `dpi` | TIFF 的分辨率；PDF、EPS 里是内嵌位图的最低分辨率 |
| `color_mode` | 只管 TIFF：`RGB`、`CMYK`、`Grayscale` |
| `compression` | 只管 TIFF：`LZW`，或 `null` 表示不作要求 |
| `fonts` | 只管 PDF、EPS：`embed` 嵌入字体、文字可搜索；`outline` 把文字转成轮廓 |
| `transparency_allowed` | `false` 时把半透明换成叠在白底上看起来一样的不透明颜色 |
| `min_line_width_pt` | 只管 PDF、EPS：最细的线不能低于这个值 |
| `max_file_size_mb` | 1 MB 按 1024×1024 字节算 |

## 脚本会替你做的取舍

- 图缩小后文字会重新排版：图例、标题、刻度全部收进画布，在不互相重叠的前提下尽量保持约 7 pt 以上。
- 刻度位置沿用原图，包括插图、副坐标轴和三维图，不因图变小而增减。
- 过细的线只加粗到下限，其他线不动。
- 深色底的图保留底色，因为改成白底会让浅色文字消失。期刊只收白底时，请用户先改作图脚本；报告不检查这一项。
- 热图等位图会重采样到要求的分辨率。这满足文件规格，但不会增加原始数据没有的细节。

## 文件

- `export_artwork.py`：导出并写报告，可单独使用。
- `check_artwork.py`：独立复查，不依赖导出脚本。
- `SUBMISSION.md`：设计说明、验证结果和已知限制。
