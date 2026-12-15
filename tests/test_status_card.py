from __future__ import annotations

import asyncio
import base64
import json
import re
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from jinja2 import StrictUndefined
from jinja2.sandbox import SandboxedEnvironment

from market_watcher.models import RunReport, SourceState, WatcherState
from tests.test_status_observability import NOW, observable_state
from tests.test_test_push import (
    DIAGNOSTIC_ORIGIN,
    StatusEvent,
    collect,
    initialize_plugin,
    load_main_module,
)

IMAGE = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
    "+A8AAQUBAScY42YAAAAASUVORK5CYII="
)
COMMAND = "/marketwatch status text"


class StatusCardTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.main = load_main_module()

    async def asyncSetUp(self):
        self.event = StatusEvent()
        self.context = SimpleNamespace(send_message=AsyncMock())
        self.plugin = self.main.MarketWatcherPlugin(
            self.context,
            {
                "enabled": True,
                "source_market_api": True,
                "push_targets": ["group:CANARY_CONFIG"],
                "github_token": "CANARY_TOKEN",
                "llm_provider_id": "CANARY_PROVIDER",
            },
        )
        self.plugin.html_render = AsyncMock(return_value=IMAGE)
        self.state = WatcherState(
            sources={"market": SourceState(complete=True, last_success_at=NOW)},
            subscriptions=["group:CANARY_SUBSCRIPTION"],
            last_run=RunReport(
                status="success",
                started_at=NOW,
                finished_at="2026-07-20T12:01:12.345Z",
                sources_succeeded=1,
                targets_pending=2,
                run_id="CANARY_RUN",
            ).to_dict(),
        )
        await initialize_plugin(self, self.main, self.plugin, self.state)
        self.store = self.plugin._store

    async def card(self):
        replies = await collect(self.plugin.status(self.event))
        self.assertEqual(replies, [])
        self.event.send.assert_awaited_once()
        (chain,) = self.event.send.await_args.args
        self.assertEqual(chain.chain, [IMAGE, COMMAND])
        self.assertFalse(chain.use_markdown_)
        self.context.send_message.assert_not_awaited()
        self.plugin.html_render.assert_awaited_once()
        args, kwargs = self.plugin.html_render.await_args
        self.assertIs(kwargs["return_url"], False)
        options = kwargs["options"]
        self.assertEqual(options["viewport_width"], 760)
        self.assertLess(options["viewport_height"], 720)
        self.assertTrue(options["full_page"])
        self.assertEqual(options["wait_until"], "domcontentloaded")
        template, data = args
        self.assert_safe(json.dumps(data, ensure_ascii=False))
        env = SandboxedEnvironment(undefined=StrictUndefined)
        html = env.from_string(template).render(data)
        self.assert_safe(html)
        self.assertNotRegex(html, r"https?://|<script|<img|url\(")
        return " ".join(re.sub(r"<[^>]+>", " ", html.split("<body>")[1]).split())

    def assert_safe(self, text):
        for private in ("CANARY", "987654321", DIAGNOSTIC_ORIGIN, "umo:one"):
            self.assertNotIn(private, text)

    async def details(self, mode=""):
        (result,) = await collect(self.plugin.status(self.event, mode))
        self.assertIs(result.use_t2i_, False)
        self.assertIs(result.use_markdown_, False)
        (text,) = result.chain
        self.assert_safe(text)
        self.assertIn("状态字段 JSON bytes", text)
        self.assertIn("检查调度上次成功", text)
        self.assertIn("GitHub 剩余/重置", text)
        self.assertIn("群订阅数", text)
        self.assertIn("上次检查报告（历史数据，不代表当前队列）", text)
        return text

    async def test_normal_card_and_full_text_separate_history_from_current_queue(self):
        with patch.object(self.main, "collect_state_diagnostics") as diagnostics:
            card = await self.card()
            diagnostics.assert_not_called()
        self.assertIn("自动检查开启", card)
        self.assertIn("最近成功检查 2026-07-20 12:01 UTC", card)
        self.assertIn("AstrBot 市场 正常", card)
        self.assertIn("GitHub 补充发现 未启用", card)
        self.assertIn("当前队列（按目标计） 待投递 0", card)
        self.assertIn("上次检查报告（历史） 当时待投递 2", card)
        self.assertIn(COMMAND, card)
        self.plugin.html_render.reset_mock()
        text = await self.details("text")
        current, history = text.split("上次检查报告")
        self.assertIn("当前队列\n- 待投递目标：0", current)
        self.assertIn("已发送/待处理/永久失败目标：0/2/0", history)
        self.plugin.html_render.assert_not_awaited()
        self.event.send.assert_awaited_once()

    async def test_disabled_check_and_empty_state_render_from_a_local_file(self):
        self.plugin.config["enabled"] = False
        self.store.save(WatcherState())
        path = self.store.path.with_name("CANARY.png")
        path.write_bytes(IMAGE)
        self.plugin.html_render.return_value = str(path)
        card = await self.card()
        self.assertIn("自动检查关闭", card)
        self.assertIn("最近成功检查 暂无记录", card)
        self.assertIn("AstrBot 市场 尚未检查", card)
        self.assertIn("暂无报告", card)
        self.assertTrue(path.is_file())

    async def test_failed_source_after_restart_keeps_previous_success_and_no_ids(self):
        self.plugin.config["source_github_discovery"] = True
        self.state.sources["market"].complete = False
        self.state.sources["market"].error_code = "market_field_loss"
        self.state.sources["github_discovery"] = SourceState(
            error_code="qq:GROUP_MESSAGE:987654321", last_success_at="CANARY_TIME"
        )
        self.state.last_run.update(
            status="failed", sources_failed=2, sources_succeeded=0
        )
        self.store.save(self.state)
        card = await self.card()
        self.assertIn("AstrBot 市场 异常", card)
        self.assertIn("GitHub 补充发现 异常", card)
        self.assertIn("最近成功检查 2026-07-20 12:00 UTC", card)
        self.assertIn("market_field_loss", await self.details("text"))

    async def test_query_does_not_collect_write_deliver_or_change_pending_state(self):
        # Pause the independent scheduler, then introduce an immediately due batch.
        await self.plugin._drain_scheduler.stop()
        state = observable_state()
        state.subscriptions = self.state.subscriptions
        state.outbox["batch:demo"].message = "CANARY_MESSAGE"
        self.store.save(state)
        before = self.store.path.read_bytes()
        with (
            patch.object(self.plugin._service, "check") as check,
            patch.object(self.plugin._service, "drain_pending") as drain,
            patch.object(self.store, "save") as save,
        ):
            self.assertIn("待投递 1", await self.card())
            self.assertIn("待投递目标：1", await self.details("text"))
            check.assert_not_called()
            drain.assert_not_called()
            save.assert_not_called()
        self.assertEqual(before, self.store.path.read_bytes())
        self.context.send_message.assert_not_awaited()

    async def test_images_disabled_or_unavailable_return_full_text_without_render(self):
        self.plugin.config["enable_image_card"] = False
        self.assertIn("待投递目标：0", await self.details())
        self.plugin.html_render.assert_not_awaited()
        self.plugin.config["enable_image_card"] = True
        self.plugin.html_render = None
        await self.details()
        self.event.send.assert_not_awaited()

    async def test_render_deadline_cancels_work_once_then_returns_text(self):
        blocked = asyncio.Event()

        async def render(*args, **kwargs):
            await blocked.wait()

        self.plugin.html_render.side_effect = render
        runtime = replace(self.plugin._runtime(), image_render_timeout_seconds=0.01)
        with patch.object(self.plugin, "_runtime", return_value=runtime):
            await asyncio.wait_for(self.details(), timeout=1)
        self.plugin.html_render.assert_awaited_once()
        self.event.send.assert_not_awaited()

    async def test_invalid_renderer_response_or_error_never_reaches_adapter(self):
        for bad in (None, b"<html>CANARY", b"\xff\xd8" + b"x" * 80, "https://CANARY"):
            with self.subTest(bad=bad):
                self.plugin.html_render.return_value = bad
                await self.details()
        self.plugin.html_render.side_effect = RuntimeError("CANARY_RENDER")
        await self.details()
        self.event.send.assert_not_awaited()

    async def test_image_send_exception_or_false_returns_explicit_text(self):
        expected = await self.details("text")
        self.event.send.side_effect = [RuntimeError("CANARY_SEND"), False]
        for _ in range(2):
            self.assertEqual(await self.details(), expected)
        self.assertEqual(self.event.send.await_count, 2)
        self.assertEqual(self.plugin.html_render.await_count, 2)
        self.context.send_message.assert_not_awaited()

    async def test_cancellation_does_not_trigger_fallback(self):
        self.plugin.html_render.side_effect = asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):
            await collect(self.plugin.status(self.event))
        self.event.send.assert_not_awaited()
        self.plugin.html_render.side_effect = None
        self.event.send.side_effect = asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):
            await collect(self.plugin.status(self.event))

    async def test_bad_history_and_unreadable_state_do_not_fake_an_empty_queue(self):
        self.state.last_run["targets_pending"] = "CANARY_ID"
        self.store.save(self.state)
        self.assertIn("暂无运行报告", await self.details("text"))
        with patch.object(self.store, "load", side_effect=OSError("CANARY_PATH")):
            text = await self.details()
        self.assertIn("状态健康：OSError", text)
        self.assertIn("待投递目标：未知", text)
        self.plugin.html_render.assert_not_awaited()
