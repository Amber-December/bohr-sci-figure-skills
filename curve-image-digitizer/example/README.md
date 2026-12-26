# 示例：两条曲线 + 一组竖棒

这里的 `data.csv`、`figure.svg`、`digitize_report.json`、`result.json` 是 `digitize.py` 对一张 640×480 的 PNG 实际运行的输出，没有手工改动。提交包只收文本文件，所以输入图片本身不在包里；它由 `make_input.py` 生成（需要 matplotlib），想复现时运行：

```bash
python3 example/make_input.py /tmp/example.png
python3 digitize.py /tmp/example.png example/meta.json /tmp/example_out
```

## 输入

- 图片：两条放电曲线（蓝 `0.1 C`、红 `1 C`，前 120 mAh g⁻¹ 几乎重合）和 7 根绿色竖棒（`Reference`），带网格，图例在左下角并压住了两根竖棒。
- `meta.json`：横轴刻度 0、40、80、120、160，纵轴刻度 2.5、3、3.5、4，线性轴。

## 输出要点

| 项 | 结果 |
|-|-|
| `result.json` 的 `status` | `success` |
| 点数 | `0.1 C` 448 点，`1 C` 439 点，`Reference` 7 根 |
| 警告 | `Reference` 有 2 根棒的棒顶在图例后面，高度是透过半透明图例读的，可信度较低 |
| 与作图数据对比（自测，量程归一化） | 两条曲线 95 % 的点偏差 ≤ 0.35 %，最大 0.41 %；7 根棒全部找到，棒顶最大偏差 0.59 %（偏差最大的是图例后面的那两根） |

`figure.svg` 可以直接用浏览器、Inkscape、Illustrator 打开：刻度数字、轴名、标题、图例都是可编辑文字，每条曲线是一条 `<polyline>`，每根棒是一条 `<line>`。
