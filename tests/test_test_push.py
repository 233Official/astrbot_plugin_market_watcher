from __future__ import annotations

import asyncio
import importlib.util
import inspect
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from market_watcher import astrbot_adapter
from market_watcher.models import DeliveryStatus, DeliveryTargetState, WatcherState
from market_watcher.outbox import create_batches
from tests.test_t2i_card import NOW, make_event

ROOT = Path(__file__).resolve().parents[1]
DIAGNOSTIC_ORIGIN = "qqws:GROUP_MESSAGE:group_openid"
PRODUCTION_TARGETS = ("qqws:GROUP_MESSAGE:first", "qqws:GROUP_MESSAGE:second")
PRODUCTION_IMAGE = b"\x89PNG\r\n\x1a\n" + b"P" * 60
DIAGNOSTIC_IMAGE = b"\x89PNG\r\n\x1a\n" + b"D" * 60


def load_main_module():
    common_path = ROOT / "scripts" / "release_common.py"
    common_spec = importlib.util.spec_from_file_location(
        "release_common_for_test_push", common_path
    )
    if common_spec is None or common_spec.loader is None:
        raise ImportError("cannot load release_common.py")
    common = importlib.util.module_from_spec(common_spec)
    common_spec.loader.exec_module(common)

    saved = {
        name: module
        for name, module in sys.modules.items()
        if name == "astrbot" or name.startswith("astrbot.")
    }
    for name in saved:
        sys.modules.pop(name, None)
    common._install_astrbot_stubs()
    try:
        # Record what the plugin actually registers with the host decorators.
        filters = sys.modules["astrbot.api.event"].filter
        filters.commands = {}
        filters.permissions = {}

        def command_group(group):
            def command(name):
                def register(handler):
                    filters.commands[group, name] = handler
                    return handler

                return register

            def decorate(handler):
                handler.command = command
                return handler

            return decorate

        def permission_type(permission):
            def decorate(handler):
                filters.permissions[handler] = permission
                return handler

            return decorate

        filters.command_group = command_group
        filters.permission_type = permission_type
        spec = importlib.util.spec_from_file_location(
            "main_for_test_push", ROOT / "main.py"
        )
        if spec is None or spec.loader is None:
            raise ImportError("cannot load main.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        for name in list(sys.modules):
            if name == "astrbot" or name.startswith("astrbot."):
                sys.modules.pop(name, None)
        sys.modules.update(saved)


class Event:
    def __init__(self, *, private: bool = False) -> None:
        self.unified_msg_origin = DIAGNOSTIC_ORIGIN
        self.private = private

    def is_private_chat(self) -> bool:
        return self.private

    def plain_result(self, text: str) -> str:
        return text


class StatusEvent(Event):
    def __init__(self):
        super().__init__(private=True)
        self.send = AsyncMock(return_value=None)

    def get_platform_name(self):
        return "aiocqhttp"

    def chain_result(self, chain):
        return MessageChain(chain=chain)

    def plain_result(self, text):
        return MessageChain().message(text)


class MessageChain:
    def __init__(self, *, chain=None):
        self.chain = chain or []
        self.use_t2i_ = None
        self.use_markdown_ = None

    def use_t2i(self, value):
        self.use_t2i_ = value
        return self

    def use_markdown(self, value):
        self.use_markdown_ = value
        return self

    def message(self, text):
        self.chain.append(text)
        return self


async def initialize_plugin(case, main, plugin, state=None):
    """Use the real plugin lifecycle and disk store, replacing host I/O only."""
    stack = ExitStack()
    case.addCleanup(stack.close)
    directory = Path(stack.enter_context(tempfile.TemporaryDirectory()))
    if state is not None:
        main.JsonStateStore(directory / "state.json").save(state)
    stack.enter_context(
        patch.object(main.StarTools, "get_data_dir", return_value=directory)
    )
    stack.enter_context(
        patch.object(main.AioHttpClient, "get", side_effect=AssertionError("offline"))
    )
    stack.enter_context(
        patch.object(astrbot_adapter, "load_message_chain", return_value=MessageChain)
    )
    image = SimpleNamespace(fromBytes=lambda data: data, fromFileSystem=Path)
    stack.enter_context(
        patch.object(astrbot_adapter, "load_image_component", return_value=image)
    )
    case.addAsyncCleanup(plugin.terminate)
    await plugin.initialize()


async def collect(generator) -> list[str]:
    return [item async for item in generator]


class TestPushCommandTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.main = load_main_module()

    def setUp(self):
        self.sent = []
        self.first_started = asyncio.Event()
        self.release_first = asyncio.Event()
        self.second_sent = asyncio.Event()
        self.send_diagnostic = AsyncMock(return_value=True)
        self.context = SimpleNamespace(
            send_message=self.send_message, html_render=AsyncMock()
        )
        self.plugin = self.main.MarketWatcherPlugin(
            self.context, {"enabled": False, "enable_image_card": True}
        )
        self.plugin.html_render = AsyncMock(side_effect=self.render)

    async def send_message(self, target, chain):
        (content,) = chain.chain
        self.sent.append((target, content))
        if target == PRODUCTION_TARGETS[0]:
            self.first_started.set()
            await self.release_first.wait()
        elif target == PRODUCTION_TARGETS[1]:
            self.second_sent.set()
        else:
            return await self.send_diagnostic(content)
        return True

    async def render(self, template, data, *, return_url, options):
        (item,) = data["card"]["items"]
        return {"插件 7": PRODUCTION_IMAGE, "测试插件": DIAGNOSTIC_IMAGE}[item["name"]]

    async def start_production(self):
        (batch,) = create_batches(
            [make_event(7)],
            list(PRODUCTION_TARGETS),
            max_items=10,
            created_at=NOW,
            enable_image_card=True,
        )
        failed = "qqws:GROUP_MESSAGE:exhausted"
        batch.targets[failed] = DeliveryTargetState(
            target=failed, status=DeliveryStatus.EXHAUSTED, attempts=batch.max_attempts
        )
        state = WatcherState(outbox={batch.batch_id: batch}, compacted_exhausted=4)
        await initialize_plugin(self, self.main, self.plugin, state)
        await asyncio.wait_for(self.first_started.wait(), timeout=2)
        return batch

    async def finish_production(self):
        self.release_first.set()
        await asyncio.wait_for(self.second_sent.wait(), timeout=2)
        production = [call for call in self.sent if call[0] != DIAGNOSTIC_ORIGIN]
        self.assertEqual(
            production, [(t, PRODUCTION_IMAGE) for t in PRODUCTION_TARGETS]
        )
        async with self.plugin._service.lock:
            self.assertFalse(self.plugin._store.load().outbox)

    async def push(self):
        return await asyncio.wait_for(
            collect(self.plugin.test_push(Event())), timeout=2
        )

    def test_registered_commands_and_permissions(self):
        filters = self.main.filter
        commands = {
            "status",
            "check",
            "migration",
            "migration_release",
            "migration_discard",
            "test-push",
            "test-outbox-prepare",
            "test-outbox-status",
            "test-outbox-deliver",
            "test-outbox-cleanup",
            "test-ai",
            "test-github",
            "subscribe",
            "unsubscribe",
            "subscriptions",
        }
        self.assertEqual(
            set(filters.commands), {("marketwatch", name) for name in commands}
        )
        for (_, name), handler in filters.commands.items():
            with self.subTest(command=name):
                if name == "status":
                    self.assertNotIn(handler, filters.permissions)
                else:
                    self.assertEqual(
                        filters.permissions[handler], filters.PermissionType.ADMIN
                    )
                signature = inspect.signature(handler)
                signature.bind(object(), Event())
                if name == "status":
                    signature.bind(object(), Event(), mode="text")

    async def test_private_and_uninitialized_commands_do_not_send(self):
        self.assertEqual(await self.push(), ["市场观察器尚未完成初始化。"])
        await initialize_plugin(self, self.main, self.plugin)
        replies = await collect(self.plugin.test_push(Event(private=True)))
        self.assertEqual(replies, ["主动推送测试仅可在群聊中使用。"])
        self.assertEqual(self.sent, [])
        self.plugin.html_render.assert_not_awaited()

    async def test_no_plugin_renderer_sends_text_without_using_context_renderer(self):
        self.plugin.html_render = None
        await initialize_plugin(self, self.main, self.plugin)
        self.assertEqual(
            await self.push(), ["Market Watcher 主动推送测试已发送（模式：text）。"]
        )
        self.context.html_render.assert_not_awaited()
        ((target, message),) = self.sent
        self.assertEqual(target, DIAGNOSTIC_ORIGIN)
        self.assertIn("主动推送测试", message)

    async def test_push_between_production_targets_does_not_change_card_or_state(self):
        await self.start_production()
        before = self.plugin._store.load()
        replies = await self.push()
        self.assertEqual(
            replies, ["Market Watcher 主动推送测试已发送（模式：image）。"]
        )
        self.assertEqual(before, self.plugin._store.load())
        await self.finish_production()
        self.assertEqual(
            self.sent,
            [
                (PRODUCTION_TARGETS[0], PRODUCTION_IMAGE),
                (DIAGNOSTIC_ORIGIN, DIAGNOSTIC_IMAGE),
                (PRODUCTION_TARGETS[1], PRODUCTION_IMAGE),
            ],
        )
        self.assertEqual(self.plugin.html_render.await_count, 2)
        self.context.html_render.assert_not_awaited()

    async def test_failed_push_cannot_leak_image_to_next_push_or_production(self):
        await self.start_production()
        self.send_diagnostic.side_effect = RuntimeError("token=SECRET")
        (reply,) = await self.push()
        self.assertIn("astrbot_send_exception", reply)
        self.assertIn("text_fallback", reply)
        self.assertNotIn("SECRET", reply)
        self.assertNotIn(DIAGNOSTIC_ORIGIN, reply)
        self.assertEqual(self.sent[1], (DIAGNOSTIC_ORIGIN, DIAGNOSTIC_IMAGE))
        self.assertIn("主动推送测试", self.sent[2][1])
        self.send_diagnostic.side_effect = None
        self.plugin.config["enable_image_card"] = False
        self.assertIn("模式：text）", (await self.push())[0])
        self.assertIn("主动推送测试", self.sent[-1][1])
        await self.finish_production()

    async def test_cancelled_push_and_overlapping_push_do_not_share_images(self):
        await self.start_production()
        sending = asyncio.Event()

        async def block_image(content):
            if isinstance(content, bytes):
                sending.set()
                await asyncio.Event().wait()
            return True

        self.send_diagnostic.side_effect = block_image
        task = asyncio.create_task(collect(self.plugin.test_push(Event())))
        try:
            await asyncio.wait_for(sending.wait(), timeout=2)
            self.plugin.config["enable_image_card"] = False
            self.assertIn("模式：text）", (await self.push())[0])
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertIn("模式：text）", (await self.push())[0])
        self.assertEqual(self.sent[1], (DIAGNOSTIC_ORIGIN, DIAGNOSTIC_IMAGE))
        self.assertEqual(len(self.sent), 4)
        for target, content in self.sent[2:]:
            self.assertEqual(target, DIAGNOSTIC_ORIGIN)
            self.assertIn("主动推送测试", content)
        await self.finish_production()

    async def test_render_failure_reports_actual_text_fallback(self):
        self.plugin.html_render.side_effect = RuntimeError("token=SECRET")
        await initialize_plugin(self, self.main, self.plugin)
        self.assertEqual(
            await self.push(),
            ["Market Watcher 主动推送测试已发送（模式：text_fallback）。"],
        )
        ((target, message),) = self.sent
        self.assertEqual(target, DIAGNOSTIC_ORIGIN)
        self.assertIn("主动推送测试", message)

    async def test_disabled_collection_still_drains_and_reports_safe_counts(self):
        batch = await self.start_production()
        self.assertIsNone(self.plugin._scheduler.task)
        (result,) = await collect(self.plugin.status(StatusEvent(), "text"))
        (status,) = result.chain
        self.assertIn("自动检查调度：disabled", status)
        self.assertIn("待投递目标：2", status)
        self.assertIn("永久失败目标：1", status)
        self.assertIn("已压缩生产批次累计耗尽：4", status)
        for target in batch.targets:
            self.assertNotIn(target, status)
        self.assertNotIn(batch.message, status)
        self.assertNotIn("插件 7", status)
        await self.finish_production()
        (result,) = await collect(self.plugin.status(StatusEvent(), "text"))
        (status,) = result.chain
        self.assertIn("待投递目标：0", status)
        self.assertIn("永久失败目标：0", status)
        self.assertIn("已压缩生产批次累计耗尽：5", status)


if __name__ == "__main__":
    unittest.main()
