# Google 断电邮件与日志接入核对

PowerWatch 通过 Gmail 接收电力通知。以下 Cloud Logging 查询可用于在自己的 Google Cloud 项目中核对事件。

## 是否有统一的断电邮件模板

在本次查阅的 Google 官方公开资料中，没有找到可以作为通用协议的“计划性限电邮件”或“自然灾害断电 / TAM 转发邮件”固定主题、正文模板。不能把我们自拟的测试邮件当作官方样本。

官方能确认的是：配置 Cloud Monitoring 的 Service Health 邮件通知后，发件地址由 Google 管理，通知内容可通过 `labelExtractors` 和 `documentation.content` 自定义。这是 Monitoring 告警邮件的信息，不能用它限定所有 Google / TAM 来信。[通知格式和自定义说明](https://docs.cloud.google.com/service-health/docs/configure-alerts-cloud-logging)

因此当前识别依据是主题 + 正文 + 转发内容里的语义证据。发件地址辅助判断，不作为唯一入口；普通 API 开通、账单、产品升级、软件公告不归入机房电力通知。

## 日志能拿到什么

| 数据源 | 能获取的信息 | 与业务断电告警的关系 |
|---|---|---|
| Unified Maintenance | 计划维护窗口、资源、标题、描述、维护状态 | 只覆盖计划维护；不属于非计划性断电告警 |
| Compute / TPU system event | 即将或正在进行的宿主机维护，`SCHEDULED` / `UNSCHEDULED` | 非计划维护也能出现在日志中，但不代表根因是断电 |
| Personalized Service Health（PSH） | 产品故障、地区、调查/确认/恢复进展 | 用于补充非计划故障；是否提供某次 TPU 电力事件取决于实际覆盖和发布情况 |

[Unified Maintenance 明确不覆盖非计划事故](https://docs.cloud.google.com/unified-maintenance/docs/overview)。其[支持清单](https://docs.cloud.google.com/unified-maintenance/docs/supported-services)列出部分 Compute TPU 机型和 Cloud TPU V4/V5E/V5P/V6E，接入前需要核对客户型号及管理方式。

Compute 官方说明紧急维护可能通知更短，甚至没有提前通知。`UNSCHEDULED` 还可能对应紧急更新或硬件故障，不能直接映射“自然灾害断电 P0”。用户给出的 5 天 / 20 分钟按业务要求使用，公开文档未证实它们是所有资源通用的通知保证。[宿主机维护与紧急事件说明](https://docs.cloud.google.com/compute/docs/instances/monitor-plan-host-maintenance-event)

PSH 当前[产品清单](https://docs.cloud.google.com/service-health/docs/supported-products-locations)有 Compute Engine 和 GKE，本次未找到独立 TPU 产品条目。因此建议将 PSH 作为补充；Gmail / TAM 仍是当前主要来源。

## 可直接放进 Logs Explorer 的查询

在客户实际资源所在项目运行，不能用 OAuth 测试项目有无日志判断客户事件覆盖。

### 1. 计划宿主机维护

文件：`docs/logging-filters/host-scheduled.filter`

```text
log_id("cloudaudit.googleapis.com/system_event")
protoPayload.serviceName="compute.googleapis.com"
protoPayload.methodName="compute.instances.upcomingMaintenance"
protoPayload.metadata.type="SCHEDULED"
```

需要只看待开始通知时再加 `protoPayload.metadata.maintenanceStatus="PENDING"`。基础查询保留 `ONGOING` 等更新。

### 2. 非计划宿主机维护

文件：`docs/logging-filters/host-unscheduled.filter`，将上面的 `SCHEDULED` 换成 `UNSCHEDULED`。不限定 `PENDING`，避免漏掉已经开始的事件。

读取 `protoPayload.resourceName`、`metadata.windowStartTime`、`windowEndTime`、`maintenanceStatus`、`canReschedule`；有 `maintenanceReason` 时也保留。结合真实 TPU VM 映射，再分析是否影响电力 / 训练。

官方 [Cloud TPU 日志完整示例](https://docs.cloud.google.com/tpu/docs/view-maintenance-notifications)使用复数 `compute.instances.upcomingMaintenance`；页面一处叙述使用单数，但查询和完整样例均为复数，本项目按完整样例处理。此 Cloud TPU API 页面也说明 TPU7x 及以后版本应使用 Compute / GKE 路径。

补充查宿主机迁移 / 维护终止：`docs/logging-filters/host-lifecycle.filter`。这用于追踪维护进展，不能自动认定物理断电。[系统事件说明](https://docs.cloud.google.com/compute/docs/instances/monitor-plan-host-maintenance-event)

### 3. Unified Maintenance 计划维护

文件：`docs/logging-filters/unified-maintenance.filter`

```text
log_id("maintenance.googleapis.com/maintenance_events")
jsonPayload."@type"="type.googleapis.com/google.cloud.maintenance.logging.v1beta.ResourceMaintenanceLog"
jsonPayload.resource.type="compute.googleapis.com/Instance"
```

读取 `jsonPayload.name`、`resource.resourceName`、`resource.location`、`maintenance.title`、`maintenance.description`、`state`、`maintenanceScheduledStartTime`、`maintenanceScheduledEndTime`。状态包含计划、开始、取消、完成；要同步后续变更时保留所有状态。[官方日志 schema](https://docs.cloud.google.com/unified-maintenance/docs/log-schema)

该查询包含一般 Compute VM，必须按客户 TPU VM 资源名单限定。GKE 接入需要改成对应的 Cluster / NodePool 类型，不能沿用 Instance 限制。

### 4. 产品故障 / 地区故障补充

文件：`docs/logging-filters/service-health.filter`

```text
log_id("servicehealth.googleapis.com/activity")
jsonPayload."@type"="type.googleapis.com/google.cloud.servicehealth.logging.v1.EventLog"
jsonPayload.category="INCIDENT"
```

读取 `resource.labels.event_id`、标题、描述、影响产品/地区、`state`、`detailedState`、`relevance` 和时间字段；保留调查中事件及更新，不仅收“已确认且明确影响本项目”的事件。`impactedProductIds` / `impactedLocations` 是序列化字符串，官方示例使用正则匹配。[Service Health 字段参考](https://docs.cloud.google.com/service-health/docs/reference/event-logs/rpc/google.cloud.servicehealth.logging.v1)、[告警查询示例](https://docs.cloud.google.com/service-health/docs/example-alerting-policies)

可选地区限制：`jsonPayload.impactedLocations =~ "us-central1"`，地区必须来自客户资源名单。初报可能只有产品和影响描述，不能强制要求正文出现 power；可以先进入内部待核实，后续更新再确认根因。该处理方式是本项目的设计建议。

## 命令行导出日志

在本项目根目录执行下面的只读命令，替换 `PROJECT_ID` 并使用已有日志读取权限的账号。更换 `.filter` 文件即可读取其他来源：

```sh
gcloud logging read "$(cat docs/logging-filters/host-unscheduled.filter)" \
  --project=PROJECT_ID \
  --freshness=7d --order=desc --limit=1000 --format=json \
  > output/host-unscheduled.json
```

`--freshness` 仅在倒序且查询不包含 timestamp 时生效，所以这里使用 `--order=desc`。1000 条是人工抽样上限，不用于承诺全量生产采集。[gcloud logging read 参数](https://docs.cloud.google.com/sdk/gcloud/reference/logging/read)

没有结果时先检查项目、时间范围、权限、是否存在维护事件，以及机型/服务覆盖；不能直接解释为“没有断电风险”。

## 后续与 Gmail 合并的方式

日志事件转成统一事件对象，保留来源、原始事件 ID、客户资源和变更时间；按事件 ID + 更新版本去重。邮件去重仍使用 Gmail message ID；同一线程中的新邮件有独立 ID，需要继续识别。跨来源关联依赖资源和事件窗口，不能只按主题去重。

平台只支持邮件中的非计划性断电 P0。断电相关邮件统一为 P0，无电力风险的普通产品故障按非相关处理；当前运行链路为监控 Gmail、识别 P0、提取原文事实、通过已启用客户渠道转发。日志查询仅作为人工调查参考，不是额外的告警等级或运行通路。
