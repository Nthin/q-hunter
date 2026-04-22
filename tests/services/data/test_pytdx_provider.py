from __future__ import annotations

import sys
import types

from app.services.data.pytdx_provider import PytdxProvider


def test_ensure_client_passes_explicit_timeout(monkeypatch):
    calls: list[tuple[str, int, int | None]] = []

    class FakeAPI:
        def __init__(self, *args, **kwargs):
            pass

        def connect(self, host: str, port: int, time_out: int | None = None):
            calls.append((host, port, time_out))
            return True

    fake_pytdx = types.ModuleType("pytdx")
    fake_pytdx.__path__ = []
    fake_hq = types.ModuleType("pytdx.hq")
    fake_hq.TdxHq_API = FakeAPI
    fake_pytdx.hq = fake_hq
    monkeypatch.setitem(sys.modules, "pytdx", fake_pytdx)
    monkeypatch.setitem(sys.modules, "pytdx.hq", fake_hq)

    provider = PytdxProvider()
    monkeypatch.setattr(provider, "is_enabled", lambda: True)
    monkeypatch.setattr(provider, "_in_cooldown", lambda: False)
    monkeypatch.setattr(provider, "_get_hosts", lambda: [("127.0.0.1", 7709)])

    api = provider._ensure_client()

    assert api is not None
    assert calls == [("127.0.0.1", 7709, 3)]
