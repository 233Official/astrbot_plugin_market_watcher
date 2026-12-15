"""Pure local status rendering and safe state diagnostics."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import RuntimeConfig
from .models import DeliveryStatus, RunReport, SourceKind, SourceState, WatcherState
from .outbox import parse_utc

_STATE_BYTE_FIELDS = (
    "sources",
    "plugins",
    "github",
    "outbox",
    "id_aliases",
    "image_delivery_windows",
)
_STATE_COUNT_FIELDS = (
    "source_observations",
    "snapshots",
    "snapshot_observations",
    "plugins",
    "github_repos",
    "outbox_batches",
    "pending_targets",
    "aliases",
    "image_windows",
)
_SAFE_ERROR_CODE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")


@dataclass(frozen=True, slots=True)
class StateDiagnostics:
    """Safe, non-content state size and count diagnostics."""

    state_file_bytes: int | None
    field_bytes: dict[str, int] = field(default_factory=dict)
    counts: dict[str, int] = field(default_factory=dict)
    available: bool = True
    compacted_exhausted: int = 0


def compact_json_bytes(value: Any) -> int:
    """Return compact UTF-8 JSON size without exposing the serialized value."""
    return len(
        json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    )


def collect_state_diagnostics(
    state: WatcherState, state_path: Path | None = None
) -> StateDiagnostics:
    """Collect safe state metrics with one in-memory ``to_dict`` traversal.

    The returned byte sizes are calculated per top-level serialized field.  No
    serialized content is returned, logged, or rendered by this module.
    """
    disk_bytes = _state_file_bytes(state_path)
    try:
        data = state.to_dict()
        field_bytes = {
            key: compact_json_bytes(value) for key, value in sorted(data.items())
        }
        counts = {
            "source_observations": sum(
                len(source.observations) for source in state.sources.values()
            ),
            "snapshots": sum(
                len(source.snapshots) for source in state.sources.values()
            ),
            "snapshot_observations": sum(
                len(snapshot.observations)
                for source in state.sources.values()
                for snapshot in source.snapshots.values()
            ),
            "plugins": len(state.plugins),
            "github_repos": len(state.github.repos),
            "outbox_batches": len(state.outbox),
            "pending_targets": sum(
                target.status in {DeliveryStatus.PENDING, DeliveryStatus.FAILED}
                for batch in state.outbox.values()
                for target in batch.targets.values()
            ),
            "aliases": len(state.id_aliases),
            "image_windows": len(state.image_delivery_windows),
        }
    except Exception:
        return StateDiagnostics(
            state_file_bytes=disk_bytes,
            available=False,
        )
    return StateDiagnostics(
        state_file_bytes=disk_bytes,
        field_bytes=field_bytes,
        counts=counts,
        compacted_exhausted=state.compacted_exhausted,
    )


def unavailable_state_diagnostics(state_path: Path | None = None) -> StateDiagnostics:
    """Return a non-throwing fallback when state metrics cannot be collected."""
    return StateDiagnostics(
        state_file_bytes=_state_file_bytes(state_path),
        available=False,
    )


def _timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return parse_utc(value).astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def latest_success(
    report: RunReport | None,
    sources: dict[str, SourceState],
    enabled_sources: set[SourceKind],
) -> str:
    """A successful scheduler tick alone does not imply a source was checked."""
    times = [
        _timestamp(source.last_success_at)
        for key, source in sources.items()
        if key in enabled_sources
    ]
    if report and report.status in {"success", "partial"} and report.sources_succeeded:
        times.append(_timestamp(report.finished_at))
    latest = max((value for value in times if value is not None), default=None)
    return latest.strftime("%Y-%m-%d %H:%M UTC") if latest else "暂无记录"


def _status_code(value: object) -> str:
    # Status is public. Unlike internal logs, don't admit UMO separators or IDs.
    if value is None:
        return "none"
    if isinstance(value, str) and re.fullmatch(r"[a-z][a-z_]{0,63}", value):
        return value
    return "invalid"


def stored_status_report(data: dict[str, Any]) -> RunReport | None:
    """last_run is an untyped JSON object, not a validated RunReport."""
    if not data:
        return None
    try:
        report = RunReport(**data)
    except TypeError:
        return None
    if report.status not in ("success", "partial", "failed"):
        return None
    # The pre-delivery checkpoint already has a status, but no completion time.
    if _timestamp(report.finished_at) is None:
        return None
    if type(data.get("targets_pending")) is not int:
        return None
    if not isinstance(report.phase_durations_ms, dict):
        return None
    for key, value in data.items():
        if key in {"started_at", "finished_at", "run_id", "busy"}:
            continue
        if key == "phase_durations_ms":
            continue
        if key in {"status", "ai_status"} or key.endswith("error_code"):
            if _status_code(value) == "invalid":
                return None
        elif value is not None and (type(value) is not int or value < 0):
            return None
    if any(
        _status_code(phase) == "invalid" or type(duration) is not int
        for phase, duration in report.phase_durations_ms.items()
    ):
        return None
    return report


def format_source_states(sources: dict[str, SourceState]) -> str:
    """Render per-source status using only controlled state fields."""
    entries: list[str] = []
    for key, source in sorted(sources.items(), key=lambda item: str(item[0])):
        source_key = _source_key(key)
        if source_key is None:
            continue
        success = source.last_success_at
        entries.append(
            f"{source_key}:complete={'yes' if source.complete else 'no'},"
            f"failed={'no' if source.complete else 'yes'},"
            f"error_code={_status_code(source.error_code)},"
            f"last_success_at={success if _timestamp(success) else 'none'},"
            f"observations={len(source.observations)},"
            f"snapshots={len(source.snapshots)}"
        )
    return "; ".join(entries) or "暂无"


def format_source_errors(sources: dict[str, SourceState]) -> str:
    """Render only ``SourceKind`` keys and safe ``error_code`` values."""
    entries: list[str] = []
    for key, source in sorted(sources.items(), key=lambda item: str(item[0])):
        source_key = _source_key(key)
        if source_key is None:
            continue
        entries.append(f"{source_key}:{_safe_error_code(source.error_code)}")
    return ", ".join(entries)


def _source_key(value: object) -> str | None:
    try:
        return SourceKind(value).value
    except (TypeError, ValueError):
        return None


def _safe_error_code(value: object) -> str:
    if value is None:
        return "none"
    if type(value) is str and _SAFE_ERROR_CODE.fullmatch(value):
        return value
    return "invalid"


def _state_file_bytes(path: Path | None) -> int | None:
    if path is None:
        return None
    try:
        if not path.exists():
            return 0
        return path.stat().st_size
    except FileNotFoundError:
        return 0
    except OSError:
        return None


def _format_state_field_bytes(diagnostics: StateDiagnostics) -> str:
    if not diagnostics.available or not diagnostics.field_bytes:
        return "unavailable"
    return ", ".join(
        f"{key}={diagnostics.field_bytes.get(key, 'unavailable')}"
        for key in _STATE_BYTE_FIELDS
    )


def _format_state_counts(diagnostics: StateDiagnostics) -> str:
    if not diagnostics.available or not diagnostics.counts:
        return "unavailable"
    return ", ".join(
        f"{key}={diagnostics.counts.get(key, 'unavailable')}"
        for key in _STATE_COUNT_FIELDS
    )


def format_status(
    *,
    runtime: RuntimeConfig,
    enabled_sources: set[SourceKind],
    scheduler_state: str,
    scheduler_last_attempt: str | None,
    scheduler_last_success: str | None,
    scheduler_error: str,
    drain_scheduler_state: str,
    drain_last_attempt: str | None,
    drain_last_success: str | None,
    drain_error: str,
    service_busy: bool,
    health: str,
    schema_version: str,
    plugin_count: int,
    source_states: str,
    github_remaining: str,
    github_reset: str,
    github_cache_count: int,
    configured_target_count: int,
    subscription_count: int,
    effective_target_count: int,
    pending: int | None,
    exhausted: int | None,
    throttled: int | None,
    next_drain: str,
    last_text: str,
    last_success: str = "暂无记录",
    plugin_version: str = "unknown",
    state_diagnostics: StateDiagnostics | None = None,
) -> str:
    """Render status without exposing configured target or token values."""
    source_flags = {
        SourceKind.MARKET: "market",
        SourceKind.GITHUB_DISCOVERY: "github_discovery",
    }
    switches = ", ".join(
        f"{label}={'enabled' if kind in enabled_sources else 'disabled'}"
        for kind, label in source_flags.items()
    )
    image_card = (
        f"图片卡片：{'enabled' if runtime.enable_image_card else 'disabled'}"
        f"（超时：{runtime.image_render_timeout_seconds}s"
        f"，单图事件数：{runtime.image_card_max_items}"
        f"，每窗口上限：{runtime.max_images_per_delivery}"
        f"，发送间隔：{runtime.image_send_interval_seconds}s）"
    )
    drain_status = (
        f"出站箱调度：{drain_scheduler_state}"
        f"（上次尝试：{drain_last_attempt or '无'}，"
        f"上次成功：{drain_last_success or '无'}，"
        f"错误：{drain_error}）"
    )
    diagnostics = state_diagnostics or StateDiagnostics(
        state_file_bytes=None,
        available=False,
    )
    state_file_bytes = (
        str(diagnostics.state_file_bytes)
        if diagnostics.state_file_bytes is not None
        else "unknown"
    )
    return "\n".join(
        (
            "AstrBot 插件市场观察器",
            f"- 插件版本：{plugin_version}",
            f"- 配置启用：{'enabled' if runtime.enabled else 'disabled'}",
            f"- 自动检查调度：{scheduler_state}",
            f"- {drain_status}",
            f"- 服务忙碌：{'yes' if service_busy else 'no'}",
            f"- 轮询间隔：{runtime.poll_interval_minutes} 分钟",
            f"- 检查调度上次尝试：{scheduler_last_attempt or '无'}",
            f"- 检查调度上次成功：{scheduler_last_success or '无'}",
            f"- 最近成功检查：{last_success}",
            f"- 检查调度错误：{scheduler_error}",
            f"- 状态健康：{health}",
            f"- 状态 schema_version：{schema_version}",
            f"- 插件记录：{plugin_count}",
            f"- 来源开关：{switches}",
            f"- 来源状态：{source_states}",
            f"- 状态文件磁盘 bytes：{state_file_bytes}",
            f"- 状态字段 JSON bytes：{_format_state_field_bytes(diagnostics)}",
            f"- 状态计数：{_format_state_counts(diagnostics)}",
            f"- GitHub Token：{'已配置' if runtime.github_token else '未配置'}",
            f"- 配置目标数：{configured_target_count}",
            f"- 群订阅数：{subscription_count}",
            f"- 本轮有效目标数：{effective_target_count}",
            f"- GitHub 剩余/重置：{github_remaining}/"
            f"{github_reset if _timestamp(github_reset) else '未知'}",
            f"- GitHub 缓存：{github_cache_count}",
            f"- {image_card}",
            "\n当前队列",
            f"- 待投递目标：{pending if pending is not None else '未知'}",
            f"- 窗口节流目标：{throttled if throttled is not None else '未知'}",
            f"- 下次出站箱投递：{next_drain}",
            f"- 永久失败目标：{exhausted if exhausted is not None else '未知'}",
            "- 已压缩生产批次累计耗尽："
            f"{diagnostics.compacted_exhausted if diagnostics.available else '未知'}",
            "\n上次检查报告（历史数据，不代表当前队列）",
            last_text,
        )
    )
