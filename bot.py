import asyncio
import os
import logging
import time
import re
import sqlite3

from aiogram import Bot, Dispatcher, types, Router
from google import genai
from google.genai import types as genai_types
from aiohttp import web
from io import BytesIO

try:
    from telethon import TelegramClient
    from telethon.sessions import StringSession
except ImportError:
    TelegramClient = None
    StringSession = None

logging.basicConfig(level=logging.INFO)

TOKEN = os.getenv("BOT_TOKEN")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
API_ID = os.getenv("API_ID")
API_HASH = os.getenv("API_HASH")
STRING_SESSION = os.getenv("STRING_SESSION")

if not TOKEN:
    raise ValueError("BOT_TOKEN environment variable is missing.")
if not GEMINI_API_KEY:
    raise ValueError("GEMINI_API_KEY environment variable is missing.")

client = genai.Client(api_key=GEMINI_API_KEY)
user_client = None
bot = Bot(token=TOKEN)
dp = Dispatcher()
router = Router()
dp.include_router(router)

user_memories = {}
muted_chats = {}

OWNER_USERNAME = "Deepam09"
GEMINI_MODEL = "gemini-2.5-flash"

# True = AI chat + media saver; False = media saver only (AI replies off).
AI_CHAT_ENABLED = False

# Persist message IDs and message counts across normal bot restarts.
db = sqlite3.connect(
    os.getenv("CHAT_HISTORY_DB", "deepam_chat_history.db"),
    check_same_thread=False,
)
db.execute(
    "CREATE TABLE IF NOT EXISTS chat_messages "
    "(chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL, "
    "PRIMARY KEY (chat_id, message_id))"
)
db.execute(
    "CREATE TABLE IF NOT EXISTS chat_counters "
    "(chat_id INTEGER PRIMARY KEY, message_count INTEGER NOT NULL DEFAULT 0)"
)
db.commit()

# Add/remove blocked words inside this expression.
BLOCKED_TERMS = re.compile(
    r"\b(?:janu(?:di)?|miss\s*you|love(?:\s*you)?|lovely|oye\s*oye\s*ji)\b",
    re.IGNORECASE,
)
LOVE_EMOJIS = set("❤️❤♥️💕💞💓💗💖💘💝💟😍🥰😘😗😙😚💋")


def contains_blocked_content(text):
    if not text:
        return False
    return bool(BLOCKED_TERMS.search(text)) or any(emoji in text for emoji in LOVE_EMOJIS)


def remember_message(chat_id, message_id):
    db.execute(
        "INSERT OR IGNORE INTO chat_messages (chat_id, message_id) VALUES (?, ?)",
        (chat_id, message_id),
    )
    db.commit()


def get_message_ids(chat_id):
    rows = db.execute(
        "SELECT message_id FROM chat_messages WHERE chat_id = ? ORDER BY message_id",
        (chat_id,),
    ).fetchall()
    return [row[0] for row in rows]


def get_message_count(chat_id):
    row = db.execute(
        "SELECT message_count FROM chat_counters WHERE chat_id = ?",
        (chat_id,),
    ).fetchone()
    return row[0] if row else 0


def set_message_count(chat_id, count):
    db.execute(
        "INSERT INTO chat_counters (chat_id, message_count) VALUES (?, ?) "
        "ON CONFLICT(chat_id) DO UPDATE SET message_count = excluded.message_count",
        (chat_id, count),
    )
    db.commit()


async def delete_entire_tracked_chat(chat_id, business_connection_id, current_message_id=None):
    """Delete all tracked message IDs from both sides when Telegram grants permission."""
    ids = get_message_ids(chat_id)
    if current_message_id and current_message_id not in ids:
        ids.append(current_message_id)

    if not business_connection_id:
        logging.error("No business_connection_id for chat %s; cannot bulk-delete chat", chat_id)
        return False

    if not ids:
        logging.warning("No tracked message IDs for chat %s", chat_id)
        return False

    all_deleted = True

    # Telegram allows up to 100 IDs per deleteBusinessMessages request.
    # Deleting both sides requires the business right can_delete_all_messages.
    for start in range(0, len(ids), 100):
        batch = ids[start:start + 100]
        try:
            await bot.delete_business_messages(
                business_connection_id=business_connection_id,
                message_ids=batch,
            )
        except Exception:
            all_deleted = False
            logging.exception(
                "Could not delete business messages for chat %s. "
                "Enable can_delete_all_messages and check the 48-hour Telegram limit.",
                chat_id,
            )
            # Best-effort fallback: Telegram may permit individual private-chat
            # incoming message deletion through deleteMessage.
            for message_id in batch:
                try:
                    await bot.delete_message(chat_id=chat_id, message_id=message_id)
                except Exception:
                    logging.warning(
                        "Fallback deletion failed for message %s in chat %s",
                        message_id, chat_id,
                    )

    if all_deleted:
        db.execute("DELETE FROM chat_messages WHERE chat_id = ?", (chat_id,))
        db.execute("DELETE FROM chat_counters WHERE chat_id = ?", (chat_id,))
        db.commit()
        user_memories.pop(chat_id, None)
        return True

    # Keep IDs so the next blocked message/4th message can retry deletion.
    set_message_count(chat_id, 4)
    return False


SAVE_COMMANDS = {".op", ".😍❤️", ".wow", ".nyc"}


def is_save_command(value):
    return (value or "").strip().casefold() in {x.casefold() for x in SAVE_COMMANDS}


async def save_replied_media(message):
    """Save accessible, ordinary replied-to media to the owner's Saved Messages."""
    if user_client is None:
        await message.answer("Media Saver configured nahi hai. API_ID, API_HASH aur STRING_SESSION set karein.")
        return
    target = message.reply_to_message
    if not target:
        await message.answer("Photo/Video par reply karke save command bhejein.")
        return
    if target.has_protected_content:
        await message.answer("Protected media save nahi kiya ja sakta.")
        return
    if not (target.photo or target.video or target.document or target.animation):
        await message.answer("Reply kiya gaya message supported photo/video nahi hai.")
        return
    try:
        remote = await user_client.get_messages(message.chat.id, ids=target.message_id)
        if not remote or not remote.media:
            await message.answer("Media user session se accessible nahi hai.")
            return
        ttl = getattr(remote.media, "ttl_seconds", None)
        if ttl or getattr(remote, "ttl_period", None):
            await message.answer("View-once / self-destructing media save nahi kiya ja sakta.")
            return
        data = await user_client.download_media(remote, file=bytes)
        if not data:
            await message.answer("Media download nahi ho paya.")
            return
        file_obj = BytesIO(data)
        file_obj.name = "saved_video.mp4" if (target.video or target.animation) else ("saved_photo.jpg" if target.photo else "saved_media")
        await user_client.send_file("me", file_obj, caption="Saved via DM-Manage-AI")
        await message.answer("Saved Messages mein save ho gaya.")
    except Exception:
        logging.exception("Reply media save failed")
        await message.answer("Media save nahi ho paya. Session/access aur chat permissions check karein.")


async def get_ai_response(user_id, user_name, user_text):
    if user_id not in user_memories:
        user_memories[user_id] = []

    history = "\n".join(user_memories[user_id][-5:])
    system_prompt = (
        f"Your name is Deepam. The user's name is {user_name}. "
        "Chat like a real person in a natural, friendly Indian Hinglish style. "
        "Keep replies short and casual, usually one short sentence; use simple everyday words. "
        "Do not sound like a customer-support bot, an essay, or an AI assistant. "
        "Respond directly to what the person said. Do not add unnecessary greetings, explanations, "
        "follow-up questions, or repeated phrases. Match the other person's tone and the context. "
        "Use emojis only occasionally when they genuinely fit the mood: funny/joking, sad, or happy. "
        "Most replies should have no emoji. Serious or ordinary chats should usually have none. "
        "Never use more than ONE emoji in a reply, and never put emojis together. "
        "Do not force an emoji at the end of every message. "
        "Keep the conversation respectful and appropriate."
    )

    try:
        response = await asyncio.to_thread(
            client.models.generate_content,
            model=GEMINI_MODEL,
            contents=f"History: {history}\nMessage: {user_text}",
            config=genai_types.GenerateContentConfig(
                system_instruction=system_prompt,
                temperature=0.8,
                max_output_tokens=150,
            ),
        )
        reply = response.text
        if reply:
            user_memories[user_id].append(f"User: {user_text}")
            user_memories[user_id].append(f"Deepam: {reply}")
            user_memories[user_id] = user_memories[user_id][-8:]
            return reply
    except Exception:
        logging.exception("Gemini API Error")
    return None


@router.business_message()
async def business_handler(message: types.Message):
    chat_id = message.chat.id
    current_time = time.time()
    business_connection_id = message.business_connection_id

    # Include text, captions, photos, stickers, voice notes, etc.
    message_text = message.text or message.caption or ""

    # Record both contact and account-owner messages before any checks.
    remember_message(chat_id, message.message_id)

    is_owner = bool(
        message.from_user
        and message.from_user.username
        and message.from_user.username.casefold() == OWNER_USERNAME.casefold()
    )

    # Owner messages are recorded for cleanup but do not count toward the limit.
    if is_owner:
        if is_save_command(message_text):
            await save_replied_media(message)
            return
        if message_text == "/mute":
            muted_chats[chat_id] = current_time + 86400
            return
        if message_text == "/unmute":
            muted_chats.pop(chat_id, None)
            return
        muted_chats[chat_id] = current_time + 900
        return

    # A blocked word/emoji in any text or caption triggers full tracked-chat cleanup.
    if contains_blocked_content(message_text):
        await delete_entire_tracked_chat(
            chat_id, business_connection_id, current_message_id=message.message_id
        )
        return

    # Count only messages from the other person. The fourth message triggers cleanup.
    new_count = get_message_count(chat_id) + 1
    set_message_count(chat_id, new_count)
    if new_count > 1:
        await delete_entire_tracked_chat(
            chat_id, business_connection_id, current_message_id=message.message_id
        )
        return

    # Muting pauses AI replies, not the message filter or counter.
    if chat_id in muted_chats:
        if current_time < muted_chats[chat_id]:
            return
        muted_chats.pop(chat_id, None)

    # Keep media-save commands available even when AI chat is disabled.
    if not AI_CHAT_ENABLED:
        return

    user_name = message.from_user.first_name if message.from_user else "User"
    reply = await get_ai_response(chat_id, user_name, message_text)
    if reply:
        sent_message = await message.answer(reply)
        remember_message(chat_id, sent_message.message_id)


async def web_handle(request):
    return web.Response(text="Deepam AI with Smart Mute is Online!")


async def start_server():
    app = web.Application()
    app.router.add_get("/", web_handle)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.getenv("PORT", 10000))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()


async def main():
    global user_client
    if API_ID and API_HASH and STRING_SESSION:
        if TelegramClient is None:
            raise RuntimeError("Install Telethon to enable Saved Messages media saving.")
        user_client = TelegramClient(StringSession(STRING_SESSION), int(API_ID), API_HASH)
        await user_client.start()
        logging.info("Optional Saved Messages media client started.")
    else:
        logging.warning("Saved Messages media saver disabled: API_ID/API_HASH/STRING_SESSION not configured.")
    asyncio.create_task(start_server())
    await bot.delete_webhook(drop_pending_updates=True)
    logging.info("Deepam AI with Auto-Mute Active!")
    await dp.start_polling(bot)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        pass
