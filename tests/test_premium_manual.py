"""Tests for staff manual premium management: /addpremium, /removepremium,
/premiumlist, and the channel_sweep.py removal-sequence extraction they
reuse.

Covers: duration parsing, the atomic manual-grant/-removal DB primitives
(idempotency, lifetime protection), pagination, staff gating on every
command and callback, the full add/remove confirm flows (including
idempotent double-confirm and stale/mismatched-session rejection), channel
delivery/removal reuse, owner-as-actor notification dedup, and graceful
notification-failure reporting.
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from bson import ObjectId

import plugins.premium_manual as pm
from database import catalog as catalog_db
from database import channel_access as ca
from database import memberships as memberships_db
from database.sessions import get_session, start_session
from utils import format_manual_duration_label, parse_manual_duration


# ---------------------------------------------------------------------------
# utils.parse_manual_duration
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "raw,expected",
    [
        ("lifetime", (None, True)),
        ("LIFETIME", (None, True)),
        ("30d", (30, False)),
        ("2w", (14, False)),
        ("6m", (180, False)),
        ("1y", (365, False)),
    ],
)
def test_parse_manual_duration_valid(raw, expected):
    assert parse_manual_duration(raw) == expected


@pytest.mark.parametrize("raw", ["", "0d", "-1d", "30", "d30", "30x", "99999y", "  "])
def test_parse_manual_duration_invalid(raw):
    assert parse_manual_duration(raw) is None


def test_format_manual_duration_label():
    assert format_manual_duration_label(None, True) == "Lifetime"
    assert format_manual_duration_label(30, False) == "30 day(s)"


# ---------------------------------------------------------------------------
# database.memberships manual grant/removal primitives
# ---------------------------------------------------------------------------

def _product(**overrides):
    doc = {
        "_id": ObjectId(),
        "code": "abc123",
        "name": "VIP",
        "enabled": True,
        "deleted": False,
    }
    doc.update(overrides)
    return doc


@pytest.mark.asyncio
async def test_add_manual_grant_lifetime_never_downgraded(mock_db):
    product = _product()
    user_id = 111

    lifetime_membership = await memberships_db.add_manual_grant(
        user_id=user_id, product=product, duration_days=None, is_lifetime=True,
        action_id="aaaa0001", added_by=999,
    )
    assert lifetime_membership["is_lifetime"] is True

    # A subsequent *timed* manual grant must never downgrade the lifetime.
    result = await memberships_db.add_manual_grant(
        user_id=user_id, product=product, duration_days=30, is_lifetime=False,
        action_id="aaaa0002", added_by=999,
    )
    assert result["is_lifetime"] is True


@pytest.mark.asyncio
async def test_add_manual_grant_stacks_and_is_idempotent_on_action_id(mock_db):
    product = _product()
    user_id = 222

    first = await memberships_db.add_manual_grant(
        user_id=user_id, product=product, duration_days=30, is_lifetime=False,
        action_id="bbbb0001", added_by=999,
    )
    first_expiry = first["expires_at"]

    # Extension stacks from current expiry.
    second = await memberships_db.add_manual_grant(
        user_id=user_id, product=product, duration_days=30, is_lifetime=False,
        action_id="bbbb0002", added_by=999,
    )
    assert second["expires_at"] > first_expiry

    # Replaying the *same* action_id must not extend again (idempotent).
    replay = await memberships_db.add_manual_grant(
        user_id=user_id, product=product, duration_days=30, is_lifetime=False,
        action_id="bbbb0002", added_by=999,
    )
    assert replay["expires_at"] == second["expires_at"]
    assert "bbbb0002" in replay["manual_grant_ids"]
    assert replay["manual_grant_ids"].count("bbbb0002") == 1

    # No order document was ever written for a manual grant.
    assert await mock_db["orders"].count_documents({}) == 0


@pytest.mark.asyncio
async def test_remove_manual_grant_idempotent_second_call_is_noop(mock_db):
    product = _product()
    user_id = 333

    await memberships_db.add_manual_grant(
        user_id=user_id, product=product, duration_days=30, is_lifetime=False,
        action_id="cccc0001", added_by=999,
    )

    removed = await memberships_db.remove_manual_grant(
        user_id=user_id, product_id=product["_id"], action_id="dddd0001", removed_by=999,
    )
    assert removed is not None
    assert removed["status"] == "removed"
    assert removed["is_lifetime"] is False

    # A replayed/double-clicked confirm after the first successful removal
    # must be a no-op (no matching *active* membership left), not an error.
    replay = await memberships_db.remove_manual_grant(
        user_id=user_id, product_id=product["_id"], action_id="dddd0002", removed_by=999,
    )
    assert replay is None


@pytest.mark.asyncio
async def test_list_and_count_active_memberships_paginated(mock_db):
    product = _product()
    for uid in range(5):
        await memberships_db.add_manual_grant(
            user_id=1000 + uid, product=product, duration_days=30, is_lifetime=False,
            action_id=f"page{uid:04d}", added_by=999,
        )

    assert await memberships_db.count_active_memberships() == 5

    page0 = await memberships_db.list_active_memberships_paginated(skip=0, limit=3)
    page1 = await memberships_db.list_active_memberships_paginated(skip=3, limit=3)
    assert len(page0) == 3
    assert len(page1) == 2
    assert {m["user_id"] for m in page0} | {m["user_id"] for m in page1} == {
        1000, 1001, 1002, 1003, 1004
    }


# ---------------------------------------------------------------------------
# Staff gating on entry commands
# ---------------------------------------------------------------------------

class _FakeUser:
    def __init__(self, user_id):
        self.id = user_id


class _FakeMessage:
    def __init__(self, user_id, text=""):
        self.from_user = _FakeUser(user_id)
        self.text = text
        self.replies = []

        class _Chat:
            id = user_id

        self.chat = _Chat()
        self.id = 1

    async def reply_text(self, text, reply_markup=None):
        self.replies.append(text)

        class _Sent:
            class chat:
                id = 1
            id = 42

        return _Sent()

    async def delete(self):
        pass


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "handler_name",
    ["cmd_addpremium", "cmd_removepremium", "cmd_premiumlist"],
)
async def test_entry_commands_reject_non_staff(mock_db, handler_name):
    with patch("plugins.premium_manual.is_staff", new=AsyncMock(return_value=False)):
        handler = getattr(pm, handler_name)
        message = _FakeMessage(555, text="/addpremium")
        await handler(client=None, message=message)

    assert message.replies
    assert pm._STAFF_ONLY_ALERT in message.replies[0]
    assert await get_session(555) is None


# ---------------------------------------------------------------------------
# Full flow helpers
# ---------------------------------------------------------------------------

class _FakeEditableMessage:
    """Stand-in for the persistent bot menu message: supports edit_text and
    tracks every edit for assertions."""

    def __init__(self, chat_id, message_id):
        class _Chat:
            id = chat_id

        self.chat = _Chat()
        self.id = message_id
        self.photo = None
        self.edits = []

    async def edit_text(self, text, reply_markup=None):
        self.edits.append(text)

    async def edit_caption(self, caption, reply_markup=None):
        self.edits.append(caption)

    async def delete(self):
        pass


class _FakeClient:
    def __init__(self):
        self.sent_messages = []  # (user_id, text)
        self.messages_by_id = {}

    async def send_message(self, user_id, text, reply_markup=None):
        self.sent_messages.append((user_id, text))
        msg = _FakeEditableMessage(user_id, len(self.sent_messages))
        return msg

    async def get_messages(self, chat_id, message_id):
        return self.messages_by_id.get((chat_id, message_id))


class _FakeCallbackQuery:
    def __init__(self, staff_id, message, token, match_group):
        self.from_user = _FakeUser(staff_id)
        self.message = message
        self.answers = []

        class _Match:
            def group(self, n):
                return match_group

        self.matches = [_Match()]

    async def answer(self, text=None, show_alert=False):
        self.answers.append((text, show_alert))


async def _setup_product(mock_db, **overrides):
    product = _product(**overrides)
    await mock_db["products"].insert_one(product)
    return product


@pytest.mark.asyncio
async def test_addpremium_full_flow_lifetime_grant_notifies_and_delivers_channel(mock_db):
    staff_id = 10
    target_user_id = 20
    product = await _setup_product(mock_db, access_channel={"channel_id": -100123, "channel_title": "VIP"})

    menu = _FakeEditableMessage(staff_id, 1)
    client = _FakeClient()
    client.messages_by_id[(staff_id, 1)] = menu

    await start_session(
        staff_id, flow="addpremium", step="awaiting_user_id",
        menu_chat_id=staff_id, menu_message_id=1, return_view="premium_manual_cancel", data={},
    )

    with patch("plugins.premium_manual.is_staff", new=AsyncMock(return_value=True)):
        # Step 1: user id text input.
        session = await get_session(staff_id)
        message = _FakeMessage(staff_id, text=str(target_user_id))
        await pm.handle_addpremium_text_input(client, message, session)
        session = await get_session(staff_id)
        assert session["step"] == "awaiting_product"
        assert session["data"]["target_user_id"] == target_user_id

        # Step 2: product pick callback.
        cq = _FakeCallbackQuery(staff_id, menu, token=None, match_group=product["code"])
        await pm.premium_add_pick_callback(client, cq)
        session = await get_session(staff_id)
        assert session["step"] == "awaiting_duration"

        # Step 3: duration text input -> lifetime.
        message2 = _FakeMessage(staff_id, text="lifetime")
        await pm.handle_addpremium_text_input(client, message2, session)
        session = await get_session(staff_id)
        assert session["step"] == "confirm"
        action_id = session["data"]["action_id"]

        with patch("plugins.premium_manual.deliver_product_channel_access", new=AsyncMock(return_value=True)) as mocked_deliver:
            cq2 = _FakeCallbackQuery(staff_id, menu, token=action_id, match_group=action_id)
            await pm.premium_add_confirm_callback(client, cq2)

    # Session cleared after a successful confirm.
    assert await get_session(staff_id) is None

    membership = await memberships_db.get_membership(target_user_id, product["_id"])
    assert membership["is_lifetime"] is True

    mocked_deliver.assert_awaited_once()
    assert mocked_deliver.await_args.kwargs["order_id"] == f"manual:{action_id}"

    # Target user notified, owner (non-actor) audit-notified.
    notified_ids = {uid for uid, _ in client.sent_messages}
    assert target_user_id in notified_ids
    import config
    assert config.OWNER_ID in notified_ids

    assert "ᴘʀᴇᴍɪᴜᴍ ᴀᴅᴅᴇᴅ" in menu.edits[-1]


@pytest.mark.asyncio
async def test_addpremium_confirm_is_idempotent_against_double_click(mock_db):
    staff_id = 11
    target_user_id = 21
    product = await _setup_product(mock_db)

    menu = _FakeEditableMessage(staff_id, 1)
    client = _FakeClient()
    client.messages_by_id[(staff_id, 1)] = menu

    action_id = "deadbeef"
    await start_session(
        staff_id, flow="addpremium", step="confirm",
        menu_chat_id=staff_id, menu_message_id=1, return_view="premium_manual_cancel",
        data={
            "target_user_id": target_user_id,
            "product_id": product["_id"],
            "product_code": product["code"],
            "product_name": product["name"],
            "duration_days": 30,
            "is_lifetime": False,
            "action_id": action_id,
        },
    )

    with patch("plugins.premium_manual.is_staff", new=AsyncMock(return_value=True)):
        cq1 = _FakeCallbackQuery(staff_id, menu, token=action_id, match_group=action_id)
        await pm.premium_add_confirm_callback(client, cq1)
        assert await get_session(staff_id) is None
        membership = await memberships_db.get_membership(target_user_id, product["_id"])
        first_expiry = membership["expires_at"]

        # Second click: session is already gone -> must be rejected as expired,
        # never re-executed.
        cq2 = _FakeCallbackQuery(staff_id, menu, token=action_id, match_group=action_id)
        await pm.premium_add_confirm_callback(client, cq2)
        assert cq2.answers[0][0] == pm._EXPIRED_ALERT

    membership_after = await memberships_db.get_membership(target_user_id, product["_id"])
    assert membership_after["expires_at"] == first_expiry


@pytest.mark.asyncio
async def test_addpremium_confirm_rejects_mismatched_menu_message(mock_db):
    """Bound to (staff user, session, exact menu message) -- a callback that
    arrives on a *different* message than the one the session was started
    against must be rejected even if the token matches."""
    staff_id = 12
    action_id = "cafef00d"
    await start_session(
        staff_id, flow="addpremium", step="confirm",
        menu_chat_id=staff_id, menu_message_id=1, return_view="premium_manual_cancel",
        data={"action_id": action_id},
    )

    other_message = _FakeEditableMessage(staff_id, 999)  # wrong message id
    cq = _FakeCallbackQuery(staff_id, other_message, token=action_id, match_group=action_id)
    with patch("plugins.premium_manual.is_staff", new=AsyncMock(return_value=True)):
        await pm.premium_add_confirm_callback(client=_FakeClient(), callback_query=cq)

    assert cq.answers[0][0] == pm._EXPIRED_ALERT
    # Session must be left untouched (not cleared) since this callback never
    # passed validation.
    assert await get_session(staff_id) is not None


@pytest.mark.asyncio
async def test_removepremium_lifetime_grant_shows_warning_then_removes_and_revokes_channel(mock_db):
    staff_id = 30
    target_user_id = 40
    product = await _setup_product(mock_db, access_channel={"channel_id": -100777, "channel_title": "VIP"})

    membership = await memberships_db.add_manual_grant(
        user_id=target_user_id, product=product, duration_days=None, is_lifetime=True,
        action_id="lifetimegrant0", added_by=999,
    )
    access_record = {
        "access_id": "acc-1",
        "membership_id": membership["_id"],
        "user_id": target_user_id,
        "channel_id": -100777,
        "channel_title": "VIP",
        "product_name": product["name"],
        "status": "approved",
    }
    await mock_db["channel_access"].insert_one(access_record)

    menu = _FakeEditableMessage(staff_id, 1)
    client = _FakeClient()
    client.messages_by_id[(staff_id, 1)] = menu

    await start_session(
        staff_id, flow="removepremium", step="awaiting_product",
        menu_chat_id=staff_id, menu_message_id=1, return_view="premium_manual_cancel",
        data={"target_user_id": target_user_id},
    )
    session = await get_session(staff_id)

    with patch("plugins.premium_manual.is_staff", new=AsyncMock(return_value=True)):
        cq = _FakeCallbackQuery(staff_id, menu, token=None, match_group=product["code"])
        await pm.premium_remove_pick_callback(client, cq)
        assert "irreversible" in menu.edits[-1].lower() or "ɪʀʀᴇᴠᴇʀsɪʙʟᴇ" in menu.edits[-1].lower()

        session = await get_session(staff_id)
        action_id = session["data"]["action_id"]

        with patch("plugins.premium_manual.revoke_channel_access_record", new=AsyncMock()) as mocked_revoke:
            cq2 = _FakeCallbackQuery(staff_id, menu, token=action_id, match_group=action_id)
            await pm.premium_remove_confirm_callback(client, cq2)

    assert await get_session(staff_id) is None
    mocked_revoke.assert_awaited_once()

    updated = await memberships_db.get_membership(target_user_id, product["_id"])
    assert updated["status"] == "removed"

    notified_ids = {uid for uid, _ in client.sent_messages}
    assert target_user_id in notified_ids


@pytest.mark.asyncio
async def test_removepremium_confirm_already_removed_is_graceful_noop(mock_db):
    staff_id = 31
    target_user_id = 41
    product = await _setup_product(mock_db)

    membership = await memberships_db.add_manual_grant(
        user_id=target_user_id, product=product, duration_days=30, is_lifetime=False,
        action_id="rmgrant0001", added_by=999,
    )
    # Simulate the membership already being removed by an earlier confirm.
    await memberships_db.remove_manual_grant(
        user_id=target_user_id, product_id=product["_id"], action_id="rmalready01", removed_by=999,
    )

    menu = _FakeEditableMessage(staff_id, 1)
    client = _FakeClient()
    action_id = "feedface"
    await start_session(
        staff_id, flow="removepremium", step="confirm",
        menu_chat_id=staff_id, menu_message_id=1, return_view="premium_manual_cancel",
        data={
            "target_user_id": target_user_id,
            "product_id": product["_id"],
            "product_code": product["code"],
            "product_name": product["name"],
            "action_id": action_id,
        },
    )

    with patch("plugins.premium_manual.is_staff", new=AsyncMock(return_value=True)):
        cq = _FakeCallbackQuery(staff_id, menu, token=action_id, match_group=action_id)
        await pm.premium_remove_confirm_callback(client, cq)

    assert "already" in menu.edits[-1].lower() or "ᴀʟʀᴇᴀᴅʏ" in menu.edits[-1].lower()
    assert client.sent_messages == []  # no notifications sent for a no-op


@pytest.mark.asyncio
async def test_owner_actor_skips_duplicate_owner_notification(mock_db):
    """When the owner performs the grant themselves, the audit notification
    to the owner must be skipped (they already know -- no duplicate ping)."""
    import config

    product = await _setup_product(mock_db)
    target_user_id = 50

    message = _FakeEditableMessage(config.OWNER_ID, 1)
    client = _FakeClient()

    await pm._execute_addpremium(
        client, message, config.OWNER_ID,
        {
            "target_user_id": target_user_id,
            "product_id": product["_id"],
            "duration_days": 30,
            "is_lifetime": False,
            "action_id": "ownerskip1",
        },
    )

    notified_ids = [uid for uid, _ in client.sent_messages]
    assert notified_ids.count(config.OWNER_ID) == 0
    assert target_user_id in notified_ids


@pytest.mark.asyncio
async def test_notification_failure_is_reported_gracefully_not_raised(mock_db):
    product = await _setup_product(mock_db)
    target_user_id = 60
    staff_id = 999999  # non-owner staff so an owner notification is attempted too

    message = _FakeEditableMessage(staff_id, 1)

    class _FailingClient(_FakeClient):
        async def send_message(self, user_id, text, reply_markup=None):
            raise RuntimeError("blocked by user")

    client = _FailingClient()

    # Must not raise even though every notification attempt fails.
    await pm._execute_addpremium(
        client, message, staff_id,
        {
            "target_user_id": target_user_id,
            "product_id": product["_id"],
            "duration_days": 30,
            "is_lifetime": False,
            "action_id": "notifyfail1",
        },
    )

    final_text = message.edits[-1]
    assert "notification" in final_text.lower() or "ɴᴏᴛɪғɪᴄᴀᴛɪᴏɴ" in final_text.lower()
    # The membership grant itself must still have succeeded.
    membership = await memberships_db.get_membership(target_user_id, product["_id"])
    assert membership is not None
    assert membership["status"] == "active"


# ---------------------------------------------------------------------------
# /premiumlist pagination + staff gating on every callback
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_premiumlist_pagination(mock_db):
    product = await _setup_product(mock_db)
    for uid in range(10):
        await memberships_db.add_manual_grant(
            user_id=2000 + uid, product=product, duration_days=30, is_lifetime=False,
            action_id=f"lst{uid:05d}", added_by=999,
        )

    text0, _ = await pm._build_list_page(0)
    text1, _ = await pm._build_list_page(1)
    assert "2000" in text0 or "2007" in text0
    assert text0 != text1


@pytest.mark.asyncio
async def test_premiumlist_noop_callback_requires_staff():
    with patch("plugins.premium_manual.is_staff", new=AsyncMock(return_value=False)):
        cq = _FakeCallbackQuery(777, message=None, token=None, match_group=None)
        await pm.premium_list_noop_callback(client=None, callback_query=cq)

    assert cq.answers
    assert cq.answers[0][1] is True  # show_alert=True denial


# ---------------------------------------------------------------------------
# services/channel_sweep.py extraction regression: the class method must
# delegate to the exact same module-level sequence /removepremium reuses.
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_channel_sweep_class_method_delegates_to_module_level_function():
    import services.channel_sweep as channel_sweep

    sweep = channel_sweep.ChannelAccessSweep.__new__(channel_sweep.ChannelAccessSweep)
    sweep._client = object()
    record = {"access_id": "x", "user_id": 1, "channel_id": -100}

    with patch("services.channel_sweep.revoke_channel_access_record", new=AsyncMock()) as mocked:
        await sweep._revoke_channel_access(record)

    mocked.assert_awaited_once_with(sweep._client, record)
