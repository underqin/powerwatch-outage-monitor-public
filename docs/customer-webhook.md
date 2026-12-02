# 客户电力通知与通知渠道

PowerWatch 将非计划性断电邮件提取成统一的客户消息，再通过钉钉、飞书或通用 HTTPS Webhook 发送。平台规则、模型、控制台及客户通知统一只处理 **P0**；明确计划内限电、常规维护及普通邮件不形成告警，保留邮件核对记录。应用检测 P0 后自动处理，不需要人工确认。时间或 cell 缺失不会阻止通知，也不会由模型补造；没有地理信息时使用客户区域 `us-west8-a`。

这份文档定义 PowerWatch 自有推送消息格式与渠道适配器。新渠道默认关闭，已保存并启用的渠道继续自动推送。供阿里客户平台主动轮询的只读协议见[客户 API 接入文档](customer-api.md)及 [OpenAPI 3.1 文件](customer-api.openapi.json)。

## 动态客户消息

`monitor.customer_notice.build_customer_notice` 保留版本为 `powerwatch.customer-notice.v1` 的结构，并生成 Markdown。P0 客户消息的 `title` / `type` 固定为 `TPU机房非计划性断电预警`，内部 `priority` 仍为 `P0`。客户正文不显示“事件状态”行；内部 `occurrence` / `certainty` 保留来源语义，可能影响不能改成客户全部实例已经停电。

Gmail 实际收取的 TEST / 测试 / 模拟断电邮件也可以识别为 P0，提取来源事实并向已启用的通知渠道推送。邮件中的测试标记必须保留，`test` / `simulation` 不能单独作为排除依据；仍需有机房供电及受影响资源的内容，普通测验或模型测试邮件不会仅因包含测试字眼变成 P0。模拟内容保留其测试性质，不表示真实机房已发生断电。

当前完整字段模板如下（无时区时保留原文时刻）：

```markdown
### TPU机房非计划性断电预警

**维护开始时间：** 2026年8月22日 09:00 AM

**预计结束时间：** 2026年8月22日 01:00 PM

**维护总时长：** 预计4小时

**影响区域：** us-west8-a

**受影响资源：**

- Cloud TPU Pod / Slices
- 相关联的TPU主机
```

合成的计划外限电样本生成以下正文：

```markdown
### TPU机房非计划性断电预警

**维护开始时间：** 原通知发出后的 5–30 分钟内可能开始（以 Google 原通知时间为准；开始窗口，非持续时长）

**预计结束时间：** 尚未提供，等待后续更新

**维护总时长：** 尚未提供

**影响区域：** us-west8-a

**受影响资源：**

- 可能影响相关范围内的全部容量优化型工作负载
```

正文按用户模板提供五项客户信息：维护开始时间、预计结束时间、维护总时长、影响区域、受影响资源。区域与资源分开展示，资源采用项目列表。预计时长显示为“预计4小时”，未知字段显示“尚未提供”；去掉机柜 / 实例的“影响数量”行。原邮件主题、模型判断依据、人工核实提示、补充通知及版本号不会写入客户正文。

开始窗口只描述可能开始影响的时间，不能充当停电持续时长。相对时间以 Google 原通知为准，不能从 TAM 转发后的本地收件时间计算精确开始时间。只有原文明示日期、时间和时区时，才可以得到绝对时间；正文将该值转换为中文日期与 12 小时 AM/PM，并标注北京时间，结构化 ISO8601 保留原始时区。原文只有日期时刻、未注明时区时，按原文时刻展示，不添加时区说明，也不猜测或填入 UTC 偏移。

区域和 cell 占位符（如 `<zone(s), cell(s)>`）不作为真实地点。原文明示 region、zone 或分区地点时保留原值；没有地理信息时，客户正文和 API 使用 `us-west8-a`，不额外标注来源，也不改写内部原文提取结果。`Affected TPU cells: 6` 表示 6 个 cell，保存在 `affected_cells`，不能当作 cell 编号。可能影响全部工作负载不代表已确认的全部影响，也不能换算机柜或实例数量。每项模型补充的具体时间、数量、时长和位置，须经过原文引用校验；没有对应依据则保留未知。

原文明示已经造成停机或机柜失电时，内部 `occurrence: occurred` 表示已发生；VM 或任务描述中的 `may` 不会降低该事实。开始、结束、时长和数量分别保留 `*_estimated` 标记，客户正文保留“预计”或“约”。预计恢复时间仅是恢复预估，`resolution_known` 仅表示该时间有来源，不代表服务已经恢复。CEST 明示为 UTC+02:00、CET 为 UTC+01:00，JST 为 UTC+09:00；没有明确时区或含混的 CST 不进行猜测。[IANA 欧洲时区数据](https://data.iana.org/time-zones/tzdb-2025b/europe)、[亚洲时区数据](https://data.iana.org/time-zones/tzdb-2025b/asia)

合成的断电样本生成以下正文（时间转换为北京时间）：

```markdown
### TPU机房非计划性断电预警

**维护开始时间：** 2026年8月19日 01:24 AM（北京时间）

**预计结束时间：** 2026年8月19日 04:24 AM（北京时间）

**维护总时长：** 预计3小时

**影响区域：** europe-west3、europe-west3-b

**受影响资源：**

- 6 个 TPU cell
```

更新解析后启动时本地校准已缓存事实，不再次调用已完成邮件的模型 API，也不重新发送已经提交的客户通知。

多个 zone 的事实分别保存在 `affected_locations`，客户 Markdown 分区列表只展示 zone 和 cell 信息。顶层 cell 数量取原文明示的总计；没有总计时不把最后一个分区当总计，也不自动加总。另一个合成样本解析为北京时间 8 月 20 日 22:17 开始、预计 8 月 21 日 02:17 恢复、预计约 4 小时；两个 zone 分别为 5 和 4 个 cell，原文总计为 9 个 cell。原文“最终削减容量无法确定”不会抹去已经提供的影响估计；这些数量保持估计性质。历史原文中明确提供的机柜 / 实例数量仍保留在内部提取事实中，但不形成客户正文行或轮询 API 字段。

| 字段 | 含义 |
| --- | --- |
| `schema_version` | `powerwatch.customer-notice.v1` |
| `title`、`type` | P0 客户消息固定为 `TPU机房非计划性断电预警` |
| `event_id`、`source`、`subject` | Gmail 消息标识、来源、原主题，供结构化接收端使用 |
| `priority`、`category`、`status`、`needs_review` | 内部分类与处理状态；不会形成发送审批步骤 |
| `received_at`、`detected_at` | 邮件收到 / 本地发现时间，不代表停电开始时间 |
| `planning`、`power_details` | 来源事实及下面的结构化详情；未知保留空值 |
| `impact` | 客户呈现的 region、zone、cell、分区 cell 信息及 cell 总数，不含机柜 / 实例数量 |
| `message`、`markdown_message` | 相同的 Markdown 客户正文 |
| `missing_fields`、`information_completeness` | 缺失字段及 `minimal` / `partial` / `complete` 完整程度 |
| `delivery.customer_acknowledged` | 默认 `false`，接口接受不代表客户已读确认 |
| `notification.idempotency_key` | 同一邮件、同一渠道的稳定幂等键；失败重试保持不变 |

`power_details` 包含 `event_type`、`certainty`、`occurrence`、`start_time`、`start_window_minutes`、`end_time`、`duration_minutes`、`regions`、`zones`、`cells`、`affected_locations`、`affected_cells`、`affected_racks`、`affected_instances`、`scope_text`、`scope_extent`、`resolution_known`、`evidence`，以及 `start_time_estimated`、`end_time_estimated`、`duration_estimated`、`affected_cells_estimated`、`affected_racks_estimated`、`affected_instances_estimated`。时间 / 数量未知用 `null`，地点未知用 `[]`，范围未知用空字符串，枚举未知用 `unknown`；`evidence` 保存原文短引用。

## 阿里平台轮询渠道

本地只读 API 为 `http://127.0.0.1:8766`，通过 `python3 customer_api.py init --enable` 初始化；专用 Bearer 令牌保存在权限 `600` 的 `data/customer_api.json`，初始化后重启主应用。`GET /v1/status` 提供监控健康状态和最新游标，`GET /v1/alerts` 按游标分页拉取 P0，`GET /v1/alerts/{id}` 获取详情，`GET /v1/openapi.json` 返回接口契约。所有接口都需要 Bearer 鉴权。

客户平台处理成功后保存 `next_cursor`，按稳定的告警 `id` 去重；`has_more` 为真时继续下一页。此读取通路与原钉钉推送并行，不调用模型，不触发群通知，不依赖钉钉发送结果。接口提供开始 / 结束时间、持续时长、region、zone、cell 及 Markdown，不包含机柜 / 实例数量字段或完整原邮件。

目前仅在本地开发和测试，尚未部署 GCP；`127.0.0.1` 无法被外部客户直接访问。后续部署配置客户可达地址、HTTPS 和独立访问控制，管理控制台保持独立。具体轮询流程、字段、错误和命令见[客户 API 接入文档](customer-api.md)及 [OpenAPI 3.1 文件](customer-api.openapi.json)。

## 平台配置多个渠道

左侧“客户通知渠道”支持新增、编辑、独立启停、删除和发送测试。每条记录有名称、备注、类型、HTTPS 地址、认证选项及请求超时；同一类型可配置多个客户群或多个 Webhook。编辑后保存即可生效，无需重启 Gmail 监控。

已保存地址与密钥不会回显。平台只返回是否已保存和地址的主机提示，不返回 URL 路径、查询参数或密钥。编辑同一渠道时，地址 / 密钥留空代表保留；显式清除才删除。切换渠道类型会清空旧地址和认证配置，避免把上一种渠道的凭据用于新渠道。启用前必须有有效 HTTPS 地址。

配置原子保存到权限 600 的 `data/notifications.json`，目录权限 700。新格式如下（示例关闭且不含真实地址）：

```json
{
  "version": 2,
  "channels": [
    {
      "id": "generated-channel-id",
      "name": "客户 A 运维通知",
      "note": "接收 P0 电力通知",
      "enabled": false,
      "channel": "dingtalk",
      "url": "",
      "timeout_seconds": 10,
      "signing_secret": "",
      "bearer_token": "",
      "hmac_secret": "",
      "mention_mode": "none",
      "mention_mobiles": [],
      "mention_user_ids": []
    }
  ]
}
```

`channel` 支持 `dingtalk`、`feishu`、`webhook`。最多 50 条记录，ID 唯一，名称与备注不要求唯一。旧单渠道 `notifications.json` 及旧 `webhook.json` 可以加载为 ID 为 `legacy` 的渠道，保留已有私有值；新配置文件优先生效，即使列表为空也不回退启用旧配置。

平台接口使用现有 Host、Origin 和 CSRF 校验：

| 接口 | 行为 |
| --- | --- |
| `GET /api/notifications/settings` | 返回 `channels` 元数据列表，以及聚合 `state` / `status` 和每渠道队列状态 |
| `POST /api/notifications/settings` | 无 `id` 新增；有 `id` 更新对应单条记录，不影响其他渠道 |
| `POST /api/notifications/delete` | 按 `id` 删除对应渠道并取消它的待发任务 |
| `POST /api/notifications/test` | 按 `id` 使用已保存配置发送固定测试消息 |

## 渠道协议与回执

钉钉渠道可配置“不 @”“@所有人”或“指定成员”。默认 `mention_mode: none`，旧配置不会自动改为 @ 群成员。`all` 发送 `at.isAtAll: true`；`members` 可填写 `mention_mobiles` 和 / 或 `mention_user_ids`，同时在 Markdown 正文加入对应 `@手机号` / `@用户ID`，并发送 `at.atMobiles` / `at.atUserIds`。这些字段依据阿里云官方的 [DingTalkWebhook 通知参数](https://help.aliyun.com/zh/oos/user-guide/acs-notify-dingtalkwebhook)和 [Markdown 消息示例](https://help.aliyun.com/zh/eventbridge/user-guide/route-events-to-dingtalk)实现。指定成员模式至少需要一个目标；每类最多 100 位，重复值去重。

平台仅返回通知成员的数量、脱敏提示和逐项编辑标识，不回显完整手机号 / 用户 ID。编辑时，新增列表会追加到已保存成员，重复值去重；留空保留现有成员。每个已保存成员旁提供“移除”，保存前可逐项撤销；取消编辑或撤销更改会放弃未保存草稿。切换 @ 模式保留名单和草稿，所有成员更改保存后生效。指定成员模式至少保留一位；全部移除时可改为“不 @ 成员”。

接口返回 `mention_mobile_targets` / `mention_user_id_targets`，每项为 `{id, hint}`；更新时 `mention_mobiles` / `mention_user_ids` 仅表示新增，`remove_mention_target_ids` 表示逐项移除。标识绑定渠道、成员类型和成员值，不以掩码或列表位置作为删除依据；失效、未知及跨渠道标识会拒绝整次保存并保留原配置。应用重启后旧标识失效，需重新加载配置或撤销草稿后再编辑。旧 `clear_mention_mobiles` / `clear_mention_user_ids` 接口保留兼容，页面不再提供一键清除成员的复选框。

切换渠道类型会重置为不 @ 并清空目标。固定渠道测试也使用所选渠道已保存的 @ 配置，因此 @所有人 或指定成员的测试会真实提醒对应群成员；保存配置本身不会发送测试。飞书和通用 Webhook 当前不使用这些钉钉 @ 字段。

通用 Webhook 默认将统一客户消息作为 UTF-8 JSON，通过 HTTPS `POST` 发送。不会转发完整 Gmail 正文或内部 outbox 包装。机器人使用同一份 Markdown：钉钉为 `msgtype: markdown` 的 `markdown.title` / `markdown.text`；飞书为 `msg_type: interactive` 消息卡片，标题为 `plain_text`，正文为 `lark_md`。测试卡片独立标记为渠道测试，不标为 P0 断电。

| 渠道 | 认证与签名 | 成功判定 |
| --- | --- | --- |
| 通用 Webhook | 可选 Bearer；可选 PowerWatch HMAC | HTTP 2xx 只证明 HTTP 提交，不假设客户业务响应字段 |
| 钉钉机器人 | 可选平台加签 `signing_secret`；毫秒时间戳，用 secret 作 HMAC-SHA256 key，签 timestamp、换行、secret 后 Base64 / URL 编码 | JSON `errcode` 必须为整数 0 |
| 飞书机器人 | 可选平台加签 `signing_secret`；秒时间戳，timestamp、换行、secret 作 HMAC-SHA256 key，对空消息签名后 Base64 | JSON `code` 必须为整数 0；无 `code` 时兼容整数 `StatusCode: 0` |

钉钉按[官方机器人接口](https://open.dingtalk.com/document/isvapp/custom-robot-access)及[安全设置](https://open.dingtalk.com/document/isvapp/customize-robot-security-settings)实现，飞书按[官方自定义机器人指南](https://open.feishu.cn/document/client-docs/bot-v3/add-custom-bot)实现。平台安全策略由客户的机器人配置决定，程序不会修改它们。

通用 Webhook 的请求头为 `Content-Type: application/json; charset=utf-8` 和稳定的 `Idempotency-Key`。有 `bearer_token` 时添加 `Authorization: Bearer …`。有 `hmac_secret` 时添加 `X-PowerWatch-Timestamp` 和 `X-PowerWatch-Signature: sha256=…`：以 UTF-8 密钥，对 ASCII Unix 秒时间戳、一个 `.` 字节和请求原始 JSON 字节计算 HMAC-SHA256 十六进制摘要。这是 PowerWatch 自有约定，需客户接口支持，不能当成钉钉 / 飞书的平台签名。

请求超时可设置为 1–60 秒，拒绝重定向。3xx、4xx、5xx、网络失败，以及机器人 HTTP 200 但业务代码非 0 / 响应无明确成功值时，保留待发任务并按原退避策略重试。错误诊断只记录固定消息、HTTP 状态和平台数字错误码，不保存响应正文、URL token 或认证密钥。

回执中的 `provider_accepted` 表示机器人接口接受；`http_status` 表示 HTTP 提交状态；`customer_acknowledged` 始终为 `false`。客户是否读到或业务处理成功，需要以后按客户真实 API 的确认协议接入。

## 每封邮件仅一条客户通知

每个 Gmail 消息 ID 对每个路由渠道保留一条逻辑通知。同一封邮件重复扫描、规则重复命中或模型后续补齐，不会额外生成“补充通知”。不同邮件 ID 的后续来信仍是独立邮件，按新来信处理。

P0 规则先写入持久化队列。若该邮件已有待完成的模型任务，最多留出 30 秒提取窗口；模型提前完成则立即使用已提取事实，超过窗口仍按已有信息发送，不等待缺失字段。发送开始之前可更新未尝试的客户快照；任一渠道首次取出任务时，同一邮件的所有目的渠道快照冻结。此后事件详情可继续补齐，但客户首次消息和失败重试正文保持相同，不再额外发送一版消息。

路由时将消息分配到当时已启用的渠道。每条渠道独立执行发送和重试；慢渠道或某渠道失败，不会把其他渠道已经成功的消息重新排队。后续新增渠道不会重放已路由 / 已提交的历史邮件。尚未路由的待发 P0 会在有启用渠道后分配。

暂停保留该渠道已排队任务与尝试记录，恢复后继续；删除只取消该渠道待发任务。保存配置不重置失败次数、下一次重试时间或送达回执。进行中的网络发送不能被撤回，配置替换或删除会等待该渠道当前发送与回执结束；其他渠道仍独立处理。

队列使用 `processing` 状态防止同一进程并发领取同一任务。重启在旧进程停止后将未完成任务恢复为 `pending`，保留被冻结的正文和稳定幂等键。旧补充通知策略的未送达多版本会合并 / 退役；已有回执保留，已提交邮件不会在迁移后再次创建新的逻辑通知。旧版本尚未配置任何渠道时，未尝试、未冻结且无回执的 `legacy` 待发记录恢复为未路由消息，随后可分配到启用渠道；已有尝试或送达证据的历史记录不会自动改投新渠道。

传输是至少一次：若请求已成功但进程在写入回执之前崩溃，恢复后可能重试同一消息。通用客户接收端应按幂等键去重；钉钉和飞书未提供本应用可依赖的该请求头去重保证，因此这种不确定传输仍可能在群中重复显示。

## 测试与扩展

通过 Gmail 收到的 TEST / 模拟 P0 邮件走常规收件通路：规则与模型识别、事实提取、持久队列、每渠道派发及失败重试；测试标记不会取消这个流程。内部分类仍为 P0，并继续按 Gmail 消息 ID 和渠道去重，不因重复扫描重新调用已完成的模型任务或重新发送消息。

平台“测试”只发送固定的 `source: test`、`priority: null`、`test_only: true` 消息。不读取邮箱、不调用模型、不创建告警任务，也不改变真实通知队列或客户确认状态。关闭自动推送后仍可显式测试已保存地址；未保存的编辑不参与测试。测试失败只展示本次测试结果，不把真实 P0 监控状态改为失败。

“邮件识别测试”页面中的粘贴测试仍只生成预览，不写入告警或推送队列。它与 Gmail 收取的模拟 P0 来信、固定的渠道连通性测试是三个不同入口。

客户给出正式接口后，可以在 `WebhookNotificationAdapter.map_payload` 映射客户字段、在 `response_receipt` 验证客户已确认的业务响应规则；其他协议可实现 `NotificationAdapter.send(payload, idempotency_key=...)`。客户实例清单和资源映射尚未提供时，不能把邮件工作负载范围转换成客户具体数量。

相关回归在 `tests/test_power_notice.py`、`tests/test_notifications.py`、`tests/test_channel_config.py`、`tests/test_single_notice_delivery.py`。测试使用合成邮件、模拟响应和隔离临时目录，覆盖 Markdown、证据校验、缺失信息、私有配置、多渠道隔离、冻结 / 重启、迁移、失败重试与 API 校验，不向真实客户地址发送。
