"""An idle lab must generate no requests, including on startup."""

from threading import Event

import pytest

from services.loadgen import loadgen


@pytest.mark.parametrize("rate", [0, -1])
def test_disabled_rate_skips_client(monkeypatch, rate):
    monkeypatch.setattr(loadgen, "RATE", rate)
    monkeypatch.setattr(loadgen.httpx, "Client", lambda **kw: pytest.fail("unexpected connection"))
    loadgen.worker(Event())
