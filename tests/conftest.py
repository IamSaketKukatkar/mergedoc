import os

import pytest

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures")
TRACE_FIXTURE = os.path.join(FIXTURES, "trace-head-3000.js")


@pytest.fixture
def trace_path():
    return TRACE_FIXTURE


def sync(a, b):
    """Two-way state-vector sync between two docs."""
    to_b = a.encode_update(b.encode_state_vector())
    to_a = b.encode_update(a.encode_state_vector())
    b.apply_update(to_b)
    a.apply_update(to_a)
