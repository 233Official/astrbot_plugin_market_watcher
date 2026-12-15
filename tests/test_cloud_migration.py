from __future__ import annotations

import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

from market_watcher.astrbot_adapter import FakeNotifier
from market_watcher.http import HttpResponse
from market_watcher.models import (
    DeliveryBatch,
    DeliveryStatus,
    DeliveryTargetState,
    SourceKind,
    SourceState,
)
from market_watcher.outbox import compact_terminal_batches, next_outbox_due_at
from market_watcher.service import MarketWatcherService
from market_watcher.sources.github_search import GitHubSearchFetcher
from market_watcher.sources.market import MARKET_API_URL, MarketFetcher
from market_watcher.state import JsonStateStore
from market_watcher.subscriptions import update_subscription
from tests.test_sources import fixture
from tests.test_state import sample_state

NOW = "2026-11-02T00:00:00Z"
TARGET = "local:test"


def catalog(version="1.0.0"):
    return {
        "$meta": {"updated_at": NOW},
        "demo": {
            "name": "astrbot_plugin_demo",
            "repo": "https://github.com/example/astrbot_plugin_demo",
            "desc": "Cloud description",
            "version": version,
        },
        "second": {
            "name": "second",
            "repo": "https://github.com/example/second",
            "version": "1.0.0",
        },
    }


class CatalogHttp:
    def __init__(self, payload=None):
        self.payload = catalog() if payload is None else payload
        self.calls = []

    async def get(self, url, *, headers=None):
        self.calls.append(url)
        if isinstance(self.payload, Exception):
            raise self.payload
        return HttpResponse(200, json.dumps(self.payload).encode(), url=url)


class LocalNotifier:
    def __init__(self):
        self.messages = []

    async def prepare(self, batch):
        return None

    async def send(self, target, message):
        self.messages.append(message)
        return True, None

    def clear_prepared(self):
        pass


def legacy_fixture(version=2):
    state = sample_state()
    state.subscriptions = [TARGET]
    retired = deepcopy(state.sources["market"])
    for item in retired.observations.values():
        item.source_kind = SourceKind.COLLECTION_ISSUE
    for snapshot in retired.snapshots.values():
        for item in snapshot.observations.values():
            item.source_kind = SourceKind.COLLECTION_ISSUE
    state.sources[SourceKind.COLLECTION_ISSUE.value] = retired
    meta = deepcopy(state.sources["market"].observations["demo"])
    meta.source_record_id = "$meta"
    meta.canonical_id = "source:market:old-meta"
    meta.name = "$meta"
    state.sources["market"].observations["$meta"] = meta
    for snapshot in state.sources["market"].snapshots.values():
        snapshot.observations["$meta"] = meta
    meta_record = deepcopy(next(iter(state.plugins.values())))
    meta_record.canonical_id = meta.canonical_id
    meta_record.name = "$meta"
    meta_record.evidence[0].source_record_id = "$meta"
    state.plugins[meta.canonical_id] = meta_record
    state.outbox = {
        "old": DeliveryBatch(
            batch_id="old",
            event_ids=("unverifiable-old-event",),
            message="Legacy unverified page",
            created_at=NOW,
            targets={
                TARGET: DeliveryTargetState(
                    target=TARGET,
                    status=DeliveryStatus.FAILED,
                    attempts=1,
                    next_retry_at=NOW,
                ),
                "held:pending": DeliveryTargetState(
                    target="held:pending",
                    next_retry_at="2099-01-01T00:00:00Z",
                ),
                "already:sent": DeliveryTargetState(
                    target="already:sent", status=DeliveryStatus.SENT, attempts=1
                ),
            },
            card_payload={"batch_index": 3, "batch_total": 4},
        ),
        "exhausted": DeliveryBatch(
            batch_id="exhausted",
            event_ids=("exhausted-event",),
            message="Exhausted legacy page",
            created_at=NOW,
            targets={
                TARGET: DeliveryTargetState(
                    target=TARGET, status=DeliveryStatus.EXHAUSTED, attempts=5
                )
            },
        ),
    }
    value = state.to_dict()
    value["schema_version"] = version
    del value["legacy_outbox_ids"]
    del value["market_baseline_pending"]
    if version == 1:
        del value["image_delivery_windows"]
    return value


class CloudMigrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.store = JsonStateStore(Path(self.directory.name) / "state.json")
        self.http = CatalogHttp()
        self.notifier = LocalNotifier()

    def service(self):
        return MarketWatcherService(
            store=self.store,
            fetchers={SourceKind.MARKET: MarketFetcher(self.http, clock=lambda: NOW)},
            notifier=self.notifier,
            clock=lambda: NOW,
        )

    def seed_legacy(self, version=2):
        self.store.path.write_text(
            json.dumps(legacy_fixture(version)), encoding="utf-8"
        )

    async def check(self, service):
        return await service.check(
            enabled_sources={SourceKind.MARKET},
            push_targets=[],
            max_items_per_push=10,
            image_send_interval_seconds=0,
        )

    async def test_bulk_field_loss_preserves_cloud_snapshot_until_recovery(self):
        self.http.payload = {
            "$meta": {"updated_at": NOW},
            **{
                f"plugin{i}": {
                    "repo": f"https://github.com/demo/plugin{i}",
                    "name": f"plugin{i}",
                    "version": "1.0",
                    "desc": "正常描述",
                    "support_platforms": ["aiocqhttp"],
                }
                for i in range(15)
            },
        }
        state = self.store.load()
        state.subscriptions = [TARGET]
        self.store.save(state)
        self.assertEqual((await self.check(self.service())).discovered, 0)
        baseline = self.store.load()
        normal = deepcopy(self.http.payload)
        for slug, row in self.http.payload.items():
            if slug != "$meta":
                del row["version"]
                row["desc"] = None
        report = await self.check(self.service())
        self.assertEqual((report.status, report.updated), ("failed", 0))
        preserved = self.store.load()
        self.assertEqual(preserved.plugins, baseline.plugins)
        market = preserved.sources["market"]
        self.assertEqual(market.error_code, "market_field_loss")
        self.assertEqual(market.snapshots, baseline.sources["market"].snapshots)
        self.http.payload = normal
        self.assertEqual((await self.check(self.service())).updated, 0)
        self.assertEqual(self.notifier.messages, [])

        normal["plugin0"]["desc"] = ""
        self.assertEqual((await self.check(self.service())).updated, 1)
        self.assertIsNone(self.store.load().plugins["github:demo/plugin0"].description)
        for slug, row in normal.items():
            if slug != "$meta":
                row["version"] = "2.0"
        self.assertEqual((await self.check(self.service())).updated, 15)
        self.assertEqual(self.http.calls, [MARKET_API_URL] * 5)

    async def test_name_fallback_does_not_mask_bulk_loss(self):
        self.http.payload = fixture("market_cloud_a.json")
        await self.check(self.service())
        baseline = self.store.load()
        for slug, item in self.http.payload.items():
            if slug != "$meta":
                del item["name"]
        report = await self.check(self.service())
        self.assertEqual((report.sources_failed, report.updated), (1, 0))
        self.assertEqual(self.store.load().plugins, baseline.plugins)
        self.http.payload = fixture("market_cloud_a.json")
        self.assertEqual((await self.check(self.service())).updated, 0)

    async def test_aliases_count_once_and_only_winning_fields_matter(self):
        payload = fixture("market_cloud_a.json")
        payload["other"] = deepcopy(payload["demo"])
        self.http.payload = payload
        await self.check(self.service())
        # The losing alias cannot turn a clear on another plugin into bulk loss.
        del payload["other"]["version"]
        del payload["second"]["version"]
        self.assertEqual((await self.check(self.service())).updated, 1)
        payload["other"]["version"] = "1.2.0"
        await self.check(self.service())
        del payload["demo"]["version"]
        del payload["other"]["version"]
        report = await self.check(self.service())
        self.assertEqual((report.status, report.updated), ("success", 1))

    async def test_repo_promotion_cannot_hide_version_loss(self):
        baseline = {key: {"name": key, "version": "1.0"} for key in ("first", "second")}
        self.http.payload = baseline
        await self.check(self.service())
        original = self.store.load()
        self.http.payload = {
            key: {"name": key, "repo": f"https://github.com/demo/{key}"}
            for key in baseline
        }
        failed = await self.check(self.service())
        self.assertEqual(
            (failed.status, failed.updated, failed.discovered), ("failed", 0, 0)
        )
        restored = self.store.load()
        self.assertEqual(restored.plugins, original.plugins)
        self.assertEqual(restored.id_aliases, {})
        self.assertEqual(restored.sources["market"].error_code, "market_field_loss")
        self.http.payload = baseline
        recovered = await self.check(self.service())
        self.assertEqual(
            (recovered.status, recovered.updated, recovered.discovered),
            ("success", 0, 0),
        )
        for key, row in baseline.items():
            row["repo"] = f"https://github.com/demo/{key}"
        promoted = await self.check(self.service())
        self.assertEqual((promoted.updated, promoted.discovered), (2, 0))
        self.assertEqual(
            set(self.store.load().plugins), {"github:demo/first", "github:demo/second"}
        )

    async def test_promoting_lower_slug_preserves_existing_nonempty_versions(self):
        baseline = {}
        for i in (1, 2):
            baseline[f"a{i}"] = {"name": f"plugin{i}"}
            baseline[f"z{i}"] = {
                "name": f"plugin{i}",
                "repo": f"https://github.com/demo/plugin{i}",
                "version": "1.0",
            }
        self.http.payload = baseline
        await self.check(self.service())
        original = self.store.load()
        broken = deepcopy(baseline)
        for i in (1, 2):
            broken[f"a{i}"]["repo"] = broken[f"z{i}"]["repo"]
            del broken[f"z{i}"]["version"]
        self.http.payload = broken
        failed = await self.check(self.service())
        self.assertEqual(
            (failed.status, failed.discovered, failed.updated), ("failed", 0, 0)
        )
        preserved = self.store.load()
        self.assertEqual(preserved.sources["market"].error_code, "market_field_loss")
        self.assertEqual(
            preserved.sources["market"].snapshots, original.sources["market"].snapshots
        )
        self.assertEqual(preserved.plugins, original.plugins)
        self.assertEqual(preserved.id_aliases, {})

        self.http.payload = baseline
        recovered = await self.check(self.service())
        self.assertEqual(
            (recovered.status, recovered.discovered, recovered.updated),
            ("success", 0, 0),
        )
        self.assertEqual(self.store.load().plugins, original.plugins)
        baseline["z1"]["version"] = "2.0"
        self.assertEqual((await self.check(self.service())).updated, 1)

    async def test_same_repo_aliases_losing_urls_do_not_split_or_block_updates(self):
        payload = fixture("market_cloud_a.json")
        payload["other"] = deepcopy(payload["demo"])
        self.http.payload = payload
        await self.check(self.service())
        original = self.store.load().plugins
        repo = payload["demo"]["repo"]
        for slug in ("demo", "other"):
            del payload[slug]["repo"]
        for version in ("2.0", "3.0"):
            payload["second"]["version"] = version
            report = await self.check(self.service())
            self.assertEqual(
                (report.status, report.updated, report.discovered), ("success", 1, 0)
            )
            plugins = self.store.load().plugins
            self.assertEqual(plugins.keys(), original.keys())
            self.assertEqual(
                plugins["github:example/astrbot_plugin_second"].version, version
            )
            self.assertEqual(
                plugins["github:example/astrbot_plugin_demo"].repo_url,
                original["github:example/astrbot_plugin_demo"].repo_url,
            )
        for slug in ("demo", "other"):
            payload[slug]["repo"] = repo
        recovered = await self.check(self.service())
        self.assertEqual((recovered.updated, recovered.discovered), (0, 0))

    async def test_only_losing_repo_alias_and_actual_repo_switch_are_not_losses(self):
        payload = fixture("market_cloud_a.json")
        payload["other"] = deepcopy(payload["demo"])
        self.http.payload = payload
        await self.check(self.service())
        del payload["demo"]["repo"]
        del payload["second"]["version"]
        report = await self.check(self.service())
        self.assertEqual((report.updated, report.discovered), (1, 0))
        payload["demo"] = {"name": "replacement", "repo": "https://github.com/demo/new"}
        payload["second"] = {
            "name": "second-new",
            "repo": "https://github.com/demo/new2",
        }
        report = await self.check(self.service())
        self.assertEqual((report.status, report.discovered), ("success", 2))
        plugins = self.store.load().plugins
        self.assertIn("github:demo/new", plugins)
        self.assertIn("github:demo/new2", plugins)

    async def test_first_cloud_baseline_survives_primary_loss(self):
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                self.store.path.unlink(missing_ok=True)
                self.store.backup_path.unlink(missing_ok=True)
                if legacy:
                    self.seed_legacy()
                self.http.payload = catalog()
                service = self.service()
                await service.prepare_migration()
                if legacy:
                    await service.resolve_legacy_outbox("discard")
                self.assertEqual((await self.check(service)).updated, 0)
                self.store.path.write_text("{broken", encoding="utf-8")
                self.http.payload = catalog("2.0")
                report = await self.check(self.service())
                self.assertEqual((report.discovered, report.updated), (0, 1))

    async def test_persisted_upgrade_holds_payloads_and_rebases_once(self):
        for version in (1, 2):
            with self.subTest(version=version):
                self.seed_legacy(version)
                self.notifier.messages.clear()
                service = self.service()
                status = await service.prepare_migration()
                self.assertEqual(
                    status, {"quarantined_batches": 2, "baseline_pending": True}
                )
                before = self.store.load()
                self.assertNotIn("collection_issue", before.sources)
                self.assertEqual(before.subscriptions, [TARGET])
                self.assertNotIn("source:market:old-meta", before.plugins)
                self.assertNotIn("$meta", before.sources["market"].observations)
                self.assertEqual(
                    before.outbox["old"].card_payload,
                    {"batch_index": 3, "batch_total": 4},
                )
                self.assertEqual(compact_terminal_batches(before).removed_batches, 0)
                self.assertIsNone(next_outbox_due_at(before, now=NOW))
                await service.drain_pending()
                self.assertEqual(self.notifier.messages, [])
                report = await self.check(service)
                self.assertEqual((report.discovered, report.updated), (0, 0))
                self.assertEqual(self.notifier.messages, [])
                after = self.store.load()
                self.assertFalse(after.market_baseline_pending)
                self.assertEqual(after.outbox, before.outbox)
                self.assertEqual(after.subscriptions, before.subscriptions)
                restarted = self.service()
                self.assertEqual(
                    await restarted.prepare_migration(),
                    {"quarantined_batches": 2, "baseline_pending": False},
                )
                report = await self.check(restarted)
                self.assertEqual((report.discovered, report.updated), (0, 0))
                self.http.payload = catalog("2.0.0")
                report = await self.check(restarted)
                self.assertEqual((report.discovered, report.updated), (0, 1))
                self.assertEqual(len(self.notifier.messages), 1)
                self.assertEqual(
                    self.store.load().legacy_outbox_ids, ["exhausted", "old"]
                )
                self.http.payload = catalog()

    async def test_failed_rebase_is_not_consumed_and_restart_stays_silent(self):
        self.seed_legacy()
        original_plugins = self.store.load().plugins
        for bad_payload in (TimeoutError(), [], {"$meta": {"updated_at": NOW}}):
            self.http.payload = bad_payload
            service = self.service()
            await service.prepare_migration()
            report = await self.check(service)
            self.assertEqual(report.status, "failed")
            state = self.store.load()
            self.assertTrue(state.market_baseline_pending)
            self.assertEqual(state.plugins, original_plugins)
            self.assertEqual(self.notifier.messages, [])
        self.http.payload = catalog()
        report = await self.check(self.service())
        self.assertEqual((report.discovered, report.updated), (0, 0))
        self.assertFalse(self.store.load().market_baseline_pending)
        self.assertTrue(all(url == MARKET_API_URL for url in self.http.calls))

    async def test_configuration_and_unsubscribe_affect_only_new_batches(self):
        event = SimpleNamespace(
            is_private_chat=lambda: False, unified_msg_origin=TARGET
        )
        update_subscription(self.store, event, subscribe=True)
        service = self.service()
        notifier = FakeNotifier({TARGET: [False], "configured": [False]})
        service.notifier = notifier
        await self.check(service)
        self.http.payload = catalog("2.0")
        await service.check(
            enabled_sources={SourceKind.MARKET},
            push_targets=["configured"],
            max_items_per_push=10,
        )
        self.http.payload = catalog("3.0")
        await self.check(service)
        self.assertEqual([t for t, _ in notifier.calls], ["configured", TARGET, TARGET])
        update_subscription(self.store, event, subscribe=False)
        self.http.payload = catalog("4.0")
        self.assertEqual((await self.check(service)).batches_created, 0)
        service.clock = lambda: "2026-11-02T00:01:00Z"
        await service.drain_pending()
        self.assertEqual([t for t, _ in notifier.calls[3:]], ["configured", TARGET])
        self.assertTrue(all("2.0" in msg for _, msg in notifier.calls[3:]))

    async def test_admin_discard_only_removes_quarantined_unsent_work(self):
        self.seed_legacy()
        service = self.service()
        await service.prepare_migration()
        state = self.store.load()
        state.outbox["new"] = DeliveryBatch(
            "new",
            ("real-event",),
            "New verified page",
            NOW,
            {TARGET: DeliveryTargetState(target=TARGET)},
        )
        self.store.save(state)
        result = await service.resolve_legacy_outbox("discard")
        self.assertEqual(result["affected_batches"], 2)
        state = self.store.load()
        self.assertEqual(state.legacy_outbox_ids, [])
        self.assertEqual(set(state.outbox["old"].targets), {"already:sent"})
        self.assertNotIn("exhausted", state.outbox)
        await self.service().drain_pending()
        self.assertEqual(self.notifier.messages, ["New verified page"])
        self.assertEqual(
            (await self.service().migration_status())["quarantined_batches"], 0
        )

    async def test_admin_release_preserves_sent_pages_retries_and_exhaustion(self):
        self.seed_legacy()
        service = self.service()
        await service.prepare_migration()
        before = self.store.load()
        result = await service.resolve_legacy_outbox("release")
        self.assertEqual(result["affected_batches"], 2)
        state = self.store.load()
        self.assertEqual(state.outbox, before.outbox)
        self.assertEqual(state.legacy_outbox_ids, [])
        restarted = self.service()
        await restarted.prepare_migration()
        await restarted.drain_pending(image_send_interval_seconds=0)
        self.assertEqual(self.notifier.messages, ["Legacy unverified page"])
        await self.service().drain_pending(image_send_interval_seconds=0)
        self.assertEqual(self.notifier.messages, ["Legacy unverified page"])

    async def test_new_install_has_no_legacy_migration_or_quarantine(self):
        service = self.service()
        self.assertEqual(
            await service.prepare_migration(),
            {"quarantined_batches": 0, "baseline_pending": False},
        )
        report = await self.check(service)
        self.assertEqual((report.discovered, report.updated), (0, 0))
        self.http.payload["third"] = {
            "name": "third",
            "repo": "https://github.com/example/third",
        }
        report = await self.check(self.service())
        self.assertEqual((report.discovered, report.updated), (1, 0))
        self.assertEqual(self.store.load().schema_version, 3)
        self.assertEqual(self.store.load().legacy_outbox_ids, [])

    async def test_cloud_rebase_does_not_silence_independent_new_discovery(self):
        self.seed_legacy()
        service = self.service()
        await service.prepare_migration()
        state = self.store.load()
        state.sources[SourceKind.GITHUB_DISCOVERY.value] = SourceState(
            baseline_established=True,
            complete=True,
        )
        self.store.save(state)
        service.fetchers[SourceKind.GITHUB_DISCOVERY] = GitHubSearchFetcher(
            CatalogHttp(
                {
                    "total_count": 1,
                    "incomplete_results": False,
                    "items": [
                        {
                            "id": 777,
                            "name": "astrbot_plugin_independent",
                            "owner": {"login": "example"},
                            "html_url": "https://github.com/example/astrbot_plugin_independent",
                        }
                    ],
                }
            ),
            clock=lambda: NOW,
        )
        report = await service.check(
            enabled_sources={SourceKind.MARKET, SourceKind.GITHUB_DISCOVERY},
            push_targets=[],
            max_items_per_push=10,
            include_star_count=False,
            image_send_interval_seconds=0,
        )
        self.assertEqual((report.discovered, report.updated), (1, 0))
        self.assertEqual(len(self.notifier.messages), 1)
        report = await service.check(
            enabled_sources={SourceKind.MARKET, SourceKind.GITHUB_DISCOVERY},
            push_targets=[],
            max_items_per_push=10,
            include_star_count=False,
            image_send_interval_seconds=0,
        )
        self.assertEqual((report.discovered, report.updated), (0, 0))
