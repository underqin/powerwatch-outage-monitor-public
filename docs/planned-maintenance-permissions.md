# 计划性维护通知权限申请表

填写日志来源项目、Topic 和 Subscription 所属项目、Reservation 所属项目，以及负责配置和运行的身份。将运行权限授予专用消费者，将资源创建和 IAM 绑定交由对应的配置管理员。

## 方案一：客户配置链路，接入方消费和查询

客户管理员在客户项目配置 Logging、Log Sink、Pub/Sub Topic 和 Subscription，并为 Sink 写入身份配置目标权限。

| 授权对象 | 角色或权限 | 授权范围 |
|---|---|---|
| 联调人员（如需查看日志） | `roles/logging.viewer` | 日志所在项目 |
| 消费身份 | `roles/pubsub.subscriber` | 指定 Subscription |
| 查询身份 | `compute.reservationBlocks.list`、`compute.reservationSubBlocks.list` | Reservation 所属项目 |

交接时提供 Subscription 完整路径、运行身份及其授权边界。消费和查询可使用同一运行身份。

## 方案二：接入方在客户项目配置并运行

| 配置任务 | 所需角色或权限 | 授权范围 |
|---|---|---|
| 查看日志和 Sink | `roles/logging.viewer`，按实际操作补充 `logging.sinks.get`、`logging.sinks.list` | 日志来源项目 |
| 创建和修改 Sink | `logging.sinks.create`、`logging.sinks.update` | 日志来源项目 |
| 创建和查看 Topic | `pubsub.topics.create`、`pubsub.topics.list`、`pubsub.topics.get` | 资源所属项目或指定 Topic |
| 创建和查看订阅 | `pubsub.subscriptions.create`、`pubsub.subscriptions.list`、`pubsub.subscriptions.get` | 资源所属项目或指定 Subscription |
| 把订阅关联到 Topic | `pubsub.topics.attachSubscription` | 指定 Topic |
| 给 Sink 写入身份绑定发布权限 | `pubsub.topics.getIamPolicy`、`pubsub.topics.setIamPolicy` | 指定 Topic |
| 给运行身份绑定消费权限 | `pubsub.subscriptions.getIamPolicy`、`pubsub.subscriptions.setIamPolicy` | 指定 Subscription |

需要调整已创建的 Pub/Sub 资源时，再补充对应的 `update` 权限。项目级角色和绑定可由项目管理员预先准备。运行身份所需权限见下方通用清单。

## 方案三：客户日志跨项目路由到接入方 Pub/Sub

客户项目授权配置人员查看日志并创建或更新 Sink。接入方管理员在目标项目创建 Topic 和 Subscription，将 Sink 指向 `pubsub.googleapis.com/projects/DESTINATION_PROJECT/topics/TOPIC_ID`。两个项目的管理员分别完成本项目的绑定。

| 授权对象 | 角色或权限 | 授权范围 |
|---|---|---|
| Sink 写入身份 | `roles/pubsub.publisher` | 目标项目的指定 Topic |
| 同一 Sink 写入身份 | `logging.logEntries.route` | 目标项目，按 Cloud Logging 目标授权要求配置 |
| 消费身份 | `roles/pubsub.subscriber` | 目标项目的指定 Subscription |
| 查询身份 | `compute.reservationBlocks.list`、`compute.reservationSubBlocks.list` | Reservation 所属项目 |

跨项目联调需要检查两侧组织策略和实际路由结果。

## 通用运行权限

| 操作 | 角色或权限 | 范围 |
|---|---|---|
| 写入练习日志 | `roles/logging.logWriter` | 练习日志所属项目 |
| Sink 写入 Pub/Sub | `roles/pubsub.publisher`，并按目标授权要求核对 `logging.logEntries.route` | 指定 Topic 与目标项目 |
| 拉取消息和 ACK | `roles/pubsub.subscriber` | 指定 Subscription |
| 分页查询 Block 和 Subblock | `compute.reservationBlocks.list`、`compute.reservationSubBlocks.list` | Reservation 所属项目 |
| 使用指定的服务消费或配额项目（如适用） | `serviceusage.services.use` | 实际配额项目 |

启用 Logging、Pub/Sub、Compute 和可选的 UMM API 可由各项目管理员完成。脚本联调使用明确指定的已授权 gcloud 身份和短期令牌。

[Cloud Logging 目标授权](https://docs.cloud.google.com/logging/docs/export/configure_export_v2#dest-auth) · [Pub/Sub IAM](https://docs.cloud.google.com/pubsub/docs/access-control) · [Block 查询](https://docs.cloud.google.com/compute/docs/reference/rest/v1/reservationBlocks/list) · [Subblock 查询](https://docs.cloud.google.com/compute/docs/reference/rest/v1/reservationSubBlocks/list)
