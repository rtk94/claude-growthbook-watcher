import json
from pathlib import Path

import pytest

from claude_growthbook_watcher import watch
from claude_growthbook_watcher.clients import ClientScan

FIXTURES = Path(__file__).parent / "fixtures"


def load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


@pytest.fixture
def flags_a() -> dict:
    return load("claude_json_a.json")


@pytest.fixture
def flags_b() -> dict:
    return load("claude_json_b.json")


@pytest.fixture
def settings_a() -> dict:
    return load("settings_a.json")


@pytest.fixture
def settings_b() -> dict:
    return load("settings_b.json")


@pytest.fixture(autouse=True)
def no_real_proc(monkeypatch):
    """No test reads the real machine's processes: the collector sees no clients unless a test
    passes its own scan."""
    monkeypatch.setattr(watch, "running_clients", lambda: ClientScan([]))
    monkeypatch.setattr(watch, "client_start_times", lambda: [])
