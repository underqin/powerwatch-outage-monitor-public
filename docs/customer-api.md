# 阿里运维平台轮询告警 API


## 与通知一致的六项字段（2026-10-13 更新）

客户展示和自动通知优先使用以下字段，列表每项与详情接口均返回：

| 字段 | 类型 | 通知对应内容 | 示例 |
|---|---|---|---|
| `maintenance_start_time` | string | 维护开始时间 | `2026年10月16日 10:00 AM` |
| `expected_end_time` | string | 预计结束时间 | `2026年10月16日 02:00 PM` |
| `maintenance_duration` | string | 维护总时长 | `预计4小时` |
| `affected_area` | string | 影响区域 | `us-west8-a` |
| `affected_resources` | array[string] | 受影响资源，每项独立 | `["Cloud TPU Pod /Slices", "相关联的TPU主机", "相关联的VM主机"]` |
| `impact_scope` | string | 影响范围 | `30 x TPU subblock` |

这六项与同一条告警的 `message_markdown` 一致，历史详情也返回新增字段，不需要重新发送邮件。缺失文本为“尚未提供”，资源未提供时可能为 `["尚未提供"]`，旧模板无资源字段则为 `[]`。

原 `start_time`、`end_time` 继续保留UTC时间语义，未注明时区仍为 `null`；不要用它们判断通知是否提供原文时间，展示应使用上述新字段。新字段中的无时区时间不代表北京时间或UTC，不应直接作为绝对时间调度任务。ID、游标及原消息正文保持不变，不会因此重新发布或推送历史告警。


PowerWatch 持续监控 Gmail、识别 P0 非计划性断电，并提供只读 API 供客户平台轮询。客户平台负责处理告警和发起自己的自动化通知；既有钉钉渠道可以同时运行。查询 API 不会调用模型，也不会向钉钉或其他客户渠道发送消息。

本地开发地址为 `http://127.0.0.1:8766`。管理控制台仍在 `http://127.0.0.1:8765`，客户 API 与管理接口分开监听。`127.0.0.1` 只能从运行服务的机器访问，目前没有公网地址；GCP 部署、客户网络连通性和 HTTPS 配置将在部署阶段完成。

接口定义见 [OpenAPI 3.1 文件](customer-api.openapi.json)。本 API 是 PowerWatch 提供的轮询协议，不是阿里已有接口。

## 鉴权与启用

每次请求必须带专用令牌：

```http
Authorization: Bearer <customer-api-token>
```

不要把令牌放进 URL、查询参数、日志或源码。此令牌与 Google OAuth、模型 API Key、钉钉机器人密钥完全独立，只能访问本文列出的只读接口。客户不需要 Gmail 或 GCP 权限。

在项目目录初始化本地配置：

```bash
python3 customer_api.py init --enable
```

令牌保存在私有 `data/customer_api.json` 中，权限为 `600`，命令不会把完整令牌打印到终端。请通过受控方式把令牌交给客户平台。`init` 默认不启用，`--enable` 启用；已有配置时初始化会拒绝覆盖。应用启动时读取配置并启动客户 API，初始化后需要重启正在运行的主应用。

独立运行只读服务时，可以指定数据库目录和监听地址：

```bash
python3 customer_api.py serve --data-dir data --bind 127.0.0.1 --port 8766
```

使用默认主应用自动启动的客户 API 时，不要再启动占用相同端口的独立服务。独立只读服务读取同一份持久化数据，本身不运行 Gmail 同步或模型识别。

轮换令牌：

```bash
python3 customer_api.py rotate-token
```

更新客户平台使用的令牌；运行中的接口会在下一次请求使用新令牌，不需要为轮换令牌而重启。令牌轮换只更换专用令牌，不改变已有告警 ID、轮询游标及其他配置。配置还有 Host 允许列表；使用域名或反向代理时，必须将实际请求 Host 的主机名加入允许列表，不能通过放开管理控制台来实现客户访问。初始化时可使用 `--allowed-host` 多次指定允许的主机名，不包含协议、端口或路径，也不支持通配符；`--bind`、`--port`、`--data-dir` 可设置监听地址、端口和私有数据目录。

## 接口

### `GET /v1/status`

返回监控状态、最近成功检查时间和当前告警流的最新游标。状态接口不消费任何告警。

| 字段 | 含义 |
| --- | --- |
| `schema_version` | 固定为 `powerwatch.alert-feed.v1` |
| `latest_cursor` | 当前告警流末尾的游标，可用于从此时开始接收新告警 |
| `status` | 当前监控状态：`healthy`、`syncing`、`error`、`stale`、`disconnected`、`connecting` 或 `unknown` |
| `last_success` | 最近一次成功检查时间；尚无成功记录时为 `null` |

首次上线通常先读取 `latest_cursor` 并保存，再从该游标轮询，这样不会把现有历史告警作为新通知重放。如果需要历史告警，则省略下一个接口的 `cursor` 参数。

由主应用运行时，`status` 使用实际 Gmail 监控健康状态；独立运行只读服务时，`status` 为 `unknown`，`last_success` 从持久化检查记录读取。

### `GET /v1/alerts?cursor=<cursor>&limit=50`

按游标顺序返回新告警。省略 `cursor` 从当前数据库中现有告警流的起点开始；`limit` 默认 `50`，取值 `1` 至 `100`。

响应示例：

```json
{
  "schema_version": "powerwatch.alert-feed.v1",
  "items": [],
  "next_cursor": "<opaque-cursor>",
  "has_more": false
}
```

`items` 中每项使用下面的完整告警结构。`next_cursor` 是下一次请求的游标，不能解析或修改。`has_more: true` 时立即继续拉取；即使这一页 `items` 为空，也应推进到 `next_cursor` 并继续，因为被排除或不再属于监控范围的记录可能形成序号空隙。

只有客户已成功持久化或处理本页全部告警后，才保存 `next_cursor`。请求失败或业务处理失败时，重试原来的游标；可能再次得到同一条告警，客户必须按 `id` 去重。服务不记录“客户已读”，也不提供取到即删除或确认回执接口。

### `GET /v1/alerts/{id}`

按公开告警 ID 读取单条详情，响应为完整告警对象。ID 格式为 `pwa_` 加 32 位十六进制字符，与 Gmail 原始消息 ID 分开；同一封邮件对应稳定的公开 ID。未知、被排除或不再可用的告警返回 `404`。

### `GET /v1/openapi.json`

返回本服务的 OpenAPI 3.1 JSON 定义，供客户生成接口客户端或核对契约。该接口也需要同一 Bearer 令牌和 Host 校验，不接受查询参数。它只包含协议、字段及示例，不包含实际告警或私有配置。

## 告警字段

API 只提供 P0 非计划性断电预警。没有断电相关内容的普通邮件按非相关处理；断电相关输入统一为 P0。API 不依赖钉钉渠道是否启用或发送成功：客户可以单独使用轮询接口。

| 字段 | 类型 | 含义 |
| --- | --- | --- |
| `schema_version` | string | `powerwatch.alert.v1` |
| `id` | string | 客户去重使用的稳定告警 ID |
| `priority` | string | 固定 `P0` |
| `event_type` | string | 固定 `tpu_unplanned_power_warning` |
| `title` | string | 新通知为 `TPU机房非计划性断电预警`；已发布历史快照保留原标题 |
| `received_at` | string / null | Gmail 收到邮件的时间，不能当作停电开始时间 |
| `detected_at` | string / null | 本系统发现告警的时间 |
| `start_time` | string / null | 有明确原文依据的停电开始时间 |
| `end_time` | string / null | 有明确原文依据的结束 / 预计恢复时间 |
| `duration_minutes` | integer / null | 原文提供的持续时长，单位分钟 |
| `start_window_minutes` | object / null | 相对原通知的开始窗口，例如 `{ "min": 5, "max": 30 }`；不是持续时长 |
| `start_time_estimated` | boolean | 开始时间是否为估计 |
| `end_time_estimated` | boolean | 结束 / 恢复时间是否为估计 |
| `duration_estimated` | boolean | 持续时长是否为估计 |
| `regions` | array[string] | region 列表 |
| `zones` | array[string] | zone 列表；未识别到地理信息时使用客户区域 `us-west8-a` |
| `cells` | array[string] | 原文提供的 cell 标识；不是 cell 数量 |
| `affected_cells` | integer / null | 原文明示的受影响 cell 总数；不会把分区数量当总计 |
| `affected_cells_estimated` | boolean | cell 总数是否为估计 |
| `affected_locations` | array[object] | 各 zone 的 cell 数量：`zone`、`affected_cells`、`affected_cells_estimated` |
| `message_markdown` | string | 可直接展示的中文 Markdown 通知 |

API 时间统一使用带时区的 ISO 8601，并归一到 UTC。邮件未提供时区时，不猜测绝对时间；缺失时间和时长保留 `null`，未知 cell 标识为 `[]`。API 仍返回这条告警，缺少字段不会挡住通知。原文明示其他 region / zone 时保留原值；已有 region 时不会再填入可能与其冲突的 `us-west8-a`。

地区固定值按当前客户配置使用，不额外输出默认来源标记。`us-west8-a` 属于 `zones` 字段；不会将 zone 字符串填进 `regions`。客户通知与 API 不包含机柜 / 实例数量行，也不会把 cell 数量换算成机柜或实例。

消息示例：

```markdown
### TPU机房非计划性断电预警

**维护开始时间：** 尚未提供

**预计结束时间：** 尚未提供，等待后续更新

**维护总时长：** 尚未提供

**影响区域：** us-west8-a

**受影响资源：**

- 尚未提供
```

结构化响应不包含 Gmail 原始 ID、发件人、主题、邮件正文、内部识别依据、人工审核状态、钉钉回执、OAuth 凭据或模型密钥。

## 轮询处理建议

1. 初始化时明确选择历史补拉或从 `GET /v1/status` 的 `latest_cursor` 开始。
2. 每次请求使用已持久化的游标，建议每 `10` 至 `30` 秒轮询一次。
3. 对每条 `items`，以 `id` 作为客户平台唯一键，持久化后执行通知；重复 ID 不重复告警。
4. 本页业务处理成功后保存 `next_cursor`。`has_more` 为 `true` 时立即继续下一页。
5. 网络错误或 `5xx` 采用退避重试；不要清空原游标。`401` 检查令牌，`403` 检查 Host。
6. `409 invalid_cursor` 表示游标所属数据集不再可用，例如数据库被重新创建。需要明确决定从新的最新游标开始还是重新补拉历史，不能静默放弃积压。

API 告警采用持久化的首次就绪快照。规则识别后最多给模型 `30` 秒提取窗口；模型完成时可提前就绪，超过窗口仍以已有事实提供告警。模型首次请求失败时立即使用原文已知事实发布。无时区原文时刻保留在 message_markdown 中，start_time/end_time 机器字段保持 null。已经发布的同一条告警不会因为模型后来补齐而新增“补充通知”，因此不要等待所有时间和 cell 字段齐全才处理。单条详情与列表中的首次快照保持一致。

整个通路包括 Gmail 增量检查、正文获取、识别、最多 `30` 秒提取窗口及客户轮询间隔。轮询 API 的响应速度不能代表邮箱到客户通知的总延迟，也不承诺固定端到端 SLA。

## 本地调用示例

已提供可直接运行的只读轮询脚本。在项目目录执行，每 5 秒重新查看全部告警历史：

```bash
python3 scripts/poll_customer_alerts.py --mode history --interval 5
```

脚本自动读取本机 `data/customer_api.json` 中的专用令牌，不需要手工复制密钥。`Ctrl+C` 停止；加 `--cycles 2` 只查两轮，加 `--json` 显示全部 JSON 字段。历史模式每轮重取历史，看到相同告警属于正常结果，不表示新事件或重新发送通知。

模拟客户平台先补历史、之后只取新增：

```bash
python3 scripts/poll_customer_alerts.py --mode incremental --interval 5
```

这个本地示例在内存中保留游标，重启脚本会重新补拉历史；客户正式接入时应持久保存游标并按告警 ID 去重。5 秒只控制 API 查询间隔，Gmail 当前仍每 30 秒检查变化，邮件还需读取与识别；更频繁查 API 不会加快 Gmail 检查，也不会重新调用模型或发送客户群消息。脚本中的时间字段为 UTC（`Z`）。

以下使用 Bash 环境变量，令牌仅用于请求头；不要在启用命令跟踪（`set -x`）的终端运行。

```bash
export CUSTOMER_API_BASE='http://127.0.0.1:8766'
export CUSTOMER_API_TOKEN='替换为专用 API 令牌'

curl --silent --show-error \
  -H "Authorization: Bearer $CUSTOMER_API_TOKEN" \
  "$CUSTOMER_API_BASE/v1/status"

curl --silent --show-error --get \
  -H "Authorization: Bearer $CUSTOMER_API_TOKEN" \
  --data-urlencode 'limit=50' \
  "$CUSTOMER_API_BASE/v1/alerts"

export CUSTOMER_API_CURSOR='替换为上次成功保存的 next_cursor'
curl --silent --show-error --get \
  -H "Authorization: Bearer $CUSTOMER_API_TOKEN" \
  --data-urlencode "cursor=$CUSTOMER_API_CURSOR" \
  --data-urlencode 'limit=50' \
  "$CUSTOMER_API_BASE/v1/alerts"

curl --silent --show-error \
  -H "Authorization: Bearer $CUSTOMER_API_TOKEN" \
  "$CUSTOMER_API_BASE/v1/alerts/pwa_ee91491b01fc0470c8507650806acc81"

curl --silent --show-error \
  -H "Authorization: Bearer $CUSTOMER_API_TOKEN" \
  "$CUSTOMER_API_BASE/v1/openapi.json"
```

## HTTP 错误与部署边界

| HTTP 状态 | 含义 | 客户处理 |
| --- | --- | --- |
| `400` | 参数 / 游标格式不正确 | 修正请求；不要跳过原积压 |
| `401` | 缺少或错误的 Bearer 令牌 | 更新认证配置 |
| `403` | Host 不在允许列表 | 检查域名、代理 Host 和服务配置 |
| `404` | 路径或告警不存在 | 核对路径或 ID |
| `405` | 非 GET 方法 | 使用只读 GET 接口 |
| `409` | `invalid_cursor`：游标与当前数据集不匹配 | 明确重新初始化策略 |
| `500` | 内部处理错误 | 保留原游标并退避重试 |
| `503` | API 禁用或暂时不可用 | 检查服务配置并退避重试 |

错误响应统一为 `{ "error": { "code": "机器可读错误", "message": "固定说明" } }`。例如缺少或错误的令牌返回 `401 unauthorized`，Host 不匹配返回 `403 invalid_host`，告警不存在返回 `404 alert_not_found`；`503 disabled` 表示 API 禁用，`503 stream_initializing` 表示持久告警流正在初始化，`503 configuration_error` 表示私有配置不可用。HTTP 状态、`error.code` 和网络失败应分别处理，不要把失败响应当成空告警页。

生产部署需配置可达的固定地址、HTTPS、受限访问、独立 API 令牌及持久磁盘。不要把 `8765` 管理控制台直接公开给客户；反向代理只能转发专用客户 API。令牌及数据目录不得打入镜像或提交到 Git。数据库备份、恢复和更换会影响客户游标，部署迁移时应保留同一数据集或安排客户重新初始化。
