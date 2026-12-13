"""Which questions are for an open session, and when it loses the focus or closes."""

import time

import pytest

from claude_code import session as s
from dispatcher.notes.inference import Inference


def made(**changes):
    return s.Session("render-box", **changes)


@pytest.mark.parametrize("text, found, verdict", [
    ("where are we at?", Inference(None, "unclear"), True),
    ("how's it going with that?", Inference(None, "unclear"), True),
    ("ask claude code about the fans", Inference(None, "unclear"), True),
    ("what about the render box fans?", Inference("render-box", "named"), True),
    ("how's the garden going? where are we at", Inference("garden", "named"), True),
    ("plan the garden beds", Inference("garden", "named"), False),
    # Worked out from shared words, not named: too loose to move the focus
    ("water the beds", Inference("garden", "notes"), None),
    ("and the other disk?", Inference(None, "unclear"), None)
])
def test_which_questions_are_for_the_session(text, found, verdict):
    assert s.for_session(made(), text, found) is verdict


def test_the_focus_lapses_after_quiet_but_not_while_a_turn_runs():
    quiet = made(last=time.monotonic() - s.FOCUS_MINUTES * 60 - 1)
    busy = made(last=time.monotonic() - s.FOCUS_MINUTES * 60 - 1, running={3})
    assert quiet.focus_lapsed() and not busy.focus_lapsed()
    assert not made().focus_lapsed()


def test_it_closes_when_idle_later_when_unfocused():
    focused = made(last=time.monotonic() - s.IDLE_FOCUSED_MINUTES * 60 - 1)
    unfocused = made(focused=False, last=time.monotonic() - s.IDLE_FOCUSED_MINUTES * 60 - 1)
    running = made(last=0.0, running={1})
    assert focused.idle() and not unfocused.idle() and not running.idle()
    assert made(focused=False, last=time.monotonic() - s.IDLE_MINUTES * 60 - 1).idle()
