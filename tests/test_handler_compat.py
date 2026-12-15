from __future__ import annotations

import sys
import unittest
from contextlib import contextmanager
from functools import partial
from types import ModuleType, SimpleNamespace
from unittest import mock

from market_watcher import astrbot_handler_compat as compat
from tests.test_test_push import Event, collect, initialize_plugin, load_main_module


class Registry:
    def __init__(self, handlers):
        self.handlers = handlers
        self.module_names = []

    def get_handlers_by_module_name(self, module_name):
        self.module_names.append(module_name)
        return self.handlers


@contextmanager
def installed_registry(registry):
    saved = {
        name: module
        for name, module in sys.modules.items()
        if name == "astrbot" or name.startswith("astrbot.")
    }
    for name in saved:
        sys.modules.pop(name, None)
    modules = {
        "astrbot": ModuleType("astrbot"),
        "astrbot.core": ModuleType("astrbot.core"),
        "astrbot.core.star": ModuleType("astrbot.core.star"),
        "astrbot.core.star.star_handler": ModuleType("astrbot.core.star.star_handler"),
    }
    setattr(
        modules["astrbot.core.star.star_handler"],
        "star_handlers_registry",
        registry,
    )
    sys.modules.update(modules)
    try:
        yield
    finally:
        for name in list(sys.modules):
            if name == "astrbot" or name.startswith("astrbot."):
                sys.modules.pop(name, None)
        sys.modules.update(saved)


def plugin_type(module_name="tests.dynamic_market_watcher"):
    def command(self, event):
        return self.label, event

    return type(
        "Plugin",
        (),
        {
            "__module__": module_name,
            "command": command,
            "not_function": object(),
        },
    )


class HandlerCompatTests(unittest.IsolatedAsyncioTestCase):
    def test_correct_single_binding_is_unchanged(self):
        plugin = plugin_type()
        current = plugin()
        original = plugin.__dict__["command"]
        handler = partial(original, current)
        metadata = SimpleNamespace(handler_name="command", handler=handler)
        registry = Registry([metadata])
        with installed_registry(registry):
            self.assertEqual(compat.normalize_plugin_handler_bindings(current), 0)
        self.assertIs(metadata.handler, handler)
        self.assertEqual(registry.module_names, [plugin.__module__])

    def test_double_and_triple_bindings_converge_to_current_instance(self):
        for depth in (2, 3):
            with self.subTest(depth=depth):
                plugin = plugin_type(f"tests.dynamic_depth_{depth}")
                instances = [plugin() for _ in range(depth)]
                current = instances[-1]
                setattr(current, "label", "current")
                original = plugin.__dict__["command"]
                handler = partial(original, instances[0])
                for item in instances[1:]:
                    handler = partial(handler, item)
                metadata = SimpleNamespace(handler_name="command", handler=handler)
                with installed_registry(Registry([metadata])):
                    self.assertEqual(
                        compat.normalize_plugin_handler_bindings(current), 1
                    )
                self.assertIs(metadata.handler.func, original)
                self.assertEqual(metadata.handler.args, (current,))
                self.assertEqual(metadata.handler("event"), ("current", "event"))

    def test_unsafe_shapes_are_skipped(self):
        plugin = plugin_type()
        current = plugin()
        old = plugin()
        original = plugin.__dict__["command"]

        def other(instance, event):
            return instance, event

        handlers = [
            SimpleNamespace(handler_name="command", handler=partial(other, old)),
            SimpleNamespace(
                handler_name="command", handler=partial(original, object())
            ),
            SimpleNamespace(
                handler_name="command",
                handler=partial(original, old, diagnostic=True),
            ),
            SimpleNamespace(handler_name="not_function", handler=object()),
        ]
        before = [item.handler for item in handlers]
        with installed_registry(Registry(handlers)):
            self.assertEqual(compat.normalize_plugin_handler_bindings(current), 0)
        self.assertEqual([item.handler for item in handlers], before)

    def test_registry_or_api_unavailable_returns_zero(self):
        plugin = plugin_type()
        with mock.patch.object(
            compat.importlib, "import_module", side_effect=ImportError("missing")
        ):
            self.assertEqual(compat.normalize_plugin_handler_bindings(plugin()), 0)
        with mock.patch.object(
            compat.importlib, "import_module", return_value=ModuleType("star_handler")
        ):
            self.assertEqual(compat.normalize_plugin_handler_bindings(plugin()), 0)

    def test_registry_logic_errors_are_not_silenced(self):
        plugin = plugin_type()
        registry = mock.Mock()
        registry.get_handlers_by_module_name.side_effect = RuntimeError("registry bug")
        with installed_registry(registry):
            with self.assertRaisesRegex(RuntimeError, "registry bug"):
                compat.normalize_plugin_handler_bindings(plugin())

    def test_exact_dynamic_and_astrbot_package_module_paths(self):
        for module_name in (
            "tests.dynamic_market_watcher",
            "data.plugins.astrbot_plugin_market_watcher.main",
        ):
            with self.subTest(module_name=module_name):
                plugin = plugin_type(module_name)
                current = plugin()
                metadata = SimpleNamespace(
                    handler_name="command",
                    handler=partial(plugin.__dict__["command"], plugin(), current),
                )
                registry = Registry([metadata])
                with installed_registry(registry):
                    self.assertEqual(
                        compat.normalize_plugin_handler_bindings(current), 1
                    )
                self.assertEqual(registry.module_names, [module_name])

    async def test_reenable_normalization_uses_new_test_push_instance(self):
        main = load_main_module()
        old_context = SimpleNamespace(send_message=mock.AsyncMock(return_value=True))
        new_context = SimpleNamespace(send_message=mock.AsyncMock(return_value=True))
        old = main.MarketWatcherPlugin(old_context, {})
        new = main.MarketWatcherPlugin(new_context, {"enable_image_card": False})
        metadata = SimpleNamespace(
            handler_name="test_push",
            handler=partial(main.MarketWatcherPlugin.test_push, old, new),
        )
        with installed_registry(Registry([metadata])):
            await initialize_plugin(self, main, new)
        event = Event()
        replies = await collect(metadata.handler(event))
        old_context.send_message.assert_not_awaited()
        new_context.send_message.assert_awaited_once()
        target, chain = new_context.send_message.await_args.args
        self.assertEqual(target, event.unified_msg_origin)
        self.assertIn("主动推送测试", chain.chain[0])
        self.assertIn("已发送", replies[0])

    async def test_failed_resource_setup_still_unbinds_stale_instance(self):
        main = load_main_module()
        old = main.MarketWatcherPlugin(object(), {})
        new = main.MarketWatcherPlugin(object(), {})
        metadata = SimpleNamespace(
            handler_name="test_push",
            handler=partial(main.MarketWatcherPlugin.test_push, old, new),
        )
        with (
            installed_registry(Registry([metadata])),
            mock.patch.object(main.StarTools, "get_data_dir", side_effect=OSError),
            self.assertRaises(OSError),
        ):
            await new.initialize()
        replies = await collect(metadata.handler(Event()))
        self.assertEqual(replies, ["市场观察器尚未完成初始化。"])


if __name__ == "__main__":
    unittest.main()
