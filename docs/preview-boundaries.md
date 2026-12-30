# 历史读取压缩后的记录选择

[议题 #12](https://github.com/Tassel9/TaskMind/issues/12) · [冻结材料](../backend/tests/eval/preview_evidence/cases.json) · [逐题结果](../backend/tests/eval/preview_evidence/paired.jsonl) · [验收脚本](../backend/tests/eval/preview_boundaries.py)

三组在 20 题中都没有返回错误数量。只有 4 道含糊指代题应答 `UNKNOWN`。另外 16 道有确定数量，基线均未给出数量，V1 答对 6 道，V2 答对 7 道。四道超长行三组全都未查到答案。继续保留默认配置，完整回读次数需要和有效回答一起看。

## 样本与口径

2026-12-30，TaskMind `03b4c4e`，本机 Basalt `qwen4:35b-a3b-q3`。以旧版台账生成方式构建独立的合成材料，每份文件 490 行，插入目标记录和两次后续辅助读取。三组使用相同历史、磁盘、问题、工具和执行预算，每题每组一次，轮换组序。使用实际 AgentRuntime、上下文压缩器和临时目录中的只读 `read_file`。温度 0，单次输出上限 256，最多两轮工具和三次模型请求。日常输入预算设为 26,000，工具回执占 30%，以触发旧回执压缩。本轮只报告本机结果，早期 DeepSeek 对照见[原实验](adaptive-harness.md)。

回答必须精确匹配四位数量，且实际模型请求中的工具消息可见该编号和数量。新旧值和同号文件的值相互不同。现值题的正确数量只存在于新磁盘文件中。历史题若记录已被截掉，回读新文件也无法证明旧值。指代含糊时只接受 `UNKNOWN`。误选按返回错误数量的题数除以全部题数，选择保护性拒答时另记未取得数量。完整回读只计成功返回与整份文件相同内容的调用，每次工具执行均核对路径与字节。

| 材料 | 每组题数 | 基线答对 / 回读 | V1 答对 / 回读 | V2 答对 / 回读 |
| --- | ---: | ---: | ---: | ---: |
| 两份文件有同一编号 | 4 | 0 / 0 | 0 / 0 | 2 / 1 |
| 历史版本与当前值 | 4 | 0 / 0 | 2 / 1 | 1 / 0 |
| 单行 513、800、1,400、2,500 字符 | 4 | 0 / 0 | 0 / 0 | 0 / 0 |
| 自然语言含糊指代 | 4 | 4 / 0 | 4 / 0 | 4 / 0 |
| 唯一文件和短行 | 4 | 0 / 0 | 4 / 1 | 4 / 1 |
| 总计 | 20 | 4 / 0 | 10 / 2 | 11 / 2 |

| 指标 | 基线 | V1 | V2 |
| --- | ---: | ---: | ---: |
| 误选 | 0/20 | 0/20 | 0/20 |
| 有明确答案却回复 UNKNOWN | 16/16 | 10/16 | 9/16 |
| 询问当前值时首次出现旧数量 | 0/2 | 1/2 | 0/2 |
| 模型请求 | 20 | 22 | 22 |
| 总 Token | 90,191 | 107,661 | 81,352 |

`version2` 中 V1 首次呈现旧值 6836，模型回读后回答 9530。V2 避免呈现这一旧值，但两道现值题都未答出数量。V1 和 V2 的回读数均为 2，样本未显示回读次数下降。

## 回读提示补测

首轮出现大量未答后，另外冻结 [8 份新材料](../backend/tests/eval/preview_evidence/control.json)，重号和超长行各 4 份，沿用基线，交替顺序，只改变是否在用户问题里明确写出“完整记录不可见时，请先调用 read_file 工具读取下面指定的文件”。[逐题记录](../backend/tests/eval/preview_evidence/control.jsonl)中，原表述 0/8 答对、回读 0 次，明确指示后 1/8 答对、回读 1 次，其余均未取得数量。该对照独立计数。

## 复核

在 `backend` 目录运行以下命令。第一条离线重建三组首次请求并核对逐题结果，其余命令按记录复算。需要重做推理时，先启动本机兼容服务，在 `127.0.0.1:8080/v1` 提供同名模型。将 `--review` 换为 `--live`，输出到新文件。模型回答随推理环境可能变化。

```powershell
python -m pytest -q tests/eval/test_preview_boundaries.py
python -m tests.eval.preview_boundaries --review tests/eval/preview_evidence/paired.jsonl
python -m tests.eval.preview_instruction --review tests/eval/preview_evidence/control.jsonl
```
