from __future__ import annotations

import asyncio
from pathlib import Path

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, StarTools, register

if __package__:
    from .market_watcher.ai import AI_DIAGNOSTIC_FACTS, AiIntroService
    from .market_watcher.astrbot_adapter import (
        AstrBotAiClient,
        AstrBotNotifier,
        send_status_card,
    )
    from .market_watcher.astrbot_handler_compat import normalize_plugin_handler_bindings
    from .market_watcher.config import RuntimeConfig, parse_runtime_config
    from .market_watcher.github import GitHubGateway, GitHubMetadataService
    from .market_watcher.github_diagnostic import (
        format_github_diagnostic,
        run_github_diagnostic,
    )
    from .market_watcher.http import (
        AioHttpClient,
        GitHubAuthHttpClient,
        HttpClient,
        RetryingHttpClient,
    )
    from .market_watcher.models import RunReport, SourceKind
    from .market_watcher.outbox import (
        count_exhausted,
        count_pending,
        count_throttled,
        merge_targets,
        next_outbox_due_at,
        parse_utc,
        validate_targets,
    )
    from .market_watcher.push_diagnostic import (
        log_renderer_diagnostic,
        run_push_diagnostic,
    )
    from .market_watcher.scheduler import DrainScheduler, FixedDelayScheduler
    from .market_watcher.service import MarketWatcherService
    from .market_watcher.sources.github_search import GitHubSearchFetcher
    from .market_watcher.sources.market import MarketFetcher
    from .market_watcher.state import JsonStateStore, StateError
    from .market_watcher.status import (
        collect_state_diagnostics,
        format_source_states,
        format_status,
        latest_success,
        stored_status_report,
        unavailable_state_diagnostics,
    )
    from .market_watcher.status_card import DETAIL_COMMAND, build_status_request
    from .market_watcher.subscriptions import subscription_status, update_subscription
else:
    from market_watcher.ai import AI_DIAGNOSTIC_FACTS, AiIntroService
    from market_watcher.astrbot_adapter import (
        AstrBotAiClient,
        AstrBotNotifier,
        send_status_card,
    )
    from market_watcher.astrbot_handler_compat import normalize_plugin_handler_bindings
    from market_watcher.config import RuntimeConfig, parse_runtime_config
    from market_watcher.github import GitHubGateway, GitHubMetadataService
    from market_watcher.github_diagnostic import (
        format_github_diagnostic,
        run_github_diagnostic,
    )
    from market_watcher.http import (
        AioHttpClient,
        GitHubAuthHttpClient,
        HttpClient,
        RetryingHttpClient,
    )
    from market_watcher.models import RunReport, SourceKind
    from market_watcher.outbox import (
        count_exhausted,
        count_pending,
        count_throttled,
        merge_targets,
        next_outbox_due_at,
        parse_utc,
        validate_targets,
    )
    from market_watcher.push_diagnostic import (
        log_renderer_diagnostic,
        run_push_diagnostic,
    )
    from market_watcher.scheduler import DrainScheduler, FixedDelayScheduler
    from market_watcher.service import MarketWatcherService
    from market_watcher.sources.github_search import GitHubSearchFetcher
    from market_watcher.sources.market import MarketFetcher
    from market_watcher.state import JsonStateStore, StateError
    from market_watcher.status import (
        collect_state_diagnostics,
        format_source_states,
        format_status,
        latest_success,
        stored_status_report,
        unavailable_state_diagnostics,
    )
    from market_watcher.status_card import DETAIL_COMMAND, build_status_request
    from market_watcher.subscriptions import subscription_status, update_subscription


PLUGIN_VERSION = "1.2.3"


@register(
    "astrbot_plugin_market_watcher",
    "233Official",
    "聚合 AstrBot 插件市场与 GitHub 发布信号的监控插件",
    PLUGIN_VERSION,  # release contract marker: , "1.2.3")
)
class MarketWatcherPlugin(Star):
    """M3 market checks with manual commands and fixed-delay scheduling."""

    def __init__(self, context: Context, config: AstrBotConfig) -> None:
        super().__init__(context)
        self.config = config
        self._http: HttpClient | None = None
        self._store: JsonStateStore | None = None
        self._notifier: AstrBotNotifier | None = None
        self._ai_client: AstrBotAiClient | None = None
        self._ai_intro: AiIntroService | None = None
        self._service: MarketWatcherService | None = None
        self._scheduler: FixedDelayScheduler | None = None
        self._drain_scheduler: DrainScheduler | None = None
        self._runtime_config: RuntimeConfig | None = None

    async def initialize(self) -> None:
        normalized_handlers = normalize_plugin_handler_bindings(self)
        if normalized_handlers > 0:
            logger.info(
                "[MarketWatcher] normalized %s stale AstrBot handler bindings",
                normalized_handlers,
            )
        data_dir = Path(StarTools.get_data_dir("astrbot_plugin_market_watcher"))
        self._store = JsonStateStore(data_dir / "state.json")
        runtime = self._runtime()
        token = runtime.github_token
        headers = {"User-Agent": "astrbot-plugin-market-watcher"}
        base_http = AioHttpClient(
            timeout_seconds=runtime.request_timeout_seconds,
            default_headers=headers,
        )
        auth_http = GitHubAuthHttpClient(base_http, token)
        retrying_http = RetryingHttpClient(auth_http)
        github_gateway = GitHubGateway(retrying_http, auth_http)
        self._http = github_gateway
        fetchers = {
            SourceKind.MARKET: MarketFetcher(self._http),
            SourceKind.GITHUB_DISCOVERY: GitHubSearchFetcher(self._http),
        }
        self._notifier = self._new_notifier(runtime)
        log_renderer_diagnostic(logger.info, self, self._notifier, runtime)
        self._ai_client = AstrBotAiClient(
            self.context, timeout_seconds=runtime.ai_timeout_seconds
        )
        self._ai_intro = AiIntroService(self._ai_client)
        self._service = MarketWatcherService(
            store=self._store,
            fetchers=fetchers,
            notifier=self._notifier,
            github_gateway=github_gateway,
            github_metadata=GitHubMetadataService(
                self._http, github_gateway, clock=lambda: self._service_clock()
            ),
            ai_intro=self._ai_intro,
            observer=self._observe_run,
            wake_drain=self._wake_drain,
        )
        service = self._service
        migration = await service.prepare_migration()
        if service.stopping:
            return
        if migration["quarantined_batches"] > 0:
            logger.warning(
                "[MarketWatcher] 旧生产队列已隔离保留，不会自动重放；"
                "请管理员审查备份后使用 marketwatch migration 查看，"
                "并明确选择 migration_release 或 migration_discard（批次数=%s）",
                migration["quarantined_batches"],
            )
        self._scheduler = FixedDelayScheduler(
            self._automatic_check,
            lambda: self._runtime().poll_interval_minutes * 60,
            on_error=lambda code: logger.error(
                "[MarketWatcher] scheduler error: %s", code
            ),
        )
        self._drain_scheduler = DrainScheduler(
            self._drain_callback,
            on_error=lambda code: logger.error(
                "[MarketWatcher] drain scheduler error: %s", code
            ),
        )
        if runtime.enabled:
            self._scheduler.start()
        # The drain scheduler always runs: overflow pages must be delivered
        # even when automatic checking is disabled.
        self._drain_scheduler.start()
        logger.info(
            "[MarketWatcher] M3 市场检查与 fixed-delay 调度已就绪 version=%s",
            PLUGIN_VERSION,
        )

    async def terminate(self) -> None:
        service = self._service
        if service is not None:
            service.stopping = True
        self._service = None
        self._store = None
        if self._drain_scheduler is not None:
            await self._drain_scheduler.stop()
            self._drain_scheduler = None
        if self._scheduler is not None:
            await self._scheduler.stop()
            self._scheduler = None
        if service is not None:
            # Manual commands aren't owned by either scheduler. Their writes
            # must finish before another instance can reuse the data directory.
            async with service.lock:
                pass
        if self._http is not None:
            await self._http.close()
            self._http = None
        self._notifier = None
        self._ai_intro = None
        self._ai_client = None
        logger.info("[MarketWatcher] 插件已停止")

    def _new_notifier(self, runtime: RuntimeConfig) -> AstrBotNotifier:
        renderer = getattr(self, "html_render", None)
        return AstrBotNotifier(
            self.context,
            html_render=renderer if callable(renderer) else None,
            image_render_timeout=runtime.image_render_timeout_seconds,
        )

    def _wake_drain(self) -> None:
        if self._drain_scheduler is not None:
            self._drain_scheduler.wake()

    async def _drain_callback(self) -> float | None:
        """Drain due outbox work and report seconds until the next due action."""
        if self._service is None:
            return None
        runtime = self._runtime()
        await self._service.drain_pending(
            max_images_per_delivery=runtime.max_images_per_delivery,
            image_send_interval_seconds=runtime.image_send_interval_seconds,
        )
        due = await self._service.next_outbox_due(
            max_images_per_delivery=runtime.max_images_per_delivery,
            image_send_interval_seconds=runtime.image_send_interval_seconds,
        )
        if due is None:
            return None
        now = self._service_clock()
        try:
            seconds = (parse_utc(due) - parse_utc(now)).total_seconds()
        except ValueError:
            return None
        return max(0.0, seconds)

    @filter.command_group("marketwatch")
    def marketwatch(self) -> None:
        """AstrBot 插件市场观察器命令组。"""

    @marketwatch.command("status")
    async def status(self, event: AstrMessageEvent, mode: str = ""):
        """查看状态概览；追加 text 获取完整纯文本诊断。"""
        store = self._store
        if store is None:
            yield event.plain_result("市场观察器尚未完成初始化。")
            return
        if mode not in {"", "text"}:
            yield event.plain_result(f"查看完整诊断：{DETAIL_COMMAND}").use_t2i(False)
            return
        runtime = self._runtime()
        enabled_sources = self._enabled_sources()
        try:
            state = await asyncio.to_thread(store.load)
            health = "正常"
            schema_version = str(state.schema_version)
            plugin_count = len(state.plugins)
            pending = count_pending(state)
            exhausted = count_exhausted(state)
            status_now = self._service_clock()
            throttled = count_throttled(
                state,
                now=status_now,
                max_images_per_delivery=runtime.max_images_per_delivery,
                image_send_interval_seconds=runtime.image_send_interval_seconds,
            )
            next_drain = (
                next_outbox_due_at(
                    state,
                    now=status_now,
                    max_images_per_delivery=runtime.max_images_per_delivery,
                    image_send_interval_seconds=runtime.image_send_interval_seconds,
                )
                or "无"
            )
            sources = state.sources
            github_remaining = state.github.rate_limit.remaining
            github_reset = state.github.rate_limit.reset_at or "未知"
            github_cache_count = len(state.github.repos)
            subscription_count = len(state.subscriptions)
            configured_targets, _ = validate_targets(runtime.push_targets)
            effective_targets, _ = merge_targets(
                runtime.push_targets, state.subscriptions
            )
            stored_report = state.last_run
        except (StateError, ValueError, OSError) as exc:
            state = None
            health = type(exc).__name__
            schema_version = "不可用"
            plugin_count = 0
            pending = exhausted = throttled = None
            next_drain = "不可用"
            sources = {}
            github_remaining = None
            github_reset = "未知"
            github_cache_count = 0
            subscription_count = 0
            configured_targets = []
            effective_targets = []
            stored_report = {}
        # A check can complete while load() is in the worker. Only the persisted
        # report belongs to the same snapshot as the queue and source counts.
        last = stored_status_report(stored_report)
        scheduler = self._scheduler.status if self._scheduler else None
        scheduler_text = (
            "disabled"
            if not runtime.enabled
            else "running"
            if self._scheduler is not None
            and self._scheduler.task is not None
            and not self._scheduler.task.done()
            else "stopped"
        )
        scheduler_success = scheduler.last_success_at if scheduler else None
        # A pre-delivery checkpoint also contains this unfinished run's source times.
        last_success = (
            latest_success(last, sources, enabled_sources)
            if last or not stored_report
            else "暂无记录"
        )
        renderer = getattr(self, "html_render", None)
        if not mode and state and runtime.enable_image_card and callable(renderer):
            request = build_status_request(
                scheduler_state=scheduler_text,
                last_success=last_success,
                enabled_sources=enabled_sources,
                sources=sources,
                pending=pending,
                throttled=throttled,
                exhausted=exhausted,
                previous_pending=last.targets_pending if last else None,
            )
            if await send_status_card(
                event,
                renderer,
                request,
                timeout=runtime.image_render_timeout_seconds,
                caption=DETAIL_COMMAND,
            ):
                return

        # The card never needs the costly per-field JSON sizes or the full report.
        state_diagnostics = (
            await asyncio.to_thread(collect_state_diagnostics, state, store.path)
            if state
            else unavailable_state_diagnostics(store.path)
        )
        last_text = last.to_chinese() if last else "暂无运行报告"
        attempt = self._service.last_report if self._service else None
        if attempt and attempt.status in {
            "state_error",
            "state_save_failed",
            "delivery_state_save_failed",
        }:
            last_text += (
                "\n\n最近一次检查失败（内存诊断，未计入历史报告）"
                f"\n- 状态：{attempt.status}"
                f"\n- 错误类别：{attempt.error_code or '未知'}"
                "\n- 本次投递目标数：未统计"
            )
        scheduler_error = (
            scheduler.last_error_code
            if scheduler and scheduler.last_error_code
            else "无"
        )
        drain_scheduler = (
            self._drain_scheduler.status if self._drain_scheduler else None
        )
        drain_scheduler_text = (
            "running"
            if self._drain_scheduler is not None
            and self._drain_scheduler.task is not None
            and not self._drain_scheduler.task.done()
            else "stopped"
        )
        drain_error = (
            drain_scheduler.last_error_code
            if drain_scheduler and drain_scheduler.last_error_code
            else "无"
        )
        github_remaining_text = (
            str(github_remaining) if github_remaining is not None else "未知"
        )
        result = event.plain_result(
            format_status(
                runtime=runtime,
                enabled_sources=enabled_sources,
                scheduler_state=scheduler_text,
                scheduler_last_attempt=scheduler.last_attempt_at if scheduler else None,
                scheduler_last_success=scheduler_success,
                last_success=last_success,
                scheduler_error=scheduler_error,
                drain_scheduler_state=drain_scheduler_text,
                drain_last_attempt=(
                    drain_scheduler.last_attempt_at if drain_scheduler else None
                ),
                drain_last_success=(
                    drain_scheduler.last_success_at if drain_scheduler else None
                ),
                drain_error=drain_error,
                service_busy=bool(self._service and self._service.lock.locked()),
                health=health,
                schema_version=schema_version,
                plugin_count=plugin_count,
                source_states=format_source_states(sources) if state else "不可用",
                github_remaining=github_remaining_text,
                github_reset=github_reset,
                github_cache_count=github_cache_count,
                configured_target_count=len(configured_targets),
                subscription_count=subscription_count,
                effective_target_count=len(effective_targets),
                pending=pending,
                exhausted=exhausted,
                throttled=throttled,
                next_drain=next_drain,
                last_text=last_text,
                plugin_version=PLUGIN_VERSION,
                state_diagnostics=state_diagnostics,
            )
        )
        yield result.use_t2i(False).use_markdown(False)

    @marketwatch.command("migration")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def migration(self, event: AstrMessageEvent):
        if self._service is None:
            yield event.plain_result("市场观察器尚未完成初始化。")
            return
        try:
            status = await self._service.migration_status()
        except (StateError, OSError, ValueError):
            yield event.plain_result("迁移状态不可用，请检查状态文件。")
            return
        yield event.plain_result(
            f"隔离旧批次：{status['quarantined_batches']}\n"
            f"Cloud 静默基线待建立：{'是' if status['baseline_pending'] else '否'}\n"
            "旧队列不会自动重放。审查备份后，管理员可明确选择 "
            "migration_release 恢复或 migration_discard 丢弃隔离队列；"
            "只影响隔离批次，保留已发送状态。"
        )

    @marketwatch.command("migration_release")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def migration_release(self, event: AstrMessageEvent):
        async for result in self._resolve_migration(event, action="release"):
            yield result

    @marketwatch.command("migration_discard")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def migration_discard(self, event: AstrMessageEvent):
        async for result in self._resolve_migration(event, action="discard"):
            yield result

    async def _resolve_migration(self, event: AstrMessageEvent, *, action: str):
        if self._service is None:
            yield event.plain_result("市场观察器尚未完成初始化。")
            return
        try:
            status = await self._service.resolve_legacy_outbox(action)
        except (StateError, OSError, ValueError):
            yield event.plain_result("旧队列处置失败，未确认成功；请检查状态文件。")
            return
        outcome = "恢复投递" if action == "release" else "丢弃未发送投递"
        yield event.plain_result(
            f"已明确选择{outcome}，仅处理隔离批次并保留已发送状态。\n"
            f"剩余隔离批次：{status['quarantined_batches']}"
        )

    @marketwatch.command("check")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def check(self, event: AstrMessageEvent):
        if self._service is None:
            yield event.plain_result("市场观察器尚未完成初始化。")
            return
        runtime = self._runtime()
        report = await self._service.check(
            enabled_sources=self._enabled_sources(),
            push_targets=runtime.push_targets,
            max_items_per_push=runtime.max_items_per_push,
            include_star_count=runtime.include_star_count,
            enable_ai_summary=runtime.enable_ai_summary,
            llm_provider_id=runtime.llm_provider_id,
            provider_origin=event.unified_msg_origin,
            enable_image_card=runtime.enable_image_card,
            image_card_max_items=runtime.image_card_max_items,
            max_images_per_delivery=runtime.max_images_per_delivery,
            image_send_interval_seconds=runtime.image_send_interval_seconds,
        )
        yield event.plain_result(report.to_chinese())

    @marketwatch.command("test-push")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def test_push(self, event: AstrMessageEvent):
        if event.is_private_chat():
            yield event.plain_result("主动推送测试仅可在群聊中使用。")
            return
        if self._notifier is None:
            yield event.plain_result("市场观察器尚未完成初始化。")
            return
        runtime = self._runtime()
        # The production notifier may still hold a rendered card for other targets.
        notifier = self._new_notifier(runtime)
        logger.info(
            "[MarketWatcher] test-push diagnostic"
            " instance_marker=%x notifier_marker=%x runtime_marker=%x image_card=%s"
            " plugin_callable=%s notifier_callable=%s condition=%s"
            " notifier_present=%s service_present=%s",
            id(self),
            id(notifier),
            id(runtime),
            runtime.enable_image_card,
            callable(getattr(self, "html_render", None)),
            callable(notifier.html_render),
            runtime.enable_image_card and notifier.html_render is not None,
            self._notifier is not None,
            self._service is not None,
        )
        result = await run_push_diagnostic(
            notifier,
            target=event.unified_msg_origin,
            enable_image_card=runtime.enable_image_card,
        )
        yield event.plain_result(result)

    @marketwatch.command("test-outbox-prepare")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def test_outbox_prepare(self, event: AstrMessageEvent):
        if event.is_private_chat():
            yield event.plain_result("出站箱跨重启诊断仅可在群聊中使用。")
            return
        if self._service is None:
            yield event.plain_result("市场观察器尚未完成初始化。")
            return
        try:
            counts = await self._service.prepare_outbox_diagnostic(
                event.unified_msg_origin
            )
        except (StateError, OSError, ValueError):
            yield event.plain_result(
                "出站箱诊断准备失败（错误类别：outbox_diagnostic_state_error）。"
            )
            return
        yield event.plain_result(
            "出站箱跨重启诊断已准备并进入长期 hold；"
            "必须显式执行 deliver 或 cleanup。\n"
            f"{_format_outbox_diagnostic_counts(counts)}"
        )

    @marketwatch.command("test-outbox-status")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def test_outbox_status(self, event: AstrMessageEvent):
        if event.is_private_chat():
            yield event.plain_result("出站箱跨重启诊断仅可在群聊中使用。")
            return
        if self._service is None:
            yield event.plain_result("市场观察器尚未完成初始化。")
            return
        try:
            counts = await self._service.outbox_diagnostic_status()
        except (StateError, OSError, ValueError):
            yield event.plain_result(
                "出站箱诊断状态不可用（错误类别：outbox_diagnostic_state_error）。"
            )
            return
        yield event.plain_result(_format_outbox_diagnostic_counts(counts))

    @marketwatch.command("test-outbox-deliver")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def test_outbox_deliver(self, event: AstrMessageEvent):
        if event.is_private_chat():
            yield event.plain_result("出站箱跨重启诊断仅可在群聊中使用。")
            return
        if self._service is None:
            yield event.plain_result("市场观察器尚未完成初始化。")
            return
        runtime = self._runtime()
        try:
            counts = await self._service.deliver_outbox_diagnostic(
                max_images_per_delivery=runtime.max_images_per_delivery,
                image_send_interval_seconds=runtime.image_send_interval_seconds,
            )
        except (StateError, OSError, ValueError):
            yield event.plain_result(
                "出站箱诊断投递失败（错误类别：outbox_diagnostic_state_error）。"
            )
            return
        yield event.plain_result(
            "已解除诊断 hold 并调用生产 outbox 投递链路；"
            "其他已到期真实 pending 也可能同时处理。\n"
            f"{_format_outbox_diagnostic_counts(counts)}"
        )

    @marketwatch.command("test-outbox-cleanup")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def test_outbox_cleanup(self, event: AstrMessageEvent):
        if event.is_private_chat():
            yield event.plain_result("出站箱跨重启诊断仅可在群聊中使用。")
            return
        if self._service is None:
            yield event.plain_result("市场观察器尚未完成初始化。")
            return
        try:
            counts = await self._service.cleanup_outbox_diagnostic()
        except (StateError, OSError, ValueError):
            yield event.plain_result(
                "出站箱诊断清理失败（错误类别：outbox_diagnostic_state_error）。"
            )
            return
        yield event.plain_result(
            f"出站箱诊断记录已清理。\n{_format_outbox_diagnostic_counts(counts)}"
        )

    @marketwatch.command("test-ai")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def test_ai(self, event: AstrMessageEvent):
        if event.is_private_chat():
            yield event.plain_result("AI Provider 测试仅可在群聊中使用。")
            return
        if self._ai_intro is None:
            yield event.plain_result("市场观察器尚未完成初始化。")
            return
        runtime = self._runtime()
        result = await self._ai_intro.diagnose(
            provider_id=runtime.llm_provider_id,
            provider_origin=event.unified_msg_origin,
        )
        if result.status == "success" and result.intro:
            yield event.plain_result(
                f"真实 Provider 调用成功。安全导语：{result.intro}"
            )
            return
        error_code = result.error_code or "ai_fallback"
        yield event.plain_result(
            f"真实 Provider 调用未成功（错误类别：{error_code}），"
            f"已回退纯事实模板：{AI_DIAGNOSTIC_FACTS}"
        )

    @marketwatch.command("test-github")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def test_github(self, event: AstrMessageEvent):
        if event.is_private_chat():
            yield event.plain_result("GitHub API 测试仅可在群聊中使用。")
            return
        runtime = self._runtime()
        result = await run_github_diagnostic(
            token=runtime.github_token,
            timeout_seconds=runtime.request_timeout_seconds,
        )
        yield event.plain_result(format_github_diagnostic(result))

    @marketwatch.command("subscribe")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def subscribe(self, event: AstrMessageEvent):
        if self._store is None:
            yield event.plain_result("市场观察器尚未完成初始化。")
            return
        try:
            result = await self._change_subscription(event, subscribe=True)
        except (StateError, OSError, ValueError):
            yield event.plain_result("群订阅状态不可用或保存失败，请检查状态文件。")
            return
        messages = {
            "private_chat": "群订阅命令仅可在群聊中使用。",
            "invalid_origin": "无法识别当前群会话，请稍后重试。",
            "already_subscribed": "当前群已订阅市场变化通知。",
            "subscribed": "当前群已成功订阅市场变化通知。",
        }
        yield event.plain_result(messages[result])

    @marketwatch.command("unsubscribe")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def unsubscribe(self, event: AstrMessageEvent):
        if self._store is None:
            yield event.plain_result("市场观察器尚未完成初始化。")
            return
        try:
            result = await self._change_subscription(event, subscribe=False)
        except (StateError, OSError, ValueError):
            yield event.plain_result("群订阅状态不可用或保存失败，请检查状态文件。")
            return
        messages = {
            "private_chat": "群订阅命令仅可在群聊中使用。",
            "invalid_origin": "无法识别当前群会话，请稍后重试。",
            "already_unsubscribed": "当前群尚未订阅市场变化通知。",
            "unsubscribed": "当前群已取消市场变化订阅。",
        }
        yield event.plain_result(messages[result])

    @marketwatch.command("subscriptions")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def subscriptions(self, event: AstrMessageEvent):
        if self._store is None:
            yield event.plain_result("市场观察器尚未完成初始化。")
            return
        if event.is_private_chat():
            yield event.plain_result("群订阅命令仅可在群聊中使用。")
            return
        try:
            total, current = await self._subscription_snapshot(event)
        except (StateError, OSError, ValueError):
            yield event.plain_result("群订阅状态不可用，请检查状态文件。")
            return
        current_text = "已订阅" if current else "未订阅"
        yield event.plain_result(f"群订阅总数：{total}\n当前群：{current_text}")

    async def _change_subscription(
        self, event: AstrMessageEvent, *, subscribe: bool
    ) -> str:
        service = self._service
        if service is None:
            raise StateError("service is not initialized")
        async with service.operation():
            return update_subscription(service.store, event, subscribe=subscribe)

    async def _subscription_snapshot(
        self, event: AstrMessageEvent
    ) -> tuple[int, bool | None]:
        service = self._service
        if service is None:
            raise StateError("service is not initialized")
        async with service.operation():
            return subscription_status(service.store, event)

    def _enabled_sources(self) -> set[SourceKind]:
        mapping = {
            "source_market_api": SourceKind.MARKET,
            "source_github_discovery": SourceKind.GITHUB_DISCOVERY,
        }
        return {
            kind
            for key, kind in mapping.items()
            if type(self.config.get(key, False)) is bool and self.config.get(key, False)
        }

    async def _automatic_check(self) -> RunReport:
        if self._service is None:
            return RunReport(
                status="state_error",
                started_at=self._service_clock(),
                error_code="service_not_initialized",
            )
        runtime = self._runtime()
        report = await self._service.check(
            enabled_sources=self._enabled_sources(),
            push_targets=runtime.push_targets,
            max_items_per_push=runtime.max_items_per_push,
            include_star_count=runtime.include_star_count,
            enable_ai_summary=runtime.enable_ai_summary,
            llm_provider_id=runtime.llm_provider_id,
            enable_image_card=runtime.enable_image_card,
            image_card_max_items=runtime.image_card_max_items,
            max_images_per_delivery=runtime.max_images_per_delivery,
            image_send_interval_seconds=runtime.image_send_interval_seconds,
        )
        return report

    def _runtime(self) -> RuntimeConfig:
        self._runtime_config = parse_runtime_config(self.config)
        return self._runtime_config

    @staticmethod
    def _observe_run(payload: dict) -> None:
        logger.info(
            "[MarketWatcher] run=%s phase=%s duration_ms=%s events=%s "
            "sources_ok=%s sources_failed=%s error_code=%s source_errors=%s",
            payload.get("run_id"),
            payload.get("phase"),
            payload.get("duration_ms"),
            payload.get("events"),
            payload.get("sources_succeeded"),
            payload.get("sources_failed"),
            payload.get("error_code"),
            payload.get("source_errors"),
        )

    @staticmethod
    def _service_clock() -> str:
        if __package__:
            from .market_watcher.normalize import utc_now
        else:
            from market_watcher.normalize import utc_now

        return utc_now()


def _format_outbox_diagnostic_counts(counts: dict[str, int]) -> str:
    return (
        "Market Watcher 出站箱跨重启诊断\n"
        f"- count={counts['count']}\n"
        f"- pending={counts['pending']}\n"
        f"- failed={counts['failed']}\n"
        f"- sent={counts['sent']}\n"
        f"- exhausted={counts['exhausted']}"
    )
