# PowerWatch：Google TPU 断电告警

PowerWatch 通过 Gmail API 监控 Google TPU 机房的 P0 非计划性断电和紧急限电通知。它使用规则和可选模型识别邮件，提取时间、影响区域和受影响资源，生成中文告警。告警可推送到钉钉、飞书或通用 Webhook，也可由客户运维平台通过只读 API 轮询。

## 快速开始

需要 Python 3.10+，仅使用标准库。

```bash
python3 app.py --open
```

控制台地址为 <http://127.0.0.1:8765>。可点击“查看演示”预览。要连接 Gmail，请按以下步骤设置：

1. 在自己的 Google Cloud 项目中启用 Gmail API，配置 OAuth 同意屏幕。
2. 创建 Web 应用 OAuth 客户端，将授权重定向 URI 设为 `http://127.0.0.1:8765/`，保留末尾斜杠，然后下载客户端 JSON。
3. 停止演示进程，将下面的示例地址换成要监控的 Gmail 或 Google Workspace 邮箱，再启动应用。

   ```bash
   POWERWATCH_MAILBOX=monitor@example.test python3 app.py --open
   ```

4. 在“连接与识别设置”中导入 JSON，用上一步配置的账号登录并授予 Gmail 只读权限。

首次连接会补齐历史邮件，之后默认每 30 秒增量检查。可在同一页面设置发件人白名单，或填写 OpenAI 兼容服务的 Base URL、模型名和 API Key 来启用模型识别。

## 通知接入

- **推送**：在控制台的“客户通知渠道”中添加并启用钉钉、飞书或通用 Webhook，可用“发送测试消息”验证连通性。[渠道配置与消息格式](docs/customer-webhook.md)
- **轮询**：运行 `python3 customer_api.py init --enable` 后启动或重启应用。客户使用专用 Bearer Token 从本地 `http://127.0.0.1:8766` 增量读取 P0 告警。[API 接入文档](docs/customer-api.md) · [OpenAPI 定义](docs/customer-api.openapi.json)

## 更多文档

- [Gmail 同步与监控](docs/gmail-monitoring.md)
- [阿里云 CMS 电话告警](docs/aliyun-cms-phone.md)

## Cloud TPU 计划性维护

- [Cloud TPU / UMM 维护事件接入练习指南](docs/umm-maintenance-practice-guide.md)
- [计划性维护通知权限申请表](docs/planned-maintenance-permissions.md)
- [模拟维护事件验证记录](docs/planned-maintenance-validation.md)

## 验证

```bash
python3 -m unittest discover -s tests -v
node --check static/app.js
```
