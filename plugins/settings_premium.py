"""Settings > Premium: manage the product/plan catalog shown on Buy."""

from __future__ import annotations

from bson import ObjectId
from pyrogram import Client, filters
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

import config
from database import catalog
from database.sessions import clear_session, get_session, start_session, update_session
from plugins._menu import MENU_UNAVAILABLE_ALERT_TEXT, edit_menu_message, require_staff_callback, safe_answer_callback
from plugins._settings_flow import delete_user_input, edit_session_menu
from utils import clean_display_text, safe_text

_MAX_NAME_LENGTH = 48
_MAX_DURATION_DAYS = 3650
_MAX_PRICE = 1_000_000


def get_premium_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("ᴀᴅᴅ ᴘʀᴏᴅᴜᴄᴛ", callback_data="settings:premium:add_product")],
            [InlineKeyboardButton("ᴍᴀɴᴀɢᴇ ᴘʀᴏᴅᴜᴄᴛs", callback_data="settings:premium:products")],
            [
                InlineKeyboardButton("sᴇʟᴇᴄᴛ ᴘᴀɢᴇ ᴘᴏsᴛᴇʀ", callback_data="settings:content:buy_poster"),
                InlineKeyboardButton("ʀᴇsᴇᴛ ᴘᴏsᴛᴇʀ", callback_data="settings:content:buy_poster_reset"),
            ],
            [InlineKeyboardButton("ʙᴀᴄᴋ", callback_data="settings:home")],
        ]
    )


@Client.on_callback_query(filters.regex("^settings:premium$"))
async def settings_premium_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    await safe_answer_callback(callback_query)
    await edit_menu_message(message, caption_or_text="<b>ᴘʀᴇᴍɪᴜᴍ ᴄᴀᴛᴀʟᴏɢ</b>", keyboard=get_premium_menu_keyboard())


# --------------------------------------------------------------- products --

@Client.on_callback_query(filters.regex("^settings:premium:add_product$"))
async def settings_premium_add_product_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    await start_session(
        callback_query.from_user.id,
        flow="add_product_name",
        step="awaiting_name",
        menu_chat_id=message.chat.id,
        menu_message_id=message.id,
        return_view="premium_home",
    )
    await safe_answer_callback(callback_query)
    await edit_menu_message(
        message,
        caption_or_text="<b>ᴀᴅᴅ ᴘʀᴏᴅᴜᴄᴛ</b>\n\n<b>sᴇɴᴅ ᴛʜᴇ ᴘʀᴏᴅᴜᴄᴛ ɴᴀᴍᴇ, ᴏʀ /cancel.</b>",
        keyboard=InlineKeyboardMarkup(
            [[InlineKeyboardButton("ᴄᴀɴᴄᴇʟ", callback_data="settings:flow:cancel")]]
        ),
    )


async def handle_add_product_name_input(client: Client, message: Message, session: dict) -> None:
    name = clean_display_text(message.text, max_length=_MAX_NAME_LENGTH)
    await delete_user_input(message)

    if name is None:
        await edit_session_menu(
            client,
            session,
            caption_or_text="<b>ᴀᴅᴅ ᴘʀᴏᴅᴜᴄᴛ</b>\n\n<b>ɪɴᴠᴀʟɪᴅ ɴᴀᴍᴇ. sᴇɴᴅ ᴀ ᴠᴀʟɪᴅ ᴘʀᴏᴅᴜᴄᴛ ɴᴀᴍᴇ, ᴏʀ /cancel.</b>",
            keyboard=InlineKeyboardMarkup(
                [[InlineKeyboardButton("ᴄᴀɴᴄᴇʟ", callback_data="settings:flow:cancel")]]
            ),
            fallback_user_id=message.from_user.id,
        )
        return

    if await catalog.find_active_product_by_name(name) is not None:
        await edit_session_menu(
            client,
            session,
            caption_or_text="<b>ᴀᴅᴅ ᴘʀᴏᴅᴜᴄᴛ</b>\n\n<b>ᴀ ᴘʀᴏᴅᴜᴄᴛ ᴡɪᴛʜ ᴛʜɪs ɴᴀᴍᴇ ᴀʟʀᴇᴀᴅʏ ᴇxɪsᴛs. sᴇɴᴅ ᴀ ᴅɪғғᴇʀᴇɴᴛ ɴᴀᴍᴇ, ᴏʀ /cancel.</b>",
            keyboard=InlineKeyboardMarkup(
                [[InlineKeyboardButton("ᴄᴀɴᴄᴇʟ", callback_data="settings:flow:cancel")]]
            ),
            fallback_user_id=message.from_user.id,
        )
        return

    product = await catalog.create_product(name, name, message.from_user.id)
    await clear_session(message.from_user.id)
    await edit_session_menu(
        client,
        session,
        caption_or_text=(
            f"<b>ᴘʀᴏᴅᴜᴄᴛ ᴄʀᴇᴀᴛᴇᴅ</b>\n\n"
            f"<b>{safe_text(name)}</b>\n\n"
            "<b>ɴᴏᴡ ᴀᴅᴅ ᴀᴛ ʟᴇᴀsᴛ ᴏɴᴇ ᴘʟᴀɴ.</b>"
        ),
        keyboard=InlineKeyboardMarkup(
            [[InlineKeyboardButton("ᴀᴅᴅ ᴘʟᴀɴ", callback_data=f"settings:premium:add_plan:{product['code']}")]]
        ),
        fallback_user_id=message.from_user.id,
    )


async def build_products_list() -> tuple[str, InlineKeyboardMarkup]:
    products = await catalog.list_all_products()
    if not products:
        text = "<b>ɴᴏ ᴘʀᴏᴅᴜᴄᴛs ʏᴇᴛ.</b>"
        rows = []
    else:
        text = "<b>ᴍᴀɴᴀɢᴇ ᴘʀᴏᴅᴜᴄᴛs</b>"
        rows = [
            [
                InlineKeyboardButton(
                    f"{product['name']} · {'ᴏɴ' if product['enabled'] else 'ᴏғғ'}",
                    callback_data=f"settings:premium:product:{product['code']}",
                )
            ]
            for product in products
        ]
    rows.append([InlineKeyboardButton("ʙᴀᴄᴋ", callback_data="settings:premium")])
    return text, InlineKeyboardMarkup(rows)


@Client.on_callback_query(filters.regex("^settings:premium:products$"))
async def settings_premium_products_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    await safe_answer_callback(callback_query)
    text, keyboard = await build_products_list()
    await edit_menu_message(message, caption_or_text=text, keyboard=keyboard)


def build_product_detail_keyboard(product: dict) -> InlineKeyboardMarkup:
    toggle_label = "ᴅɪsᴀʙʟᴇ" if product["enabled"] else "ᴇɴᴀʙʟᴇ"
    code = product["code"]
    rows = [
        [
            InlineKeyboardButton("ʀᴇɴᴀᴍᴇ", callback_data=f"settings:premium:rename:{code}"),
            InlineKeyboardButton(toggle_label, callback_data=f"settings:premium:toggle:{code}"),
        ],
        [
            InlineKeyboardButton("ᴇᴅɪᴛ ᴅᴇᴛᴀɪʟs", callback_data=f"settings:content:details:{code}"),
            InlineKeyboardButton("sᴇᴛ ᴘᴏsᴛᴇʀ", callback_data=f"settings:content:poster:{code}"),
        ],
        [
            InlineKeyboardButton("ᴘʀᴇᴠɪᴇᴡ", callback_data=f"settings:content:preview:{code}"),
            InlineKeyboardButton("ᴄʟᴇᴀʀ ᴅᴇᴛᴀɪʟs", callback_data=f"settings:content:clear_details:{code}"),
        ],
        [
            InlineKeyboardButton("ʙᴏʟᴅ / ʙʟᴏᴄᴋǫᴜᴏᴛᴇ ʜᴇʟᴘ", callback_data=f"settings:content:format_help:{code}"),
        ],
        [
            InlineKeyboardButton("ᴠɪᴇᴡ ᴘʟᴀɴs", callback_data=f"settings:premium:plans:{code}"),
            InlineKeyboardButton("ᴀᴅᴅ ᴘʟᴀɴ", callback_data=f"settings:premium:add_plan:{code}"),
        ],
        [
            InlineKeyboardButton(
                "ᴀᴄᴄᴇss ᴄʜᴀɴɴᴇʟ · sᴇᴛ" if (product.get("access_channel") or {}).get("channel_id") else "ᴀᴄᴄᴇss ᴄʜᴀɴɴᴇʟ · ᴀᴅᴅ",
                callback_data=f"settings:channel:{code}",
            ),
        ],
        [
            InlineKeyboardButton("ᴅᴇᴍᴏ", callback_data=f"settings:demo:{code}"),
        ],
    ]
    if product.get("poster_file_id"):
        rows.append([InlineKeyboardButton("ʀᴇᴍᴏᴠᴇ ᴘᴏsᴛᴇʀ", callback_data=f"settings:content:remove_poster:{code}")])
    rows.extend([
        [InlineKeyboardButton("ʀᴇᴍᴏᴠᴇ ᴘʀᴏᴅᴜᴄᴛ", callback_data=f"settings:premium:remove:{code}")],
        [InlineKeyboardButton("ʙᴀᴄᴋ", callback_data="settings:premium:products")],
    ])
    return InlineKeyboardMarkup(rows)


def build_product_detail_text(product: dict) -> str:
    status = "ᴇɴᴀʙʟᴇᴅ" if product.get("enabled") else "ᴅɪsᴀʙʟᴇᴅ"
    poster = "sᴇᴛ" if product.get("poster_file_id") else "ɴᴏᴛ sᴇᴛ"
    details = "sᴇᴛ (ʀɪᴄʜ ᴛᴇxᴛ)" if (product.get("details_html") or "").strip() else ("sᴇᴛ" if (product.get("details_text") or "").strip() else "ɴᴏᴛ sᴇᴛ")
    channel = product.get("access_channel") or {}
    channel_text = safe_text(channel.get("channel_title") or "ɴᴏᴛ sᴇᴛ")
    return (
        f"<b>{safe_text(product.get('name') or '')}</b>\n\n"
        f"<b>sᴛᴀᴛᴜs:</b> {status}\n"
        f"<b>ᴘᴏsᴛᴇʀ:</b> {poster}\n"
        f"<b>ᴅᴇᴛᴀɪʟs:</b> {details}\n"
        f"<b>ᴍᴀɪɴ ᴄʜᴀɴɴᴇʟ:</b> {channel_text}\n\n"
        "<blockquote>ʙᴀᴄᴋᴜᴘ ᴀᴄᴄᴇss ɪs ɴᴏᴡ ᴄᴏɴғɪɢᴜʀᴇᴅ ᴘᴇʀ ᴘʟᴀɴ. "
        "ᴏᴘᴇɴ ᴀ ᴘʟᴀɴ ᴛᴏ ᴀᴅᴅ / ʀᴇᴍᴏᴠᴇ ɪᴛ.</blockquote>"
    )


async def _load_product_or_alert(callback_query: CallbackQuery, code: str) -> dict | None:
    product = await catalog.get_product_by_code(code)
    if product is None or product.get("deleted"):
        await safe_answer_callback(callback_query, "ᴛʜɪs ᴘʀᴏᴅᴜᴄᴛ ɴᴏ ʟᴏɴɢᴇʀ ᴇxɪsᴛs.", show_alert=True)
        return None
    return product


@Client.on_callback_query(filters.regex(r"^settings:premium:product:([0-9a-f]{6})$"))
async def settings_premium_product_detail_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    product = await _load_product_or_alert(callback_query, callback_query.matches[0].group(1))
    if product is None:
        return

    await safe_answer_callback(callback_query)
    await edit_menu_message(
        message,
        caption_or_text=build_product_detail_text(product),
        keyboard=build_product_detail_keyboard(product),
        photo=config.SETTINGS_PIC,
        fallback_photo=config.START_PIC,
    )


@Client.on_callback_query(filters.regex(r"^settings:premium:toggle:([0-9a-f]{6})$"))
async def settings_premium_toggle_product_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    product = await _load_product_or_alert(callback_query, callback_query.matches[0].group(1))
    if product is None:
        return

    await catalog.update_product(product["_id"], {"enabled": not product["enabled"]}, updated_by=callback_query.from_user.id)
    product = await catalog.get_product_by_id(product["_id"])
    await safe_answer_callback(callback_query)
    await edit_menu_message(
        message,
        caption_or_text=build_product_detail_text(product),
        keyboard=build_product_detail_keyboard(product),
        photo=config.SETTINGS_PIC,
        fallback_photo=config.START_PIC,
    )


@Client.on_callback_query(filters.regex(r"^settings:premium:remove:([0-9a-f]{6})$"))
async def settings_premium_remove_product_callback(client: Client, callback_query: CallbackQuery) -> None:
    """Step 1 of the remove-product flow: store confirmation in session and
    show Confirm / Cancel buttons. The actual deletion happens in
    ``settings_premium_confirm_remove_product_callback`` after the user
    presses Confirm -- session state persists across bot restarts.
    """
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    product = await _load_product_or_alert(callback_query, callback_query.matches[0].group(1))
    if product is None:
        return

    # Store the pending confirmation in the persistent session, NOT in a
    # Python-level dict -- survives restarts.
    await start_session(
        callback_query.from_user.id,
        flow="confirm_remove_product",
        step="awaiting_confirm",
        data={"product_id": str(product["_id"]), "product_code": product["code"]},
        menu_chat_id=message.chat.id,
        menu_message_id=message.id,
        return_view=f"product:{product['code']}",
    )
    await safe_answer_callback(callback_query)
    await edit_menu_message(
        message,
        caption_or_text=(
            f"<b>ʀᴇᴍᴏᴠᴇ ᴘʀᴏᴅᴜᴄᴛ</b>\n\n"
            f"<b>{safe_text(product['name'])}</b>\n\n"
            "<b>ᴛʜɪs ᴡɪʟʟ ʀᴇᴍᴏᴠᴇ ᴛʜᴇ ᴘʀᴏᴅᴜᴄᴛ ᴀɴᴅ ᴀʟʟ ɪᴛs ᴘʟᴀɴs. ᴀʀᴇ ʏᴏᴜ sᴜʀᴇ?</b>"
        ),
        keyboard=InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "ᴄᴏɴғɪʀᴍ ʀᴇᴍᴏᴠᴇ",
                        callback_data=f"settings:premium:confirm_remove:{product['code']}",
                    ),
                    InlineKeyboardButton("ᴄᴀɴᴄᴇʟ", callback_data="settings:flow:cancel"),
                ]
            ]
        ),
    )


@Client.on_callback_query(filters.regex(r"^settings:premium:confirm_remove:([0-9a-f]{6})$"))
async def settings_premium_confirm_remove_product_callback(client: Client, callback_query: CallbackQuery) -> None:
    """Step 2 of the remove-product flow: verify the session exists, then delete.

    The session is the confirmation token -- if it is absent (expired or
    already cleared) the operation is safely refused.
    """
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    from database.sessions import get_session
    session = await get_session(callback_query.from_user.id)
    if session is None or session.get("flow") != "confirm_remove_product":
        await safe_answer_callback(callback_query, "ᴄᴏɴғɪʀᴍᴀᴛɪᴏɴ ᴇxᴘɪʀᴇᴅ. ᴘʟᴇᴀsᴇ ᴛʀʏ ᴀɢᴀɪɴ.", show_alert=True)
        return

    product_code = callback_query.matches[0].group(1)
    # Cross-check callback code vs session to prevent replay.
    if session["data"].get("product_code") != product_code:
        await safe_answer_callback(callback_query, "ᴄᴏɴғɪʀᴍᴀᴛɪᴏɴ ᴍɪsᴍᴀᴛᴄʜ. ᴘʟᴇᴀsᴇ ᴛʀʏ ᴀɢᴀɪɴ.", show_alert=True)
        await clear_session(callback_query.from_user.id)
        return

    from bson import ObjectId as _ObjectId
    product_id = _ObjectId(session["data"]["product_id"])
    product = await catalog.get_product_by_id(product_id)
    if product is None or product.get("deleted"):
        await clear_session(callback_query.from_user.id)
        await safe_answer_callback(callback_query, "ᴘʀᴏᴅᴜᴄᴛ ɴᴏ ʟᴏɴɢᴇʀ ᴇxɪsᴛs.", show_alert=True)
        text, keyboard = await build_products_list()
        await edit_menu_message(message, caption_or_text=text, keyboard=keyboard)
        return

    await clear_session(callback_query.from_user.id)
    await catalog.soft_delete_product(product["_id"], updated_by=callback_query.from_user.id)
    await safe_answer_callback(callback_query, "ᴘʀᴏᴅᴜᴄᴛ ʀᴇᴍᴏᴠᴇᴅ.", show_alert=True)
    text, keyboard = await build_products_list()
    await edit_menu_message(message, caption_or_text=text, keyboard=keyboard)


@Client.on_callback_query(filters.regex(r"^settings:premium:rename:([0-9a-f]{6})$"))
async def settings_premium_rename_product_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    product = await _load_product_or_alert(callback_query, callback_query.matches[0].group(1))
    if product is None:
        return

    await start_session(
        callback_query.from_user.id,
        flow="rename_product",
        step="awaiting_name",
        data={"product_id": str(product["_id"])},
        menu_chat_id=message.chat.id,
        menu_message_id=message.id,
        return_view=f"product:{product['code']}",
    )
    await safe_answer_callback(callback_query)
    await edit_menu_message(
        message,
        caption_or_text="<b>ʀᴇɴᴀᴍᴇ ᴘʀᴏᴅᴜᴄᴛ</b>\n\n<b>sᴇɴᴅ ᴛʜᴇ ɴᴇᴡ ɴᴀᴍᴇ, ᴏʀ /cancel.</b>",
        keyboard=InlineKeyboardMarkup(
            [[InlineKeyboardButton("ᴄᴀɴᴄᴇʟ", callback_data="settings:flow:cancel")]]
        ),
    )


async def handle_rename_product_input(client: Client, message: Message, session: dict) -> None:
    name = clean_display_text(message.text, max_length=_MAX_NAME_LENGTH)
    await delete_user_input(message)

    if name is None:
        await edit_session_menu(
            client,
            session,
            caption_or_text="<b>ʀᴇɴᴀᴍᴇ ᴘʀᴏᴅᴜᴄᴛ</b>\n\n<b>ɪɴᴠᴀʟɪᴅ ɴᴀᴍᴇ. sᴇɴᴅ ᴀ ᴠᴀʟɪᴅ ɴᴀᴍᴇ, ᴏʀ /cancel.</b>",
            keyboard=InlineKeyboardMarkup(
                [[InlineKeyboardButton("ᴄᴀɴᴄᴇʟ", callback_data="settings:flow:cancel")]]
            ),
            fallback_user_id=message.from_user.id,
        )
        return

    product_id = ObjectId(session["data"]["product_id"])
    product = await catalog.get_product_by_id(product_id)
    if product is None or product.get("deleted"):
        await clear_session(message.from_user.id)
        await edit_session_menu(
            client,
            session,
            caption_or_text="<b>ᴛʜɪs ᴘʀᴏᴅᴜᴄᴛ ɴᴏ ʟᴏɴɢᴇʀ ᴇxɪsᴛs.</b>",
            keyboard=InlineKeyboardMarkup(
                [[InlineKeyboardButton("ʙᴀᴄᴋ", callback_data="settings:premium:products")]]
            ),
            fallback_user_id=message.from_user.id,
        )
        return

    duplicate = await catalog.find_active_product_by_name(name)
    if duplicate is not None and duplicate["_id"] != product_id:
        await edit_session_menu(
            client,
            session,
            caption_or_text="<b>ʀᴇɴᴀᴍᴇ ᴘʀᴏᴅᴜᴄᴛ</b>\n\n<b>ᴀ ᴘʀᴏᴅᴜᴄᴛ ᴡɪᴛʜ ᴛʜɪs ɴᴀᴍᴇ ᴀʟʀᴇᴀᴅʏ ᴇxɪsᴛs. sᴇɴᴅ ᴀ ᴅɪғғᴇʀᴇɴᴛ ɴᴀᴍᴇ, ᴏʀ /cancel.</b>",
            keyboard=InlineKeyboardMarkup(
                [[InlineKeyboardButton("ᴄᴀɴᴄᴇʟ", callback_data="settings:flow:cancel")]]
            ),
            fallback_user_id=message.from_user.id,
        )
        return

    await catalog.update_product(product_id, {"name": name, "button_text": name}, updated_by=message.from_user.id)
    await clear_session(message.from_user.id)
    await edit_session_menu(
        client,
        session,
        caption_or_text=f"<b>ᴘʀᴏᴅᴜᴄᴛ ʀᴇɴᴀᴍᴇᴅ ᴛᴏ: {safe_text(name)}</b>",
        keyboard=InlineKeyboardMarkup(
            [[InlineKeyboardButton("ʙᴀᴄᴋ", callback_data=f"settings:premium:product:{product['code']}")]]
        ),
        fallback_user_id=message.from_user.id,
    )


# ------------------------------------------------------------------ plans --

async def build_plans_list(product: dict) -> tuple[str, InlineKeyboardMarkup]:
    plans = await catalog.list_all_plans(product["_id"])
    if not plans:
        text = f"<b>{safe_text(product['name'])}</b>\n\n<b>ɴᴏ ᴘʟᴀɴs ʏᴇᴛ.</b>"
        rows = []
    else:
        text = f"<b>{safe_text(product['name'])} — ᴘʟᴀɴs</b>"
        rows = []
        for plan in plans:
            duration = "ʟɪғᴇᴛɪᴍᴇ" if plan["is_lifetime"] else f"{plan['duration_days']}ᴅ"
            status = "ᴏɴ" if plan["enabled"] else "ᴏғғ"
            backup = " · ʙᴋᴘ" if (
                plan.get("backup_enabled")
                and (plan.get("backup_channel") or {}).get("channel_id")
            ) else ""
            rows.append(
                [
                    InlineKeyboardButton(
                        f"{plan['name']} · {duration} · ₹{plan['price']} · {status}{backup}",
                        callback_data=f"settings:premium:plan:{plan['code']}",
                    )
                ]
            )
    rows.append([InlineKeyboardButton("ᴀᴅᴅ ᴘʟᴀɴ", callback_data=f"settings:premium:add_plan:{product['code']}")])
    rows.append([InlineKeyboardButton("ʙᴀᴄᴋ", callback_data=f"settings:premium:product:{product['code']}")])
    return text, InlineKeyboardMarkup(rows)


@Client.on_callback_query(filters.regex(r"^settings:premium:plans:([0-9a-f]{6})$"))
async def settings_premium_plans_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    product = await _load_product_or_alert(callback_query, callback_query.matches[0].group(1))
    if product is None:
        return

    await safe_answer_callback(callback_query)
    text, keyboard = await build_plans_list(product)
    await edit_menu_message(message, caption_or_text=text, keyboard=keyboard)


@Client.on_callback_query(filters.regex(r"^settings:premium:add_plan:([0-9a-f]{6})$"))
async def settings_premium_add_plan_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    product = await _load_product_or_alert(callback_query, callback_query.matches[0].group(1))
    if product is None:
        return

    await start_session(
        callback_query.from_user.id,
        flow="add_plan_name",
        step="awaiting_name",
        data={"product_id": str(product["_id"])},
        menu_chat_id=message.chat.id,
        menu_message_id=message.id,
        return_view=f"plans:{product['code']}",
    )
    await safe_answer_callback(callback_query)
    await edit_menu_message(
        message,
        caption_or_text="<b>ᴀᴅᴅ ᴘʟᴀɴ</b>\n\n<b>sᴇɴᴅ ᴛʜᴇ ᴘʟᴀɴ ɴᴀᴍᴇ, ᴏʀ /cancel.</b>",
        keyboard=InlineKeyboardMarkup(
            [[InlineKeyboardButton("ᴄᴀɴᴄᴇʟ", callback_data="settings:flow:cancel")]]
        ),
    )


async def handle_add_plan_name_input(client: Client, message: Message, session: dict) -> None:
    name = clean_display_text(message.text, max_length=_MAX_NAME_LENGTH)
    await delete_user_input(message)

    if name is None:
        await edit_session_menu(
            client,
            session,
            caption_or_text="<b>ᴀᴅᴅ ᴘʟᴀɴ</b>\n\n<b>ɪɴᴠᴀʟɪᴅ ɴᴀᴍᴇ. sᴇɴᴅ ᴀ ᴠᴀʟɪᴅ ᴘʟᴀɴ ɴᴀᴍᴇ, ᴏʀ /cancel.</b>",
            keyboard=InlineKeyboardMarkup(
                [[InlineKeyboardButton("ᴄᴀɴᴄᴇʟ", callback_data="settings:flow:cancel")]]
            ),
            fallback_user_id=message.from_user.id,
        )
        return

    data = dict(session["data"])
    data["name"] = name
    await update_session(message.from_user.id, flow="add_plan_duration", step="awaiting_duration", data=data)
    await edit_session_menu(
        client,
        session,
        caption_or_text='<b>ᴀᴅᴅ ᴘʟᴀɴ</b>\n\n<b>sᴇɴᴅ ᴛʜᴇ ᴅᴜʀᴀᴛɪᴏɴ ɪɴ ᴅᴀʏs, ᴏʀ sᴇɴᴅ "lifetime", ᴏʀ /cancel.</b>',
        keyboard=InlineKeyboardMarkup(
            [[InlineKeyboardButton("ᴄᴀɴᴄᴇʟ", callback_data="settings:flow:cancel")]]
        ),
        fallback_user_id=message.from_user.id,
    )


async def handle_add_plan_duration_input(client: Client, message: Message, session: dict) -> None:
    raw = (message.text or "").strip().lower()
    await delete_user_input(message)

    if raw == "lifetime":
        is_lifetime = True
        duration_days = 0
    else:
        if not raw.isdigit() or not (0 < int(raw) <= _MAX_DURATION_DAYS):
            await edit_session_menu(
                client,
                session,
                caption_or_text=(
                    f'<b>ᴀᴅᴅ ᴘʟᴀɴ</b>\n\n<b>ɪɴᴠᴀʟɪᴅ ᴅᴜʀᴀᴛɪᴏɴ. sᴇɴᴅ ᴀ ᴠᴀʟɪᴅ ɴᴜᴍʙᴇʀ ᴏғ ᴅᴀʏs (1-{_MAX_DURATION_DAYS}) ᴏʀ "lifetime", ᴏʀ /cancel.</b>'
                ),
                keyboard=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("ᴄᴀɴᴄᴇʟ", callback_data="settings:flow:cancel")]]
                ),
                fallback_user_id=message.from_user.id,
            )
            return
        is_lifetime = False
        duration_days = int(raw)

    data = dict(session["data"])
    data["is_lifetime"] = is_lifetime
    data["duration_days"] = duration_days
    await update_session(message.from_user.id, flow="add_plan_rate", step="awaiting_price", data=data)
    await edit_session_menu(
        client,
        session,
        caption_or_text="<b>ᴀᴅᴅ ᴘʟᴀɴ</b>\n\n<b>sᴇɴᴅ ᴛʜᴇ ᴘʀɪᴄᴇ ɪɴ ʀᴜᴘᴇᴇs (ᴡʜᴏʟᴇ ɴᴜᴍʙᴇʀ), ᴏʀ /cancel.</b>",
        keyboard=InlineKeyboardMarkup(
            [[InlineKeyboardButton("ᴄᴀɴᴄᴇʟ", callback_data="settings:flow:cancel")]]
        ),
        fallback_user_id=message.from_user.id,
    )


async def handle_add_plan_price_input(client: Client, message: Message, session: dict) -> None:
    raw = (message.text or "").strip()
    await delete_user_input(message)

    if not raw.isdigit() or not (0 < int(raw) <= _MAX_PRICE):
        await edit_session_menu(
            client,
            session,
            caption_or_text=f"<b>ᴀᴅᴅ ᴘʟᴀɴ</b>\n\n<b>ɪɴᴠᴀʟɪᴅ ᴘʀɪᴄᴇ. sᴇɴᴅ ᴀ ᴠᴀʟɪᴅ ᴡʜᴏʟᴇ-ʀᴜᴘᴇᴇ ᴘʀɪᴄᴇ (1-{_MAX_PRICE}), ᴏʀ /cancel.</b>",
            keyboard=InlineKeyboardMarkup(
                [[InlineKeyboardButton("ᴄᴀɴᴄᴇʟ", callback_data="settings:flow:cancel")]]
            ),
            fallback_user_id=message.from_user.id,
        )
        return

    data = dict(session["data"])
    product_id = ObjectId(data["product_id"])
    product = await catalog.get_product_by_id(product_id)
    if product is None or product.get("deleted"):
        await clear_session(message.from_user.id)
        await edit_session_menu(
            client,
            session,
            caption_or_text="<b>ᴛʜɪs ᴘʀᴏᴅᴜᴄᴛ ɴᴏ ʟᴏɴɢᴇʀ ᴇxɪsᴛs.</b>",
            keyboard=InlineKeyboardMarkup(
                [[InlineKeyboardButton("ʙᴀᴄᴋ", callback_data="settings:premium:products")]]
            ),
            fallback_user_id=message.from_user.id,
        )
        return

    data["price"] = int(raw)
    await update_session(
        message.from_user.id,
        flow="add_plan_backup_choice",
        step="awaiting_backup_choice",
        data=data,
    )
    await edit_session_menu(
        client,
        session,
        caption_or_text=(
            "<b>ᴀᴅᴅ ᴘʟᴀɴ — ʙᴀᴄᴋᴜᴘ ᴀᴄᴄᴇss</b>\n\n"
            f"<b>ᴘʟᴀɴ:</b> {safe_text(data['name'])}\n"
            f"<b>ᴘʀɪᴄᴇ:</b> ₹{int(raw)}\n\n"
            "<blockquote>ᴅᴏᴇs ᴛʜɪs ᴘʟᴀɴ ɪɴᴄʟᴜᴅᴇ ᴀ ʙᴀᴄᴋᴜᴘ ᴄʜᴀɴɴᴇʟ?</blockquote>"
        ),
        keyboard=InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("ʏᴇs · ᴀᴅᴅ ʙᴀᴄᴋᴜᴘ", callback_data="settings:premium:addplanbackup:yes"),
                    InlineKeyboardButton("ɴᴏ · ᴍᴀɪɴ ᴏɴʟʏ", callback_data="settings:premium:addplanbackup:no"),
                ],
                [InlineKeyboardButton("ᴄᴀɴᴄᴇʟ", callback_data="settings:flow:cancel")],
            ]
        ),
        fallback_user_id=message.from_user.id,
    )


async def _create_plan_from_backup_choice(callback_query: CallbackQuery, *, with_backup: bool) -> None:
    """Finalize Add Plan after the per-plan backup YES/NO choice."""
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    session = await get_session(callback_query.from_user.id)
    if (
        session is None
        or session.get("flow") != "add_plan_backup_choice"
        or session.get("step") != "awaiting_backup_choice"
    ):
        await safe_answer_callback(callback_query, "ᴛʜɪs ᴀᴅᴅ-ᴘʟᴀɴ sᴇssɪᴏɴ ʜᴀs ᴇxᴘɪʀᴇᴅ.", show_alert=True)
        return

    data = session.get("data") or {}
    try:
        product_id = ObjectId(data["product_id"])
        price = int(data["price"])
    except (KeyError, TypeError, ValueError):
        await clear_session(callback_query.from_user.id)
        await safe_answer_callback(callback_query, "ɪɴᴠᴀʟɪᴅ ᴘʟᴀɴ sᴇssɪᴏɴ. ᴛʀʏ ᴀɢᴀɪɴ.", show_alert=True)
        return

    product = await catalog.get_product_by_id(product_id)
    if product is None or product.get("deleted"):
        await clear_session(callback_query.from_user.id)
        await safe_answer_callback(callback_query, "ᴘʀᴏᴅᴜᴄᴛ ɴᴏ ʟᴏɴɢᴇʀ ᴇxɪsᴛs.", show_alert=True)
        return

    plan = await catalog.create_plan(
        product_id=product_id,
        name=data["name"],
        duration_days=data["duration_days"],
        is_lifetime=data["is_lifetime"],
        price=price,
        created_by=callback_query.from_user.id,
    )

    if with_backup:
        # The plan is created main-only first.  Backup becomes enabled only
        # after a channel ID passes Telegram/admin-permission validation.
        await start_session(
            callback_query.from_user.id,
            flow="set_plan_backup_channel_id",
            step="awaiting_channel_id",
            data={"plan_id": str(plan["_id"])},
            menu_chat_id=message.chat.id,
            menu_message_id=message.id,
            return_view=f"plan:{plan['code']}",
        )
        await safe_answer_callback(callback_query)
        await edit_menu_message(
            message,
            caption_or_text=(
                f"<b>ᴘʟᴀɴ ᴄʀᴇᴀᴛᴇᴅ: {safe_text(plan['name'])}</b>\n\n"
                "<b>ɴᴏᴡ sᴇɴᴅ ᴛʜᴇ ʙᴀᴄᴋᴜᴘ ᴄʜᴀɴɴᴇʟ ɪᴅ.</b>\n"
                "<blockquote>ᴇxᴀᴍᴘʟᴇ: <code>-1001234567890</code>\n"
                "ᴛʜᴇ ʙᴏᴛ ᴍᴜsᴛ ʙᴇ ᴀɴ ᴀᴅᴍɪɴ ᴡɪᴛʜ ɪɴᴠɪᴛᴇ + ʀᴇsᴛʀɪᴄᴛ ᴘᴇʀᴍɪssɪᴏɴs.</blockquote>"
            ),
            keyboard=InlineKeyboardMarkup(
                [[InlineKeyboardButton("ᴄᴀɴᴄᴇʟ", callback_data="settings:flow:cancel")]]
            ),
        )
        return

    await clear_session(callback_query.from_user.id)
    await safe_answer_callback(callback_query, "ᴘʟᴀɴ ᴄʀᴇᴀᴛᴇᴅ.")
    await edit_menu_message(
        message,
        caption_or_text=(
            f"<b>ᴘʟᴀɴ ᴄʀᴇᴀᴛᴇᴅ: {safe_text(plan['name'])}</b>\n\n"
            "<b>ʙᴀᴄᴋᴜᴘ ᴀᴄᴄᴇss:</b> ᴏғғ"
        ),
        keyboard=InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("ᴏᴘᴇɴ ᴘʟᴀɴ", callback_data=f"settings:premium:plan:{plan['code']}")],
                [InlineKeyboardButton("ᴀᴅᴅ ᴀɴᴏᴛʜᴇʀ ᴘʟᴀɴ", callback_data=f"settings:premium:add_plan:{product['code']}")],
                [InlineKeyboardButton("ғɪɴɪsʜ", callback_data=f"settings:premium:plans:{product['code']}")],
            ]
        ),
    )


async def handle_add_plan_backup_choice_text(client: Client, message: Message, session: dict) -> None:
    """Keep the Add Plan session alive if staff types instead of tapping YES/NO."""
    await delete_user_input(message)
    data = session.get("data") or {}
    await edit_session_menu(
        client,
        session,
        caption_or_text=(
            "<b>ᴀᴅᴅ ᴘʟᴀɴ — ʙᴀᴄᴋᴜᴘ ᴀᴄᴄᴇss</b>\n\n"
            f"<b>ᴘʟᴀɴ:</b> {safe_text(str(data.get('name') or 'ᴘʟᴀɴ'))}\n"
            f"<b>ᴘʀɪᴄᴇ:</b> ₹{safe_text(str(data.get('price') or '-'))}\n\n"
            "<b>ᴜsᴇ ᴛʜᴇ ʏᴇs / ɴᴏ ʙᴜᴛᴛᴏɴ ʙᴇʟᴏᴡ.</b>"
        ),
        keyboard=InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("ʏᴇs · ᴀᴅᴅ ʙᴀᴄᴋᴜᴘ", callback_data="settings:premium:addplanbackup:yes"),
                    InlineKeyboardButton("ɴᴏ · ᴍᴀɪɴ ᴏɴʟʏ", callback_data="settings:premium:addplanbackup:no"),
                ],
                [InlineKeyboardButton("ᴄᴀɴᴄᴇʟ", callback_data="settings:flow:cancel")],
            ]
        ),
        fallback_user_id=message.from_user.id,
    )


@Client.on_callback_query(filters.regex(r"^settings:premium:addplanbackup:(yes|no)$"))
async def settings_premium_add_plan_backup_choice_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    await _create_plan_from_backup_choice(
        callback_query,
        with_backup=callback_query.matches[0].group(1) == "yes",
    )


def build_plan_detail_keyboard(plan: dict, product_code: str) -> InlineKeyboardMarkup:
    toggle_label = "ᴅɪsᴀʙʟᴇ" if plan["enabled"] else "ᴇɴᴀʙʟᴇ"
    backup_on = bool(plan.get("backup_enabled") and (plan.get("backup_channel") or {}).get("channel_id"))
    backup_label = "ʙᴀᴄᴋᴜᴘ ᴀᴄᴄᴇss · ᴏɴ" if backup_on else "ʙᴀᴄᴋᴜᴘ ᴀᴄᴄᴇss · ᴏғғ"
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("ᴇᴅɪᴛ ɴᴀᴍᴇ", callback_data=f"settings:premium:editplanname:{plan['code']}")],
            [InlineKeyboardButton("ᴇᴅɪᴛ ᴅᴜʀᴀᴛɪᴏɴ", callback_data=f"settings:premium:editplanduration:{plan['code']}")],
            [InlineKeyboardButton("ᴇᴅɪᴛ ʀᴀᴛᴇ", callback_data=f"settings:premium:editplanrate:{plan['code']}")],
            [InlineKeyboardButton(backup_label, callback_data=f"settings:planbackup:{plan['code']}")],
            [InlineKeyboardButton(toggle_label, callback_data=f"settings:premium:toggleplan:{plan['code']}")],
            [InlineKeyboardButton("ʀᴇᴍᴏᴠᴇ", callback_data=f"settings:premium:removeplan:{plan['code']}")],
            [InlineKeyboardButton("ʙᴀᴄᴋ", callback_data=f"settings:premium:plans:{product_code}")],
        ]
    )


def build_plan_detail_text(plan: dict) -> str:
    duration = "ʟɪғᴇᴛɪᴍᴇ" if plan["is_lifetime"] else f"{plan['duration_days']} ᴅᴀʏs"
    status = "ᴇɴᴀʙʟᴇᴅ" if plan["enabled"] else "ᴅɪsᴀʙʟᴇᴅ"
    backup = plan.get("backup_channel") or {}
    backup_on = bool(plan.get("backup_enabled") and backup.get("channel_id"))
    backup_title = safe_text(backup.get("channel_title") or "ɴᴏᴛ sᴇᴛ")
    return (
        f"<b>{safe_text(plan['name'])}</b>\n\n"
        f"<b>ᴅᴜʀᴀᴛɪᴏɴ: {duration}</b>\n"
        f"<b>ᴘʀɪᴄᴇ: ₹{plan['price']}</b>\n"
        f"<b>sᴛᴀᴛᴜs: {status}</b>\n"
        f"<b>ʙᴀᴄᴋᴜᴘ ᴀᴄᴄᴇss:</b> {'ᴏɴ' if backup_on else 'ᴏғғ'}\n"
        f"<b>ʙᴀᴄᴋᴜᴘ ᴄʜᴀɴɴᴇʟ:</b> {backup_title}"
    )


async def _load_plan_or_alert(callback_query: CallbackQuery, code: str) -> dict | None:
    plan = await catalog.get_plan_by_code(code)
    if plan is None or plan.get("deleted"):
        await safe_answer_callback(callback_query, "ᴛʜɪs ᴘʟᴀɴ ɴᴏ ʟᴏɴɢᴇʀ ᴇxɪsᴛs.", show_alert=True)
        return None
    return plan


@Client.on_callback_query(filters.regex(r"^settings:premium:plan:([0-9a-f]{6})$"))
async def settings_premium_plan_detail_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    plan = await _load_plan_or_alert(callback_query, callback_query.matches[0].group(1))
    if plan is None:
        return
    product = await catalog.get_product_by_id(plan["product_id"])

    await safe_answer_callback(callback_query)
    await edit_menu_message(
        message,
        caption_or_text=build_plan_detail_text(plan),
        keyboard=build_plan_detail_keyboard(plan, product["code"] if product else ""),
    )


@Client.on_callback_query(filters.regex(r"^settings:premium:toggleplan:([0-9a-f]{6})$"))
async def settings_premium_toggle_plan_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    plan = await _load_plan_or_alert(callback_query, callback_query.matches[0].group(1))
    if plan is None:
        return

    await catalog.update_plan(plan["_id"], {"enabled": not plan["enabled"]}, updated_by=callback_query.from_user.id)
    plan = await catalog.get_plan_by_id(plan["_id"])
    product = await catalog.get_product_by_id(plan["product_id"])

    await safe_answer_callback(callback_query)
    await edit_menu_message(
        message,
        caption_or_text=build_plan_detail_text(plan),
        keyboard=build_plan_detail_keyboard(plan, product["code"] if product else ""),
    )


@Client.on_callback_query(filters.regex(r"^settings:premium:removeplan:([0-9a-f]{6})$"))
async def settings_premium_remove_plan_callback(client: Client, callback_query: CallbackQuery) -> None:
    """Step 1 of the remove-plan flow: store confirmation in session and
    show Confirm / Cancel buttons. Deletion happens in
    ``settings_premium_confirm_remove_plan_callback``.
    """
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    plan = await _load_plan_or_alert(callback_query, callback_query.matches[0].group(1))
    if plan is None:
        return
    product = await catalog.get_product_by_id(plan["product_id"])

    await start_session(
        callback_query.from_user.id,
        flow="confirm_remove_plan",
        step="awaiting_confirm",
        data={"plan_id": str(plan["_id"]), "plan_code": plan["code"]},
        menu_chat_id=message.chat.id,
        menu_message_id=message.id,
        return_view=f"plans:{product['code'] if product else ''}",
    )
    await safe_answer_callback(callback_query)
    duration_text = "ʟɪғᴇᴛɪᴍᴇ" if plan.get("is_lifetime") else f"{plan.get('duration_days', '?')}ᴅ"
    await edit_menu_message(
        message,
        caption_or_text=(
            f"<b>ʀᴇᴍᴏᴠᴇ ᴘʟᴀɴ</b>\n\n"
            f"<b>{safe_text(plan['name'])} · {duration_text} · ₹{plan['price']}</b>\n\n"
            "<b>ᴀʀᴇ ʏᴏᴜ sᴜʀᴇ ʏᴏᴜ ᴡᴀɴᴛ ᴛᴏ ʀᴇᴍᴏᴠᴇ ᴛʜɪs ᴘʟᴀɴ?</b>"
        ),
        keyboard=InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "ᴄᴏɴғɪʀᴍ ʀᴇᴍᴏᴠᴇ",
                        callback_data=f"settings:premium:confirm_removeplan:{plan['code']}",
                    ),
                    InlineKeyboardButton("ᴄᴀɴᴄᴇʟ", callback_data="settings:flow:cancel"),
                ]
            ]
        ),
    )


@Client.on_callback_query(filters.regex(r"^settings:premium:confirm_removeplan:([0-9a-f]{6})$"))
async def settings_premium_confirm_remove_plan_callback(client: Client, callback_query: CallbackQuery) -> None:
    """Step 2 of the remove-plan flow: verify session then delete.

    The session is the confirmation token. If absent (expired or cleared),
    the operation is safely refused.
    """
    if not await require_staff_callback(callback_query):
        return
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    from database.sessions import get_session
    session = await get_session(callback_query.from_user.id)
    if session is None or session.get("flow") != "confirm_remove_plan":
        await safe_answer_callback(callback_query, "ᴄᴏɴғɪʀᴍᴀᴛɪᴏɴ ᴇxᴘɪʀᴇᴅ. ᴘʟᴇᴀsᴇ ᴛʀʏ ᴀɢᴀɪɴ.", show_alert=True)
        return

    plan_code = callback_query.matches[0].group(1)
    if session["data"].get("plan_code") != plan_code:
        await safe_answer_callback(callback_query, "ᴄᴏɴғɪʀᴍᴀᴛɪᴏɴ ᴍɪsᴍᴀᴛᴄʜ. ᴘʟᴇᴀsᴇ ᴛʀʏ ᴀɢᴀɪɴ.", show_alert=True)
        await clear_session(callback_query.from_user.id)
        return

    from bson import ObjectId as _ObjectId
    plan_id = _ObjectId(session["data"]["plan_id"])
    plan = await catalog.get_plan_by_id(plan_id)
    if plan is None or plan.get("deleted"):
        await clear_session(callback_query.from_user.id)
        await safe_answer_callback(callback_query, "ᴘʟᴀɴ ɴᴏ ʟᴏɴɢᴇʀ ᴇxɪsᴛs.", show_alert=True)
        return

    product = await catalog.get_product_by_id(plan["product_id"])
    await clear_session(callback_query.from_user.id)
    await catalog.soft_delete_plan(plan["_id"], updated_by=callback_query.from_user.id)
    await safe_answer_callback(callback_query, "ᴘʟᴀɴ ʀᴇᴍᴏᴠᴇᴅ.", show_alert=True)
    if product is not None:
        text, keyboard = await build_plans_list(product)
        await edit_menu_message(message, caption_or_text=text, keyboard=keyboard)


async def _start_edit_plan_flow(callback_query: CallbackQuery, *, flow: str, prompt: str) -> None:
    message = callback_query.message
    if message is None:
        await safe_answer_callback(callback_query, MENU_UNAVAILABLE_ALERT_TEXT, show_alert=True)
        return

    plan = await _load_plan_or_alert(callback_query, callback_query.matches[0].group(1))
    if plan is None:
        return

    await start_session(
        callback_query.from_user.id,
        flow=flow,
        step="awaiting_value",
        data={"plan_id": str(plan["_id"])},
        menu_chat_id=message.chat.id,
        menu_message_id=message.id,
        return_view=f"plan:{plan['code']}",
    )
    await safe_answer_callback(callback_query)
    await edit_menu_message(
        message,
        caption_or_text=prompt,
        keyboard=InlineKeyboardMarkup(
            [[InlineKeyboardButton("ᴄᴀɴᴄᴇʟ", callback_data="settings:flow:cancel")]]
        ),
    )


@Client.on_callback_query(filters.regex(r"^settings:premium:editplanname:([0-9a-f]{6})$"))
async def settings_premium_edit_plan_name_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    await _start_edit_plan_flow(
        callback_query, flow="edit_plan_name", prompt="<b>sᴇɴᴅ ᴛʜᴇ ɴᴇᴡ ᴘʟᴀɴ ɴᴀᴍᴇ, ᴏʀ /cancel.</b>"
    )


@Client.on_callback_query(filters.regex(r"^settings:premium:editplanduration:([0-9a-f]{6})$"))
async def settings_premium_edit_plan_duration_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    await _start_edit_plan_flow(
        callback_query,
        flow="edit_plan_duration",
        prompt='<b>sᴇɴᴅ ᴛʜᴇ ɴᴇᴡ ᴅᴜʀᴀᴛɪᴏɴ ɪɴ ᴅᴀʏs, ᴏʀ "lifetime", ᴏʀ /cancel.</b>',
    )


@Client.on_callback_query(filters.regex(r"^settings:premium:editplanrate:([0-9a-f]{6})$"))
async def settings_premium_edit_plan_rate_callback(client: Client, callback_query: CallbackQuery) -> None:
    if not await require_staff_callback(callback_query):
        return
    await _start_edit_plan_flow(
        callback_query, flow="edit_plan_rate", prompt="<b>sᴇɴᴅ ᴛʜᴇ ɴᴇᴡ ᴘʀɪᴄᴇ ɪɴ ʀᴜᴘᴇᴇs, ᴏʀ /cancel.</b>"
    )


async def _load_edit_plan(session: dict) -> dict | None:
    return await catalog.get_plan_by_id(ObjectId(session["data"]["plan_id"]))


async def handle_edit_plan_name_input(client: Client, message: Message, session: dict) -> None:
    name = clean_display_text(message.text, max_length=_MAX_NAME_LENGTH)
    await delete_user_input(message)

    if name is None:
        await edit_session_menu(
            client,
            session,
            caption_or_text="<b>ɪɴᴠᴀʟɪᴅ ɴᴀᴍᴇ. sᴇɴᴅ ᴀ ᴠᴀʟɪᴅ ᴘʟᴀɴ ɴᴀᴍᴇ, ᴏʀ /cancel.</b>",
            keyboard=InlineKeyboardMarkup(
                [[InlineKeyboardButton("ᴄᴀɴᴄᴇʟ", callback_data="settings:flow:cancel")]]
            ),
            fallback_user_id=message.from_user.id,
        )
        return

    plan = await _load_edit_plan(session)
    if plan is None or plan.get("deleted"):
        await clear_session(message.from_user.id)
        await edit_session_menu(
            client,
            session,
            caption_or_text="<b>ᴛʜɪs ᴘʟᴀɴ ɴᴏ ʟᴏɴɢᴇʀ ᴇxɪsᴛs.</b>",
            keyboard=InlineKeyboardMarkup(
                [[InlineKeyboardButton("ʙᴀᴄᴋ", callback_data="settings:premium:products")]]
            ),
            fallback_user_id=message.from_user.id,
        )
        return

    await catalog.update_plan(plan["_id"], {"name": name}, updated_by=message.from_user.id)
    await clear_session(message.from_user.id)
    await edit_session_menu(
        client,
        session,
        caption_or_text=f"<b>ᴘʟᴀɴ ʀᴇɴᴀᴍᴇᴅ ᴛᴏ: {safe_text(name)}</b>",
        keyboard=InlineKeyboardMarkup(
            [[InlineKeyboardButton("ʙᴀᴄᴋ", callback_data=f"settings:premium:plan:{plan['code']}")]]
        ),
        fallback_user_id=message.from_user.id,
    )


async def handle_edit_plan_duration_input(client: Client, message: Message, session: dict) -> None:
    raw = (message.text or "").strip().lower()
    await delete_user_input(message)

    if raw == "lifetime":
        fields = {"is_lifetime": True, "duration_days": 0}
    else:
        if not raw.isdigit() or not (0 < int(raw) <= _MAX_DURATION_DAYS):
            await edit_session_menu(
                client,
                session,
                caption_or_text=(
                    f'<b>ɪɴᴠᴀʟɪᴅ ᴅᴜʀᴀᴛɪᴏɴ. sᴇɴᴅ ᴀ ᴠᴀʟɪᴅ ɴᴜᴍʙᴇʀ ᴏғ ᴅᴀʏs (1-{_MAX_DURATION_DAYS}) ᴏʀ "lifetime", ᴏʀ /cancel.</b>'
                ),
                keyboard=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("ᴄᴀɴᴄᴇʟ", callback_data="settings:flow:cancel")]]
                ),
                fallback_user_id=message.from_user.id,
            )
            return
        fields = {"is_lifetime": False, "duration_days": int(raw)}

    plan = await _load_edit_plan(session)
    if plan is None or plan.get("deleted"):
        await clear_session(message.from_user.id)
        await edit_session_menu(
            client,
            session,
            caption_or_text="<b>ᴛʜɪs ᴘʟᴀɴ ɴᴏ ʟᴏɴɢᴇʀ ᴇxɪsᴛs.</b>",
            keyboard=InlineKeyboardMarkup(
                [[InlineKeyboardButton("ʙᴀᴄᴋ", callback_data="settings:premium:products")]]
            ),
            fallback_user_id=message.from_user.id,
        )
        return

    await catalog.update_plan(plan["_id"], fields, updated_by=message.from_user.id)
    await clear_session(message.from_user.id)
    await edit_session_menu(
        client,
        session,
        caption_or_text="<b>ᴘʟᴀɴ ᴅᴜʀᴀᴛɪᴏɴ ᴜᴘᴅᴀᴛᴇᴅ.</b>",
        keyboard=InlineKeyboardMarkup(
            [[InlineKeyboardButton("ʙᴀᴄᴋ", callback_data=f"settings:premium:plan:{plan['code']}")]]
        ),
        fallback_user_id=message.from_user.id,
    )


async def handle_edit_plan_rate_input(client: Client, message: Message, session: dict) -> None:
    raw = (message.text or "").strip()
    await delete_user_input(message)

    if not raw.isdigit() or not (0 < int(raw) <= _MAX_PRICE):
        await edit_session_menu(
            client,
            session,
            caption_or_text=f"<b>ɪɴᴠᴀʟɪᴅ ᴘʀɪᴄᴇ. sᴇɴᴅ ᴀ ᴠᴀʟɪᴅ ᴡʜᴏʟᴇ-ʀᴜᴘᴇᴇ ᴘʀɪᴄᴇ (1-{_MAX_PRICE}), ᴏʀ /cancel.</b>",
            keyboard=InlineKeyboardMarkup(
                [[InlineKeyboardButton("ᴄᴀɴᴄᴇʟ", callback_data="settings:flow:cancel")]]
            ),
            fallback_user_id=message.from_user.id,
        )
        return

    plan = await _load_edit_plan(session)
    if plan is None or plan.get("deleted"):
        await clear_session(message.from_user.id)
        await edit_session_menu(
            client,
            session,
            caption_or_text="<b>ᴛʜɪs ᴘʟᴀɴ ɴᴏ ʟᴏɴɢᴇʀ ᴇxɪsᴛs.</b>",
            keyboard=InlineKeyboardMarkup(
                [[InlineKeyboardButton("ʙᴀᴄᴋ", callback_data="settings:premium:products")]]
            ),
            fallback_user_id=message.from_user.id,
        )
        return

    await catalog.update_plan(plan["_id"], {"price": int(raw)}, updated_by=message.from_user.id)
    await clear_session(message.from_user.id)
    await edit_session_menu(
        client,
        session,
        caption_or_text="<b>ᴘʟᴀɴ ᴘʀɪᴄᴇ ᴜᴘᴅᴀᴛᴇᴅ.</b>",
        keyboard=InlineKeyboardMarkup(
            [[InlineKeyboardButton("ʙᴀᴄᴋ", callback_data=f"settings:premium:plan:{plan['code']}")]]
        ),
        fallback_user_id=message.from_user.id,
    )
