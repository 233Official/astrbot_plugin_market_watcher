"""Deterministic Chinese fact summaries without AI dependencies."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterator
from os.path import commonprefix
from urllib.parse import urlsplit

from .models import ChangeEvent, ChangeKind, SourceKind

MAX_MESSAGE_LENGTH = 3500

SOURCE_NAMES = {
    SourceKind.MARKET: "AstrBot 市场",
    SourceKind.GITHUB_DISCOVERY: "GitHub 补充发现",
}
FIELD_NAMES = {
    "display_name": "展示名",
    "description": "用途描述",
    "name": "插件名",
    "tags": "标签",
    "author": "作者",
    "version": "版本",
    "repo_url": "仓库地址",
    "astrbot_version": "AstrBot 兼容版本",
    "platforms": "支持平台",
    "market_status": "市场状态",
    "archived": "仓库归档状态",
}


def chunk_events(events: list[ChangeEvent], max_items: int) -> list[list[ChangeEvent]]:
    size = max(1, max_items)
    return [events[index : index + size] for index in range(0, len(events), size)]


def render_summary(
    events: list[ChangeEvent],
    batch_index: int,
    batch_total: int,
    *,
    total_items: int | None = None,
) -> str:
    header = (
        "AstrBot 插件市场变化\n"
        f"第 {batch_index}/{batch_total} 批，共 {total_items or len(events)} 项"
    )
    if not events:
        return header

    # Include both newlines in each item's share. Even at the text limit of
    # 50 items, each event has room for its kind and a recognizable title.
    available = MAX_MESSAGE_LENGTH - len(header)
    share = available // len(events)
    # Compare titles and identities at the same width across change kinds.
    title_budget = share - len("\n\n- 【实质更新】")
    titles = []
    prefixes = []
    for event in events:
        record = event.current
        kind = "新增" if event.kind is ChangeKind.DISCOVERED else "实质更新"
        prefix = f"\n\n- 【{kind}】"
        limit = min(80, title_budget)
        if limit < 1:
            raise ValueError("Too many events for one summary")
        titles.append(
            _safe_text(record.display_name or record.name, limit, keep_tail=True)
        )
        prefixes.append(prefix)

    counts = Counter(titles)
    for index, event in enumerate(events):
        title = titles[index]
        if counts[title] > 1:
            limit = title_budget
            identity = _safe_text(event.canonical_id, limit, keep_tail=True)
            titles[index] = (
                f"{title} ({identity})"
                if len(title) + len(identity) + 3 <= limit
                else identity
            )

    # Show the differing middle of long IDs, not just their common ends.
    # Number the page too if sanitization or this excerpt still collides.
    for title, count in Counter(titles).items():
        if count < 2:
            continue
        indexes = [i for i, value in enumerate(titles) if value == title]
        ids = [events[i].canonical_id for i in indexes]
        start = len(commonprefix(ids))
        for i, identity in zip(indexes, ids, strict=True):
            hint = _safe_text(identity[start : start + 16], 16)
            limit = title_budget - len(hint) - 3
            titles[i] = f"{_safe_text(identity, limit, keep_tail=True)} ({hint})"
    number_items = len(set(titles)) != len(titles)
    parts = [header]
    for index, event in enumerate(events):
        prefix = prefixes[index]
        title = titles[index]
        if number_items:
            ordinal = f"{index + 1}. "
            limit = share - len(prefix) - len(ordinal)
            title = ordinal + _safe_text(title, limit, keep_tail=True)
        budget = available // (len(events) - index)
        heading = prefix + title
        parts.append(heading)
        available -= len(heading)
        budget -= len(heading)
        for line in _details(event, budget):
            if len(line) > budget:
                continue
            parts.append(line)
            available -= len(line)
            budget -= len(line)
            if not budget:
                break
    return "".join(parts)


def _details(event: ChangeEvent, budget: int) -> Iterator[str]:
    record = event.current
    if record.version:
        version = f"\n  版本：{_safe_text(record.version, 40)}"
        yield version
        budget -= len(version)
    description_limit = min(240, budget - len("\n  用途："))
    if record.description and description_limit > 1:
        yield f"\n  用途：{_safe_text(record.description, description_limit)}"
    if record.github_metadata_status != "disabled":
        if record.stars is None:
            yield "\n  Star：未知"
        elif record.github_metadata_fetched_at:
            stale = (
                "，stale"
                if record.github_metadata_status not in {"fresh", "ok"}
                else ""
            )
            yield (
                f"\n  Star：{record.stars}（缓存于 "
                f"{record.github_metadata_fetched_at}{stale}）"
            )
        else:
            yield f"\n  Star（当前或缓存值）：{record.stars}"
    if event.changed_fields:
        changed = [FIELD_NAMES.get(item, item) for item in event.changed_fields]
        yield f"\n  变化字段：{', '.join(changed)}"
    sources = sorted({SOURCE_NAMES[item.source_kind] for item in record.evidence})
    if sources:
        yield f"\n  来源：{', '.join(sources)}"
    for evidence in record.evidence:
        link = _safe_url(evidence.source_url)
        if link:
            yield f"\n  链接：{link}"
            break


def _safe_text(value: str, limit: int, *, keep_tail: bool = False) -> str:
    value = re.sub(r"[\x00-\x1f\x7f]+", " ", str(value))
    value = re.sub(r"\s+", " ", value).strip()
    translations = str.maketrans(
        {"@": "＠", "[": "［", "]": "］", "`": "ˋ", "*": "＊", "_": "＿"}
    )
    value = value.translate(translations)
    if value.startswith(("-", "+", ">", "#")):
        value = "·" + value[1:]
    value = value or "未命名插件"
    if len(value) <= limit:
        return value
    if keep_tail and limit >= 3:
        tail = (limit - 1) // 2
        return value[: limit - tail - 1].rstrip() + "…" + value[-tail:]
    return value[: limit - 1].rstrip() + "…"


def _safe_url(value: str) -> str | None:
    value = re.sub(r"[\x00-\x20\x7f]+", "", str(value))[:500]
    parsed = urlsplit(value)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        return None
    return (
        value.replace("@", "%40")
        .replace("[", "%5B")
        .replace("]", "%5D")
        .replace("`", "%60")
        .replace("*", "%2A")
        .replace("_", "%5F")
    )
