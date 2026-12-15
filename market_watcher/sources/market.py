"""AstrBot Cloud market feed, the sole source of market facts."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import replace
from typing import Any

from ..detect import UPDATE_FIELDS
from ..errors import classify_exception
from ..http import HttpClient, HttpResponse
from ..merge import previous_field_record
from ..models import FetchResult, SourceKind, SourceObservation, SourceState
from ..normalize import (
    bounded_excerpt,
    fallback_canonical_id,
    normalize_github_repo,
    observation_hash,
    repo_parts,
    sanitize_text,
    utc_now,
)

MARKET_API_URL = "https://cloud.astrbot.app/api/v1/market/plugins.json"


class MarketFetcher:
    def __init__(self, http: HttpClient, *, clock: Callable[[], str] = utc_now) -> None:
        self.http = http
        self.clock = clock

    async def fetch(self, previous: SourceState | None = None) -> FetchResult:
        endpoint = MARKET_API_URL
        snapshot = previous.snapshot_for(endpoint) if previous else None
        headers = _conditional_headers(
            snapshot.etag if snapshot else None,
            snapshot.last_modified if snapshot else None,
        )
        try:
            response = await self.http.get(endpoint, headers=headers)
        except Exception as exc:
            code, summary = classify_exception(exc)
            return _failure(endpoint, None, code, summary)
        if response.status == 304:
            if snapshot is None:
                return _failure(
                    endpoint,
                    response,
                    "not_modified_without_endpoint_snapshot",
                    "304 had no matching endpoint snapshot",
                )
            if not snapshot.observations:
                return _failure(
                    endpoint,
                    response,
                    "no_valid_plugins",
                    "cached market snapshot contained no valid plugins",
                )
            return FetchResult(
                source_kind=SourceKind.MARKET,
                success=True,
                complete=True,
                observations=list(snapshot.observations.values()),
                endpoint=endpoint,
                http_status=304,
                etag=response.header("ETag") or snapshot.etag,
                last_modified=(
                    response.header("Last-Modified") or snapshot.last_modified
                ),
                records_received=len(snapshot.observations),
                not_modified=True,
            )
        if not 200 <= response.status < 300:
            return _failure(
                endpoint,
                response,
                "http_error",
                f"HTTP {response.status}",
            )
        try:
            payload = response.json()
        except (ValueError, TypeError):
            return _failure(
                endpoint, response, "invalid_json", "response was not valid JSON"
            )
        result = self._parse(payload, endpoint, response)
        if (
            result.complete
            and snapshot
            and _reconcile_and_detect_loss(
                snapshot.observations, result.observations, payload
            )
        ):
            return _failure(
                endpoint,
                response,
                "market_field_loss",
                "multiple known plugins lost substantive fields",
            )
        return result

    def _parse(
        self,
        payload: Any,
        endpoint: str,
        response: HttpResponse,
    ) -> FetchResult:
        if type(payload) is not dict or not payload:
            return _failure(
                endpoint,
                response,
                "invalid_market_shape",
                "market payload was not a non-empty mapping",
            )
        observed_at = self.clock()
        observations: list[SourceObservation] = []
        rejected = 0
        for slug, item in payload.items():
            if slug == "$meta":
                continue
            if type(slug) is not str or type(item) is not dict:
                rejected += 1
                continue
            if not slug.strip() or not item:
                rejected += 1
                continue
            observation = _market_observation(
                slug,
                item,
                endpoint,
                observed_at=observed_at,
            )
            if observation is None:
                rejected += 1
            else:
                observations.append(observation)
        received = len(payload) - ("$meta" in payload)
        complete = bool(observations) and rejected / max(received, 1) <= 0.05
        return FetchResult(
            source_kind=SourceKind.MARKET,
            success=bool(observations),
            complete=complete,
            observations=observations,
            endpoint=endpoint,
            http_status=response.status,
            etag=response.header("ETag"),
            last_modified=response.header("Last-Modified"),
            pages_fetched=1,
            records_received=received,
            records_rejected=rejected,
            error_code=(
                None
                if complete
                else "incomplete_parse"
                if observations
                else "no_valid_plugins"
            ),
            error_summary=(
                None
                if complete
                else "market parse rejection threshold exceeded"
                if observations
                else "market payload contained no valid plugins"
            ),
        )


def _market_winners(
    rows: Iterable[SourceObservation],
) -> tuple[dict[str, SourceObservation], set[str]]:
    # Cloud clears are authoritative on the lowest slug. Repository URLs
    # are the exception: merge takes a non-empty URL from any matching alias.
    winners: dict[str, SourceObservation] = {}
    repos: set[str] = set()
    for row in rows:
        identity = row.canonical_id
        other = winners.get(identity)
        if other is None or row.source_record_id < other.source_record_id:
            winners[identity] = row
        if row.repo_url:
            repos.add(identity)
    return winners, repos


def _reconcile_and_detect_loss(
    previous: dict[str, SourceObservation],
    current: list[SourceObservation],
    payload: dict[str, Any],
) -> bool:
    """Reconcile fresh rows with Cloud IDs before comparing matching plugins."""
    promotions = {}
    for item in current:
        old = previous.get(item.source_record_id)
        if old is None:
            continue
        if old.canonical_id.startswith("source:") and item.repo_url:
            # Project the same fallback -> GitHub alias the service will record.
            promotions[old.canonical_id] = item.canonical_id
        elif old.canonical_id.startswith("github:") and not item.repo_url:
            # A missing URL isn't a new plugin. Keep the identity, not the URL:
            # the loss remains visible to this guard and merge retains its value.
            item.canonical_id = old.canonical_id

    # First resolve slugs within each *original* identity. Only then may an
    # alias promotion combine old records, where empty fields cannot win.
    old_by_id, old_repos = _market_winners(previous.values())
    promoted: dict[str, list[SourceObservation]] = {}
    for source, target in promotions.items():
        promoted.setdefault(target, []).append(old_by_id.pop(source))
    for target, records in promoted.items():
        if target in old_by_id:
            records.append(old_by_id[target])
        if len(records) == 1:
            old_by_id[target] = records[0]
            continue
        old_by_id[target] = replace(
            records[0],
            **{
                key: getattr(winner, key)
                for key in UPDATE_FIELDS
                if (winner := previous_field_record(records, key)) is not None
            },
        )
    winners, repos = _market_winners(current)
    matched = losses = 0
    for identity, item in winners.items():
        old = old_by_id.get(identity)
        if old is None:
            continue
        matched += 1
        missing_name = old.name != item.name and not sanitize_text(
            _first(payload[item.source_record_id], "name", "plugin_name"), 256
        )
        missing_repo = identity in old_repos and identity not in repos
        if (
            missing_name
            or missing_repo
            or any(
                getattr(old, key) and not getattr(item, key)
                for key in UPDATE_FIELDS
                if key != "repo_url"
            )
        ):
            losses += 1
    # Allow isolated clears. Bound the absolute blast radius on large catalogs.
    return losses >= 10 or (losses >= 2 and losses > matched * 0.05)


def _market_observation(
    slug: str,
    item: dict[str, Any],
    endpoint: str,
    *,
    observed_at: str,
) -> SourceObservation | None:
    repo_value = _first(item, "repo", "repo_url", "repository", "url")
    normalized = normalize_github_repo(repo_value)
    if not normalized and not sanitize_text(_first(item, "name", "plugin_name"), 256):
        return None
    canonical_id = (
        normalized[0] if normalized else fallback_canonical_id(SourceKind.MARKET, slug)
    )
    repo_url = normalized[1] if normalized else None
    owner, repo_name = repo_parts(repo_url)
    name = sanitize_text(_first(item, "name", "plugin_name") or slug, 256)
    if not name:
        return None
    fields = {
        "name": name,
        "display_name": sanitize_text(_first(item, "display_name", "title"), 256),
        "description": sanitize_text(_first(item, "desc", "description"), 4096),
        "author": sanitize_text(item.get("author"), 256),
        "version": sanitize_text(item.get("version"), 128),
        "repo_url": repo_url,
        "astrbot_version": sanitize_text(item.get("astrbot_version"), 256),
        "platforms": _string_tuple(_first(item, "support_platforms", "platforms")),
        "tags": _string_tuple(item.get("tags")),
        "market_status": sanitize_text(item.get("status"), 128),
        "issue_state": None,
        "issue_labels": (),
        "archived": _optional_bool(item.get("archived")),
    }
    excerpt_keys = {
        "author",
        "astrbot_version",
        "desc",
        "display_name",
        "repo",
        "status",
        "support_platforms",
        "tags",
        "updated_at",
        "version",
    }
    return SourceObservation(
        source_kind=SourceKind.MARKET,
        source_record_id=slug,
        source_url=repo_url or endpoint,
        observed_at=observed_at,
        fetched_from=endpoint,
        canonical_id=canonical_id,
        repo_url=repo_url,
        repo_owner=owner,
        repo_name=repo_name,
        name=name,
        display_name=fields["display_name"],
        description=fields["description"],
        author=fields["author"],
        version=fields["version"],
        astrbot_version=fields["astrbot_version"],
        platforms=fields["platforms"],
        tags=fields["tags"],
        market_status=fields["market_status"],
        stars=_optional_int(item.get("stars")),
        forks=_optional_int(item.get("forks")),
        archived=fields["archived"],
        repo_updated_at=sanitize_text(item.get("updated_at"), 128),
        observation_hash=observation_hash(**fields),
        sparse=False,
        raw_excerpt=bounded_excerpt(
            {key: item[key] for key in sorted(item) if key in excerpt_keys}
        ),
    )


def _conditional_headers(etag: str | None, last_modified: str | None) -> dict[str, str]:
    headers: dict[str, str] = {}
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified
    return headers


def _failure(
    endpoint: str,
    response: HttpResponse | None,
    code: str,
    summary: str,
) -> FetchResult:
    return FetchResult(
        source_kind=SourceKind.MARKET,
        success=False,
        complete=False,
        endpoint=endpoint,
        http_status=response.status if response else None,
        etag=response.header("ETag") if response else None,
        last_modified=response.header("Last-Modified") if response else None,
        error_code=code,
        error_summary=summary,
    )


def _first(item: dict[str, Any], *keys: str) -> Any:
    return next((item[key] for key in keys if item.get(key) not in (None, "")), None)


def _string_tuple(value: Any) -> tuple[str, ...]:
    values = value if isinstance(value, (list, tuple, set)) else [value]
    cleaned = {text for item in values if (text := sanitize_text(item, 128))}
    return tuple(sorted(cleaned, key=str.casefold))


def _optional_int(value: Any) -> int | None:
    if type(value) is int:
        return value
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _optional_bool(value: Any) -> bool | None:
    return value if type(value) is bool else None
