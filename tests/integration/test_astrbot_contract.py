from __future__ import annotations

import importlib
import importlib.util
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from market_watcher.astrbot_adapter import AstrBotAiClient, AstrBotNotifier


def load_astrbot_contract():
    if importlib.util.find_spec("astrbot") is None:
        raise unittest.SkipTest(
            "AstrBot is not installed; set PYTHONPATH or install AstrBot"
        )
    main_module = importlib.import_module("main")
    event_module = importlib.import_module("astrbot.api.event")
    star_module = importlib.import_module("astrbot.api.star")
    return main_module, event_module.MessageChain, star_module.StarTools


class AstrBotContractIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.main, cls.MessageChain, cls.StarTools = load_astrbot_contract()

    def test_event_module_exports_message_chain(self) -> None:
        self.assertTrue(callable(self.MessageChain))
        self.assertTrue(callable(self.StarTools.get_data_dir))
        context_type = importlib.import_module("astrbot.api.star").Context
        self.assertTrue(callable(context_type.get_current_chat_provider_id))

    def test_status_registration_and_reply_contract(self) -> None:
        import asyncio

        from astrbot.api.event import AstrMessageEvent
        from astrbot.api.message_components import Image, Plain
        from astrbot.core.star.filter.command import CommandFilter
        from astrbot.core.star.star_handler import star_handlers_registry

        from tests.test_status_card import COMMAND, IMAGE

        handlers = star_handlers_registry.get_handlers_by_module_name(
            self.main.__name__
        )
        (status,) = [h for h in handlers if h.handler_name == "status"]
        (command,) = status.event_filters
        self.assertIsInstance(command, CommandFilter)

        async def exercise():
            with tempfile.TemporaryDirectory() as directory:
                plugin = self.main.MarketWatcherPlugin(SimpleNamespace(), {})
                plugin._store = self.main.JsonStateStore(Path(directory) / "state.json")
                plugin.html_render = AsyncMock(return_value=IMAGE)
                event = object.__new__(AstrMessageEvent)
                event.session = "offline:GROUP_MESSAGE:example"
                event.platform_meta = SimpleNamespace(name="aiocqhttp")
                event.is_at_or_wake_command = True
                event.send = AsyncMock(return_value=None)

                async def invoke(message):
                    event.message_str = message
                    event._extras = {}
                    self.assertTrue(command.filter(event, {}))
                    params = event.get_extra("parsed_params")
                    return [r async for r in status.handler(plugin, event, **params)]

                self.assertEqual(await invoke("marketwatch status"), [])
                self.assertEqual(
                    plugin.html_render.await_args.kwargs["umo"],
                    event.unified_msg_origin,
                )
                event.send.assert_awaited_once()
                (chain,) = event.send.await_args.args
                image, caption = chain.chain
                self.assertIsInstance(image, Image)
                self.assertTrue(image.file.startswith("base64://"))
                self.assertIsInstance(caption, Plain)
                self.assertEqual(caption.text, COMMAND)
                (details,) = await invoke(caption.text.removeprefix("/"))
                self.assertIs(details.use_t2i_, False)
                self.assertIs(details.use_markdown_, False)
                self.assertIn("当前队列", details.get_plain_text())
                plugin.html_render.assert_awaited_once()
                event.send.side_effect = RuntimeError("offline")
                (fallback,) = await invoke("marketwatch status")
                self.assertEqual(fallback.get_plain_text(), details.get_plain_text())

        asyncio.run(exercise())

    def test_plugin_construct_initialize_and_terminate(self) -> None:
        class Context:
            async def send_message(self, target, chain):
                return True

            async def llm_generate(self, **kwargs):
                return SimpleNamespace(role="assistant", completion_text="ok")

            async def get_current_chat_provider_id(self, origin):
                return "provider"

        class Http:
            def __init__(self, **kwargs):
                self.kwargs = kwargs

            async def get(self, url, *, headers=None):
                raise AssertionError("initialize must not access the network")

            async def close(self):
                return None

        async def exercise():
            with tempfile.TemporaryDirectory() as directory:
                with (
                    patch.object(
                        self.main.StarTools,
                        "get_data_dir",
                        return_value=Path(directory),
                    ) as data_dir,
                    patch.object(self.main, "AioHttpClient", Http),
                ):
                    plugin = self.main.MarketWatcherPlugin(Context(), {})
                    await plugin.initialize()
                    self.assertIsNotNone(plugin._scheduler)
                    self.assertIs(plugin._service.notifier, plugin._notifier)
                    self.assertIs(plugin._service.ai_intro, plugin._ai_intro)
                    self.assertIs(plugin._ai_intro.client, plugin._ai_client)
                    self.assertEqual(plugin._ai_client.timeout_seconds, 60)
                    data_dir.assert_called_once_with("astrbot_plugin_market_watcher")
                    await plugin.terminate()
                    self.assertIsNone(plugin._scheduler)

        import asyncio

        asyncio.run(exercise())

    def test_llm_generate_and_send_message_boundaries(self) -> None:
        class Context:
            def __init__(self):
                self.llm_calls = []
                self.send_calls = []

            async def llm_generate(self, **kwargs):
                self.llm_calls.append(kwargs)
                return SimpleNamespace(role="assistant", completion_text="导语")

            async def get_current_chat_provider_id(self, origin):
                return "provider"

            async def send_message(self, target, chain):
                self.send_calls.append((target, chain))
                return True

        async def exercise():
            context = Context()
            text = await AstrBotAiClient(context).generate(
                provider_id="provider", prompt="facts", system_prompt="rules"
            )
            self.assertEqual(text, "导语")
            self.assertEqual(context.llm_calls[0]["chat_provider_id"], "provider")
            success, error = await AstrBotNotifier(context).send("umo:test", "message")
            self.assertTrue(success, error)
            self.assertEqual(context.send_calls[0][0], "umo:test")

        import asyncio

        asyncio.run(exercise())


if __name__ == "__main__":
    unittest.main()
