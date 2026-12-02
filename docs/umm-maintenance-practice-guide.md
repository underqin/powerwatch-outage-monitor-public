# Cloud TPU / UMM 维护事件接入练习指南

使用独立的 Google Cloud 测试项目和 Cloud Shell（Bash、Python 3、gcloud、curl）。本指南使用合成资源名称和维护事件。

## 1. 练习目标与边界

先完成以下基础链路，无需购买 TPU，也无需等待实际电力维护：

```text
生成模拟维护日志
    → Cloud Logging
    → 按资源、标题、状态筛选
    → Log Sink
    → Pub/Sub 测试订阅
    → 拉取并检查事件内容
```

之后再开展两类进阶工作：

- 实现通知处理程序，测试去重、乱序、重试以及测试接收端。
- 接入 Google 实际生成的 UMM 事件，结合 Sub-block 审计日志/API 验证具体 Cube。

基础练习验证日志路由。真实 UMM 接入依赖 Google 生成的维护事件，需在目标项目另行验收。

| 阶段 | 需要什么 | 能验证什么 |
|---|---|---|
| 基础练习，第 2～7 节 | 测试项目和相关权限 | 日志结构、过滤、路由、消息读取 |
| API 熟悉，第 8 节 | Maintenance API 和读取权限 | 鉴权、查询、分页；有真实事件后才能核对内容 |
| Cube 定位，第 9 节 | 适用的 Reservation、Block、Sub-block 和真实事件 | Reservation 与具体受影响 Cube 的关联 |
| 消费程序和通知进阶，第 10 节 | 验证脚本、独立处理订阅及测试接收端 | 消费、资源查询及后续通知联调 |

## 2. 准备测试环境

### 2.1 权限和费用

使用已有测试项目。以下权限按职责配置，不要求统一授予 Owner：

| 工作 | 所需权限或常见角色 |
|---|---|
| 启用 API | `serviceusage.services.enable`，常见为 Service Usage Admin |
| 写入模拟日志 | Logs Writer：`roles/logging.logWriter` |
| 查询日志 | Logs Viewer：`roles/logging.viewer` |
| 创建日志 Sink | Logs Configuration Writer：`roles/logging.configWriter` |
| 创建 Topic、Subscription、设置 Topic IAM | 需要相应 Pub/Sub 创建和 IAM 权限；测试管理员可使用 Pub/Sub Admin |
| 消费消息 | 对测试订阅拥有 `pubsub.subscriptions.consume` 等必要权限 |
| 查询 UMM | `maintenance.resourceMaintenances.list` / `get` |
| 查询 Block / Subblock | `compute.reservationBlocks.list` 和 `compute.reservationSubBlocks.list`，授予在 Reservation 所属项目中运行查询的身份 |

三种接入拓扑的配置与运行权限见[计划性维护通知权限申请表](planned-maintenance-permissions.md)。

日志写入和存储、Pub/Sub 等服务可能产生费用。本练习只写少量事件，结束后按第 12 节清理专用资源。

### 2.2 在 Cloud Shell 中设置变量

替换 `你的测试项目ID`，在同一个 Bash 会话中按顺序执行。每次练习使用一个新编号，避免与之前的消息混在一起。

```bash
export LAB_PROJECT_ID='你的测试项目ID'
export LAB_RUN_ID="$(date -u +%Y%m%d%H%M%S)"
export LAB_LOG_ID='umm-maintenance-test'
export LAB_TOPIC="umm-lab-${LAB_RUN_ID}"
export LAB_SUB="umm-lab-${LAB_RUN_ID}-inspect"
export LAB_SINK="umm-lab-${LAB_RUN_ID}-sink"

gcloud auth list --filter=status:ACTIVE --format='value(account)'
gcloud projects describe "$LAB_PROJECT_ID" \
  --format='table(projectId,projectNumber,name)'

export LAB_PROJECT_NUMBER="$(gcloud projects describe "$LAB_PROJECT_ID" \
  --format='value(projectNumber)')"

mkdir -p "umm-lab-${LAB_RUN_ID}"
cd "umm-lab-${LAB_RUN_ID}"
```

确认输出项目正确，且 `LAB_PROJECT_NUMBER` 非空，再继续。下面所有云命令都显式指定测试项目。

```bash
gcloud services enable logging.googleapis.com pubsub.googleapis.com \
  maintenance.googleapis.com --project="$LAB_PROJECT_ID"
```

预期：命令成功，无权限错误。Maintenance API 用于第 8 节查询；维护活动日志的产生不依赖是否启用这个 API。[官方设置说明](https://docs.cloud.google.com/unified-maintenance/docs/set-up-unified-maintenance)

## 3. 先建立日志到 Pub/Sub 的链路

必须先创建 Topic、订阅和 Sink，再写入事件。新 Sink 不会自动重放之前已有的日志。

### 3.1 创建专用 Topic 和检查订阅

```bash
gcloud pubsub topics create "$LAB_TOPIC" --project="$LAB_PROJECT_ID"

gcloud pubsub subscriptions create "$LAB_SUB" \
  --topic="$LAB_TOPIC" --ack-deadline=30 \
  --message-retention-duration=1d --project="$LAB_PROJECT_ID"
```

### 3.2 设置筛选条件

此规则保留所有生命周期状态，只路由本次练习的目标标题及 Reservation 类型。不要在基础 Sink 中仅保留 `SCHEDULED`，否则会丢失完成、取消等消息。

```bash
cat > sink.filter <<EOF
log_id("${LAB_LOG_ID}")
labels.lab_run="${LAB_RUN_ID}"
jsonPayload.resource.type="compute.googleapis.com/Reservation"
jsonPayload.maintenance.title="Scheduled Cloud TPU Infrastructure Maintenance"
EOF

gcloud logging sinks create "$LAB_SINK" \
  "pubsub.googleapis.com/projects/${LAB_PROJECT_ID}/topics/${LAB_TOPIC}" \
  --log-filter="$(cat sink.filter)" --project="$LAB_PROJECT_ID"
```

### 3.3 授予 Sink 发布权限

```bash
export LAB_SINK_WRITER="$(gcloud logging sinks describe "$LAB_SINK" \
  --project="$LAB_PROJECT_ID" --format='value(writerIdentity)')"

test -n "$LAB_SINK_WRITER"

gcloud pubsub topics add-iam-policy-binding "$LAB_TOPIC" \
  --member="$LAB_SINK_WRITER" --role=roles/pubsub.publisher \
  --project="$LAB_PROJECT_ID"
```

如果 `test` 返回失败，停止本步骤，检查 Sink 创建结果。`writerIdentity` 通常已包含 `serviceAccount:` 前缀，直接使用，不要再拼接一次。

确认 Sink 指向本次 Topic，并由目标项目管理员依据官方说明核对 Sink 写入身份的 `logging.logEntries.route` 权限。IAM 生效可能有延迟。首批消息未路由时，先检查权限，再用新一轮练习数据重试。

Sink 支持 Pub/Sub 等目的地；任意 Webhook 不是直接的 Sink 目的地。对外通知需要后续消费者转换并发送。[日志路由说明](https://docs.cloud.google.com/logging/docs/export/configure_export_v2)

## 4. 生成模拟事件

下列脚本仅生成本地 JSON 文件，不访问云端。使用完整 `LogEntry` 结构，是为了保留顶层 `labels`，从而练习 `updated_fields` 查询。

不要把完整 LogEntry 当作 `gcloud logging write --payload-type=json` 的消息直接传入，否则会多嵌套一层 `jsonPayload`。这里统一使用第 5 节的 `entries.write` API。

```bash
cat > generate_events.py <<'PY'
import copy
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

project = os.environ['LAB_PROJECT_ID']
number = os.environ['LAB_PROJECT_NUMBER']
run = os.environ['LAB_RUN_ID']
log_id = os.environ['LAB_LOG_ID']
now = datetime.now(timezone.utc).replace(microsecond=0)
start = now + timedelta(days=2)
end = start + timedelta(hours=6)

def iso(value):
    return value.isoformat().replace('+00:00', 'Z')

def payload(reservation, event, state):
    return {
        '@type': 'type.googleapis.com/google.cloud.maintenance.logging.v1beta.ResourceMaintenanceLog',
        'name': f'projects/{number}/locations/us-central1/resourceMaintenances/lab-{run}-{event}-{reservation}',
        'resource': {
            'resourceName': f'//compute.googleapis.com/projects/{number}/zones/us-central1-a/reservations/{reservation}',
            'location': 'us-central1',
            'type': 'compute.googleapis.com/Reservation',
        },
        'maintenance': {
            'maintenanceName': f'lab-{run}-{event}',
            'title': 'Scheduled Cloud TPU Infrastructure Maintenance',
            'description': 'SIMULATION ONLY: UMM integration practice; no real resource is affected.',
        },
        'state': state,
        'maintenanceScheduledStartTime': iso(start),
        'maintenanceScheduledEndTime': iso(end),
        'userControllable': False,
    }

entries = []
def add(case, body, fields, new=False):
    entries.append({
        'logName': f'projects/{project}/logs/{log_id}',
        'resource': {'type': 'global', 'labels': {'project_id': project}},
        'insertId': f'{run}-{case}',
        'timestamp': iso(now - timedelta(seconds=60) + timedelta(seconds=len(entries))),
        'severity': 'INFO',
        'labels': {
            'lab_run': run,
            'lab_case': case,
            'simulation': 'true',
            'maintenance.googleapis.com/new_resource_maintenance': 'True' if new else 'False',
            'maintenance.googleapis.com/updated_fields': str(fields),
        },
        'jsonPayload': copy.deepcopy(body),
    })

a = payload('lab-reservation-a', 'event-a', 'SCHEDULED')
add('01-scheduled', a, ['state', 'maintenanceScheduledStartTime', 'maintenanceScheduledEndTime'], True)
a['maintenanceScheduledStartTime'] = iso(start + timedelta(hours=1))
add('02-start-time-changed', a, ['maintenanceScheduledStartTime'])
a['maintenanceScheduledEndTime'] = iso(end + timedelta(hours=2))
add('03-end-time-changed', a, ['maintenanceScheduledEndTime'])
a['state'] = 'STARTED'
a['maintenanceStartTime'] = iso(now - timedelta(seconds=30))
add('04-started', a, ['state', 'maintenanceStartTime'])
a['state'] = 'SUCCEEDED'
a['maintenanceEndTime'] = iso(now - timedelta(seconds=20))
add('05-succeeded', a, ['state', 'maintenanceEndTime'])
b = payload('lab-reservation-b', 'event-b', 'SCHEDULED')
add('06-before-cancel', b, ['state'], True)
b['state'] = 'CANCELLED'
b['maintenanceCancelTime'] = iso(now - timedelta(seconds=10))
add('07-cancelled', b, ['state', 'maintenanceCancelTime'])
c = payload('lab-reservation-c', 'event-a', 'SCHEDULED')
add('08-second-resource', c, ['state'], True)
d = payload('lab-reservation-d', 'event-d', 'SCHEDULED')
d['maintenance']['title'] = 'Unrelated software maintenance'
add('09-unrelated-title', d, ['state'], True)
e = payload('lab-reservation-e', 'event-e', 'SCHEDULED')
e['resource']['type'] = 'compute.googleapis.com/Instance'
e['resource']['resourceName'] = f'//compute.googleapis.com/projects/{number}/zones/us-central1-a/instances/lab-vm'
add('10-unrelated-resource', e, ['state'], True)

Path('events.json').write_text(json.dumps(entries, ensure_ascii=False, indent=2))
Path('write-request.json').write_text(json.dumps({'entries': entries}, ensure_ascii=False, indent=2))
print(f'Generated {len(entries)} events; expected target cases: 01 through 08.')
PY

python3 generate_events.py
```

预期：生成 `events.json` 和 `write-request.json`，共 10 条日志，其中 8 条匹配 Sink。

说明：这些事件把多天生命周期压缩到一次练习中；计划时间在未来，但开始/完成字段在当前时间附近。这是专门测试字段和状态分支的夹具，不是可用于验证真实维护时序的样本。`lab-` 开头的 ID 也不是 Google 生成的正式 ID。

## 5. 写入并查询模拟日志

### 5.1 写入

```bash
curl --fail-with-body --silent --show-error \
  -X POST 'https://logging.googleapis.com/v2/entries:write' \
  -H "Authorization: Bearer $(gcloud auth print-access-token)" \
  -H 'Content-Type: application/json' \
  --data-binary @write-request.json
```

预期：成功响应通常为 `{}`。出现错误时先修复，不要把空日志查询当作写入成功。避免开启 `set -x` 或把访问令牌保存到练习记录中。

### 5.2 导出本次日志

```bash
gcloud logging read \
  "log_id(\"${LAB_LOG_ID}\") AND labels.lab_run=\"${LAB_RUN_ID}\"" \
  --project="$LAB_PROJECT_ID" --freshness=1h --order=desc \
  --limit=100 --format=json > observed-logs.json

python3 - <<'PY'
import json
rows = json.load(open('observed-logs.json'))
cases = sorted({r.get('labels', {}).get('lab_case', '?') for r in rows})
print('Log entries:', len(rows))
print('Unique cases:', cases)
PY
```

预期：最终可以看到全部 10 个 case。写入、索引和路由存在延迟，第一次查询不完整时，稍后重复查询即可，不要马上重复写入相同批次。

`--freshness` 在这里配合倒序和无时间条件查询使用；这是人工检查样本，不是生产全量采集程序。

## 6. 在 Logs Explorer 练习筛选

在控制台选择测试项目，时间范围设为最近一小时。将下面的 `你的练习编号` 替换为 `LAB_RUN_ID` 的值。

基础条件：

```text
log_id("umm-maintenance-test")
labels.lab_run="你的练习编号"
jsonPayload.resource.type="compute.googleapis.com/Reservation"
jsonPayload.maintenance.title="Scheduled Cloud TPU Infrastructure Maintenance"
```

分别在基础条件后追加以下条件，并记录结果：

| 练习 | 追加条件 | 本批样例预期 |
|---|---|---|
| 所有目标日志 | 不追加 | 8 条 |
| 当前日志表达计划状态 | `jsonPayload.state="SCHEDULED"` | 5 条；不是 5 个独立新事件 |
| 首次创建记录 | `labels."maintenance.googleapis.com/new_resource_maintenance"="True"` | 3 条 |
| 开始 | `jsonPayload.state="STARTED"` | 1 条 |
| 完成 | `jsonPayload.state="SUCCEEDED"` | 1 条 |
| 取消 | `jsonPayload.state="CANCELLED"` | 1 条 |

检测开始或结束时间字段变化：

```text
labels."maintenance.googleapis.com/updated_fields" =~ "maintenanceScheduled(Start|End)Time"
```

预期 3 条，包含首次创建时的时间字段。只看后续改期，再追加：

```text
labels."maintenance.googleapis.com/new_resource_maintenance"="False"
```

预期 2 条，分别是开始时间改变和仅结束时间改变。生产消息若没有该标签，不能直接据此丢弃，应结合前后快照比较。

学习点：`SCHEDULED` 可以重复出现；仅按状态是否变化判断通知，会漏掉维护时间更新。字段含义参考 [UMM 日志结构](https://docs.cloud.google.com/unified-maintenance/docs/log-schema)。

## 7. 验证 Pub/Sub 确实收到目标日志

### 7.1 拉取并保存

```bash
gcloud pubsub subscriptions pull "$LAB_SUB" \
  --project="$LAB_PROJECT_ID" --limit=20 --auto-ack --format=json \
  > "pull-$(date -u +%Y%m%d%H%M%S).json"
```

这里是专用检查订阅，使用 `--auto-ack` 后，已拉取的消息会被确认。生产消费者应在处理结果可靠保存后才确认消息。

一次 pull 可能只返回部分消息，甚至暂时为空。隔一会再运行，保留每次结果；不要要求一次拉满 8 条。默认投递可能重复，按 case 或日志 ID 验证唯一事件集合。[pull 命令说明](https://docs.cloud.google.com/sdk/gcloud/reference/pubsub/subscriptions/pull)

### 7.2 解码并汇总结果

以下脚本兼容 `message.data` 为 Base64 编码或已解码 JSON 文本的输出形式：

```bash
cat > inspect_messages.py <<'PY'
import base64
import json
from pathlib import Path

unique = {}
for path in sorted(Path('.').glob('pull-*.json')):
    rows = json.loads(path.read_text())
    if isinstance(rows, dict):
        rows = rows.get('receivedMessages', [])
    for row in rows:
        data = row['message']['data']
        if isinstance(data, dict):
            entry = data
        else:
            try:
                entry = json.loads(data)
            except json.JSONDecodeError:
                entry = json.loads(base64.b64decode(data))
        unique[entry['insertId']] = entry

cases = sorted(e['labels']['lab_case'] for e in unique.values())
for entry in sorted(unique.values(), key=lambda x: x['labels']['lab_case']):
    p = entry['jsonPayload']
    print(entry['labels']['lab_case'], p['state'], p['resource']['resourceName'])
print('Unique target cases:', len(cases))
print('Unexpected cases:', [c for c in cases if c.startswith(('09-', '10-'))])
Path('received-events.json').write_text(json.dumps(list(unique.values()), ensure_ascii=False, indent=2))
PY

python3 inspect_messages.py
```

验收：最终看到 `01`～`08` 共 8 个唯一 case；`09`、`10` 不应出现。`received-events.json` 用作后续通知程序的输入样本。

| 现象 | 检查方向 |
|---|---|
| Logging 没有日志 | 写入 API 错误、项目、查询时间范围、日志读取权限 |
| Logging 有 10 条，Pub/Sub 没有 | Sink 条件、目的地、writerIdentity 发布权限、订阅创建时间、路由延迟 |
| 只有部分消息 | 多次 pull 汇总；检查是否有其他消费者使用同一订阅 |
| 无关事件进入订阅 | Sink 是否缺少标题/资源类型条件，是否有其他 Sink 写入该 Topic |
| 重复消息 | 不直接认定故障；后续消费者需要幂等处理 |

## 8. 熟悉真实 UMM 控制台和 API

这一步查 Google 实际维护记录，与前面的模拟日志相互独立。

### 8.1 控制台

进入 Cloud Hub → Maintenance，选择测试项目，查看资源、区域、状态和维护窗口。项目没有真实维护事件时，空列表是合理结果。

### 8.2 不带过滤条件查询

```bash
curl --fail-with-body --silent --show-error \
  -H "Authorization: Bearer $(gcloud auth print-access-token)" \
  "https://maintenance.googleapis.com/v1/projects/${LAB_PROJECT_ID}/locations/-/resourceMaintenances" \
  -o umm-real-page1.json

python3 -m json.tool umm-real-page1.json
```

先确认基础接口成功，再增加过滤。记录 `resourceMaintenances`、`nextPageToken`，以及响应若包含的 `unreachable`；不可把部分区域不可达视作“全部区域无事件”。如果返回 `nextPageToken`，使用相同条件加 `pageToken` 继续读取，直到没有下一页。

### 8.3 过滤正在计划或执行的 Reservation 维护

```bash
curl --fail-with-body --silent --show-error -G \
  -H "Authorization: Bearer $(gcloud auth print-access-token)" \
  --data-urlencode 'filter=resource.type="compute.googleapis.com/Reservation" AND (state="SCHEDULED" OR state="RUNNING")' \
  "https://maintenance.googleapis.com/v1/projects/${LAB_PROJECT_ID}/locations/-/resourceMaintenances" \
  -o umm-real-active.json
```

UMM v1 查询使用 `RUNNING`，对应维护日志中的 `STARTED`。如果过滤查询异常，保留无过滤响应和错误信息用于排查。[API 定义](https://docs.cloud.google.com/unified-maintenance/docs/reference/rpc/google.cloud.maintenance.api.v1)

### 8.4 查询真实维护日志

```text
log_id("maintenance.googleapis.com/maintenance_events")
jsonPayload.resource.type="compute.googleapis.com/Reservation"
jsonPayload.maintenance.title="Scheduled Cloud TPU Infrastructure Maintenance"
```

初次排查先按日志名查找，再用目标项目中的真实样本确认资源类型和标题。

对同一真实事件，比较控制台、API 和日志中的资源名、维护 ID、状态、时间。模拟日志无法完成这一项验收。

## 9. 有真实资源后：关联具体 Sub-block / Cube

前提：项目具备适用的 TPU Reservation；已获得真实资源名、Zone 和 Block；Google 已确认相应维护事件覆盖。

### 9.1 查询 Compute 系统事件

```text
log_id("cloudaudit.googleapis.com/system_event")
protoPayload.serviceName="compute.googleapis.com"
```

按实际维护时间和资源缩小查询范围，再根据目标项目观测到的 `protoPayload.methodName` 细化过滤。

### 9.2 读取 Sub-block 快照

将下面三个占位符改成真实资源值：

```bash
export LAB_RESERVATION='真实Reservation名称'
export LAB_BLOCK='真实Block名称'
export LAB_ZONE='真实Zone'

gcloud compute reservations sub-blocks list "$LAB_RESERVATION" \
  --block-name="$LAB_BLOCK" --zone="$LAB_ZONE" \
  --project="$LAB_PROJECT_ID" --format=json > subblocks-all.json

gcloud compute reservations sub-blocks list "$LAB_RESERVATION" \
  --block-name="$LAB_BLOCK" --zone="$LAB_ZONE" \
  --project="$LAB_PROJECT_ID" \
  --filter='reservationSubBlockMaintenance.upcomingGroupMaintenance.maintenanceStatus=PENDING' \
  --format=json > subblocks-pending.json
```

对 Reservation 下所有相关 Block 重复读取，不能只查一个 Block 就认定覆盖全部 Cube。先保存全量快照，再看 `PENDING` 子集，避免漏掉已经开始的维护。[CLI 参考](https://docs.cloud.google.com/sdk/gcloud/reference/compute/reservations/sub-blocks/list)

关联时保留完整项目标识、Zone、Reservation 路径、维护窗口和源事件时间。项目 ID 与项目编号需要规范化映射；不能只用资源短名称或标题关联。

`PENDING` 只是维护状态，不等于“电力维护”。发生多个重叠事件时，优先使用真实样本提供的关联 ID；无法唯一关联时标记“待核实”。审计日志描述历史变化，API 快照描述当前情况，两者不一定在同一时刻一致。

验收输出示例：

| UMM 事件 | Reservation | Block | Cube/Sub-block | 维护窗口 | 关联证据 | 结论 |
|---|---|---|---|---|---|---|
| 实际 ID | 完整路径 | 实际名称 | 实际名称 | UTC 和北京时间 | 日志条目/API 快照 | 已确认/待核实 |

## 10. 进阶：通知程序与可靠性练习

[维护事件验证脚本](../scripts/maintenance_worker.py)提供 Pub/Sub 消费、持久化和 PENDING Subblock 查询。第 2～7 节的模拟日志使用自定义日志名，通过检查订阅验证。验证脚本的真实消费模式接收 Google 生成的 UMM 维护日志。可先在仓库根目录运行离线演示，事件和 Compute 响应均使用合成数据。

```bash
python3 scripts/maintenance_worker.py --demo --data-dir data/maintenance-demo
```

客户为真实 UMM 日志设置专用处理订阅后，可以使用已授权的 gcloud 账号联调。替换订阅路径与账号后执行：

```bash
python3 scripts/maintenance_worker.py \
  --data-dir data/maintenance-live \
  --subscription projects/YOUR_PROJECT/subscriptions/YOUR_SUBSCRIPTION \
  --account YOUR_GCLOUD_ACCOUNT --once
```

脚本持久保存消息后 ACK。遇到计划事件时，它按 Block 分页查询 Subblock，仅保存 `PENDING` 快照和时间窗。查询错误会进入本地重试。处理结果保存在数据目录下的 `maintenance.sqlite3`。使用单独的订阅和数据目录进行联调，每个数据目录运行一个 worker。去掉 `--once` 后持续拉取。告警发送和最终业务状态处理需在客户接入时验证。

建议链路：Pub/Sub 独立处理订阅 → 消费程序 → 事件存储与通知任务 → 测试 Webhook/测试群。检查订阅和程序订阅应分开，避免互相抢消息。

### 10.1 处理规则

- 保留原始日志，记录来源和接收时间；通知明显标注“测试”。
- 以完整 `ResourceMaintenance.name` 跟踪单个资源事件。父维护 ID 可能对应多个资源，不能单独作为去重键。
- 使用来源、日志名和 `insertId` 等识别同一日志重复投递；内容变化还应比较时间窗口、状态和影响范围。
- 不把 Pub/Sub 到达顺序当作事件发生顺序。保留源时间/版本；有冲突时使用 API 核对最新状态。
- 通知任务持久化之后再确认消息；发送失败可重试。持久化失败时不确认消息。
- UTC 是存储基准，展示附北京时间。预计结束时间已过但未完成，应标记“超出预计窗口，待确认”，不能自行宣布恢复。
- UMM 完成只代表维护记录完成；业务训练恢复还需要业务健康检查。

### 10.2 必测场景

使用 `received-events.json` 或新增样例向处理程序的测试入口重放。重复测试应重放同一原始事件，而不是依赖 Cloud Logging 接收相同 `insertId` 后再次路由。

| 编号 | 输入/操作 | 预期 |
|---|---|---|
| A1 | case 01→02→03→04→05，分别输入 | 创建通知、改开始时间、改结束时间、开始、完成都被识别 |
| A2 | case 06→07 | 待维护变为取消，不继续提醒原窗口 |
| A3 | 同一条 case 01 连续输入两次 | 一次有效通知，保留重复处理记录 |
| A4 | 先 case 05，再旧 case 01 | 不把已完成状态退回待维护 |
| A5 | case 01 和 case 08 | 同父事件下两个资源都被保留 |
| A6 | UMM 先到，Cube 信息稍后到 | 先发已知范围，后补充具体 Cube |
| A7 | 接收端超时/500，恢复后重试 | 失败可查、可补发；接收端支持幂等键以减少重复展示 |
| A8 | 处理进程重启 | 未完成任务能恢复，不依赖进程内存保存去重状态 |
| A9 | 超过预计结束时间，未收到完成 | 提示待核实，不自动恢复 |
| A10 | 只有普通软件维护或未知字段 | 无关事件不通知；新字段不导致解析失败，未知状态可记录排查 |

首次联调用测试接收端。接入客户内部通知时，核对接收字段、鉴权方式、重试约定和通知范围。

## 11. 客户项目联调检查项

1. 确认目标项目与 TPU 资源支持接收计划维护事件。
2. 用实际 UMM 日志、API 返回和 Subblock 快照核对资源路径、维护状态与时间窗口。
3. 在独立处理订阅运行验证脚本，确认消息消费和资源查询权限。
4. 核对事件关联和告警边界，再接入客户内部通知渠道。

[UMM 支持的服务](https://docs.cloud.google.com/unified-maintenance/docs/supported-services)

## 12. 清理本次练习资源

先保存查询结果和测试记录，再执行下面的删除命令。确认变量仍指向本次专用资源；这些操作只用于结束练习，不删除项目，不禁用共享 API。

```bash
gcloud logging sinks describe "$LAB_SINK" --project="$LAB_PROJECT_ID"
gcloud pubsub subscriptions describe "$LAB_SUB" --project="$LAB_PROJECT_ID"
gcloud pubsub topics describe "$LAB_TOPIC" --project="$LAB_PROJECT_ID"
```

核对后：

```bash
gcloud logging sinks delete "$LAB_SINK" --project="$LAB_PROJECT_ID"
gcloud pubsub subscriptions delete "$LAB_SUB" --project="$LAB_PROJECT_ID"
gcloud pubsub topics delete "$LAB_TOPIC" --project="$LAB_PROJECT_ID"
```

模拟日志可以随测试项目的日志保留策略自然过期；本地练习目录保留作证据。如果另外创建了处理订阅、计算服务或测试通知配置，也需单独清理。

## 13. 练习记录与验收

建议每轮保留以下信息：

| 项目 | 填写内容 |
|---|---|
| 测试项目 / Run ID |  |
| 操作人员 / 时间 |  |
| 写入日志数 / 查询到的唯一 case 数 | 预期 10 / 10 |
| Pub/Sub 唯一目标 case 数 | 预期 8 |
| 无关 case 是否被过滤 | 09、10 不进入目标订阅 |
| 从写入到拉取的观察延迟 | 自行记录，不作为 Google SLA |
| API 查询结果 | 成功且为空 / 有真实记录 / 错误待处理 |
| Cube 关联 | 未开展 / 已验证 / 待核实 |
| 通知程序可靠性 | 未实现 / 已通过的 A1～A10 编号 |
| 清理情况 |  |

- [ ] 基础链路：10 条模拟日志可查，8 个目标 case 可从 Pub/Sub 读取。
- [ ] 能解释新记录、计划状态、改期、开始、完成和取消的区别。
- [ ] 能解释顶层 `resource.type=global` 与 `jsonPayload.resource.type` 的区别：前者是模拟日志的监控资源，后者是被维护资源的业务类型。
- [ ] 知道模拟成功与真实 Google 接入成功是两个独立验收项。
- [ ] 已记录所有失败及对应证据，没有将空结果直接视作配置成功或无风险。
- [ ] 进阶通知测试与真实 Cube 联测单独记录，不勾选未执行项目。

## 14. 参考资料

- [UMM 设置](https://docs.cloud.google.com/unified-maintenance/docs/set-up-unified-maintenance)
- [UMM 日志结构](https://docs.cloud.google.com/unified-maintenance/docs/log-schema)
- [UMM API v1 类型定义](https://docs.cloud.google.com/unified-maintenance/docs/reference/rpc/google.cloud.maintenance.api.v1)
- [Cloud Logging entries.write](https://docs.cloud.google.com/logging/docs/reference/v2/rest/v2/entries/write)
- [日志 Sink 配置及权限](https://docs.cloud.google.com/logging/docs/export/configure_export_v2)
- [Pub/Sub pull 命令](https://docs.cloud.google.com/sdk/gcloud/reference/pubsub/subscriptions/pull)
- [Reservation Sub-block 查询](https://docs.cloud.google.com/sdk/gcloud/reference/compute/reservations/sub-blocks/list)
- [UMM 支持的服务](https://docs.cloud.google.com/unified-maintenance/docs/supported-services)

官方字段和服务覆盖会更新；真实联测前重新核对所用 API 版本及目标资源支持情况。
