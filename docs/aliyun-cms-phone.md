# P0 自动上报阿里云 CMS

项目沿用既有 P0 识别规则。新邮件经发件人范围检查、规则或模型识别为 P0 后，进入持久通知队列，CMS 独立 worker 调用 `PutCustomEvent`。模型提取等待沿用现有最多 30 秒策略，不改变群通知、客户 API 或识别范围。

## 渠道配置

- 在阿里云创建自定义事件报警规则，按需配置应用分组、电话接收人和静默周期。
- 在 PowerWatch 控制台新增阿里云 CMS 渠道，填写与报警规则匹配的事件名称和分组 ID。
- 提供具有 `cms:PutCustomEvent` 权限的 AccessKey。应用将密钥保存到数据目录内权限为 `0600` 的 `notifications.json`。
- 事件 API 为 `https://metrics.cn-hangzhou.aliyuncs.com/`，版本 `2019-01-01`。

## 送达语义

- 新增、重新启用或更换目标后，仅处理边界之后收到且发现的告警，不补发历史积压。普通重启保留订阅边界。
- 每封邮件每渠道一条队列；成功回执持久化，重复扫描和模型晚到不补发。
- 失败或超时按照已有 outbox 退避重试；各渠道独立线程，CMS 失败不阻塞群通知。
- HTTP 200 且业务 `Code=200` 并包含有效 RequestId 才记为已提交。回执含 CMS RequestId、关联 event_id、事件名与分组，不含密钥。
- CMS 不提供本接口的幂等参数；关联 event_id 只是审计标识。请求已被接收但响应丢失、或成功后本地回执落库前进程退出时，重试可能重复上报，不能保证恰好一次。
- “已提交”只证明 CMS 接收，不代表电话已拨打或接听。电话拨打和重复通知取决于阿里云侧规则。
- 上报时间使用当前发送时间，使延迟重试仍可进入当前报警窗口。内容限于告警摘要、主题、P0 和关联 ID，不上传完整邮件正文。
- 手动渠道测试和主题带 `[TEST]` / `[测试]` 的合成通知显式标记为测试。控制台测试调用真实 CMS，可能产生电话及规则上其他已配置通知。

## 验证

```bash
python3 -m unittest discover -s tests -p test_aliyun_cms.py
```

[阿里云 PutCustomEvent API](https://help.aliyun.com/zh/cms/cloudmonitor-1-0/developer-reference/api-cms-2019-01-01-putcustomevent)
