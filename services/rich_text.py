"""Safe Telegram rich-text helpers for admin-managed text.

Settings text fields can be entered in either of two ways:
1) use Telegram's native formatting menu (Bold, Italic, Quote, etc.), or
2) type a small allow-listed subset of Telegram HTML manually.

The saved HTML is sanitized before it is rendered back to buyers.  Existing
plain-text database values remain compatible and are escaped by their callers.
"""

from __future__ import annotations

from html import escape
from html.parser import HTMLParser
from typing import Optional
from urllib.parse import urlparse

_ALLOWED_SIMPLE_TAGS = {
    "b", "strong", "i", "em", "u", "ins", "s", "strike", "del",
    "code", "pre", "blockquote", "tg-spoiler",
}
_ALLOWED_TAGS = _ALLOWED_SIMPLE_TAGS | {"a"}
_ALLOWED_LINK_SCHEMES = {"http", "https", "tg", "mailto"}


class _TelegramHTMLSanitizer(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.stack: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        tag = tag.lower()
        if tag not in _ALLOWED_TAGS:
            return

        if tag == "a":
            href: Optional[str] = None
            for key, value in attrs:
                if key.lower() == "href" and value:
                    href = value.strip()
                    break
            if not href:
                return
            parsed = urlparse(href)
            if parsed.scheme.lower() not in _ALLOWED_LINK_SCHEMES:
                return
            self.out.append(f'<a href="{escape(href, quote=True)}">')
            self.stack.append("a")
            return

        self.out.append(f"<{tag}>")
        self.stack.append(tag)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag not in _ALLOWED_TAGS:
            return
        # Close only tags we actually emitted. This keeps malformed admin
        # input from creating broken Telegram HTML.
        if tag not in self.stack:
            return
        while self.stack:
            opened = self.stack.pop()
            self.out.append(f"</{opened}>")
            if opened == tag:
                break

    def handle_data(self, data: str) -> None:
        self.out.append(escape(data, quote=False))

    def handle_entityref(self, name: str) -> None:
        self.out.append(f"&{name};")

    def handle_charref(self, name: str) -> None:
        self.out.append(f"&#{name};")

    def finish(self) -> str:
        while self.stack:
            self.out.append(f"</{self.stack.pop()}>")
        return "".join(self.out).strip()


def sanitize_telegram_html(value: str) -> str:
    sanitizer = _TelegramHTMLSanitizer()
    sanitizer.feed(value or "")
    sanitizer.close()
    return sanitizer.finish()


def _looks_like_allowed_html(value: str) -> bool:
    lowered = (value or "").lower()
    return any(f"<{tag}" in lowered for tag in _ALLOWED_TAGS)


def message_to_safe_html(message) -> tuple[str, str, bool]:
    """Return ``(safe_html, plain_text, has_rich_formatting)`` for a Message.

    Pyrogram's ``Str.html`` preserves Telegram entities, including blockquote.
    If the admin manually typed Telegram HTML instead, that small allow-listed
    subset is accepted too. Otherwise the text is safely escaped.
    """
    text_obj = message.text
    plain = str(text_obj or "")
    if not plain:
        return "", "", False

    entities = getattr(message, "entities", None) or []
    if entities:
        generated = getattr(text_obj, "html", None)
        if isinstance(generated, str) and generated.strip():
            safe = sanitize_telegram_html(generated)
            return safe, plain, safe != escape(plain, quote=False)

    if _looks_like_allowed_html(plain):
        safe = sanitize_telegram_html(plain)
        return safe, plain, safe != escape(plain, quote=False)

    return escape(plain, quote=False), plain, False


def rich_text_help_html(*, title: str = "ᴛᴇxᴛ ғᴏʀᴍᴀᴛᴛɪɴɢ") -> str:
    return (
        f"<b>{title}</b>\n\n"
        "ʏᴏᴜ ᴄᴀɴ ғᴏʀᴍᴀᴛ ᴛᴇxᴛ ᴅɪʀᴇᴄᴛʟʏ ɪɴ ᴛᴇʟᴇɢʀᴀᴍ ʙᴇғᴏʀᴇ sᴇɴᴅɪɴɢ ɪᴛ. "
        "ʙᴏʟᴅ ᴀɴᴅ ǫᴜᴏᴛᴇ/ʙʟᴏᴄᴋǫᴜᴏᴛᴇ ᴡɪʟʟ ʙᴇ ᴘʀᴇsᴇʀᴠᴇᴅ.\n\n"
        "<b>ᴍᴀɴᴜᴀʟ ʜᴛᴍʟ ɪs ᴀʟsᴏ ᴀᴄᴄᴇᴘᴛᴇᴅ:</b>\n"
        "<code>&lt;b&gt;ʙᴏʟᴅ ᴛᴇxᴛ&lt;/b&gt;</code>\n"
        "<code>&lt;blockquote&gt;ǫᴜᴏᴛᴇᴅ ᴛᴇxᴛ&lt;/blockquote&gt;</code>\n\n"
        "ᴀʟsᴏ sᴜᴘᴘᴏʀᴛᴇᴅ: ɪᴛᴀʟɪᴄ, ᴜɴᴅᴇʀʟɪɴᴇ, sᴛʀɪᴋᴇ, sᴘᴏɪʟᴇʀ, ᴄᴏᴅᴇ, ᴘʀᴇ ᴀɴᴅ sᴀғᴇ ʟɪɴᴋs.\n\n"
        "ғᴏʀ ᴘʀᴏᴅᴜᴄᴛ ᴅᴇᴛᴀɪʟs, ᴘʟᴀɪɴ ᴜɴғᴏʀᴍᴀᴛᴛᴇᴅ ᴘᴀʀᴀɢʀᴀᴘʜs ᴀʀᴇ sᴛɪʟʟ sʜᴏᴡɴ ᴀs ǫᴜᴏᴛᴇ ʙʟᴏᴄᴋs ᴀᴜᴛᴏᴍᴀᴛɪᴄᴀʟʟʏ."
    )
