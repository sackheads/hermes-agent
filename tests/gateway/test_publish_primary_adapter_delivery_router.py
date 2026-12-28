"""Tests that gateway adapter wiring injects delivery_router via set_delivery_router()."""

from gateway.config import GatewayConfig, Platform, PlatformConfig
import gateway.run as gateway_run


class _RouterAwareAdapter:
    platform = Platform.DISCORD

    def __init__(self):
        self._delivery_router = None
        self._session_store = None
        self.calls = []

    def set_message_handler(self, handler):
        pass

    def set_fatal_error_handler(self, handler):
        pass

    def set_session_store(self, store):
        self._session_store = store

    def set_delivery_router(self, router):
        self.calls.append(router)
        self._delivery_router = router

    def set_busy_session_handler(self, handler):
        pass

    def set_topic_recovery_fn(self, fn):
        pass

    def set_authorization_check(self, fn):
        pass

    def set_platform_event_handler(self, handler):
        pass


class _MinimalAdapter(_RouterAwareAdapter):
    set_delivery_router = None  # type: ignore[assignment]


def _make_runner(tmp_path):
    config = GatewayConfig(platforms={Platform.DISCORD: PlatformConfig(enabled=True)})
    config.sessions_dir = tmp_path / "sessions"
    return gateway_run.GatewayRunner(config)


def test_wire_adapter_handlers_injects_delivery_router_and_adapters(tmp_path):
    runner = _make_runner(tmp_path)
    adapter = _RouterAwareAdapter()

    runner._wire_adapter_handlers(adapter)

    assert adapter.calls == [runner.delivery_router]
    assert adapter._delivery_router is runner.delivery_router
    assert runner.delivery_router.adapters is runner.adapters


def test_wire_adapter_handlers_skips_when_adapter_lacks_setter(tmp_path):
    runner = _make_runner(tmp_path)
    adapter = _MinimalAdapter()

    runner._wire_adapter_handlers(adapter)

    assert adapter._delivery_router is None


def test_wire_adapter_handlers_skips_when_delivery_router_is_none(tmp_path):
    runner = _make_runner(tmp_path)
    runner.delivery_router = None
    adapter = _RouterAwareAdapter()

    runner._wire_adapter_handlers(adapter)

    assert adapter.calls == []
    assert adapter._delivery_router is None
