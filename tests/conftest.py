from __future__ import annotations

import secrets
from unittest.mock import patch

import pytest


@pytest.fixture(autouse=True)
def unique_container_prefix():
    """Patch get_container_prefix() to return a unique prefix per test."""
    prefix = f"foreman-test-{secrets.token_hex(3)}"
    with patch("foreman.session.get_container_prefix", return_value=prefix):
        yield prefix
