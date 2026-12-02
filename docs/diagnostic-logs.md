# PowerWatch 诊断日志

服务输出 JSON 事件到标准日志，由现有 Docker 日志轮换保留（每份10MB，最多3份）。不打印模型密钥、Authorization、Webhook URL或邮件完整正文。

在服务器查询最近日志：

```bash
sudo docker logs --since 30m powerwatch 2>&1
```

按 Gmail 邮件 ID 串联：

```bash
sudo docker logs --since 24h powerwatch 2>&1 | grep -F '具体邮件ID'
```

关键事件：

| event | 含义 |
| --- | --- |
| mail.classified | 原文字符数/摘要、规则优先级、是否白名单过滤/跳过模型 |
| model.started | 提取或复核、模型名、输入正文字符数/摘要、超时预算 |
| model.validated | 耗时、校验前后时间/时长、资源字段长度/摘要、被修改字段及原因 |
| model.failed / model.invalid_response | 网络调用失败或响应格式/字段校验失败 |
| extraction.final | 两阶段处理后的最终字段及复核状态 |
| model.persisting | 即将保存的字段及复核状态 |
| api.snapshot_created | 客户 API 不可变快照生成 |
| delivery.started / delivery.accepted / delivery.failed | 通知尝试、接口接收或失败，关联渠道ID和幂等键 |

`source_validation_changed_claim` 表示模型值与原文独立校验不一致，需检查对应字段；`missing_or_nonliteral_evidence` 表示缺少原文依据或证据不在原文。日志不把“API返回成功”当作客户已读。

成功模型记录还保存 `extraction_trace`，记录提取/复核校验前后摘要及变化，可通过已登录的 `/api/mails/邮件ID` 查看。原文继续保存在邮件核对中。普通日志中的资源ID只保留数量/长度及摘要，排查具体值时使用受保护的邮件核对数据。

旧邮件没有新增追踪记录，部署不会为了补日志重新调用模型或补发通知；旧群消息和已冻结API快照也不会自动改写。容器重建后旧Docker日志可能不再可用；需长期留存时应另接日志采集，当前脚本不会自动配置Cloud Logging。

影响范围排版由模型填写 `impact_scope_sections`（任意原文字段名和对应明细），程序校验分组拼回后与完整原文范围的内容、顺序、重复值相同。`model.validated.model_scope_layout_accepted` 标明该阶段排版是否通过核对；`layout_source_mismatch` 表示遗漏、改动或排版结构不完整，继续使用完整原始明细，不影响P0自动通知。`layout_normalized`只表示空白排版归一化。模型复核与首次提取均执行同一检查，合并后再次验证。

旧预览没有模型分组时，可显式运行 `PYTHONPATH=. python3 deploy/format-notice-preview.py --data-dir 私有数据目录 --event 邮件ID` 补齐排版。日志 `layout.started/accepted/failed/persisted` 记录耗时、分组数和原文摘要；此路径只更新预览排版，不重跑邮件分类、不修改识别队列、群发送回执或客户API历史快照。原文范围发生变化时拒绝保存旧排版。已有完整样式的记录再次执行不调用模型。
