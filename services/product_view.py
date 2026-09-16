"""Buyer-facing product/catalog rendering helpers.

Keeps the visual product details layout in one place so buyer screens and
admin previews cannot drift apart. Admin-entered content is stored as plain
text and HTML-escaped here before being wrapped in Telegram blockquotes.
"""

from __future__ import annotations

from typing import Any

from utils import safe_text
from services.rich_text import sanitize_telegram_html

DEFAULT_PRODUCT_DETAILS = "ᴘʀᴇᴍɪᴜᴍ ᴀᴄᴄᴇss ᴀᴠᴀɪʟᴀʙʟᴇ ғᴏʀ ᴛʜɪs ᴄʜᴀɴɴᴇʟ."


def plan_button_label(plan: dict[str, Any]) -> str:
    """Readable plan button matching the reference catalog layout."""
    name = str(plan.get("name") or "ᴘʟᴀɴ")
    price = plan.get("price", 0)
    if plan.get("is_lifetime"):
        duration = "ʟɪғᴇᴛɪᴍᴇ"
    else:
        days = int(plan.get("duration_days") or 0)
        duration = f"{days} ᴅᴀʏ" if days == 1 else f"{days} ᴅᴀʏs"
    backup = " + ʙᴀᴄᴋᴜᴘ" if (
        plan.get("backup_enabled")
        and (plan.get("backup_channel") or {}).get("channel_id")
    ) else ""
    return f"{name} - ₹{price} ({duration}){backup}"


def _detail_blocks(text: str) -> list[str]:
    """Split plain details into paragraph-sized Telegram blockquotes."""
    normalized = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized:
        normalized = DEFAULT_PRODUCT_DETAILS

    # Blank lines separate independent quote cards. Newlines inside one
    # paragraph are preserved, which works well for short feature lists.
    blocks = [part.strip() for part in normalized.split("\n\n") if part.strip()]
    if len(blocks) > 6:
        # Keep Telegram's 1024-character photo-caption limit comfortably
        # below the ceiling even when an admin enters many tiny paragraphs.
        blocks = blocks[:5] + ["\n\n".join(blocks[5:])]
    return blocks or [DEFAULT_PRODUCT_DETAILS]


def build_product_caption(product: dict[str, Any], *, include_plan_prompt: bool = True) -> str:
    """Render product name/details using native Telegram HTML blockquotes."""
    parts = [
        "<b>sᴇʟᴇᴄᴛᴇᴅ ᴄʜᴀɴɴᴇʟ ᴅᴇᴛᴀɪʟs</b>",
        f"<blockquote><b>{safe_text(str(product.get('name') or 'ᴘʀᴇᴍɪᴜᴍ ᴄʜᴀɴɴᴇʟ'))}</b></blockquote>",
    ]

    rich_html = str(product.get("details_html") or "").strip()
    if product.get("details_format") == "html" and rich_html:
        rich_html = sanitize_telegram_html(rich_html)
        # If the admin used bold/italic/etc. but did not explicitly add a
        # quote, retain the reference layout by wrapping each paragraph in a
        # quote while keeping the inner rich formatting intact.
        if "<blockquote" in rich_html.lower():
            parts.append(rich_html)
        else:
            rich_blocks = [part.strip() for part in rich_html.split("\n\n") if part.strip()]
            for block in rich_blocks or [rich_html]:
                parts.append(f"<blockquote>{block}</blockquote>")
    else:
        for block in _detail_blocks(str(product.get("details_text") or "")):
            parts.append(f"<blockquote>{safe_text(block)}</blockquote>")

    if include_plan_prompt:
        parts.append("<b>ᴄʜᴏᴏsᴇ ᴀ ᴘʟᴀɴ</b>")

    return "\n\n".join(parts)


def product_poster(product: dict[str, Any], fallback: str) -> str:
    """Return this product's stored Telegram poster file_id or fallback."""
    value = str(product.get("poster_file_id") or "").strip()
    return value or fallback
