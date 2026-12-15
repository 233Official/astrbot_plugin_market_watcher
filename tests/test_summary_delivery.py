from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from market_watcher.astrbot_adapter import AstrBotNotifier
from market_watcher.models import ChangeKind, DeliveryStatus, WatcherState
from market_watcher.outbox import create_batches, deliver_pending
from market_watcher.summary import MAX_MESSAGE_LENGTH, render_summary
from tests.test_t2i_card import NOW, FakeStore, make_event

PNG = b"\x89PNG\r\n\x1a\n" + bytes(60)


class Image:
    @staticmethod
    def fromBytes(data):
        return data


class MessageChain:
    def __init__(self, chain=None):
        self.chain = chain

    def message(self, text):
        self.chain = [text]
        return self


class SummaryDeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_long_batch_text_and_image_fallback_acknowledgements(self):
        events = []
        expected = []
        for index in range(15):
            kind = ChangeKind.UPDATED if index % 2 else ChangeKind.DISCOVERED
            event = make_event(index, kind)
            event.current.display_name = f"插件-{index:02}"
            event.current.description = "@all [CQ:at,qq=all]\n**长描述**" * 100
            events.append(event)
            label = "实质更新" if kind is ChangeKind.UPDATED else "新增"
            expected.append(f"- 【{label}】插件-{index:02}")

        for mode in ("text", "render_failure", "image_rejected"):
            with self.subTest(mode=mode):
                (batch,) = create_batches(
                    events,
                    ["accepted", "rejected"],
                    max_items=15,
                    created_at=NOW,
                    enable_image_card=mode != "text",
                )
                state = WatcherState(outbox={batch.batch_id: batch})
                store = FakeStore(state)
                renderer = AsyncMock(return_value=PNG)
                if mode == "render_failure":
                    renderer.side_effect = RuntimeError("render failed")
                calls = {"accepted": [], "rejected": []}

                async def send_message(target, chain):
                    (component,) = chain.chain
                    calls[target].append(component)
                    return isinstance(component, str) and target == "accepted"

                notifier = AstrBotNotifier(
                    SimpleNamespace(send_message=send_message),
                    html_render=renderer,
                    message_chain_loader=lambda: MessageChain,
                    image_loader=lambda: Image,
                )
                result = await deliver_pending(
                    state, store, notifier, now=NOW, clock=lambda: NOW
                )
                self.assertEqual(result, (1, 1))
                self.assertEqual(renderer.await_count, int(mode != "text"))
                for messages in calls.values():
                    self.assertEqual(
                        messages[:-1], [PNG] if mode == "image_rejected" else []
                    )
                    text = messages[-1]
                    self.assertLessEqual(len(text), MAX_MESSAGE_LENGTH)
                    self.assertNotIn("@all", text)
                    self.assertNotIn("[CQ:", text)
                    self.assertEqual(
                        [line for line in text.splitlines() if line.startswith("- ")],
                        expected,
                    )
                targets = store.load().outbox[batch.batch_id].targets
                self.assertEqual(targets["accepted"].status, DeliveryStatus.SENT)
                self.assertEqual(targets["rejected"].status, DeliveryStatus.FAILED)
                self.assertIsNotNone(targets["rejected"].next_retry_at)

    def test_long_repo_names_differing_only_in_the_middle_stay_identifiable(self):
        events = [make_event(index, ChangeKind.UPDATED) for index in range(50)]
        for index, event in enumerate(events):
            event.current.display_name = "相同标题"
            event.canonical_id = (
                "github:demo/astrbot-plugin-" + "a" * 30 + f"{index:02}-" + "z" * 43
            )
            event.current.canonical_id = event.canonical_id
        text = render_summary(events, 1, 1)
        headings = [line for line in text.splitlines() if line.startswith("- ")]
        self.assertLessEqual(len(text), MAX_MESSAGE_LENGTH)
        self.assertEqual(len(set(headings)), 50)
        for index, heading in enumerate(headings):
            self.assertIn("github:demo/", heading)
            self.assertIn(f"{index:02}-", heading)

    def test_mixed_change_kinds_keep_the_distinct_middle_of_each_repo(self):
        events = []
        for i in range(50):
            kind = ChangeKind.UPDATED if i % 2 else ChangeKind.DISCOVERED
            item = make_event(i, kind)
            item.current.display_name = "共享名称" * 25
            item.canonical_id = (
                f"github:team{i // 2:02}/plugin-" + "a" * 40 + f"x{i:02}-" + "z" * 40
            )
            item.current.canonical_id = item.canonical_id
            events.append(item)
        text = render_summary(events, 1, 1)
        self.assertLessEqual(len(text), MAX_MESSAGE_LENGTH)
        headings = [line for line in text.splitlines() if line.startswith("- ")]
        self.assertEqual(len(headings), 50)
        for i, heading in enumerate(headings):
            self.assertIn(f"github:team{i // 2:02}", heading)
            self.assertIn(f"{i % 10}-", heading)
            self.assertIn("实质更新" if i % 2 else "新增", heading)

    def test_max_text_batch_disambiguates_shared_titles_and_sanitizes_ids(self):
        events = [make_event(index) for index in range(50)]
        for index, event in enumerate(events):
            event.current.display_name = "@all\n[CQ:at]" + "共享展示名" * 40
            event.canonical_id = f"github:@owner/plugin-{index:02}"
            event.current.canonical_id = event.canonical_id
        text = render_summary(events, 1, 1)
        self.assertLessEqual(len(text), MAX_MESSAGE_LENGTH)
        self.assertNotIn("@", text)
        self.assertNotIn("[CQ:", text)
        for index in range(50):
            self.assertEqual(text.count(f"plugin-{index:02}"), 1)
