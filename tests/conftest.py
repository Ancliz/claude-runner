"""The plugin's tests run a real dispatcher with the dispatcher's own test helpers, from its sibling folder.
No test touches Claude Code's real saved sessions: the runner's store is always a fake."""

import os, sys

import pytest

DISPATCHER_TESTS = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                                "dispatcher", "tests")
sys.path.insert(0, DISPATCHER_TESTS)


@pytest.fixture(autouse=True)
def fake_store(monkeypatch):
    """Claude Code's saved sessions, for every test: none, unless a test adds some."""
    from claude_runner import runner
    from fakes import FakeStore
    store = FakeStore()
    monkeypatch.setattr(runner, "Store", lambda: store)
    return store