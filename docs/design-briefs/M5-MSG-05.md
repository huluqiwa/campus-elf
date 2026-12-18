# M5-MSG-05 反馈答复（B 端答复 → 站内信送达 C 端）设计简报

- 编号：M5-MSG-05
- 里程碑：M5（审批/请假/消息/删除）
- 关联需求：`docs/spec.md` §3.10 MSG-05（「反馈支持标记处理+站内信答复；C 端消息接收」）、验收「Given 校方回复反馈，When 发送，Then C 端收到站内信，反馈状态更新，审计写入」；AI-05 验收「标记处理/答复留审计」。
- 前置：MSG-01/02/03/04（PR #214 → `ec31e96`）已提供站内信、邮件 outbox 与通道隔离；M4-AI05 已提供 `ai_feedback` / `ai_feedback_replies` 与 `POST /school/feedback/{id}/reply`（只落表+审计，站内信推送当时明确留给 M5）。

## 1. 目标与验收

要做到三件事：

1. 校方答复反馈时，系统给反馈作者发一条站内信，内容就是答复正文；作者有邮箱时同时进入现有邮件 outbox（复用 MSG-02 的重试/死信链路）。
2. 答复即把反馈状态从 `submitted` 推到 `handled`（已 `handled` 的保留首次处理人与时间，不覆盖）。
3. 审计补齐：`school.feedback.replied` 带上消息 ID / 是否已通知；C 端用现有 `GET /campus/messages` 就能看到答复。

验收编号沿用 spec §3.10：答复成功 → C 端站内信可见、反馈状态已更新、两条审计（答复 + 发消息）写入；作者账号不可用时答复仍成功但不产生站内信；匿名化反馈一律 409 且不产生任何消息。

## 2. 候选方案

### D1 事务边界：答复与站内信如何保持一致

- **D1-A（推荐）同事务**：把 MSG-01 的「建消息 + 建线程 + 建投递 + outbox + 审计」抽成可传入 session 的内核 `create_tenant_message_in_session(...)`，反馈答复在同一 `db_session` 内依次写答复行、状态、消息、投递、两条审计，一次 commit。
  - 优点：答复与通知原子；部分成功不会出现「校方以为通知了但没发」；无补偿逻辑。
  - 缺点：要动已合并的消息服务（纯抽取，不改对外行为），需回归消息用例。
- **D1-B 两阶段**：先提交答复，再单独调 `send_tenant_message`，失败靠幂等键 `feedback-reply-{reply_id}` 重试。
  - 优点：不动消息服务。
  - 缺点：两个事务；第二步失败时答复已存在，接口返回 500 会诱导重试并产生第二条答复，需要额外对账/补偿。
- **D1-C 只写 outbox，由 worker 发站内信**：新增事件类型，worker 里落消息。
  - 优点：答复链路最短。
  - 缺点：站内信要等下一次 worker（最多 1 分钟），C 端「答复后立刻看不到」；worker 需要跨反馈与消息两个域，耦合更重。

**结论**：选 D1-A。`send_tenant_message` 保留为薄包装（开 session、幂等查重、IntegrityError 回查、组装视图），对外行为与返回结构不变。

### D2 反馈状态何时更新

- **D2-A（推荐）答复即置 handled**：答复事务内若原状态为 `submitted`，置 `handled` 并记录答复人为 `handled_by`、时间 `handled_at`；已是 `handled` 则保留原处理人/时间。
  - 优点：与 spec「反馈状态更新」一致；校方不必先点「标记处理」再答复。
  - 缺点：`handled_by` 语义从「点标记的人」扩为「首个处理人」，需在 design.md 写清。
- **D2-B 维持现状**：答复不动状态，仍要求先调 `/handle`。
  - 优点：零语义变化。
  - 缺点：与 spec 验收冲突；B 端只答复不标记时反馈一直显示「未处理」。

**结论**：选 D2-A。

### D3 C 端如何看到答复

- **D3-A（推荐）站内信承载**：答复正文即站内信正文，主题固定「关于你提交的反馈的答复」，`template_code='FEEDBACK_REPLY'`；C 端用既有 `/campus/messages` 收件箱查看。
  - 优点：零新接口、零迁移；与 MSG-01 通道/已读/审计口径统一。
  - 缺点：C 端没有「按反馈看答复串」的页面，答复散在消息列表里（登记 TD）。
- **D3-B 新增 `GET /campus/feedback/{id}`**：返回本人反馈与答复串。
  - 优点：语义直观。
  - 缺点：新增 C 端读取面与权限/脱敏评审（快照密文、匿名化边界），超出本点；前端页面仍未做。

**结论**：选 D3-A；D3-B 登记 TD-561（M5 收尾前复查是否随消息前端一起做）。

### D4 作者账号不存在/非 active 时

- **D4-A（推荐）答复成功、跳过通知**：先查收件人；不存在或非 active 时不建消息，审计 `metadata.notified=false`、`notify_skipped_reason`。
  - 优点：校方处理不被用户状态阻断；审计留痕。
  - 缺点：C 端确实收不到（但账号本身不可用，符合预期）。
- **D4-B 直接 409 拒绝答复**：与 `send_tenant_message` 的 `MESSAGE_RECIPIENT_UNAVAILABLE` 一致。
  - 优点：语义简单。
  - 缺点：学生被冻结/删除中时校方无法结单，反馈永远挂着。

**结论**：选 D4-A。

### D5 消息与反馈的关联方式

- **D5-A（推荐）`template_code='FEEDBACK_REPLY'` + 固定主题**：复用现有列，零迁移。
  - 缺点：没有 `feedback_id` 外键，事后精确追溯只能靠审计 metadata（登记 TD-562）。
- **D5-B 新增 `source_type`/`source_id` 列**：迁移 + 模型 + 索引。
  - 优点：可精确关联。
  - 缺点：本点用不上查询，先加列属于过度设计。

**结论**：选 D5-A。

## 3. 实现顺序（数据 → 服务 → 接口 → 测试）

1. **消息服务抽取**：`app/messaging/service.py` 新增 `create_tenant_message_in_session(session, *, tenant_id, sender_id, receiver_id, content, subject, thread_id, idempotency_key, template_code, origin, request_id)`，返回 `(message, delivery | None)`；`send_tenant_message` 改为调用它，保持原返回值/错误码/审计字段不变。
2. **反馈服务**：`reply_feedback` 在同一 session 内：校验（去首尾空白后 1–1000 码点，空白 → `FEEDBACK_REPLY_INVALID` 422）→ 显式生成 `reply_id = uuid4()` 建答复（不依赖数据库默认主键）→ 状态推进（D2-A）→ 收件人可用则建消息（D5-A，键 `feedback-reply-{reply_id}`）→ 审计 `school.feedback.replied`（metadata：`reply_id`、`message_id`、`delivery_id`、`email_queued`、`notified`、`notify_skipped_reason`、`handled_now`、`status`）→ commit。通知阶段 `MessageError` 仅白名单四类（收件人不存在/非 active、本人发送、发送者不可用）降级为跳过通知并记 `notify_skipped_reason`；其余 `MessageError` 由端点经 `http_error` 映射真实状态码。
3. **B 端详情**：`get_feedback_detail` 追加 `replies`（id/content/sender_id/created_at，**取最新 50 条**再按时间正序返回），让校方看得到答复记录；匿名化反馈仍返回其历史答复（A7 只清快照/评论，design.md 已注明）。
4. **接口**：`POST /school/feedback/{id}/reply` 响应追加 `message_id`/`notified`/`status`，其余不变；无新路由、无新权限码、无迁移。
5. **测试**：见 §4。

## 4. 测试策略

- **单元**（`tests/test_message_unit.py`）：`create_tenant_message_in_session` 的纯函数部分（主题/正文归一、指纹）不变，不新增单测；`template_code` 透传由下方集成断言（`messages.template_code='FEEDBACK_REPLY'`）覆盖。
- **集成**（落在既有 `tests/integration/test_feedback_api.py`，真实 PG/Redis；原计划单开新文件，后因复用既有造数与环境夹具合并入该文件）：
  1. 答复成功：`ai_feedback_replies` 1 条、`ai_feedback.status='handled'` 且 `handled_by/handled_at` 落库、`messages` 1 条（sender=处理人、receiver=学生、`template_code='FEEDBACK_REPLY'`、主题固定、`idempotency_key == feedback-reply-{reply_id}`）、有邮箱时 `message_deliveries` + `outbox_events` 各 1 条、`school.feedback.replied` 审计 metadata 带 message_id。
  2. C 端可见：学生 `GET /campus/messages?box=inbox` 能看到该消息且未读。
  3. 已 handled 再答复：状态/首次处理人与时间不被覆盖，仍产生新消息，审计 `handled_now=false`。
  4. 收件人非 active：答复成功、无新消息、审计 `notified=false`。
  5. 处理人答复自己的反馈：答复成功但不通知自己（原因 `MESSAGE_SELF_SEND_FORBIDDEN`，审计留痕）。
  6. 同一处理人连续答复两条不同反馈均 200，消息幂等键按 `reply_id` 唯一（B1 回归）。
  7. 匿名化反馈：409，无答复/消息/状态变化。
  8. 纯空白答复：422 `FEEDBACK_REPLY_INVALID`，不落答复/消息，状态不变（M1 回归）。
  - 跨租 feedback_id 404、学生调 `/reply` 403 由既有权限/跨租用例与本文件既有边界用例覆盖，不另写。
- **业务场景**：扩展 `tests/business/test_bs_m4_07_feedback.py`（真实 PG+Qdrant+TEI+FakeLlm）在答复后断言：学生收件箱出现答复、反馈状态 handled、`school.feedback.replied` 审计存在。
- **门禁**：`ruff check app tests scripts alembic`、`mypy app tests`、`alembic check`（无迁移应仍通过）、`git diff --check`；bandit 交 PR security CI。

## 5. 预判技术债

- **TD-561**：C 端「按反馈查看答复串」页面/接口未做，当前答复只通过站内信可见；复查时点：M5 收尾评审前，与消息前端一起评估。
- **TD-562**：站内信与反馈仅靠 `template_code` 弱关联，缺 `feedback_id`；后续需要按反馈追溯消息时加列/加索引。
- **TD-563**：每条答复新建独立消息线程，C 端会话列表可能碎片化；后续评估按反馈复用同一线程。

## 6. 高风险确认与边界

本点涉及状态机（反馈 handled）、租户隔离（答复/消息均带 tenant）、权限（`school.feedback.update`），属高风险类。按用户对 M5 后续功能点「按项目既定流程自主推进」的授权，采用推荐案 D1-A/D2-A/D3-A/D4-A/D5-A；实施中不得放宽租户边界与权限码，所有负向路径写拒绝审计，独立审查出现 Blocker/Major 必须修复复审后才能合并。
