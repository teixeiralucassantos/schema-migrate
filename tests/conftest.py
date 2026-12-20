"""Fixtures shared by the suite."""

import pytest

from doubles import FakeConnection


@pytest.fixture
def connection():
    return FakeConnection()
