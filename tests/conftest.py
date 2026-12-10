import json
from pathlib import Path

import pytest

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
