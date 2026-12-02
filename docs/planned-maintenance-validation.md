# 模拟维护事件验证记录

## 云端链路

在独立 Google Cloud 测试环境，先配置 Log Sink 和 Pub/Sub 测试订阅，再向 Cloud Logging 写入四条合成维护事件。

| 验收项 | 结果 |
|---|---|
| 日志写入、Sink 路由、Pub/Sub 拉取 | 4 条模拟事件全部送达消费者 |
| 状态解析 | `SCHEDULED`、`STARTED`、`SUCCEEDED`、`CANCELLED` 各解析一条 |
| 持久化和消息确认 | 4 条消息写入本地 inbox，4 次 ACK 成功 |
| 去重和重启 | 重放并重新打开数据库后，仍保持 4 条记录 |
| Compute 错误处理 | 查询不存在的 Reservation 返回 404，记录进入本地重试 |
| Subblock 定位 | 使用模拟 Compute 响应定位 1 个 `PENDING` Subblock 并提取维护时间窗 |

## 客户项目验收

这轮云端实测覆盖模拟日志链路。Subblock 定位的成功结果来自模拟响应。真实 TPU 资源查询、维护事件与实际受影响 Subblock 的关联，以及内部告警接入由客户在自有 Google Cloud 项目完成验收。

可按[接入练习指南](umm-maintenance-practice-guide.md)复现日志路由，或运行[验证脚本](../scripts/maintenance_worker.py)的离线演示查看合成 Subblock 查询结果。

```bash
python3 scripts/maintenance_worker.py --demo --data-dir data/maintenance-demo
python3 -m unittest discover -s tests -p test_maintenance.py -v
```
