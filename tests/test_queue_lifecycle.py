from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from threading import Event as ThreadEvent
from types import SimpleNamespace
from unittest.mock import patch

from market_watcher.models import ImageDeliveryWindow, SourceKind, WatcherState
from market_watcher.outbox import create_batches, deliver_pending
from market_watcher.state import JsonStateStore, StateWriteError
from tests.test_cloud_migration import CatalogHttp, catalog
from tests.test_outbox_throttle import NOW, RecordingNotifier, event
from tests.test_test_push import Event, collect, initialize_plugin, load_main_module


class PausedWrite:
    """Block only the first writer after atomic replacement, before it returns."""

    def __init__(self, store):
        self.save = store.save
        self.loop = asyncio.get_running_loop()
        self.started = asyncio.Event()
        self.release = ThreadEvent()

    def __call__(self, state):
        self.save(state)
        if not self.release.is_set():
            self.loop.call_soon_threadsafe(self.started.set)
            if not self.release.wait(timeout=5):
                raise TimeoutError("writer was not released")


class QueueLifecycleTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.main = load_main_module()

    async def start(self, state=None):
        self.parked = asyncio.Event()
        self.received = asyncio.Event()
        self.messages = []
        park = self.main.DrainScheduler._park
        timed_wait = self.main.DrainScheduler._wait_for

        async def observe_park(scheduler):
            self.parked.set()
            await park(scheduler)

        async def observe_timed_wait(scheduler, delay):
            self.parked.set()
            await timed_wait(scheduler, delay)

        async def send(target, chain):
            self.messages.append((target, chain.chain))
            self.received.set()
            return True

        config = {
            "enabled": False,
            "source_market_api": True,
            "push_targets": ["group"],
            "include_star_count": False,
            "enable_image_card": False,
        }
        plugin = self.main.MarketWatcherPlugin(
            SimpleNamespace(send_message=send), config
        )
        patcher = patch.multiple(
            self.main.DrainScheduler, _park=observe_park, _wait_for=observe_timed_wait
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        await initialize_plugin(self, self.main, plugin, state)
        await asyncio.wait_for(self.parked.wait(), 2)
        self.parked.clear()
        self.plugin = plugin
        self.store = plugin._store

    async def cancel_after_replace(self, command):
        pause = PausedWrite(self.store)
        with patch.object(self.store, "save", pause):
            task = asyncio.create_task(collect(command(Event())))
            try:
                await asyncio.wait_for(pause.started.wait(), 2)
                task.cancel()
            finally:
                pause.release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        await asyncio.wait_for(self.received.wait(), 2)
        await asyncio.wait_for(self.parked.wait(), 2)

    async def test_cancelled_manual_check_wakes_idle_drain(self):
        await self.start()
        http = CatalogHttp()
        self.plugin._service.fetchers[SourceKind.MARKET].http = http
        await collect(self.plugin.check(Event()))
        await asyncio.wait_for(self.parked.wait(), 2)
        self.parked.clear()
        http.payload = catalog("2.0")
        await self.cancel_after_replace(self.plugin.check)
        self.assertEqual(len(self.messages), 1)
        self.assertIn("2.0", self.messages[0][1][0])
        self.assertFalse(self.store.load().outbox)

    async def test_cancelled_release_wakes_idle_drain(self):
        (batch,) = create_batches([event(1)], ["group"], max_items=1, created_at=NOW)
        await self.start(
            WatcherState(
                outbox={batch.batch_id: batch}, legacy_outbox_ids=[batch.batch_id]
            )
        )
        await self.cancel_after_replace(self.plugin.migration_release)
        self.assertEqual(self.messages, [("group", [batch.message])])
        self.assertFalse(self.store.load().outbox)

    async def test_failed_diagnostic_release_after_replace_wakes_idle_drain(self):
        await self.start()
        await collect(self.plugin.test_outbox_prepare(Event()))
        await asyncio.wait_for(self.parked.wait(), 2)
        save = self.store.save

        def fail_after_replace(state):
            save(state)
            raise StateWriteError("post-replace error")

        with patch.object(self.store, "save", fail_after_replace):
            (reply,) = await collect(self.plugin.test_outbox_deliver(Event()))
        self.assertIn("outbox_diagnostic_state_error", reply)
        await asyncio.wait_for(self.received.wait(), 2)
        self.assertEqual(len(self.messages), 1)

    async def test_shutdown_waits_for_writer_and_rejects_queued_and_new_writes(self):
        await self.start()
        # No scheduler can mask an early return from terminate while we hold
        # the manual writer at the barrier.
        await self.plugin._drain_scheduler.stop()
        pause = PausedWrite(self.store)
        with patch.object(self.store, "save", pause):
            writing = asyncio.create_task(
                collect(self.plugin.migration_discard(Event()))
            )
            try:
                await asyncio.wait_for(pause.started.wait(), 2)
                queued = asyncio.create_task(
                    collect(self.plugin.test_outbox_prepare(Event()))
                )
                subscription = asyncio.create_task(
                    collect(self.plugin.subscribe(Event()))
                )
                await asyncio.sleep(0)
                stopping = asyncio.create_task(self.plugin.terminate())
                await asyncio.sleep(0)
                self.assertFalse(stopping.done())
                await collect(self.plugin.subscribe(Event()))
            finally:
                pause.release.set()
            await asyncio.wait_for(
                asyncio.gather(writing, queued, subscription, stopping), 2
            )
        await collect(self.plugin.test_outbox_prepare(Event()))
        await collect(self.plugin.subscribe(Event()))
        state = self.store.load()
        self.assertFalse(state.outbox)
        self.assertFalse(state.subscriptions)


class SlotCancellationTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancel_before_or_inside_send_reloads_correct_slot_count(self):
        for inside_send in (False, True):
            for existing in (False, True):
                with (
                    self.subTest(inside_send=inside_send, existing=existing),
                    tempfile.TemporaryDirectory() as tmp,
                ):
                    store = JsonStateStore(Path(tmp) / "state.json")
                    (batch,) = create_batches(
                        [event(1)],
                        ["group"],
                        max_items=1,
                        created_at=NOW,
                        enable_image_card=True,
                    )
                    state = WatcherState(outbox={batch.batch_id: batch})
                    if existing:
                        state.image_delivery_windows["group"] = ImageDeliveryWindow(
                            NOW, 1, NOW
                        )
                    store.save(state)
                    pause = PausedWrite(store)
                    entered = asyncio.Event()

                    class BlockingNotifier(RecordingNotifier):
                        async def send(self, target, message):
                            entered.set()
                            await asyncio.Event().wait()

                    if inside_send:
                        pause.release.set()
                    with patch.object(store, "save", pause):
                        task = asyncio.create_task(
                            deliver_pending(
                                state,
                                store,
                                BlockingNotifier(),
                                now=NOW,
                                clock=lambda: NOW,
                                image_send_interval_seconds=0,
                            )
                        )
                        try:
                            barrier = entered if inside_send else pause.started
                            await asyncio.wait_for(barrier.wait(), 2)
                            task.cancel()
                        finally:
                            pause.release.set()
                        with self.assertRaises(asyncio.CancelledError):
                            await task
                    restored = JsonStateStore(store.path).load()
                    self.assertEqual(entered.is_set(), inside_send)
                    window = restored.image_delivery_windows.get(
                        "group", ImageDeliveryWindow()
                    )
                    self.assertEqual(
                        window.used_attempts, int(existing) + int(inside_send)
                    )
                    self.assertEqual(
                        restored.outbox[batch.batch_id].targets["group"].attempts, 0
                    )
