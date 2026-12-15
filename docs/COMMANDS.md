# 命令参考

本文列出 `main.py` 当前注册的全部 `marketwatch` 子命令及其实际权限边界。

---

## 唤醒方式

插件注册的命令组名称是 `marketwatch`，不包含唤醒词。AstrBot 会按当前 `wake_prefix` 处理消息：

- 默认 `/` 前缀示例：`/marketwatch status`。
- `!` 前缀示例：`!marketwatch status`。
- `wake_prefix=[]` 时，群聊通常需要先 `@机器人`，再发送 `marketwatch status`。

不要在插件配置中使用会匹配所有消息的空字符串前缀。下文统一使用默认 `/` 作为展示示例。

---

## 日常命令

| 命令 | 权限 | 会话限制 | 实际行为 |
| --- | --- | --- | --- |
| `/marketwatch status` | 所有用户 | 无额外限制 | 默认回复状态概览图，附可复制的文本详情命令 |
| `/marketwatch status text` | 所有用户 | 无额外限制 | 只返回完整纯文本，包括调度、来源、存储、GitHub 预算、目标与订阅计数、当前队列和上次检查报告 |
| `/marketwatch check` | AstrBot 管理员 | 无额外限制 | 立即执行已启用来源的检查、基线或变化检测、outbox 处理，并返回中文运行摘要 |
| `/marketwatch subscribe` | AstrBot 管理员 | 仅群聊 | 将当前 `event.unified_msg_origin` 幂等加入持久化订阅 |
| `/marketwatch unsubscribe` | AstrBot 管理员 | 仅群聊 | 幂等移除当前群的持久化订阅 |
| `/marketwatch subscriptions` | AstrBot 管理员 | 仅群聊 | 仅显示订阅总数和当前群是否已订阅，不列出 UMO |
| `/marketwatch migration` | AstrBot 管理员 | 无额外限制 | 只返回隔离批次数和 Cloud 静默基线待建立状态，不暴露目标或消息正文 |
| `/marketwatch migration_release` | AstrBot 管理员 | 无额外限制 | 明确恢复旧隔离批次；保留 sent、attempt、retry、exhausted 状态，成功后唤醒 drain |
| `/marketwatch migration_discard` | AstrBot 管理员 | 无额外限制 | 明确丢弃隔离批次未发送目标，保留 sent；成功后唤醒 drain |

`check` 与自动检查复用同一服务锁。变化推送目标由 `push_targets` 与持久化群订阅合并后产生。

`status` 和 `status text` 只查询本地记录，不触发采集，不修改订阅、队列或投递配额。图片渲染只使用状态标签、时间、计数和详情命令，不发送目标标识或消息正文。

迁移处置仅影响隔离批次，不清空全部 outbox，不影响新批次或诊断队列；空隔离队列重复处置幂等。升级前停用插件、备份 `state.json` 和 `.bak` 并审查旧队列；启用升级版本后先查看隔离状态，再选择恢复或丢弃。旧市场首次成功完整 Cloud 采集静默重建，失败不消耗迁移。`enabled=false` 不停止投递。

---

## 诊断命令

| 命令 | 权限 | 会话限制 | 实际行为与状态影响 |
| --- | --- | --- | --- |
| `/marketwatch test-push` | AstrBot 管理员 | 仅群聊 | 直接向当前会话发送测试消息；图片卡片启用时走真实卡片准备/发送/回退路径，回复注明模式（`image` / `text_fallback` / `text`）；不采集来源，不修改订阅或 outbox |
| `/marketwatch test-ai` | AstrBot 管理员 | 仅群聊 | 用固定虚构事实调用真实 Provider；不受 `enable_ai_summary` 阻止，不修改持久状态 |
| `/marketwatch test-github` | AstrBot 管理员 | 仅群聊 | 请求 GitHub `/rate_limit`，验证匿名或 Token 认证和 primary rate limit；不使用生产检查预算 |
| `/marketwatch test-outbox-prepare` | AstrBot 管理员 | 仅群聊 | 幂等创建一条长期 hold 的诊断 pending；不会自动投递 |
| `/marketwatch test-outbox-status` | AstrBot 管理员 | 仅群聊 | 显示诊断 batch 的 `count`、`pending`、`failed`、`sent`、`exhausted` 计数 |
| `/marketwatch test-outbox-deliver` | AstrBot 管理员 | 仅群聊 | 解除诊断 hold 并调用生产 outbox 投递；其他已到期真实 pending 也可能同时处理 |
| `/marketwatch test-outbox-cleanup` | AstrBot 管理员 | 仅群聊 | 幂等删除全部诊断 batch，不影响真实 `batch:` 项 |

---

## 关键结果说明

### `status`

- 卡片显示自动检查开关、最近成功检查时间（UTC）、各来源的状态和当前队列。关闭自动检查不会停止已入队消息的投递。最近成功检查要求至少一个来源成功，包括手动检查和部分成功。调度器在没有启用来源时也能正常运行，这种空跑不算成功检查。
- 当前队列和历史报告来自同一份本地快照。历史报告只显示已记录完成时间的检查。投递尚未结束或最终报告未能保存时，仍可查看当前队列，但不会把投递前的记录当成已完成的检查。读取或保存失败时，文本详情会单列内存诊断，不把未统计的目标数当作 0。
- **以当前队列判断积压。** 例如，上次检查报告中待投递 2 个目标，当前待投递 0 个，表示查询时已经没有待投递目标，不代表两条都已送达。节流数是待投递数的一部分。
- `status text` 另列已压缩生产批次的累计耗尽数，按每页每目标计算，不包含诊断或仍在隔离的批次。它不计入当前队列的永久失败数。
- 复制图片随附的 `/marketwatch status text` 即可获取详情；唤醒前缀不同请按上文替换。关闭 `enable_image_card`、渲染不可用或超时、图片发送报错时，`status` 也会直接返回完整纯文本。
- 插件未初始化时返回“市场观察器尚未完成初始化”。
- 状态文件不可用时以安全类别显示健康异常，不输出敏感目标明细。
- `pending` 与 `exhausted` 分开统计：前者仍可能重试，后者已达到最大尝试次数。

### `check`

- 第一次成功采集某来源时只建立静默基线。
- 后续新增或实质更新才生成事件和推送批次。
- AI 导语失败、超时或不合规时回退纯事实模板，不阻塞事实投递。

### 订阅命令

- 私聊执行会明确拒绝，不会写入订阅。
- 重复订阅和重复取消均为幂等操作。
- 退订只影响新批次。若当前群仍在 `push_targets` 中，新批次仍会发送；清空配置列表也不会取消订阅。
- `subscriptions` 不公开任何完整 UMO。

---

## 诊断使用建议

- 主动消息链路优先使用 `test-push`，它不会修改生产 outbox。
- Provider 排查使用 `test-ai`；显式 `llm_provider_id` 优先，否则解析当前会话默认 Provider。
- GitHub 认证排查使用 `test-github`；不要把 Token、Authorization header 或响应正文贴入 Issue。
- outbox 跨重启测试必须以 `prepare` 开始，并最终执行 `deliver` 或 `cleanup`，避免长期保留诊断 pending。
- `test-outbox-deliver` 会进入生产投递链路，执行前应确认没有不希望同时处理的到期真实 pending。

本地回归与受控平台验收流程见[插件开发与发布 Playbook](./PLUGIN_DEVELOPMENT_PLAYBOOK.md)。

---

## 权限与安全

- 代码仅为 `status` 保留无管理员权限访问；其余全部子命令使用 `PermissionType.ADMIN`。
- “AstrBot 管理员”是 AstrBot 权限判断结果，不应自行外推为任意平台的群管理员身份。
- 诊断回复只应包含安全错误类别和计数，不应包含 Token、完整 UMO、响应正文或内部配置。
- 在公开反馈中提供命令名、AstrBot 版本、adapter 类型与脱敏错误类别即可。
