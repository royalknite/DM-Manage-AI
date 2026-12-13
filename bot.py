import asyncio
import os
import logging
import time
import re

from aiogram import Bot, Dispatcher, types, Router, F
from google import genai
from google.genai import types as genai_types
from aiohttp import web

# Logging setup
logging.basicConfig(level=logging.INFO)

TOKEN = os.getenv("BOT_TOKEN")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")

if not TOKEN:
    raise ValueError("BOT_TOKEN environment variable is missing.")

if not GEMINI_API_KEY:
    raise ValueError("GEMINI_API_KEY environment variable is missing.")

client = genai.Client(api_key=GEMINI_API_KEY)
bot = Bot(token=TOKEN)
dp = Dispatcher()
router = Router()
dp.include_router(router)

user_memories = {}
muted_chats = {}

# Per-chat incoming message count and IDs of replies sent by Deepam.
message_counts = {}
bot_message_ids = {}

OWNER_USERNAME = "Deepam09"
GEMINI_MODEL = "gemini-2.5-flash"

# Any match in a message causes the whole message to be flagged.
BLOCKED_TERMS = re.compile(
    r"\b(?:janu(?:di)?|miss\s*you|love(?:\s*you)?|lovely)\b",
    re.IGNORECASE,
)
LOVE_EMOJIS = set("❤️❤♥️💕💞💓💗💖💘💝💟😍🥰😘😗😙😚💋")


def contains_blocked_content(text):
    if not text:
        return False
    return bool(BLOCKED_TERMS.search(text)) or any(ch in LOVE_EMOJIS for ch in text)


async def delete_bot_replies(chat_id, business_connection_id):
    """Best-effort removal of Deepam's own business-chat replies."""
    ids = bot_message_ids.pop(chat_id, [])
    if not ids or not business_connection_id:
        return
    try:
        # Telegram Business API only permits deletion of messages sent
        # on behalf of the connected business account.
        await bot.delete_business_messages(
            business_connection_id=business_connection_id,
            message_ids=ids,
        )
    except Exception:
        logging.exception("Could not delete previous Deepam replies for chat %s", chat_id)


async def try_delete_incoming_message(message):
    """Try deleting the user's message; Telegram may reject this in a private DM."""
    try:
        await message.delete()
        return True
    except Exception:
        logging.warning(
            "Telegram did not allow deletion of incoming message %s in chat %s",
            message.message_id,
            message.chat.id,
        )
        return False


async def clear_chat_state(chat_id, business_connection_id):
    # Remove the conversation context used by Gemini.
    user_memories.pop(chat_id, None)
    # Remove Deepam's own previous replies where Telegram Business permissions allow.
    await delete_bot_replies(chat_id, business_connection_id)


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

    except Exception as e:
        logging.exception("Gemini API Error: %s", e)
        return None


@router.business_message(F.text)
async def business_handler(message: types.Message):
    chat_id = message.chat.id
    current_time = time.time()
    business_connection_id = message.business_connection_id

    # 1. OWNER ACTION: Agar aap message bhej rahe hain
    if message.from_user and message.from_user.username == OWNER_USERNAME:
        if message.text == "/mute":
            muted_chats[chat_id] = current_time + 86400
            await message.answer("Auto-reply muted for this chat.")
            return
        elif message.text == "/unmute":
            muted_chats.pop(chat_id, None)
            await message.answer("Auto-reply unmuted!")
            return

        muted_chats[chat_id] = current_time + 900
        return

    # 2. BOT ACTION: Agar koi aur message bhej raha hai
    if chat_id in muted_chats:
        if current_time < muted_chats[chat_id]:
            return
        muted_chats.pop(chat_id, None)

    # Filter check happens before Gemini receives the text.
    if contains_blocked_content(message.text):
        await try_delete_incoming_message(message)
        await clear_chat_state(chat_id, business_connection_id)
        message_counts[chat_id] = 0
        return

    # Fourth message (more than three): clear Deepam's stored conversation
    # and best-effort delete Deepam's own previous replies.
    message_counts[chat_id] = message_counts.get(chat_id, 0) + 1
    if message_counts[chat_id] > 3:
        await try_delete_incoming_message(message)
        await clear_chat_state(chat_id, business_connection_id)
        message_counts[chat_id] = 0
        return

    user_name = message.from_user.first_name if message.from_user else "User"
    reply = await get_ai_response(chat_id, user_name, message.text)

    if reply:
        sent_message = await message.answer(reply)
        if business_connection_id:
            bot_message_ids.setdefault(chat_id, []).append(sent_message.message_id)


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
    asyncio.create_task(start_server())
    await bot.delete_webhook(drop_pending_updates=True)
    logging.info("Deepam AI with Auto-Mute Active!")
    await dp.start_polling(bot)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        pass
