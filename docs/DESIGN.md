# Market Watcher 设计

本文描述 `astrbot_plugin_market_watcher` 当前实现结构与长期不变量。

---

## 范围与非目标

当前提供 Cloud 市场与可选独立 GitHub 发现、规范化合并、新增与实质更新检测、可靠推送、群订阅、GitHub 元数据增强、可选 AI 导语、自动调度和管理员诊断。

- 首次成功采集只建立静默基线，不批量推送历史记录。
- 事实模板始终权威；Star 和 AI 只作增强，不改变事件判定。
- 不执行插件仓库代码，不下载 Release 资产，不评价安全性、质量或官方认证状态。
- 不承诺 QQ 官方频道 cron 主动推送、C2C 主动消息或 Webhook。
- 不提供通用工作流、审核、安装或自动升级。

---

## 架构模块与依赖方向

入口 `main.py` 只负责 AstrBot 生命周期、配置装配、命令和 adapter wiring。`market_watcher/service.py` 编排业务阶段，领域模块不反向依赖 AstrBot。

- `sources/` 与 `http.py`：外部事实采集和受限网络边界。
- `normalize.py`、`merge.py`、`detect.py`：纯领域转换与变化判定。
- `models.py`、`state.py`：严格 schema 与持久化。
- `github.py`：GitHub 预算、限流和缓存增强。
- `ai.py`：best-effort 导语与安全清洗。
- `outbox.py`、`summary.py`：确定性消息、目标快照和投递状态机。
- `card_renderer.py`：图片卡片（T2I）的 HTML 模板、JSON-safe 负载构建与渲染请求装配。
- `scheduler.py`：fixed-delay 调度。
- `astrbot_adapter.py`、`astrbot_handler_compat.py`：唯一宿主耦合边界。

依赖方向保持为入口/adapter → service → 领域与端口；领域代码不得导入 AstrBot。

---

## Cloud 市场与变化流水线

AstrBot Cloud 是唯一市场事实来源，无旧目录回退，不采集旧发布流程。默认启用市场，GitHub 独立仓库发现默认关闭；GitHub 元数据只补充已有仓库，不扩大市场清单。

采集结果 normalize 为 `SourceObservation`，以规范化 GitHub 仓库优先形成 canonical ID。merge 按市场 > GitHub discovery 的字段优先级生成 `PluginRecord`，保留字段来源与证据。Cloud 的 name、展示名、描述、作者、版本、仓库、兼容版本、平台和 tags 等实质字段参与检测；GitHub stars、forks、archived、repo_updated_at 只作元数据，不触发市场更新。

change detection 只比较白名单中的实质字段并生成 `discovered` 或 `updated`。来源失败、不完整响应和未建立基线的来源不得制造删除或伪变化；Star 波动不生成事件。

Cloud 解析通过后，按规范插件 ID 与同一端点的可信快照比较。同一条目补齐 GitHub 仓库时，将原来源 ID 映射到该仓库；仓库地址暂时缺失时沿用上轮身份，明确改到另一仓库则视为不同身份。同仓库多个键按合并顺序取首项，任一键仍有仓库地址就不算地址丢失。

只统计两轮都有的插件，每个插件不论丢失多少实质字段只算一次。名称缺失且回退到不同的条目键也算丢失。至少 2 个插件丢失字段且超过匹配数的 5%，或达到 10 个插件时，本轮市场报告 `market_field_loss`，保留原记录、快照和条件请求标记。单项清空和非空版本批量更新照常检测。首次采集没有对照；真实批量清空也可能触发保护，需核对 Cloud 数据，不能仅凭错误码判定原因。

---

## State schema 与原子持久化

`state.json` 使用严格 schema v3，保存来源快照、合并插件、GitHub cache/rate-limit、outbox、订阅和最后运行报告，并新增 `legacy_outbox_ids` 与 `market_baseline_pending`。未知结构、类型错误或更高 schema 版本会被拒绝。

保存流程先写同目录临时文件、`fsync`、严格回读，再维护有效 `state.json.bak`，最后用原子替换更新主文件并同步目录。主文件损坏时读取备份；主文件和备份均无效时报告损坏，不静默覆盖证据。运行状态只写入 `StarTools.get_data_dir()` 提供的数据目录。

检查和 drain 的全量读写交给工作线程，写入完成前不释放服务锁，取消时也等待写入结束。首次建立来源基线和迁移重建时，基线同时进入主文件和备份。基线建立后的普通空队列检查只在结束时保存一次快照和报告。完成时间和总耗时不含最后一次报告落盘。图片窗口仍在逐目标发送前保存，发送结果逐目标保存，不合并这两个检查点。预留落盘期间取消会恢复原窗口；进入 `send()` 后取消则保留配额，因为平台可能已经收到消息。

---

## Outbox 状态机与跨重启

每个 batch 固化事件 ID、事实消息和目标快照。每个目标独立经历 `pending`、`failed`、`sent` 或 `exhausted`。

- 创建 batch 后先保存 state，再尝试发送，保证 save-before-send。
- 失败按 1、2、4 秒递增并封顶 300 秒计算下次重试。
- 达到最大尝试次数后进入 `exhausted`，不再自动重试。
- 每次目标状态改变后立即保存，因此进程或宿主重启后可继续处理。
- 投递语义为逐目标 at-least-once；下游重复可见性优先于丢失通知。
- 新配置目标和订阅只影响新 batch，历史 batch 的目标快照不可变。

诊断 prepare 使用长期 hold，只有显式 deliver 或 cleanup 才解除；deliver 复用生产投递链路。

### #4 Cloud 迁移与隔离

- 启动构造 service 后、检查及 drain 调度启动前调用 `prepare_migration()` 并保存迁移；检查和 drain 入口同样保证迁移先落盘。
- v1/v2 旧市场在首次成功完整 Cloud 采集时静默重建当前市场记录；失败不消耗迁移，不抑制独立 GitHub 来源的真实变化。迁移会剔除历史误解析的 `$meta`，保留缺项插件身份与最后值。迁移和管理员空队列处置重启幂等，新建 v3 state 不需要旧市场迁移。
- 旧生产队列中含 pending/failed/exhausted 的批次 ID 写入隔离清单，保留原批次与 sent 状态，不自动重放，不清空全部 outbox；诊断 batch 和迁移后新批次不被隔离处置。
- 管理员 `migration` 只返回隔离批次数和待基线状态。`migration_release` 解除隔离而不重置 attempt/retry/exhausted；`migration_discard` 仅丢弃隔离批次未发送目标，sent 保留至常规压缩。成功后唤醒 drain，输出不含目标或正文。
- 升级前保持插件停用，备份 `state.json` 及 `.bak` 并审查旧队列；启用升级版本后先查看隔离状态，再明确恢复或丢弃。`enabled=false` 不停止 drain，不能作为暂停投递的手段。

### 压缩与本地观测

outbox 压缩移除所有目标均为 sent/exhausted 的非隔离生产批次，保留仍需投递的数据、诊断批次和隔离批次。`status.py` 统计顶层字段字节数、观察/快照/队列对象计数，并输出安全来源完整性、分页和错误码；不展示目标或消息正文。

压缩与 `compacted_exhausted` 累加在同一次保存中完成。只保留一个非负计数，不保留目标、消息或逐批历史；同一目标在两页耗尽算两次。旧 v3 缺此字段时从零开始。`status` 分列当前队列永久失败和累计压缩耗尽，检查报告显示当前队列永久失败加本轮已压缩耗尽。旧版本严格校验顶层字段，回退需使用升级前备份，并核对可能重复投递的历史批次。

---

## T2I 图片卡片投递

图片卡片（Text-to-Image）是事实摘要的可选增强展示层，渲染失败不影响消息到达。

### 数据隔离

- `card_payload` 是 JSON-safe 的轻量结构化快照（原始字符串受长度约束和 HTML 清洗），随 `DeliveryBatch` 进入 state outbox。
- 图片 bytes、渲染返回的文件路径或 AstrBot `MessageChain` 均不进入 state，仅存在于单次 attempt 生命周期。

### 分页与渲染

- 图片卡片启用时，`create_batches` 按 `image_card_max_items`（默认 15，可选 5/10/15）均衡分页；每页根据事件数选择 1/2/3 列。纯文本保持 `max_items_per_push` 控制。每目标默认 60 秒窗口内最多尝试 2 页，相邻图片间隔默认 2 秒；超额页面保留 pending，独立 drain 续传，不增加 attempt，页码和 payload 跨重试、重启不变。
- 每个到期 batch **最多调用一次** `html_render`。`AstrBotNotifier.prepare` 调用 `build_render_request()` 获取模板和数据，使用 `asyncio.wait_for` 施加严格超时。同一批次的多个目标复用图片，生产队列由服务锁串行处理；每次 `test-push` 使用独立 notifier，不共享图片或发送模式。

### AstrBot 本地文件路径契约

- 当 `html_render` 的 `network_strategy` 返回本地文件路径时（`str`），AstrBot 的 `download_image_by_url()` 返回存在的 `.jpg` 临时文件路径而非 bytes。
- `AstrBotNotifier.prepare()` 识别 `os.path.isfile(result)` 后通过 `asyncio.to_thread` 安全读取文件 bytes，再经过统一图片校验。不记录或返回路径，不主动删除框架临时文件。
- URL 或其他非文件字符串不作二次请求，直接安全回退。

### 发送与回退

- 当 `_pending_image_bytes` 非空时，`send` 优先通过 `Image.fromBytes()` 构造 AstrBot `MessageChain` 发送图片；图片发送**失败**时立即在同一 attempt 内发送原始 `message` 文本。
- 纯文本和图片回退共用一条不超过 3500 字符的事实摘要。每项先保留变化类型和标题，同名时用规范 ID 区分，剩余空间再分配给版本、用途等详情。超长时缩短详情，不省略整项。
- 每次尝试只计一次 attempt。图片或完整文本任一发送成功才标记该目标 `SENT`，文本也失败则按原规则重试。
- 渲染异常、超时、返回空值或非法 bytes、本地文件路径读取失败、文件内容非图片等均等价于图片不可用，直接使用文本路径，**不触发**文本回退内的额外渲染或重试。
- `asyncio.CancelledError` 必须传播，不落入文本回退路径。

### 图片校验与 fallback 判定

- `prepare()` 对返回的 bytes 和从本地文件读取的内容统一执行 magic 校验：JPEG（SOI/EOI，≥50 bytes）、PNG（signature，≥60 bytes）、WebP（RIFF/WEBP header，≥30 bytes）、GIF87a/GIF89a（signature + trailer，≥30 bytes），上限 20 MiB。
- 空、过小、截断、未知内容均拒绝。拒绝时通过 `_detect_text_signature()` 安全分类为 `internal_server_error` / `html` / `json` / `unknown`，仅记录稳定类别。
- `_prepare_attempted` 非持久化标志在 prepare 实际调用 renderer 后设置，用于 `send()` 区分 `text_fallback`（图片卡启用且已尝试）和 `text`（纯文本 batch/图片关闭）。

### 配置

- `enable_image_card`（默认 `true`）控制开关；`image_render_timeout_seconds`（默认 `8`，范围 3–20）控制单次渲染超时。
- 关闭图片卡片时 `create_batches` 不挂载 `card_payload`，`prepare` 立即返回 `None`，投递退化为纯文本路径，开销与原系统一致。

---

## Scheduler 与互斥锁

自动调度使用 fixed-delay：初始化等待 10 秒，单轮完成后再等待配置间隔。可能改变队列的命令或检查退出时唤醒 drain，包括取消和异常退出。停用时拒绝新写和排队中的写入，停止调度器，等持锁操作结束后再关闭 HTTP。

自动检查、手动检查、订阅写入和 outbox 诊断共享 service lock。检查发现锁已占用时返回 busy 并跳过，不排队；订阅和诊断则在锁内完成严格读改写，避免覆盖状态。

---

## GitHub auth、budget、cache 与 rate limit

GitHub Token 可选，只注入 exact `https://api.github.com`。每轮共享预算为 40 次，并发上限 2；元数据缓存使用 ETag，Token 模式 TTL 为 6 小时，匿名模式为 24 小时。

请求按事件相关元数据、普通元数据、GitHub Search 的顺序分配价值。401 会在本轮禁用 Token；403 根据 headers 与安全截断的响应信号区分权限不足和限流；429 或 secondary rate-limit 会阻止本轮后续 GitHub 请求。已有 cache 在失败时保留为 stale，而不是清空事实。

---

## AI best-effort 与安全输出

AI 只生成一段可选中文导语，不生成、修改或删除事实列表。显式 `llm_provider_id` 优先；为空时，手动检查按当前会话 UMO 解析默认 Provider，自动检查按首个有效目标解析。

单次 Provider 默认超时 60 秒，不自动重试。Provider 缺失、超时、异常、错误角色、空输出或超过 120 字均回退纯事实模板，不阻塞 save 或 outbox。

Prompt 只包含受限的公开规范化字段，限制事件数、字符数和 URL；不包含 Token、UMO、配置、raw excerpt 或完整响应。输出会移除控制字符并中和 CQ、mention 与 Markdown 控制字符。

---

## 平台与主动消息边界

`aiocqhttp` 与 QQ 官方 WebSocket `qq_official` 是 metadata 声明的平台。业务层只传递 AstrBot 提供的 UMO 给 `Context.send_message`，不解析群号、不重写 UMO、不实现平台专用重发。

QQ 官方 WebSocket 群主动推送要求群内允许机器人主动发言。频道主动推送依赖额外消息上下文，不作承诺；本插件未验收 C2C 主动消息或 Webhook。

---

## Canonical 命令与唤醒规则

插件只注册 canonical 命令组 `marketwatch` 及子命令，不注册 `/`、`!` 或其他前缀。`wake_prefix`、@机器人、回复机器人和消息唤醒判断全部由 AstrBot 宿主管理，插件不得重复剥离或解析唤醒词。

---

## 管理员诊断与副作用边界

- `status` 与 `status text` 只读本地状态，不要求管理员权限。当前队列和历史报告取自同一快照；调度空跑不更新最近成功检查时间。读取或保存失败的内存诊断只在文本中单列。
- 状态卡片使用触发会话绑定的 T2I 端点（旧版宿主仅有全局渲染器）。模板数据仅含时间、计数、固定标签和详情命令，不使用生产批次或占用投递窗口。图片和可复制的命令通过同一事件回复。保留已校验的本地图片路径供 QQ 官方频道及频道私信使用；这些场景只有图片字节时直接返回完整文本。图片不可用或发送报错时也返回完整文本，显式禁止宿主二次转图。
- `check` 执行真实来源检查、状态保存、新 batch 创建和投递。
- `test-push` 只向当前群直接发送诊断消息，不修改 state 或 outbox；图片卡片启用时走真实卡片准备/图片发送/回退路径，回复注明模式（`image` / `text_fallback` / `text`）。
- `test-ai` 使用固定虚构事实调用生产 AI 路径，不读写 state。
- `test-github` 使用独立 client 请求 `/rate_limit`，不消耗生产预算、不持久化响应。
- `test-outbox-prepare/status/deliver/cleanup` 只操作带专用前缀的诊断 batch；deliver 可能同时处理其他已到期真实 pending。
- `subscribe/unsubscribe/subscriptions` 只保存或汇总当前群 UMO，不向用户列出完整 UMO。

除 `status` 外，上述业务与诊断命令均受 AstrBot 管理员权限保护；群限定命令拒绝私聊。

---

## AstrBot v4.26.6 handler rebinding shim

AstrBot v4.26.6 停用插件后可能保留已绑定 handler，再启用时形成旧实例与新实例的重复 partial。兼容层只在 `initialize()` 开始运行，并仅处理当前插件精确模块、原始函数 identity、参数、keywords 和实例类型均可证明安全的 binding。

它不修改命令签名，不触碰其他插件 registry，`terminate()` 也不清理 registry。任何条件不明确时保持原状并依赖完整重启恢复。

当最低支持的 AstrBot 版本已包含上游 handler 生命周期修复，且两轮停用启用回归在该最低版本通过后，应删除 shim、对应 wiring 和专用测试。

---

## 安全、隐私与日志

- 默认 Token 为空、推送目标为空、自动调度关闭。
- 外部响应有大小限制，所有外部文本均视为不可信输入。
- 日志只记录阶段、计数、耗时和稳定错误类别，不记录 Token、Authorization、响应正文或完整 UMO。
- 状态会保存用户明确配置或订阅的 UMO，因此宿主数据目录必须限制文件访问权限。
- Star 不是安全或质量证明，发现结果也不表示官方认证。

---

## 发布打包与后续演进

`scripts/package_plugin.py` 生成以插件名称为顶层目录、固定时间戳和权限的确定性 ZIP，并写 SHA-256 sidecar。支持 `--dev-version`、`--test-label`、`--flat` 等参数。包包含运行文件、README、CHANGELOG、LICENSE、必需文档，不包含 tests、scripts、缓存、环境文件或 `pyproject.toml`。

### T2I Renderer 诊断

`initialize()` 构造 notifier 前执行只读诊断采样，记录以下字段到单条结构化日志（`renderer diagnostic`）：

- `image_card`：配置开关 `enable_image_card` 的值。
- `plugin_callable`：`self.html_render` 是否 callable（插件实例上的 `Star.html_render()`）。
- `context_callable`：`self.context.html_render` 是否 callable（仅观测，不使用）。
- `api_callable`：`astrbot.api.html_renderer.render_custom_template` 是否可导入且 callable（仅观测，不使用）。
- `owner`：`type(self).__mro__` 中第一个在 `__dict__` 定义 `html_render` 的类（`module.QualName`），或 `none`。
- `plugin_type` / `context_type`：`self` 和 `self.context` 的类名。
- `notifier_callable`：构造后的 notifier 实例持有的 `html_render` 是否 callable。

Notifier 始终只接收 `self.html_render`（callable 时）或 `None`，不使用模块级 API 作为发送 fallback。该日志用于定位 `mode=text` 时 renderer 来源不可用的根因。

`test-push diagnostic` 的 `instance_marker` 标识插件实例；`notifier_marker` 标识当前测试专用的 notifier，不应与生产队列共用。

`AstrBotNotifier.prepare()` 始终使用 `return_url=False, options=options` 关键字参数调用 renderer，并对每次调用记录结构化日志（`prepare diagnostic`），覆盖所有路径：`skipped` / `image_ready`（含 `source=bytes/file`、`image_kind`、`size`） / `invalid_image`（含安全 `invalid_signature`、`size`） / `string`（仅 URL/非文件路径，含 `string_kind`、安全 `suffix`） / `none` / `exception`（仅 `error_type`） / `timeout` / `cancelled`。日志不含原始路径、URL、异常 message 或凭据。

`verify_release.py` 检查三个版本源、必需文件、README 文档入口、安全默认值、链接、凭据模式、包上下文导入和离线测试。

功能、缺陷和技术债通过 GitHub Issues 跟踪。架构、不变量、平台边界或安全与隐私契约变化时，同步更新本文与回归测试。
