"""The plugin's tests run a real dispatcher with the dispatcher's own test helpers, from its sibling folder."""

import os, sys

DISPATCHER_TESTS = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                                "dispatcher", "tests")
sys.path.insert(0, DISPATCHER_TESTS)