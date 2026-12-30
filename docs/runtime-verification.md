# 交付核验、桌面输入与中断恢复

Run 的 completed 表示本轮执行结束。对于明确的单文件任务，客户端还应读取 verification。satisfied 表示已确认满足声明的条件，unsatisfied 表示至少一项不符，unknown 表示证据不足。没有核验对象时该字段为空。普通问答沿用原流式输出。

## 提交核验要求

可以直接发送“请在工作区根目录新建 report.txt，内容恰为 xyz（不加换行），并将该文件发布为交付物。”自动识别覆盖明确的单文件命令。涉及多个文件、举例、问句、歧义目标时，应由调用端从用户已确认的目标构造要求。

RPC 的 `conversation.send` 可随原参数提交以下可选字段。

```json
{
  "delivery_requirement": {
    "path": "report.txt",
    "create": true,
    "require_write": true,
    "exact_content": "xyz",
    "publish": true,
    "match_final": true
  }
}
```

- path 是工作区相对路径。create 检查最初是否缺失。require_write 要求本次运行或其恢复链提供写入凭证。
- exact_content 是提供给模型的公开要求，按 UTF-8 字节核验。开放式写作质量留给用户判断。评测隐藏答案不得写入该字段。
- publish 为 true 时要求托管副本，为 false 时禁止发布，省略时不强制发布。match_final 默认核对最后版本。明确接受发布时快照可设为 false。
- 宿主检查实际来源、文件版本和托管副本。多个副本列出额外记录，旧库缺少来源时标为待核实。Task 的完成、消息、历史和学习入口分别使用核验结果。仅核验成功、无额外交付或失效凭证的结果有资格作为成功样例。
- 受约束任务在终答前暂存模型文本。真实工具事件仍可用于显示进度。核验失败不会自动补发布。使用 Python 接口的离线对照可给 AgentRuntime 指定 `verification_mode="observe"`，此模式不拦截对外草稿。

## 中文文件名与交付路径

核验会回读目标路径。文件名里包含“文件”或“一个”时，以下写法都保留完整名称。

| 单文件指令 | 实际核验路径 |
| :--- | :--- |
| `创建 文件清单.md` | `文件清单.md` |
| `创建文件夹说明.txt` | `文件夹说明.txt` |
| `创建一个故事.md` | `一个故事.md` |
| `创建一个名为“文件清单.md”` | `文件清单.md` |
| `创建 文件 清单.md` | `清单.md` |

要区分描述词与文件名，可以把完整路径放进引号。例如，`创建 “一个故事.md”` 保留“一个”，`创建一个 “故事.md”` 的文件名为 `故事.md`。同时要求 `创建甲.md和乙.txt` 时，系统不会把两条路径拼成单文件核验目标。

发送 `创建 文件清单.md，内容恰为 xyz（不加换行），无需发布。` 后，应在工作区看到内容恰为 `xyz` 的 `文件清单.md`。即使 `清单.md` 的内容相同，也不能满足这项要求。[路径识别和实际回读测试](../backend/tests/offline/verification/test_delivery_paths.py)

## 从销售表到已核对的报告

在聊天框发送“请汇总 sales.csv 的 amount 列，按‘合计=整数’格式在根目录新建 report.md，并发布该文件。”复合请求会提示确认交付要求。也可以手动打开“交付核验”，修改输出路径、是否新建、是否发布、最终版本及内容检查。选择重算后，检查输入文件与列名，再点击“授权读取并发送”。

客户端调用 conversation.send 时可传入以下要求。

~~~json
{
  "delivery_requirement": {
    "path": "report.md",
    "create": true,
    "require_write": true,
    "publish": true,
    "match_final": true,
    "csv_sum": {"path": "sales.csv", "column": "amount"}
  }
}
~~~

1. 宿主在运行开始时读取点名的 CSV，将文件身份、大小、修改时间和内容摘要形成的版本标识写入检查点。恢复沿用原标识。模型收到路径、列名和格式，自己通过原有工具权限读取数据。
2. 核验支持工作区内最多 8 MiB 的 UTF-8 CSV，可带 BOM。目标列名须唯一。每行字段数量与表头相同，目标值是可带正负号的十进制整数，最多 128 位数字。空表、空值、空行、小数、额外空格、输入缺失或版本变化均使业务项待核实。校验器拒绝链接、重解析点和受保护目录。
3. 宿主用原版本数据独立求和。输出为单行 UTF-8 文本，例如 10 与 20 的报告应写成“合计=30”，允许一个末尾 LF 或 CRLF。内置 write_file 保护已确认的 CSV 输入。若要求新建，运行前已有的报告也受保护。
4. 发布前从候选副本核对来源、要求的写入凭证、输入版本和整数合计。核验不通过时移除候选副本，保留工作区报告供检查。明确不发布时拒绝 artifact_publish，核对工作区成品。终答前再回读发布副本，并按 match_final 确认最终版本。

检查项 input 和 csv_sum 分别说明输入版本和业务值。单项结论可与整体状态不同。输入被改写后业务值待核实，若同时缺少必需的发布记录，整体交付为未达要求。开放式判断可通过 content_uncertain 保留人工复核。csv_sum 与 exact_content 互斥。

旧客户端没有提交 csv_sum 时，宿主对能识别的单 CSV 汇总指令核对文件与发布，将额外内容标为待核实。自动识别不会触发宿主读取 CSV，已有工具自身仍按原权限运行。

## 桌面输入回执

Windows helper 在一次调用内核对会话、进程、窗口和 UI Automation 控件标识。替换和追加按操作前后的值比较，原值已满足时可以免写。身份丢失、密码框、无法读回时标记待核实，目标值不符时标记未满足。后续观察中出现相同编号或文字不能替代原控件的回读。恢复后失效的控件需重新确认，系统不会自动重输。

桌面核验的检查项为 computer_type。文件与桌面同时出现时，未满足优先，其次为待核实。审批时可临时预览输入，核验回执记录匹配结论。原始用户消息和其他工具返回的内容仍按各自的存储规则处理。

## 恢复与副作用

SQLite 在授权之后、工具派发之前逐项登记操作。恢复先在同一链内只读查验工作区版本及托管记录。未派发、已派发但结果未知、确认成功和确认未生效分别处理。调用 ID、重试分支与模型答复都不能替代回执。历史检查点缺乏逐项记录且存在未决操作时，保留待核实。

对于[沙箱](sandbox.md)导入的文件，核对授权路径与明确内容后，先记录暂存文件的版本，再原子创建目标。中断后即使回执丢失，也可根据版本和摘要复查。恢复不会重新运行 Shell。外部工具无法证明结果时需先查真实系统，发起新的独立请求会获得新的操作身份。

断开桌面连接后通过 run.list、run.get 和 trace.get 查询原任务，无需再次发送。取消普通等待者不会停止运行。父 Run 在等待自己创建的子 Run 时被取消，会停止子 Run 并等待回收。每次运行在进程内有独立生命周期，派发工具、工作区提交、沙箱导入和发布入库前均核对当前运行及其上级。已经发出的外部请求仍可能生效，其回执留在原运行。请求名额和恢复后的结算见[执行链预算](run-budget.md)。

## 离线测试

在 backend 目录运行以下命令。Windows 原生网络与进程测试的编译方法见[沙箱说明](sandbox.md)。

```shell
python -m pytest tests/offline/verification tests/offline/artifact tests/offline/checkpoint
python -m pytest tests/offline/run/test_shared_budget.py tests/offline/computer/test_input_verification.py
python -m pytest tests/offline/server/test_agent_server.py::test_reconnect_recovers_one_csv_receipt_without_repeating_tools
```

固定模型回放使用临时文件和 SQLite，覆盖错误来源、过期版本、诚实失败、步骤替换、强退和恢复重发。独立验收检查实际文件、副本和提交次数。
