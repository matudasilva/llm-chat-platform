import threading

import pytest

from app.infra.agent import langchain_runtime


@pytest.fixture(autouse=True)
def fresh_in_flight_slots(monkeypatch):
    """Each test starts with every in-flight slot free."""
    monkeypatch.setattr(
        langchain_runtime, "_slots", threading.BoundedSemaphore(langchain_runtime.MAX_IN_FLIGHT)
    )
