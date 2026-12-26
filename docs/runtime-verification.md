# 文件交付核验与中断恢复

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

## 恢复与副作用

SQLite 在授权之后、工具派发之前逐项登记操作。恢复先在同一链内只读查验工作区版本及托管记录。未派发、已派发但结果未知、确认成功和确认未生效分别处理。调用 ID、重试分支与模型答复都不能替代回执。历史检查点缺乏逐项记录且存在未决操作时，保留待核实。

对于[沙箱](sandbox.md)导入的文件，核对授权路径与明确内容后，先记录暂存文件的版本，再原子创建目标。中断后即使回执丢失，也可根据版本和摘要复查。恢复不会重新运行 Shell。外部工具无法证明结果时需先查真实系统，发起新的独立请求会获得新的操作身份。

## 离线测试

在 backend 目录运行以下命令。Windows 原生网络与进程测试的编译方法见[沙箱说明](sandbox.md)。

```shell
python -m pytest tests/offline/verification tests/offline/artifact tests/offline/checkpoint
```

固定模型回放使用临时文件和 SQLite，覆盖错误来源、过期版本、诚实失败、步骤替换、强退和恢复重发。独立验收检查实际文件、副本和提交次数。
