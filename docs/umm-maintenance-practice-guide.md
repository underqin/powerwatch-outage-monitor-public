# Cloud TPU / UMM 维护事件接入练习指南

在已登录的 Cloud Shell 中，用独立测试项目验证 Cloud Logging → Log Sink → Pub/Sub。以下步骤只写入模拟日志。

## 1. 创建 Topic、订阅和 Sink

把 `YOUR_TEST_PROJECT` 换成你的测试项目 ID，在同一个终端执行。

```bash
PROJECT='YOUR_TEST_PROJECT'
LAB="umm-lab-$(date -u +%Y%m%d%H%M%S)"
TOPIC="$LAB"
SUB="$LAB-inspect"
SINK="$LAB-sink"
LOG="$LAB"
FILTER="log_id(\"$LOG\") AND jsonPayload.resource.type=\"compute.googleapis.com/Reservation\""

gcloud services enable logging.googleapis.com pubsub.googleapis.com --project="$PROJECT"
gcloud pubsub topics create "$TOPIC" --project="$PROJECT"
gcloud pubsub subscriptions create "$SUB" --topic="$TOPIC" --project="$PROJECT"
gcloud logging sinks create "$SINK" \
  "pubsub.googleapis.com/projects/$PROJECT/topics/$TOPIC" \
  --log-filter="$FILTER" --project="$PROJECT"
```

## 2. 授权 Sink 写入 Pub/Sub

```bash
WRITER=$(gcloud logging sinks describe "$SINK" --project="$PROJECT" \
  --format='value(writerIdentity)')
gcloud pubsub topics add-iam-policy-binding "$TOPIC" --project="$PROJECT" \
  --member="$WRITER" --role=roles/pubsub.publisher
```

请目标项目管理员确认写入身份具备 `logging.logEntries.route` 权限，再写入日志。[Sink 目标授权](https://docs.cloud.google.com/logging/docs/export/configure_export_v2#dest-auth)

## 3. 写入模拟事件并验证

```bash
PAYLOAD=$(cat <<JSON
{
  "state": "SCHEDULED",
  "resource": {
    "type": "compute.googleapis.com/Reservation",
    "resourceName": "//compute.googleapis.com/projects/$PROJECT/zones/us-central1-a/reservations/demo-reservation"
  },
  "maintenanceScheduledStartTime": "2030-01-01T08:00:00Z",
  "maintenanceScheduledEndTime": "2030-01-01T10:00:00Z"
}
JSON
)

gcloud logging write "$LOG" "$PAYLOAD" --payload-type=json --project="$PROJECT"
gcloud logging read "$FILTER" --limit=5 --format=json --project="$PROJECT"
gcloud pubsub subscriptions pull "$SUB" --limit=5 --auto-ack --project="$PROJECT"
```

在日志和 Pub/Sub 消息中核对 `SCHEDULED`、`demo-reservation` 和起止时间。刚完成配置时若未收到消息，待权限生效后再写入一条并重新拉取。

接入真实事件时，在已确认有 UMM 日志的项目使用 `log_id("maintenance.googleapis.com/maintenance_events")`，保留 Reservation 类型条件。

## 4. 清理练习资源

```bash
gcloud logging sinks delete "$SINK" --project="$PROJECT"
gcloud pubsub subscriptions delete "$SUB" --project="$PROJECT"
gcloud pubsub topics delete "$TOPIC" --project="$PROJECT"
```
