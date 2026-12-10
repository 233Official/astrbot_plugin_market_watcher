# AstrBot 插件开发与发布 Playbook

本文说明插件的打包契约、可重复的验证步骤与故障定位方法。

---

## ZIP 与入口契约

- WebUI 验收 ZIP 只包含一个版本化顶层目录，目录内直接放置 `metadata.yaml`、`main.py`、`_conf_schema.json`、`requirements.txt` 与 `market_watcher/`。
- AstrBot 以类似 `data.plugins.astrbot_plugin_market_watcher.main` 的包名加载入口。此时 `main.py` 必须使用 `.market_watcher` 相对导入解析 sibling package。
- 本地离线测试仍会以顶层 `main` 加载入口，因此 `__package__` 为空时使用 `market_watcher` 绝对导入。
- 两条路径采用显式 `if __package__` 分支，不使用宽泛的 `try/except ImportError`，避免把内部模块的真实导入错误误判为加载模式差异。
- 函数内动态导入也必须遵守相同双路径契约。发布脚本会静态核对两组导入并在解包目录中执行包上下文加载。

---

## T2I Renderer 诊断日志

- `__init__` 为实例设置进程内安全 marker `_instance_marker`（`id(self)` 的十六进制）。
- `initialize()` 在构造 notifier 前执行只读诊断采样，记录到一条结构化日志（`renderer diagnostic`），包含 `instance_marker`、`notifier_marker`、`runtime_marker`、`image_card`、`plugin_callable`、`context_callable`、`api_callable`、`owner`、`plugin_type`、`context_type`、`notifier_callable`。
- `test_push()` 在图片/文本分支前记录 `test-push diagnostic`，包含 `instance_marker`、`notifier_marker`、`runtime_marker`、`image_card`、`plugin_callable`、`notifier_callable`、`condition`、`notifier_present`、`service_present`。
- Notifier 始终只接收 `self.html_render`（callable 时）或 `None`；不使用 `astrbot.api.html_renderer.render_custom_template` 作为发送 fallback。`api_callable` 仅用于观测宿主是否提供该 API。
- `AstrBotNotifier.prepare()` 始终使用 `return_url=False, options=options` 关键字调用 renderer，并对每次调用记录结构化诊断（`prepare diagnostic`），覆盖 `skipped` / `image_ready` / `invalid_image` / `string` / `none` / `exception` / `timeout` / `cancelled` 路径。日志不含原始值、URL、路径或凭据。`image_ready` 含 `source=bytes/file`、`image_kind` 和 `size`；`invalid_image` 含安全 `invalid_signature`（`internal_server_error`/`html`/`json`/`unknown`）和 `size`。现有文件路径不再出现 `outcome=string`，而是经 `asyncio.to_thread` 读取后进入校验路径。

---

## Metadata 与配置

- `metadata.yaml`、`main.py` 注册版本和 `pyproject.toml` 必须一致，版本不使用 `v` 前缀；Git tag 使用 `v` 前缀。
- 当前声明平台为 `aiocqhttp` 与 QQ 官方 WebSocket `qq_official`。`qq_official_webhook` 尚未验收，不在支持声明中。
- `github_token` 默认值必须为空，并使用 `obvious_hint` 提醒这是敏感输入。Token 只用于提高 GitHub API 限额，不得进入日志、fixture、文档或发布包示例。
- `llm_provider_id` 使用 AstrBot `_special: select_provider` 选择器。留空时，手动检查解析当前会话默认 Provider，自动检查解析首个有效推送目标的默认 Provider。
- `ai_timeout_seconds` 由生产 AI 导语与 `test-ai` 共用，默认 60 秒、范围 10 至 120 秒。它只包裹 `context.llm_generate`，不改变来源 HTTP、scheduler、outbox 或消息投递超时。
- AI 导语与 GitHub Token 均为可选能力；缺失或失败不得阻塞事实模板、状态保存和 outbox 投递。

---

## QQ 官方 WebSocket 验收

- 测试前确认群内允许机器人主动发言，并仅向获准的测试会话发送。`qq_official` 的适配器实例 ID 是 UMO 第一段；订阅时使用事件提供的 `unified_msg_origin`，不手工猜测或重写群标识。
- 管理员在群内按宿主的唤醒方式执行 `marketwatch test-push`。它直接使用 `AstrBotNotifier`，不检查来源，也不修改订阅或 outbox。记录实际投递模式，并核对接收端收到的消息。
- 执行 `marketwatch subscribe` 和 `marketwatch subscriptions` 检查订阅；再用受控的市场差异触发 `marketwatch check`，核对实际接收、页码及后续续传。不得把受控差异当成上游真实发布。
- 排查 AI 导语时用 `marketwatch test-ai`，分别核对当前会话默认 Provider 和显式 Provider。该命令使用固定虚构事实，不检查来源或写入状态；不可用时应返回安全错误或纯事实回退。
- `marketwatch test-github` 只检查 `/rate_limit`，不代表 Search 等端点权限，不修改生产预算或 outbox。不要为模拟限流耗尽真实配额；使用离线响应验证降级。
- `marketwatch` 命令只注册 canonical 名称。`/`、`!` 和先 @ 机器人的唤醒方式由 AstrBot 配置决定，不应写入业务解析。

### Pending outbox 跨重启实测

1. 在管理员群聊执行 `<当前唤醒方式>marketwatch test-outbox-prepare`。
2. 执行 `<当前唤醒方式>marketwatch test-outbox-status`，确认 `count=1`、`pending=1`。
3. 完整停止并重新启动 AstrBot，不要只重载插件；启动后再次执行 status，确认仍为 `pending=1`。
4. 执行 `<当前唤醒方式>marketwatch test-outbox-deliver`，确认当前群收到出站箱跨重启诊断消息。
5. 再次执行 status，确认 `sent=1`、`pending=0`。
6. 执行 `<当前唤醒方式>marketwatch test-outbox-cleanup`，最后执行 status，确认 `count=0`。

- prepare 的诊断 pending 使用长期 hold，不会被普通 scheduler 自动发送，必须显式 deliver 或 cleanup。
- deliver 复用生产 `deliver_pending`，所以同一时刻其他已到期的真实 pending 也可能被处理；成功诊断项保留为 SENT，直到 cleanup。
- 四个命令不显示 UMO、诊断 ID、消息正文、时间或异常原文。普通 status 的总 pending 在 prepare 后会临时增加 1，cleanup 后恢复。

---

## 状态目录与恢复

- 插件通过 `StarTools.get_data_dir("astrbot_plugin_market_watcher")` 获取宿主管理的数据目录，不在源码目录保存运行状态。
- `JsonStateStore` 将状态写入 `state.json`，先写同目录临时文件、执行 `fsync` 和严格反序列化校验，再使用原子替换更新主文件。
- 有效主文件会复制为 `state.json.bak`；主文件损坏时读取备份。主文件与备份均无效时明确报告 `StateCorruptError`，不得静默覆盖损坏证据。
- 磁盘 schema 版本高于当前实现时拒绝读写，避免旧代码破坏新格式数据。

---

## 来源 Fixture 与网络边界

- Cloud 是唯一市场事实来源，无旧目录回退；可选独立 GitHub 搜索仍受共享预算保护，元数据补充不扩展市场清单。
- `tests/fixtures/` 保存 Cloud、独立搜索的正常、分页、不完整和字段损坏离线样本；适配器测试通过可注入 `HttpClient` 读取 fixture，不访问真实 API。
- 默认单元测试不得依赖 GitHub Token、真实 AstrBot、真实 UMO、LLM Provider 或外部网络。真实 AstrBot 集成测试在宿主不可用时按现有契约跳过。
- 新增网络行为时应先扩展 HTTP 边界与 fixture，覆盖响应大小、分页、限流、认证主机约束和降级，再安排受控线上 canary。

---

## 发布包防线

- `scripts/package_plugin.py` 使用固定时间戳、固定文件权限、稳定排序和单一顶层目录生成确定性 ZIP，并同步写出 SHA-256 sidecar。支持正式包与 `--dev-version` 测试包，可指定 `--test-label` 和 `--flat`。`scripts/package_release.py` 是兼容包装入口。
- 打包自检拒绝绝对路径、路径穿越、符号链接、缓存、测试、脚本、环境文件和编译产物，并核对必需文件、版本、大小及包上下文导入。
- `scripts/verify_release.py` 检查三个正式版本源一致性、安全默认值、必需设计/验收文档及 README 入口、文件大小、疑似凭据、文档链接、临时 ZIP 解包导入和默认单元测试。
- 凭据扫描只是一道防线，不能替代提交前人工确认；任何真实 Token、UMO、服务器信息或私有路径都不得写入仓库。

---

## 包加载故障定位

- 已观察到的错误是 `ModuleNotFoundError: No module named 'market_watcher'`，发生在 AstrBot 成功解压 ZIP、读取 metadata 后加载包入口的阶段。
- 若 ZIP 已确认包含 `market_watcher/__init__.py` 和全部模块，而入口名是 `data.plugins.astrbot_plugin_market_watcher.main`，则证据指向 sibling 顶层绝对导入错误，而不是漏打包。
- 根因是插件根目录在该加载模式下不是顶层 `sys.path` 项；`from market_watcher...` 无法解析到入口旁的 package。
- 修复原则是在包上下文使用 `from .market_watcher...`，仅在顶层本地导入模式使用 `from market_watcher...`，并同时覆盖顶层和动态导入。
- 关闭问题前必须从实际 ZIP 解包到临时目录，以 AstrBot 风格父 package 名注册并执行入口，不能只检查 ZIP 成员列表或本地顶层导入。

---

## AstrBot v4.26.6 停用再启用故障

- 已确认 AstrBot v4.26.6 在 load 时会把 metadata handler partial 到新实例；停用保留 registry 后再次启用，会把已绑定旧实例的 handler 再次 partial，形成 nested 或由 CPython 合并的多实例 bound args。
- 不得通过给 handler 增加 `*args` 绕过，因为这会破坏 CommandFilter 参数契约，且命令仍可能使用旧终止实例。
- `normalize_plugin_handler_bindings()` 只在 `initialize()` 最开始运行，按当前类精确模块名查询自身 handlers。它验证原始函数 identity、全部 partial args、keywords 和实例类型后，才收敛为当前实例一次。
- `terminate()` 不修改 registry；root 不匹配、非插件参数、keywords、非函数属性或 AstrBot API 不可用时均不做危险修复。
- 真实验收至少执行两轮“停用 → 启用 → subscriptions → test-push”，确认命令使用新实例且不出现 positional argument `TypeError`。
- 若仍失败，先完整重载 AstrBot；必要时重新安装最新验收包。该缺陷待上报，不虚构上游 issue 编号；最低支持 AstrBot 版本包含上游修复后删除兼容模块和对应测试。

---

## 发布前检查与真实验收边界

离线检查使用以下入口：

```bash
python -m ruff check .
python -m ruff format --check .
python -m compileall -q main.py market_watcher tests scripts
python scripts/verify_release.py
python scripts/package_plugin.py
```

- `verify_release.py` 已运行默认单元测试，无需在同一 CI job 中再次执行相同 unittest 命令。
- 生成后应核对 ZIP 绝对路径、字节大小、SHA-256 sidecar，并独立确认 `market_watcher/` 成员及模拟包导入通过。
- 离线检查不能替代真实 AstrBot 生命周期和目标平台投递。区分插件重载与完整宿主重启，也区分发送 API 成功与接收端收到消息。
- 架构与安全边界变化同步更新 [DESIGN](DESIGN.md)，用户可用范围变化同步更新 README。轮次计数、数据快照和原始取证留在私有记录，不纳入版本包。
