"""Owner-only manual UPI screenshot approval, using existing orders and fulfillment."""
from datetime import datetime, timezone
from html import escape
import logging
from pyrogram import Client, filters
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup
import config
from database import orders, settings
from database.db import get_collection
from plugins._menu import safe_answer_callback
from services.premium_service import fulfill_paid_order

log = logging.getLogger('miko')
FONT = {'manual':'ᴍᴀɴᴜᴀʟ'}

def manual_qr_caption(order):
    duration = 'ʟɪғᴇᴛɪᴍᴇ' if order.get('is_lifetime') else f"{order.get('duration_days')} ᴅᴀʏs"
    return (f"<b>ᴍᴀɴᴜᴀʟ ᴘᴀʏᴍᴇɴᴛ</b>\n\n"
            f"<b>ᴏʀᴅᴇʀ:</b> <code>{escape(order['order_id'])}</code>\n"
            f"<b>ᴘʀᴏᴅᴜᴄᴛ:</b> {escape(str(order['product_name']))}\n"
            f"<b>ᴘʟᴀɴ:</b> {escape(str(order['plan_name']))}\n"
            f"<b>ᴅᴜʀᴀᴛɪᴏɴ:</b> {duration}\n"
            f"<b>ᴀᴍᴏᴜɴᴛ:</b> ₹{order['amount']}\n\n"
            "<blockquote>Scan the QR code using your UPI app. Pay the exact amount. "
            "Then tap Send Screenshot and submit a clear payment receipt. "
            "Premium access is activated only after the owner confirms receipt of funds. "
            "Do not pay twice.</blockquote>")

def manual_qr_keyboard(order, support_url):
    rows = [[InlineKeyboardButton('sᴇɴᴅ sᴄʀᴇᴇɴsʜᴏᴛ', callback_data=f"manual:send:{order['lookup_code']}")]]
    if support_url:
        rows.append([InlineKeyboardButton('ᴄᴏɴᴛᴀᴄᴛ', url=support_url)])
    rows.append([InlineKeyboardButton('ʙᴀᴄᴋ', callback_data='buy:home')])
    return InlineKeyboardMarkup(rows)

def _collection():
    return get_collection('orders')

@Client.on_callback_query(filters.regex(r'^manual:send:([0-9a-f]{8})$'))
async def request_screenshot(client, callback):
    order = await orders.get_order_by_lookup_code(callback.matches[0].group(1))
    if not order or order.get('user_id') != callback.from_user.id or order.get('payment_mode') != 'manual':
        await safe_answer_callback(callback, 'ᴏʀᴅᴇʀ ɴᴏᴛ ғᴏᴜɴᴅ.', show_alert=True)
        return
    if order.get('status') != 'pending' or order.get('manual_state') in ('submitted', 'approved', 'rejected'):
        await safe_answer_callback(callback, 'ᴛʜɪs ᴏʀᴅᴇʀ ɪs ᴀʟʀᴇᴀᴅʏ ᴘʀᴏᴄᴇssᴇᴅ.', show_alert=True)
        return
    await _collection().update_one({'_id':order['_id'],'status':'pending','manual_state':{'$nin':['submitted','approved','rejected']}}, {'$set':{'manual_state':'awaiting_screenshot','updated_at':datetime.now(timezone.utc)}})
    await safe_answer_callback(callback)
    await callback.message.edit_caption(
        f"<b>sᴇɴᴅ ᴘᴀʏᴍᴇɴᴛ sᴄʀᴇᴇɴsʜᴏᴛ</b>\n\n<code>{escape(order['order_id'])}</code>\n\n"
        "<blockquote>Please send your payment screenshot as a photo in this chat. "
        "Make sure the amount, date and transaction reference are visible. "
        "Your receipt will be sent privately to the owner for manual review.</blockquote>",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton('ʙᴀᴄᴋ', callback_data='buy:home')]]))

@Client.on_message(filters.private & (filters.photo | filters.document), group=-2)
async def accept_receipt(client, message):
    if not message.from_user:
        return
    doc = message.document
    if doc and not (doc.mime_type or '').startswith('image/'):
        return
    order = await _collection().find_one({'user_id':message.from_user.id,'payment_mode':'manual','status':'pending','manual_state':'awaiting_screenshot'}, sort=[('created_at',-1)])
    if not order:
        return
    now = datetime.now(timezone.utc)
    updated = await _collection().find_one_and_update({'_id':order['_id'],'status':'pending','manual_state':'awaiting_screenshot'}, {'$set':{'manual_state':'submitted','receipt_file_id':message.photo.file_id if message.photo else doc.file_id,'receipt_type':'photo' if message.photo else 'document','submitted_at':now,'updated_at':now}})
    if updated is None:
        return
    text = (f"<b>ᴍᴀɴᴜᴀʟ ᴘᴀʏᴍᴇɴᴛ ʀᴇᴠɪᴇᴡ</b>\n\n"
            f"<b>ᴜsᴇʀ:</b> <code>{order['user_id']}</code>\n"
            f"<b>ᴏʀᴅᴇʀ / ᴘʀᴇғɪx:</b> <code>{escape(order['order_id'])}</code>\n"
            f"<b>ᴘʀᴏᴅᴜᴄᴛ:</b> {escape(str(order['product_name']))}\n"
            f"<b>ᴘʟᴀɴ:</b> {escape(str(order['plan_name']))}\n"
            f"<b>ᴀᴍᴏᴜɴᴛ:</b> ₹{order['amount']}\n\n"
            "<blockquote>Verify the credit in your own UPI/bank account before approval. A screenshot alone is not proof of payment.</blockquote>")
    buttons = InlineKeyboardMarkup([[InlineKeyboardButton('ᴀᴘᴘʀᴏᴠᴇ',callback_data=f"manual:approve:{order['lookup_code']}"),InlineKeyboardButton('ʀᴇᴊᴇᴄᴛ',callback_data=f"manual:reject:{order['lookup_code']}")]])
    try:
        if message.photo:
            await client.send_photo(config.OWNER_ID, message.photo.file_id, caption=text, reply_markup=buttons)
        else:
            await client.send_document(config.OWNER_ID, doc.file_id, caption=text, reply_markup=buttons)
    except Exception:
        log.exception('Could not deliver manual receipt to owner')
        await _collection().update_one({'_id':order['_id'],'manual_state':'submitted'}, {'$set':{'manual_state':'awaiting_screenshot'}})
        await message.reply_text('<b>ᴅᴇʟɪᴠᴇʀʏ ғᴀɪʟᴇᴅ.</b> Please try sending your screenshot again.')
        return
    confirmation = ('<b>ʏᴏᴜʀ sᴄʀᴇᴇɴsʜᴏᴛ ʜᴀs ʙᴇᴇɴ sᴜʙᴍɪᴛᴛᴇᴅ.</b>\n\n'
                    '<blockquote>Wait for owner approval. Reviews are handled manually and response times vary. '
                    'Do not pay again. You will receive your access automatically once approved. '
                    'Contact support if your request is taking longer than expected.</blockquote>')
    try:
        await client.edit_message_caption(order['chat_id'],order['message_id'],confirmation)
    except Exception:
        await message.reply_text(confirmation)
    try:
        await message.delete()
    except Exception:
        pass

@Client.on_callback_query(filters.regex(r'^manual:(approve|reject):([0-9a-f]{8})$'))
async def decide_receipt(client, callback):
    if callback.from_user.id != config.OWNER_ID:
        await safe_answer_callback(callback,'ᴏᴡɴᴇʀ ᴏɴʟʏ.',show_alert=True)
        return
    decision, code = callback.matches[0].groups()
    order = await orders.get_order_by_lookup_code(code)
    if not order or order.get('payment_mode') != 'manual':
        await safe_answer_callback(callback,'ᴏʀᴅᴇʀ ɴᴏᴛ ғᴏᴜɴᴅ.',show_alert=True)
        return
    now = datetime.now(timezone.utc)
    if decision == 'reject':
        result = await _collection().update_one({'_id':order['_id'],'status':'pending','manual_state':'submitted'}, {'$set':{'status':'failed','manual_state':'rejected','updated_at':now,'provider_status':'manual_rejected'}})
        if not result.modified_count:
            await safe_answer_callback(callback,'ᴀʟʀᴇᴀᴅʏ ᴘʀᴏᴄᴇssᴇᴅ.',show_alert=True)
            return
        status = 'ʀᴇᴊᴇᴄᴛᴇᴅ'
        user_text = '<b>ᴘᴀʏᴍᴇɴᴛ ʀᴇᴊᴇᴄᴛᴇᴅ.</b> Please contact support if you believe this is an error.'
    else:
        result = await _collection().update_one({'_id':order['_id'],'status':'pending','manual_state':'submitted'}, {'$set':{'status':'paid','manual_state':'approved','paid_at':now,'updated_at':now,'provider_status':'manual_owner_approved'}})
        if not result.modified_count:
            await safe_answer_callback(callback,'ᴀʟʀᴇᴀᴅʏ ᴘʀᴏᴄᴇssᴇᴅ.',show_alert=True)
            return
        order = await orders.get_order_by_lookup_code(code)
        fulfilled = await fulfill_paid_order(client, order)
        status = 'ᴀᴘᴘʀᴏᴠᴇᴅ' if fulfilled.success else 'ᴀᴘᴘʀᴏᴠᴇᴅ - ᴀᴄᴛɪᴠᴀᴛɪᴏɴ ʀᴇᴛʀʏ ᴘᴇɴᴅɪɴɢ'
        user_text = ('<b>ᴘᴀʏᴍᴇɴᴛ ᴀᴘᴘʀᴏᴠᴇᴅ.</b> Your premium access has been activated.' if fulfilled.success else '<b>ᴘᴀʏᴍᴇɴᴛ ᴀᴘᴘʀᴏᴠᴇᴅ.</b> Activation is processing. Please wait.')
    await safe_answer_callback(callback)
    try:
        if callback.message.photo or callback.message.document:
            await callback.message.edit_caption((callback.message.caption or '')+f'\n\n<b>sᴛᴀᴛᴜs: {status}</b>',reply_markup=None)
        else:
            await callback.message.edit_text((callback.message.text or '')+f'\n\n<b>sᴛᴀᴛᴜs: {status}</b>',reply_markup=None)
    except Exception:
        log.exception('Owner review message edit failed')
    try:
        await client.edit_message_caption(order['chat_id'],order['message_id'],user_text)
    except Exception:
        await client.send_message(order['user_id'],user_text)
