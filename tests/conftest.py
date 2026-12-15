"""The plugin's tests run a real dispatcher with the dispatcher's own test helpers, from its sibling folder.
No test touches Claude Code's real saved sessions or asks what's used: the runner's store and usage are
always fakes."""

import os, sys

import pytest

DISPATCHER_TESTS = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                                "dispatcher", "tests")
sys.path.insert(0, DISPATCHER_TESTS)


@pytest.fixture(autouse=True)
def fake_store(monkeypatch):
    """Claude Code's saved sessions, for every test: none, unless a test adds some."""
    from claude_runner import runner
    from fakes import FakeStore, FakeUsage
    store = FakeStore()
    monkeypatch.setattr(runner, "Store", lambda: store)
    monkeypatch.setattr(runner, "Usage", FakeUsage)
    return store