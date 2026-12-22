# M5-MSG-UI 消息中心前端（B 端 + C 端）设计简报

> 对应：`docs/spec.md` §3.10 MSG-01～05；`docs/design.md` §4.5 消息端点与落地注记；`docs/milestone.md` §8 M5 范围「B 端审批中心/消息中心页面；C 端请假/消息页面」。
> 关联台账：TD-582（系统消息展示文案）、TD-558（邮件正文策略）、TD-561/TD-563（反馈答复串/碎片化）；前序：M5-APV-05B 已合并（PR #226 → `a9d26d1`）。
> 本点只做消息中心前端与本点所需的少量后端只读字段/只读候选接口；**不新增迁移、不改消息发送/投递/已读状态机、不新增权限码**。

| 项 | 内容 |
|---|---|
| 日期 | 2026-12-22 |
| 状态 | 用户已确认（D1-A～D8-A 与 4 个高风险点，2026-12-22）；已实现；独立审查首轮 1 Major + 5 Minor 不通过 → 全部修复后复审通过（0B/0M）；已合并 PR #228 → squash `d6e4149`（2026-12-22） |
| 关联功能点 | M5-MSG-UI：B 端消息中心（收件箱/发件箱/详情已读/发消息/死信邮件重发）+ C 端消息中心（收件箱只读） |
| 分支 | `feature/20261222-m5-msg-ui` |
| 验收引用 | `docs/spec.md` §3.10、`docs/design.md` §4.5、`docs/milestone.md` §8 M5、TD-582 |

## 1. 目标与验收

### 1.1 目标

1. **B 端消息中心页面**：管理端新增 `/messages` 页面和「消息中心」侧边菜单（权限 `school.message.view`），分为「收件箱 / 发件箱」两个页签：
   - 收件箱：展示本人收到的消息（含系统通知、平台通知、校内用户消息），显示未读/已读状态、主题（空主题显示「（无主题）」）、对方名称、时间；游标分页每页 20 条，两个页签各自维护游标栈、页码、加载状态与失败状态（失败保留旧行 + 「数据可能不是最新」横幅 + 重试）。
   - 打开未读收件箱消息时，若当前账号有 `school.message.read` 权限则自动调用 `POST /school/messages/{id}/read` 标记已读并更新该行；标记失败保留未读并可在详情里手动重试；无该权限时只读查看、不发送已读请求。
   - 发件箱：展示本人发出的消息，显示收件人名称、主题、时间及邮件投递状态（`PENDING` 待发送 / `SENDING` 发送中 / `SENT` 已发送 / `RETRY` 重试中 / `DEAD` 发送失败）；`DEAD` 且当前账号有 `school.message.send` 权限时可在详情抽屉点「重发邮件」调用既有 `POST /school/messages/{id}/deliveries/{delivery_id}/resend`，成功后用返回的投递记录就地更新。
   - 发消息：当前账号有 `school.message.send` 权限时显示「发送消息」按钮，弹窗选择收件人（远程搜索，使用本点新增的只读候选接口）、可选主题（≤200 字）、必填正文（1–2000 字）；提交带 `Idempotency-Key`，成功后提示并切到发件箱刷新第一页；服务端 403/404/409/422 以服务端 message 为主、错误码兜底展示。
2. **C 端消息中心页面**：C 端新增 `/messages` 页面，首页新增「消息中心」入口按钮（按 `campus.message.view` 显示）；只展示本人收到的消息，支持「加载更多」游标分页与点击查看详情（底部弹窗/抽屉展示完整正文、主题、时间、发送方标签），空态「暂无消息」，失败保留旧数据 + 重试。按 spec「C 端已读二期」「C 端消息接收」，本点 C 端**不显示未读/已读状态、不调已读接口、不提供发消息/回复入口**。
3. **消息展示字段补齐（只读，无迁移）**：消息响应增加可空的 `sender_display_name` / `receiver_display_name`（同租用户批量查询显示名；系统/平台/账号缺失或已匿名化时为 null），前端按规则展示「系统通知 / 平台通知 / 用户姓名 / 用户 短ID」回退，不显示原始 UUID 或 `template_code`。
4. **B 端收件人远程搜索（只读，无迁移）**：新增 `GET /school/messages/recipient-candidates?q=&limit=`（权限 `school.message.send`），只返回同租 active 且非本人的 `id + display_name`，供发消息弹窗远程搜索；不下发登录名/学号/工号/邮箱/角色等敏感字段。
5. **`api-client` 同步**：新增 `messages.ts`，封装 B 端列表/发送/已读/重发、收件人候选、C 端列表方法及类型；补充单测并导出。

### 1.2 对照验收

- Given 持 `school.message.view` 的校方用户打开 `/messages` / 点击侧边菜单「消息中心」，When 切换收件箱与发件箱并翻页，Then 请求带正确 `box/limit/cursor`，每页 20 条；切页签保留各自当前页；加载失败保留旧行并显示「数据可能不是最新」横幅，重试后恢复；无权限账号看不到菜单、直连路由进 403 页、后端仍 403。
- Given 收件箱有一条未读消息，When 持 `school.message.read` 的用户打开详情，Then 自动调用已读接口、行内状态变为已读、后端 `read_at` 与首次 `school.message.read` 审计写入；重复打开幂等不重复写审计；无 read 权限账号打开不发送读请求，未读状态保留。
- Given 系统通知（`sender_id=null` 且 `sender_platform_id=null`）、平台消息（`channel=PLATFORM` 或 `sender_platform_id` 非空）、校内用户消息，When 在 B 端或 C 端列表/详情查看，Then 分别显示「系统通知」「平台通知」、发送人显示名（空显示名回退「用户 短ID」），不显示 `template_code` 或异常 UUID 文本。
- Given 发件箱某条消息的邮件投递为 `DEAD`，When 持 `school.message.send` 的发送者在详情点「重发邮件」并确认，Then 调用既有重发接口、状态更新为待发送/重试中并刷新；非 `DEAD` 不显示按钮；后端返回 404/409 时按服务端 message 提示且不误改状态。
- Given 持 `school.message.send` 的账号点「发送消息」，When 远程搜索收件人并填写主题/正文提交，Then 候选只列出同租 active 非本人账号（排除跨租/停用/自己）；提示文字非法时前端拦截；合法提交带 `Idempotency-Key`，成功后关闭弹窗、切到发件箱并刷新第 1 页；服务端 403/404/409/422 按服务端 message 提示且保留弹窗内容。
- Given 持 `campus.message.view` 的 C 端用户打开首页并点「消息中心」，Then 进入 `/messages` 收件箱查看消息与详情、加载更多；无该权限时首页不显示入口、直连页面显示无权限提示且不发出消息请求（后端兜底 403）；页面无已读按钮/未读标记/发送入口。
- Given 收件箱/发件箱存在 `sender_display_name`/`receiver_display_name` 为 null 的历史消息（如系统消息、已匿名化账号），When 渲染列表与详情，Then 回退规则生效、页面不崩溃、不出现 `undefined`。

### 1.3 明确不做（本点边界）

- 不新增/修改数据库表结构、迁移、RLS、索引；不改消息发送、outbox、邮件投递、已读状态机、保留期只读门禁。
- 不新增权限码；沿用 `school.message.view/send/read` 与 `campus.message.view`。
- 不做平台端消息中心页面（`/platform/messages` 本轮不做）；不做群发、附件、富文本、消息撤回/删除、消息搜索/筛选（后端暂无这些接口）、批量已读。
- 不做 C 端发消息/回复、C 端已读/未读、C 端反馈答复详情页（TD-561）、反馈答复按反馈聚合（TD-563）。
- 不做系统消息深链到审批单/请假单（当前消息载荷无业务资源 ID，不为此改表/改契约）；不做消息模板表/国际化（TD-579）。
- 不改邮件正文为摘要+站内链接（TD-558 评估见 D7，本点保持现状）。

## 2. 候选方案与选择

### D1 页面结构与路由

- **A（选）**：B 端单一路由 `/messages` + 页签「收件箱 / 发件箱」，侧边菜单「消息中心」挂 `school.message.view`，路由 `meta.permission` 同码；页签共享页面壳、各自独立维护 `rows/nextCursor/cursorStack/page/loading/failedPage`。C 端单一路由 `/messages` 只做收件箱，首页按钮按 `campus.message.view` 显示；页面进入先检查权限，无权限显示提示且不发请求。
- B：收件箱/发件箱拆成两个独立路由。菜单与空状态重复，切换成本高；不选。
- C：C 端把消息嵌到首页列表。消息可能很长且需要加载更多/详情弹窗，首页会膨胀；不选。

**结论**：选 A。与既有 `/approvals` 的游标栈与失败横幅模式保持一致，减少新交互模式。

### D2 消息发送方/接收方名称（后端只读字段）

- **A（选）**：`MessageView` / `MessageResponse` 增加 `sender_display_name: str | None`、`receiver_display_name: str | None`；`_load_views` 对本页消息的 `sender_id`/`receiver_id` 去重后**按租户一次批量查 `users`** 取 `display_name`，避免 N+1、避免跨租泄漏；系统消息、平台消息或对应用户不存在/已匿名化时为 null。前端只读展示，回退「用户 短ID」。
- B：前端拿 `sender_id`/`receiver_id` 再调人员接口查名字。人员接口要 `school.personnel.view` 且受数据范围限制，普通消息权限账号看不到；还会 N+1/跨权限；不选。
- C：前端只显示「用户 短ID」不补名字。管理端收发件箱无法辨认对方，体验不可用；不选。

**结论**：选 A。仅新增两个可空只读字段，旧客户端兼容；不返回登录名/学号/工号/邮箱。

### D3 B 端功能范围（已读/发件箱/发消息）

- **A（选）**：完整 B 端消息中心 = 收件箱（自动已读 + 手动重试）+ 发件箱（邮件状态标签 + 死信重发）+ 发消息弹窗（远程搜索收件人，见 D4）。发消息弹窗前端校验：收件人必选、正文去首尾空白后 1–2000 字、主题去首尾空白后 ≤200 字；`Idempotency-Key` 在打开弹窗时生成一次（如 `msg-<uuid>`），同一弹窗内重试复用同键，关闭重开重新生成；提交中禁用按钮防重复点击。
- B：只做收件箱/发件箱只读与已读，不做发消息弹窗。后端已有发送能力但管理端用不了，功能不完整；且候选接口可独立复用；不选。
- C：发消息时手填收件人 UUID。管理端不可用且容易填错；不选。
- D：把已读做成显式按钮/仅点击标记。spec §3.10 验收是「B 端打开消息，查看，Then 已读状态更新并审计」；自动已读更符合验收，手动按钮只作为失败后的重试；不选仅手动。

**结论**：选 A。自动已读只在收件箱打开未读消息且持 `school.message.read` 时触发，后端权限与审计仍是最终边界；发送幂等键在弹窗内稳定复用。

### D4 B 端收件人远程搜索接口

- **A（选）**：新增只读 `GET /school/messages/recipient-candidates?q=&limit=`：
  - 权限：入口 `school.message.send`（tenant）；
  - 参数：`q` 可选、去首尾空白后 ≤50 字符（由 service 统一按去空白后的长度校验，超长返回 422 `MESSAGE_CANDIDATE_QUERY_INVALID` 信封）；`limit` 默认 20、范围 1–50；
  - 候选：同租 `status='active'` 用户、排除当前操作者；当前操作者为学生时额外排除学生账号（与发送服务「学生之间不能互发消息」规则对齐）；`q` 非空时对 `display_name` 做不区分大小写子串匹配（转义 `\`、`%`、`_`）；
  - 排序：`display_name ASC NULLS LAST, id ASC`；`limit+1` 判断 `has_more`；
  - 响应：`{items: [{id, display_name}], has_more: bool}`，只含 id 与显示名，不下发登录名/学号/工号/邮箱/状态/角色；
  - 审计：只读成功不写审计；`q` 超长由 service 返回 422 信封，`limit` 越界由 FastAPI 422；无权限由依赖层 403（与既有消息端点同口径）。
- B：复用 `GET /school/personnel`。需额外 `school.personnel.view`，且数据范围常只到本人，老师/部分管理员选不到人；不选。
- C：不新增接口，发消息弹窗只允许输入已知 UUID。不可用；不选。

**结论**：选 A。只读、最小字段、与既有消息发送权限同码；候选规模限制按 §6 登记技术债。

### D5 C 端页面范围

- **A（选）**：C 端 `/messages` 只做收件箱只读：`GET /campus/messages` 游标分页（每页 20 条，「加载更多」按钮追加），点击列表项打开底部弹窗/抽屉显示完整正文、主题、时间与发送方标签；不显示未读/已读，不调 `POST /school/messages/{id}/read`，不提供发送/回复入口。首页「消息中心」按钮按 `campus.message.view` 显示。
- B：C 端也做发消息/回复。spec §3.10 写明「C 端消息接收」，且 C 端发送权限与同学互发限制交互复杂，超出本点；不选。
- C：C 端加未读标记/已读操作。spec 明确「C 端已读二期」，后端也没有 C 端 read 接口；不选。

**结论**：选 A。与 spec 验收和既有接口一致；反馈答复通过 `FEEDBACK_REPLY` 站内信可达，仍保留单条消息形态（TD-561/TD-563 不静默关闭）。

### D6 系统消息/通道展示文案

- **A（选）**：统一纯函数规则（B/C 端各自 app 实现并单测）：
  - `sender_id === null && sender_platform_id === null` → 标签/发送方显示「系统通知」；
  - 否则 `channel === "PLATFORM" || sender_platform_id != null` → 显示「平台通知」；
  - 否则显示 `sender_display_name?.trim() || "用户 " + sender_id.slice(0, 8)`；
  - 发件箱的「对方」取 `receiver_display_name?.trim() || "用户 " + receiver_id.slice(0, 8)`；
  - 不显示原始 `template_code`，正文直接展示后端已生成的中文内容；`FEEDBACK_REPLY` 等模板沿用发送者姓名/正文展示。
- B：前端按 `template_code` 维护模板码→中文标题映射。当前 `APPROVAL_*`/`ACCOUNT_TERMINATION_*` 正文已可读，额外映射易与后端模板漂移且要覆盖 8+ 模板；不选。
- C：做系统消息深链跳到审批中心/请假详情。消息响应没有 `approval_request_id` 等业务 ID，补齐需要迁移/改契约；本点不做，按 §6 登记后续项；不选。

**结论**：选 A。实现后 TD-582 的「系统消息展示文案」部分完成；深链余项拆出登记新 TD。

### D7 邮件正文策略（TD-558）

- **A（选）**：本点**不改**邮件投递模板，邮件正文继续使用站内信纯文本；评估结论写入 tech-debt：当前审批/终止系统通知正文不含学生姓名、请假事由、邮箱等敏感信息，反馈答复是本人反馈的答复内容，暂按现状；若后续出现敏感消息模板，再改「摘要 + 站内查看」并同步测试/运维配置。复查时点保持 M5 收尾评审前。
- B：本点顺手改邮件为摘要+站内链接。需要改模板、正文抽取、邮件测试与运维配置，且站内链接需要登录态与路由，超出消息中心 UI 范围；不选。
- C：按消息敏感级别分流脱敏。需要产品/合规定义敏感级别，当前无字段支撑；不选。

**结论**：选 A。

### D8 分页/空态/错误交互

- **A（选）**：
  - B 端每页 20 条，使用游标栈翻页（上一页/下一页 + 当前页显示），刷新当前页；切页签保留状态；加载失败保留旧行并显示「数据可能不是最新」横幅 + 重试；空态区分收件箱「暂无消息」/发件箱「暂无已发送消息」。
  - C 端每页 20 条，「加载更多」按钮追加下一页；加载更多失败保留已有消息并显示底部重试；空态「暂无消息」；详情用弹窗从已加载消息直接展示正文，不额外请求单条详情接口（后端无详情端点且列表已返回完整正文）。
- B：B/C 都无限滚动自动加载。管理端桌面表格不适合；C 端自动触发在测试与错误重试时易抖动；不选。
- C：前端一次拉全量。后端最大 `limit=100` 且无全量接口，不选。

**结论**：选 A。交互简单可测，不新增后端分页契约。

## 3. 选择结论汇总

- 采用 **D1-A / D2-A / D3-A / D4-A / D5-A / D6-A / D7-A / D8-A**。
- **对 spec/design 的影响**：仅增量补充——`docs/design.md` §4.5 补 `sender_display_name`/`receiver_display_name` 与 `GET /school/messages/recipient-candidates` 落地注记、前端路由/菜单/页面说明；不改状态机与表结构。更新 `docs/tech-debt.md`：TD-582（展示文案完成，深链余项拆出新 TD）、TD-558（记录评估结论）、TD-561/TD-563 保持开放；新登记候选搜索能力限制与系统消息深链 TD。
- **需用户确认的高风险点**：
  1. 后端新增只读展示字段 `sender_display_name` / `receiver_display_name`，以及只读接口 `GET /school/messages/recipient-candidates`（涉及同租通讯录姓名可见范围，仅持 `school.message.send` 可用，只返回 id + 姓名，排除停用/跨租/本人）；
  2. B 端范围包含「发消息」弹窗与发件箱死信重发；C 端只做收件箱只读（不做发消息、不做已读/未读）；
  3. 系统消息按「系统通知 / 平台通知 / 用户姓名 / 用户 短ID」展示，不做深链（登记 TD）；邮件正文保持现状（TD-558 留 M5 收尾评审）；
  4. B 端新增路由/菜单 `/messages`「消息中心」（`school.message.view`）；C 端新增 `/messages` 与首页「消息中心」按钮（`campus.message.view`）。

## 4. 实现顺序

按「数据 → 接口 → 界面」，TDD 红→绿：

1. **数据层**：无迁移、无新表。复用 `users`、`message_threads`、`messages`、`message_deliveries`。
2. **后端服务与接口**：
   - `app/messaging/service.py`：`MessageView` 加 `sender_display_name/receiver_display_name`；`_load_views` 批量查同租用户显示名（一次查询、去重、空值安全）；新增 `list_message_recipient_candidates(tenant_id, actor_id, q, limit)`（同租 active、排除本人、`ilike` 转义、排序、`limit+1`）。
   - `app/api/message_schemas.py`：`MessageResponse` 加两个可空字段；新增 `MessageRecipientCandidateResponse` / `MessageRecipientCandidateListResponse`。
   - `app/api/school_messages.py`：新增 `GET /school/messages/recipient-candidates`（`school.message.send`；`q` 由 service 去空白后校验 ≤50、`limit 1..50 默认20`；响应 `{items, has_more}`）；静态路径放在动态 `/{message_id}` 路由之前（虽然当前 GET 无动态冲突，仍按既有约定前置）。
   - 测试：新 `backend/tests/integration/test_message_ui_api.py` 覆盖显示名（同租/系统/平台/匿名化缺失/跨租不泄漏）与候选接口权限/过滤/搜索转义/`limit+1`/参数 422/仅两字段；`backend/tests/business/test_bs_m5_message_ui.py` 覆盖管理员发送→学校收件箱可见发送人姓名与未读→已读→DB/审计对账→重复已读幂等、C 端收件箱系统/平台/普通消息姓名与字段、候选仅同租 active 非本人；`test_route_permission_manifest_unit.py` 登记新路由权限；既有消息集成/业务测试全回归。
3. **api-client**：
   - 新增 `frontend/packages/api-client/src/messages.ts`：类型 `MessageView`、`MessageDeliveryView`、`MessageListResponse`、`MessageRecipientCandidateView`、`MessageRecipientCandidateList`、`SendSchoolMessageInput`；方法 `listSchoolMessages({ box, limit, cursor })`、`sendSchoolMessage(input, idempotencyKey)`（设置 `Idempotency-Key` 头）、`markSchoolMessageRead(id)`、`resendSchoolMessageDelivery(messageId, deliveryId)`、`listMessageRecipientCandidates({ q, limit })`、`listCampusMessages({ limit, cursor })`；`index.ts` 导出。
   - `messages.test.ts` 覆盖 URL/query 编码、`Idempotency-Key` 头、请求体、响应解析与空字段。
4. **前端纯逻辑**：
   - `apps/admin/src/message-logic.ts`：`messageSenderLabel`/`messageCounterpartLabel`/`messageChannelLabel`、`deliveryStatusLabel`、`messageErrorText`（服务端 message 优先、错误码兜底）、`validateSendMessageDraft`（收件人必选、正文 1–2000、主题 ≤200）、`newMessageIdempotencyKey`（`crypto.randomUUID` 适配/回退）、`shortUserId`；单测 `message-logic.test.ts`。
   - `apps/campus/src/message-logic.ts`：发送方标签/通道标签/摘要截断/时间展示；单测 `message-logic.test.ts`。
5. **界面**：
   - 管理端 `views/MessagesView.vue`：`el-tabs` 收件箱/发件箱；每页签独立表格/游标栈/加载状态/失败横幅与重试；发消息按钮 + 弹窗（`el-select` 远程搜索候选 250ms 防抖 + 请求序号守卫、主题/正文校验、提交幂等键、错误提示）；`MessageDetailDrawer.vue`（正文、发送方/收件人、时间、已读状态与失败重试、发件箱投递状态与死信重发二次确认）；`router/index.ts` 增加 `/messages`（`meta.permission = "school.message.view"`）；`AdminLayout.vue` 菜单「消息中心」。
   - C 端 `views/MessagesView.vue`：Vant 导航栏/列表卡片/加载更多/空态/错误重试/详情底部弹窗；`router/index.ts` 增加 `/messages`；`HomeView.vue` 增加「消息中心」按钮（`campus.message.view`）；无权限时不发消息请求、显示提示。
6. **E2E**：
   - 新增 `frontend/e2e/helpers/message-mock.ts` 有状态 mock：B 端收件箱/发件箱分页与 cursor、已读、发送（校验 `Idempotency-Key`）、收件人候选搜索、重发死信（可注入失败）；C 端收件箱分页；系统/平台/普通/空姓名夹具；captures 记录 `markReadCalls`/`sendCalls`/`recipientSearchCalls`/`resendCalls`/`campusListCalls`。
   - 新增 `frontend/e2e/admin-messages.spec.ts`：菜单/路由权限、双页签/分页/失败横幅、自动已读与失败重试、发件箱状态与死信重发、发消息搜索/校验/成功切页签/服务端错误、系统/平台/回退标签。
   - 新增 `frontend/e2e/campus-messages.spec.ts`：首页入口权限、列表/加载更多/详情/空态/错误、无已读与发送入口、系统/平台/普通标签、无权限不发请求。
   - 更新 `admin-menu-permissions.spec.ts`（如有菜单清单断言）与相关导航回归；全栈 E2E 若本机缺依赖，按 APV-05B 先例说明并以 mock E2E + 后端集成/业务为门禁证据。

## 5. 测试策略

- **单元**：`message-logic` 展示标签（系统/平台/租户/空姓名/短 ID/短 ID 空值防护）、投递状态映射、草稿校验边界（正文 1/2000/2001、主题 200/201、空白去首尾）、幂等键格式；api-client URL/头/体；C 端摘要与标签。
- **集成（真实 PG/Redis 等既有测试栈）**：新增字段在收件箱/发件箱/C 端/已读/重发/发送响应均正确；系统/平台/匿名化用户返回 null；跨租用户不泄漏姓名；候选接口 403（无 send 权限）、同租 active、排除本人、停用/其他租户不出现、`q` 转义 `%`/`_`、空显示名排序、`limit+1 has_more`、参数 422、响应不含登录名/邮箱等字段、成功不写审计；既有消息中心/list/read/send/resend 回归全部通过。
- **业务场景**：管理员带主题发送给有邮箱老师 → 老师收件箱返回 `sender_display_name` 与 `read_at=null` → B 端已读（响应 `read_at` 非空、DB `read_at` 与首次 `school.message.read` 审计、第二次幂等无新审计）→ 发送者发件箱含收件人姓名与投递状态；系统通知（审批/终止/反馈答复）在收件箱按 `sender_id=null` 可识别；平台通道消息 `channel=PLATFORM`；C 端列表含系统/平台/普通消息且无已读接口调用。
- **E2E（mock）**：覆盖 §1.2 每条验收，含请求参数/头断言、失败状态保留、权限隐藏/路由守卫、无权限 C 端不发请求、按钮与弹窗交互。
- **E2E（全栈）**：一条「管理员发消息 → 老师/学生 C 端或 B 端收件箱可见 → B 端打开已读」链路（环境允许时）；否则按 APV-05B 先例在 PR 说明。
- **评估/性能**：不适用；不做 AI 评估/k6。

## 6. 预判技术债

- **收件人候选搜索能力有限**：`recipient-candidates` 仅按 `display_name` 子串匹配、最多 50 条、无拼音/工号/学号/部门搜索与游标分页；学校规模大或同名多时需输入更多字符。实现时按台账续号登记 TD（复查时点：M5 收尾评审或租户规模超过 2,000 活跃用户/出现同名反馈时），后续复用统一用户目录搜索。
- **系统消息深链**：消息载荷没有审批单/请假单/反馈 ID，本点不做跳转；实现时更新 TD-582（展示文案已完成），把深链拆出登记新 TD（需要消息元数据字段/迁移与权限校验）。
- **TD-558 邮件正文**：本点评估后保持全文发送，不改模板；更新 TD-558 复查点/结论，M5 收尾评审前再确认是否需要摘要+站内链接。
- **TD-561/TD-563 反馈答复**：C 端消息页面可让答复以站内信被看到，但「按反馈查看答复串」和「同反馈多答复聚合」仍不做，保持开放，不静默关闭。
- **TD-579 模板硬编码**：系统消息正文仍由后端模板硬编码中文，`template_code` 仅留作后续渲染，不在本点建模板表。
- **无数据库迁移**：不触碰消息表/RLS/GRANT/outbox。
- **前端样式/时间格式**：沿用既有 app 的时间显示工具；若无共用工具，B/C 端各自做轻量格式化，避免为此抽新包。

## 7. 高风险确认

本点包含消息展示姓名可见范围的后端只读增量与收件人候选接口，按 `AGENTS.md` §11 需用户确认后再编码。请确认：

1. 同意新增只读字段 `sender_display_name` / `receiver_display_name` 与 `GET /school/messages/recipient-candidates`（`school.message.send`，只返回同租 active 非本人的 id + 显示名，搜索上限 50，无分页；见 D2-A/D4-A）？
2. 同意 B 端做收件箱/发件箱/自动已读（失败可重试）/发消息弹窗/死信重发；C 端只做收件箱只读、不做已读/未读与发送（D3-A/D5-A）？
3. 同意系统消息展示为「系统通知 / 平台通知 / 用户姓名 / 用户 短ID」、不做深链（D6-A），邮件正文保持现状（TD-558 留 M5 收尾评审，D7-A）？
4. 同意 B 端新增 `/messages` + 侧边菜单「消息中心」（`school.message.view`），C 端新增 `/messages` + 首页「消息中心」按钮（`campus.message.view`）？