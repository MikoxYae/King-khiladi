"""Shared pytest fixtures for the President test suite.

Tests never touch a real MongoDB instance -- ``mongomock_motor`` provides an
in-memory async client that mimics Motor's API closely enough for our
repositories, which only use standard find/update/aggregate/index calls.
"""

import datetime as _datetime
import sys
from pathlib import Path

import pytest

# Allow `import config`, `import database.orders`, etc. as the app code does,
# regardless of the directory pytest is invoked from.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mongomock_motor import AsyncMongoMockClient  # noqa: E402

from database import db as _db_module  # noqa: E402


# ---------------------------------------------------------------------------
# mongomock compatibility shim: real MongoDB's `$add` accepts one date
# operand plus one or more numeric (millisecond) operands and returns a
# date, per the server's date-arithmetic rules. mongomock 4.3.0's `$add`
# asserts every operand is a plain number and raises otherwise, so any
# pipeline computing a new `expires_at` via `$add` (e.g.
# ``database.memberships.activate_or_extend``) cannot run under the
# in-memory test double at all. This patches only the in-test mongomock
# import to add the same date-aware handling mongomock's own `$subtract`
# already has -- production code (``activate_or_extend`` itself) is
# untouched and keeps running against real MongoDB's native `$add`.
try:
    from mongomock import aggregate as _mongomock_aggregate

    _original_handle_arithmetic_operator = _mongomock_aggregate._Parser._handle_arithmetic_operator

    def _patched_handle_arithmetic_operator(self, operator, values):
        if operator == "$add" and isinstance(values, (list, tuple)):
            parsed_values = list(self.parse_many(values))
            if any(value is None for value in parsed_values):
                return None
            dates = [v for v in parsed_values if isinstance(v, _datetime.datetime)]
            numbers_ = [v for v in parsed_values if not isinstance(v, _datetime.datetime)]
            if dates:
                if len(dates) > 1:
                    raise AssertionError("$add supports at most one date operand")
                result = dates[0]
                for number in numbers_:
                    result = result + _datetime.timedelta(milliseconds=number)
                return result
        return _original_handle_arithmetic_operator(self, operator, values)

    _mongomock_aggregate._Parser._handle_arithmetic_operator = _patched_handle_arithmetic_operator
except ImportError:  # pragma: no cover - mongomock is a required dev dependency
    pass


@pytest.fixture
async def mock_db():
    """Point the app's global ``db`` singleton at a fresh in-memory database
    for the duration of one test, then restore whatever was there before."""
    # tz_aware=True mirrors database/db.py's real AsyncIOMotorClient config, so
    # datetimes round-trip as timezone-aware (matching production) instead of
    # naive -- without this, any code comparing a stored datetime against a
    # freshly created `datetime.now(timezone.utc)` raises TypeError only
    # under the mock, never against real MongoDB.
    client = AsyncMongoMockClient(tz_aware=True)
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
