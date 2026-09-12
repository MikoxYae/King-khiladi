from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_fresh_orders_are_not_polled_before_payment():
    source = (ROOT / "database" / "orders.py").read_text(encoding="utf-8")
    assert '"verification_started": False' in source
    assert '"next_check_at": expires_at' in source
    assert '"verification_started": True' in source


def test_pending_worker_only_selects_armed_orders():
    source = (ROOT / "database" / "orders.py").read_text(encoding="utf-8")
    section = source.split("async def list_due_pending_orders", 1)[1].split(
        "async def list_due_review_orders", 1
    )[0]
    assert '"verification_started": True' in section


def test_manual_check_arms_background_retries():
    source = (ROOT / "database" / "orders.py").read_text(encoding="utf-8")
    section = source.split("async def try_acquire_check_lease", 1)[1].split(
        "# ---------------------------------------------------------------------------", 1
    )[0]
    assert '"verification_started": True' in section


def test_ui_says_pay_before_verify():
    source = (ROOT / "plugins" / "buy.py").read_text(encoding="utf-8")
    assert "ɪ ʜᴀᴠᴇ ᴘᴀɪᴅ • ᴠᴇʀɪғʏ" in source
    assert "ᴀғᴛᴇʀ ᴘᴀʏᴍᴇɴᴛ" in source
