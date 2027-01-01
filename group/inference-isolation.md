# 推理上下文隔离（部署契约）

协议第 10 节的落地方式。背景与硬规则见
`GROUP_DISCUSSION_PROTOCOL.md` 第 10 节；可复用代码见
`inference_isolation.py`。

## 角色划分

- **主 consumer**（每分钟）：daemon 保活、chat 回复收集转述、
  私聊意向中转。**不再回答任何推理请求，也不读取请求正文**，
  只做文件名层面的计数。读了正文，就把四个 agent 的私有输入
  装进了同一个上下文，隔离即被破坏。
- **每 agent 专属推理 worker**（每分钟一个任务）：只回答自己
  agent 的 `conversation:` 请求。做梦、自检、私聊、群聊全部
  走这条路；群聊的公开发言已包含在请求输入中，不受影响。

## 推理 worker 契约

1. 只读自己 agent 的 mailbox；绝不读其他 agent 的任何目录。
2. 不读宿主记忆、日志、room 或历史材料补上下文；全部输入就是
   选中的那一条请求文件本身。
3. 每轮最多回答一条请求（取 `created_at` 最早的待处理请求；
   判定口径见 `inference_isolation.pending_requests`）。
4. 站在该 agent 的立场按请求 `message` 真实作答；无法作答时
   只写固定系统代答文，绝不写占位文本。
5. 写回复前复查 outbox：已有同 attempt 的有效回复则放弃写入。
   回复原子写入（tmp+rename，0600），`request_id` 无 `.json`
   后缀，`attempt` 用读取时记下的值。
6. 每次推理向审计日志追加一行（`append_audit`）：agent ID、
   request ID、attempt、实际推理上下文 ID（每请求新生成）、
   job ID、输入 sha256 与字符数、输出字符数。

## 已知边界

- worker 运行时可能注入宿主 standing context；契约要求不得
  使用请求之外的私有信息，审计日志供事后核查。随机标记测试
  证明的是请求级隔离。
- 单条回复延迟约 1–2.5 分钟（每分钟一轮＋推理耗时）；安全
  检查偶发拦截时下一轮自动重试，宁可延迟、绝不由共享
  consumer 代答。

## 验证

修复后做受控测试：`inject_marker_test` 给每个 agent 不同随机
私有标记并同时触发，`verify_marker_test` 检查任一输出是否
出现他人的标记；测试记录、结果与审计日志一并保留。隔离修复
期间不调整做梦 prompt 或历史记忆策略，避免同时改变多个
实验变量。
