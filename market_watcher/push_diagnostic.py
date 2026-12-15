"""One-shot push diagnostics, independent of the production outbox."""

from __future__ import annotations

from collections.abc import Callable

from .astrbot_adapter import AstrBotNotifier
from .card_renderer import build_card_payload
from .config import RuntimeConfig
from .models import (
    ChangeEvent,
    ChangeKind,
    DeliveryBatch,
    PluginRecord,
    SourceEvidence,
    SourceKind,
)
from .normalize import utc_now

_MESSAGE = (
    "【Market Watcher】主动推送测试：如果你看到此消息，当前会话的主动消息链路可用。"
)


def log_renderer_diagnostic(
    info: Callable[..., None],
    plugin: object,
    notifier: AstrBotNotifier,
    runtime: RuntimeConfig,
) -> None:
    """Observe alternate renderer locations without using them for delivery."""
    try:
        from astrbot.api import html_renderer
    except ImportError:
        api_callable = False
    else:
        api_callable = callable(getattr(html_renderer, "render_custom_template", None))
    owner = next(
        (
            f"{cls.__module__}.{cls.__qualname__}"
            for cls in type(plugin).__mro__
            if "html_render" in cls.__dict__
        ),
        "none",
    )
    info(
        "[MarketWatcher] renderer diagnostic"
        " instance_marker=%x notifier_marker=%x runtime_marker=%x image_card=%s"
        " plugin_callable=%s context_callable=%s api_callable=%s owner=%s"
        " plugin_type=%s context_type=%s notifier_callable=%s",
        id(plugin),
        id(notifier),
        id(runtime),
        runtime.enable_image_card,
        callable(getattr(plugin, "html_render", None)),
        callable(getattr(notifier.context, "html_render", None)),
        api_callable,
        owner,
        type(plugin).__name__,
        type(notifier.context).__name__,
        callable(notifier.html_render),
    )


def _diagnostic_batch() -> DeliveryBatch:
    now = utc_now()
    record = PluginRecord(
        canonical_id="github:owner/test-plugin",
        name="test-plugin",
        display_name="测试插件",
        description="Market Watcher 图片卡片链路诊断。",
        version="1.0.0",
        author="测试作者",
        stars=42,
        evidence=(
            SourceEvidence(
                SourceKind.MARKET,
                "test-plugin",
                "https://github.com/owner/test-plugin",
                now,
            ),
        ),
    )
    event = ChangeEvent(
        event_id="test-push:discovered:1",
        kind=ChangeKind.DISCOVERED,
        canonical_id=record.canonical_id,
        current=record,
        previous=None,
        changed_fields=(),
        detected_at=now,
    )
    return DeliveryBatch(
        batch_id="test-push-card",
        event_ids=(event.event_id,),
        message=_MESSAGE,
        created_at=now,
        targets={},
        card_payload=build_card_payload(
            [event],
            intro="Market Watcher 主动推送测试 — 图片卡片链路诊断。",
            batch_index=1,
            batch_total=1,
            total_items=1,
        ),
    )


async def run_push_diagnostic(
    notifier: AstrBotNotifier, *, target: str, enable_image_card: bool
) -> str:
    """Prepare and send using a notifier owned solely by this invocation."""
    use_card = enable_image_card and notifier.html_render is not None
    mode = "text_fallback" if use_card else "text"
    try:
        if use_card:
            await notifier.prepare(_diagnostic_batch())
        success, error_code = await notifier.send(target, _MESSAGE)
        mode = notifier.last_delivery_mode or mode
    except Exception:
        success, error_code = False, "delivery_exception"
    finally:
        notifier.clear_prepared()
    if success:
        return f"Market Watcher 主动推送测试已发送（模式：{mode}）。"
    if error_code not in {
        "astrbot_send_exception",
        "astrbot_send_false",
        "delivery_exception",
    }:
        error_code = "delivery_failed"
    return f"Market Watcher 主动推送测试失败（错误类别：{error_code}，模式：{mode}）。"
