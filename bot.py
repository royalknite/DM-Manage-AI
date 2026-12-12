import asyncio
import os
import logging
import time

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
# Muted users ko track karne ke liye (chat_id: expiry_timestamp)
muted_chats = {}

OWNER_USERNAME = "Deepam09"
GEMINI_MODEL = "gemini-2.5-flash"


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

    # 1. OWNER ACTION: Agar aap message bhej rahe hain
    if message.from_user and message.from_user.username == OWNER_USERNAME:
        # Commands Check
        if message.text == "/mute":
            muted_chats[chat_id] = current_time + 86400  # 24 hours mute
            await message.answer("✅ Auto-reply muted for this chat.")
            return
        elif message.text == "/unmute":
            muted_chats.pop(chat_id, None)
            await message.answer("✨ Auto-reply unmuted!")
            return

        # AUTO-MUTE: Jab aap normal chat karein, bot 15 min ke liye silent ho jaye
        muted_chats[chat_id] = current_time + 900  # 15 minutes
        return

    # 2. BOT ACTION: Agar koi aur message bhej raha hai
    # Check if chat is muted
    if chat_id in muted_chats:
        if current_time < muted_chats[chat_id]:
            return  # Bot silent rahega
        else:
            muted_chats.pop(chat_id, None)  # Mute expire ho gaya

    user_name = message.from_user.first_name if message.from_user else "User"
    reply = await get_ai_response(chat_id, user_name, message.text)

    if reply:
        await message.answer(reply)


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
