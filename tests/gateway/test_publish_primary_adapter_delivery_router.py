"""Tests that gateway adapter wiring injects delivery_router via set_delivery_router()."""

from gateway.config import GatewayConfig, Platform, PlatformConfig
import gateway.run as gateway_run


class _RouterAwareAdapter:
    def __init__(self):
        self._delivery_router = None
        self.calls = []

    def set_delivery_router(self, router):
        self.calls.append(router)
        self._delivery_router = router


class _MinimalAdapter:
    pass


def _make_runner(tmp_path):
    config = GatewayConfig(platforms={Platform.DISCORD: PlatformConfig(enabled=True)})
    config.sessions_dir = tmp_path / "sessions"
    return gateway_run.GatewayRunner(config)


def test_publish_primary_adapter_injects_delivery_router(tmp_path):
    runner = _make_runner(tmp_path)
    adapter = _RouterAwareAdapter()

    runner._publish_primary_adapter(Platform.DISCORD, adapter)

    assert runner.adapters[Platform.DISCORD] is adapter
    assert adapter.calls == [runner.delivery_router]
    assert adapter._delivery_router is runner.delivery_router


def test_publish_primary_adapter_skips_when_adapter_lacks_setter(tmp_path):
    runner = _make_runner(tmp_path)
    adapter = _MinimalAdapter()

    runner._publish_primary_adapter(Platform.DISCORD, adapter)

    assert runner.adapters[Platform.DISCORD] is adapter


def test_publish_primary_adapter_skips_when_delivery_router_is_none(tmp_path):
    runner = _make_runner(tmp_path)
    runner.delivery_router = None
    adapter = _RouterAwareAdapter()

    runner._publish_primary_adapter(Platform.DISCORD, adapter)

    assert runner.adapters[Platform.DISCORD] is adapter
    assert adapter.calls == []
    assert adapter._delivery_router is None
