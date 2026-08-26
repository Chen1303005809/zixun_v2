from __future__ import annotations

from zixun_v2.adapters.base import SourceAdapter
from zixun_v2.adapters.eastmoney import EastmoneyAdapter
from zixun_v2.adapters.fixture import FixtureAdapter
from zixun_v2.adapters.http import HttpTransport, PlaywrightTransport
from zixun_v2.adapters.mysteel import MysteelAdapter
from zixun_v2.adapters.ppi100 import Ppi100Adapter
from zixun_v2.settings import Settings, get_settings


class AdapterRegistry:
    def __init__(self, settings: Settings | None = None) -> None:
        settings = settings or get_settings()
        transport = HttpTransport(
            timeout_seconds=settings.http_timeout_seconds,
            interval_seconds=settings.domain_interval_seconds,
        )
        browser_transport = PlaywrightTransport(
            timeout_seconds=settings.http_timeout_seconds,
            interval_seconds=settings.domain_interval_seconds,
        )
        self.transport = transport
        self.browser_transport = browser_transport
        self._adapters: dict[str, SourceAdapter] = {
            "fixture": FixtureAdapter(),
            "eastmoney": EastmoneyAdapter(transport),
            "mysteel": MysteelAdapter(transport),
            "ppi100": Ppi100Adapter(browser_transport),
        }

    @property
    def names(self) -> set[str]:
        return set(self._adapters)

    def get(self, name: str) -> SourceAdapter:
        try:
            return self._adapters[name]
        except KeyError as exc:
            raise KeyError(f"unknown adapter: {name}") from exc

    def close(self) -> None:
        self.transport.close()
        self.browser_transport.close()
