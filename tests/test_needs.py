"""Which dispatcher and runner the plugin works with."""

import importlib, logging, sys

import pytest

import claude_code
from claude_code import needs
from claude_runner import VERSION as RUNNER
from dispatcher.plugins import PluginError
from dispatcher.service import VERSION as DISPATCHER


def test_the_sibling_dispatcher_is_one_it_has_been_tested_with():
    """If this fails, the dispatcher's version went past what the plugin says it works with: if the rest of the
    tests pass, raise DISPATCHER's limit in needs.py and the README."""
    oldest, untested = needs.DISPATCHER
    assert needs.parts(oldest) <= needs.parts(DISPATCHER) < needs.parts(untested)
    assert not needs.old_runner(RUNNER)


@pytest.mark.parametrize("version, warned", [("0.5.0", False), ("0.5.12", False), ("0.6.0", True), ("0.10.0", True), ("1.0.0", True)])
def test_a_newer_dispatcher_is_warned_about(version, warned, caplog):
    needs.check_dispatcher(version)
    assert [getattr(r, "event") for r in caplog.records] == (["untested_version"] if warned else [])


def test_an_older_dispatcher_is_refused_before_anything_else_is_imported(monkeypatch):
    monkeypatch.setattr("dispatcher.service.VERSION", "0.4.0")
    # What an old dispatcher would be missing
    monkeypatch.setitem(sys.modules, "dispatcher.notes.links", None)
    for name in [n for n in sys.modules if n == "claude_code" or n.startswith("claude_code.")]:
        monkeypatch.delitem(sys.modules, name)
    with pytest.raises(PluginError, match="^claude_code needs dispatcher 0.5.0 or later; this is 0.4.0$"):
        importlib.import_module("claude_code")


@pytest.mark.parametrize("version, old", [("0.1.3", True), ("0.2.0", False), ("0.10.0", False), ("", True)])
def test_an_older_runner(version, old):
    assert needs.old_runner(version) is old