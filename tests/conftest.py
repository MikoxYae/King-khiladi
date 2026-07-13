"""Shared pytest fixtures for the President test suite.

Tests never touch a real MongoDB instance -- ``mongomock_motor`` provides an
in-memory async client that mimics Motor's API closely enough for our
repositories, which only use standard find/update/aggregate/index calls.
"""

import sys
from pathlib import Path

import pytest

# Allow `import config`, `import database.orders`, etc. as the app code does,
# regardless of the directory pytest is invoked from.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mongomock_motor import AsyncMongoMockClient  # noqa: E402

from database import db as _db_module  # noqa: E402


@pytest.fixture
async def mock_db():
    """Point the app's global ``db`` singleton at a fresh in-memory database
    for the duration of one test, then restore whatever was there before."""
    client = AsyncMongoMockClient()
    fake_db = client["test_miko"]

    previous_client = _db_module.db._client
    previous_db = _db_module.db._db
    _db_module.db._client = client
    _db_module.db._db = fake_db
    try:
        yield fake_db
    finally:
        _db_module.db._client = previous_client
        _db_module.db._db = previous_db
