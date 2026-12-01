
import os
import time
import sqlite3
import aiohttp
from aiohttp import web
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from aiogram import Bot, Dispatcher, F
from aiogram.types import (
    Message, CallbackQuery, LabeledPrice,
    PreCheckoutQuery, InlineKeyboardMarkup,
    InlineKeyboardButton
)
from aiogram.filters import CommandStart, Command

TOKEN = os.getenv("BOT_TOKEN")
GROQ_KEY = os.getenv("GROQ_API_KEY")
ADMIN = "xaosAI"

PRO_STARS = int(os.getenv("PRO_STARS", "100"))
ULTRA_STARS = int(os.getenv("ULTRA_STARS", "250"))

if not TOKEN:
    raise RuntimeError("BOT_TOKEN is missing")

bot = Bot(TOKEN)
dp = Dispatcher()

db = sqlite3.connect("xaos.db")
db.execute("""
CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    plan TEXT DEFAULT 'FREE',
    expires INTEGER DEFAULT 0,
    day TEXT DEFAULT '',
    used INTEGER DEFAULT 0
)
""")
db.commit()

history = {}

def get_user(uid):
    db.execute(
        "INSERT OR IGNORE INTO users(user_id) VALUES(?)",
        (uid,)
    )
    db.commit()
    return db.execute(
        "SELECT plan, expires, day, used FROM users WHERE user_id=?",
        (uid,)
    ).fetchone()

def check_user(uid):
    plan, expires, day, used = get_user(uid)
    now = int(time.time())

    if plan != "FREE" and expires <= now:
        plan = "FREE"
        db.execute(
            "UPDATE users SET plan='FREE' WHERE user_id=?",
            (uid,)
        )
        db.commit()

    today = time.strftime("%Y-%m-%d", time.gmtime())
    if day != today:
        used = 0
        db.execute(
            "UPDATE users SET day=?, used=0 WHERE user_id=?",
            (today, uid)
        )
        db.commit()

    limits = {"FREE": 10, "PRO": 100, "ULTRA": 300}
    return plan, used, limits[plan]

def menu():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text="💬 Общаться с ИИ", callback_data="chat"
        )],
        [InlineKeyboardButton(
            text="🎨 Генерация изображений", callback_data="image"
        )],
        [InlineKeyboardButton(
            text="💎 Подписки", callback_data="plans"
        )],
        [InlineKeyboardButton(
            text="💳 Покупка за гривны", url="https://t.me/xaosAI"
        )],
        [InlineKeyboardButton(
            text="👤 Мой профиль", callback_data="profile"
        )]
    ])

@dp.message(CommandStart())
async def start(message: Message):
    get_user(message.from_user.id)
    await message.answer(
        "🤖 Добро пожаловать в XAOS AI!\n\n"
        "Твой персональный искусственный интеллект.\n"
        "Общайся, задавай вопросы и изучай возможности ИИ!",
        reply_markup=menu()
    )

@dp.message(Command("clear"))
async def clear(message: Message):
    history.pop(message.from_user.id, None)
    await message.answer("🧹 История диалога очищена!")

@dp.callback_query(F.data == "chat")
async def chat(call: CallbackQuery):
    await call.message.answer(
        "💬 Напиши свой вопрос. Я готов ответить!"
    )
    await call.answer()

@dp.callback_query(F.data == "image")
async def image(call: CallbackQuery):
    await call.message.answer(
        "🎨 Генерация изображений подключается.\n"
        "Скоро здесь можно будет создавать картинки по описанию!"
    )
    await call.answer()

@dp.callback_query(F.data == "profile")
async def profile(call: CallbackQuery):
    plan, used, limit = check_user(call.from_user.id)
    await call.message.answer(
        f"👤 Твой профиль XAOS AI\n\n"
        f"💎 Тариф: {plan}\n"
        f"📊 Использовано сегодня: {used}/{limit}\n"
        f"🆔 ID: {call.from_user.id}"
    )
    await call.answer()

@dp.callback_query(F.data == "plans")
async def plans(call: CallbackQuery):
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text=f"💎 PRO — {PRO_STARS} ⭐",
            callback_data="buy_PRO"
        )],
        [InlineKeyboardButton(
            text=f"👑 ULTRA — {ULTRA_STARS} ⭐",
            callback_data="buy_ULTRA"
        )],
        [InlineKeyboardButton(
            text="💳 Купить за гривны",
            url="https://t.me/xaosAI"
        )]
    ])
    await call.message.answer(
        "💎 Выбери подписку на 30 дней:",
        reply_markup=kb
    )
    await call.answer()

@dp.callback_query(F.data.startswith("buy_"))
async def buy(call: CallbackQuery):
    plan = call.data.split("_")[1]
    amount = PRO_STARS if plan == "PRO" else ULTRA_STARS

    await bot.send_invoice(
        chat_id=call.from_user.id,
        title=f"XAOS AI {plan}",
        description=f"Подписка {plan} на 30 дней",
        payload=f"subscription_{plan}",
        provider_token="",
        currency="XTR",
        prices=[LabeledPrice(
            label=f"{plan} на 30 дней",
            amount=amount
        )],
        subscription_period=2592000
    )
    await call.answer()

@dp.pre_checkout_query()
async def checkout(query: PreCheckoutQuery):
    await query.answer(ok=True)

@dp.message(F.successful_payment)
async def payment(message: Message):
    payment = message.successful_payment
    plan = payment.invoice_payload.replace("subscription_", "")

    expected = PRO_STARS if plan == "PRO" else ULTRA_STARS

    if (
        payment.currency != "XTR"
        or payment.total_amount != expected
        or plan not in ("PRO", "ULTRA")
    ):
        await message.answer("Ошибка проверки платежа. Обратись к администратору.")
        return

    expires = int(time.time()) + 30 * 86400
    db.execute(
        "UPDATE users SET plan=?, expires=?, used=0 WHERE user_id=?",
        (plan, expires, message.from_user.id)
    )
    db.commit()

    await message.answer(
        f"🎉 Оплата прошла успешно!\n"
        f"Твой тариф: {plan}\n"
        f"Срок действия: 30 дней."
    )

@dp.message(F.text)
async def ai_chat(message: Message):
    uid = message.from_user.id
    plan, used, limit = check_user(uid)

    if used >= limit:
        await message.answer(
            "⛔ Дневной лимит исчерпан.\n"
            "Открой 💎 Подписки для увеличения лимита."
        )
        return

    if not GROQ_KEY:
        await message.answer("ИИ пока не настроен. Попробуй позже.")
        return

    await bot.send_chat_action(message.chat.id, "typing")

    messages = history.get(uid, [])
    messages.append({"role": "user", "content": message.text})
    messages = messages[-12:]

    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={
                    "Authorization": f"Bearer {GROQ_KEY}",
                    "Content-Type": "application/json"
                },
                json={
                    "model": "llama-3.3-70b-versatile",
                    "messages": [
                        {
                            "role": "system",
                            "content": "Ты XAOS AI, дружелюбный и умный ИИ-ассистент. Отвечай на языке пользователя."
                        },
                        *messages
                    ]
                },
                timeout=aiohttp.ClientTimeout(total=60)
            ) as response:
                data = await response.json()

                if response.status != 200:
                    raise RuntimeError(str(data))

                answer = data["choices"][0]["message"]["content"]

        messages.append({"role": "assistant", "content": answer})
        history[uid] = messages

        db.execute(
            "UPDATE users SET used=used+1 WHERE user_id=?",
            (uid,)
        )
        db.commit()

        await message.answer(answer[:4000])

       except Exception as e:
        print("GROQ ERROR:", repr(e), flush=True)
        await message.answer(
            "⚠️ Сейчас ИИ недоступен. Попробуй ещё раз."
        )

async def on_startup(app):
    base_url = os.getenv("RENDER_EXTERNAL_URL")
    if not base_url:
        raise RuntimeError("RENDER_EXTERNAL_URL is missing")

    await bot.set_webhook(f"{base_url}/webhook")


def main():
    app = web.Application()

    app.router.add_get(
        "/",
        lambda request: web.Response(text="XAOS AI is running")
    )

    webhook_handler = SimpleRequestHandler(
        dispatcher=dp,
        bot=bot
    )
    webhook_handler.register(app, path="/webhook")

    setup_application(app, dp, bot=bot)
    app.on_startup.append(on_startup)

    web.run_app(
        app,
        host="0.0.0.0",
        port=int(os.getenv("PORT", 10000))
    )


if __name__ == "__main__":
    main()
