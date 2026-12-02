import os
import time
import sqlite3
import aiohttp
import base64
import secrets
import string
import hashlib

from aiogram import Bot, Dispatcher, F, BaseMiddleware
from aiogram.filters import CommandStart, Command
from aiogram.types import (
    Message, CallbackQuery, LabeledPrice, PreCheckoutQuery,
    InlineKeyboardMarkup, InlineKeyboardButton, BufferedInputFile
)
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from aiohttp import web

# ============================================================
# CONFIG
# ============================================================

TOKEN = os.getenv("BOT_TOKEN")
GROQ_KEY = os.getenv("GROQ_API_KEY")
GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")

# Cloudflare Workers AI image generation.
CLOUDFLARE_ACCOUNT_ID = os.getenv("CLOUDFLARE_ACCOUNT_ID")
CLOUDFLARE_API_TOKEN = os.getenv("CLOUDFLARE_API_TOKEN")
IMAGE_MODEL = os.getenv("IMAGE_MODEL", "@cf/black-forest-labs/flux-2-dev")

ROOT_ADMIN_ID = int(os.getenv("ADMIN_ID", "8742558037"))
PRO_STARS = int(os.getenv("PRO_STARS", "100"))
ULTRA_STARS = int(os.getenv("ULTRA_STARS", "250"))

CHANNEL_ID = os.getenv("REQUIRED_CHANNEL_ID", "@xaos_info")
CHANNEL_URL = os.getenv("REQUIRED_CHANNEL_URL", "https://t.me/xaos_info")

if not TOKEN:
    raise RuntimeError("BOT_TOKEN is missing")

bot = Bot(TOKEN)
dp = Dispatcher()

# ============================================================
# DATABASE + SAFE MIGRATIONS
# ============================================================

db = sqlite3.connect("xaos.db", check_same_thread=False)
db.row_factory = sqlite3.Row

db.execute("""
CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    plan TEXT DEFAULT 'FREE',
    expires INTEGER DEFAULT 0,
    day TEXT DEFAULT '',
    used INTEGER DEFAULT 0
)
""")

def ensure_column(table, column, definition):
    columns = [r["name"] for r in db.execute(f"PRAGMA table_info({table})")]
    if column not in columns:
        db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

# Separate daily image quota; existing chat quota remains unchanged.
ensure_column("users", "image_day", "TEXT DEFAULT ''")
ensure_column("users", "image_used", "INTEGER DEFAULT 0")

db.execute("""
CREATE TABLE IF NOT EXISTS admins (
    user_id INTEGER PRIMARY KEY,
    added_by INTEGER,
    added_at INTEGER
)
""")
db.execute("""
CREATE TABLE IF NOT EXISTS admin_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    admin_id INTEGER,
    action TEXT,
    target_id INTEGER,
    details TEXT,
    created_at INTEGER
)
""")
db.execute("""
CREATE TABLE IF NOT EXISTS payments (
    charge_id TEXT PRIMARY KEY,
    user_id INTEGER,
    plan TEXT,
    amount INTEGER,
    created_at INTEGER
)
""")
db.execute("""
CREATE TABLE IF NOT EXISTS promo_codes (
    code TEXT PRIMARY KEY,
    plan TEXT NOT NULL,
    duration_days INTEGER NOT NULL,
    max_uses INTEGER NOT NULL,
    used_count INTEGER NOT NULL DEFAULT 0,
    active INTEGER NOT NULL DEFAULT 1,
    created_by INTEGER,
    created_at INTEGER
)
""")
db.execute("""
CREATE TABLE IF NOT EXISTS promo_uses (
    code TEXT NOT NULL,
    user_id INTEGER NOT NULL,
    used_at INTEGER NOT NULL,
    PRIMARY KEY (code, user_id)
)
""")
db.commit()

history = {}
pending_actions = {}

# ============================================================
# HELPERS
# ============================================================

def today_utc():
    return time.strftime("%Y-%m-%d", time.gmtime())

def get_user(uid):
    db.execute("INSERT OR IGNORE INTO users(user_id) VALUES(?)", (uid,))
    db.commit()
    return db.execute("SELECT * FROM users WHERE user_id=?", (uid,)).fetchone()

def is_root(uid):
    return uid == ROOT_ADMIN_ID

def is_admin(uid):
    if is_root(uid):
        return True
    return db.execute("SELECT 1 FROM admins WHERE user_id=?", (uid,)).fetchone() is not None

def log_admin_action(admin_id, action, target_id=0, details=""):
    db.execute(
        """INSERT INTO admin_logs(admin_id, action, target_id, details, created_at)
           VALUES (?, ?, ?, ?, ?)""",
        (admin_id, action, target_id, details, int(time.time()))
    )
    db.commit()

def check_user(uid):
    row = get_user(uid)
    plan, expires = row["plan"], row["expires"]
    now = int(time.time())

    if is_root(uid):
        db.execute("UPDATE users SET plan='ULTRA', expires=0 WHERE user_id=?", (uid,))
        db.commit()
        return "ULTRA", row["used"], "∞"

    if plan != "FREE" and expires != 0 and expires <= now:
        plan, expires = "FREE", 0
        db.execute("UPDATE users SET plan='FREE', expires=0 WHERE user_id=?", (uid,))
        db.commit()

    if row["day"] != today_utc():
        db.execute("UPDATE users SET day=?, used=0 WHERE user_id=?", (today_utc(), uid))
        db.commit()
        used = 0
    else:
        used = row["used"]

    limits = {"FREE": 10, "PRO": 100, "ULTRA": 300}
    return plan, used, limits.get(plan, 10)

def image_usage(uid):
    row = get_user(uid)
    plan, _, _ = check_user(uid)
    if is_admin(uid):
        return plan, row["image_used"], "∞"
    if row["image_day"] != today_utc():
        db.execute(
            "UPDATE users SET image_day=?, image_used=0 WHERE user_id=?",
            (today_utc(), uid)
        )
        db.commit()
        used = 0
    else:
        used = row["image_used"]
    limits = {"FREE": 10, "PRO": 40, "ULTRA": 100}
    return plan, used, limits.get(plan, 10)

def main_menu(uid):
    rows = [
        [InlineKeyboardButton(text="💬 Общаться с ИИ", callback_data="chat")],
        [InlineKeyboardButton(text="🎨 Генерация изображений", callback_data="image")],
        [InlineKeyboardButton(text="💎 Подписки", callback_data="plans")],
        [InlineKeyboardButton(text="💳 Покупка за гривны", url="https://t.me/xaosAI")],
        [InlineKeyboardButton(text="🎟 Активировать промокод", callback_data="promo_howto")],
        [InlineKeyboardButton(text="👤 Мой профиль", callback_data="profile")]
    ]
    if is_admin(uid):
        rows.append([InlineKeyboardButton(text="🛠 Админ-панель", callback_data="admin_panel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

def admin_keyboard(uid):
    rows = [
        [InlineKeyboardButton(text="📊 Статистика", callback_data="admin_stats")],
        [InlineKeyboardButton(text="👥 Пользователи", callback_data="admin_users")],
        [InlineKeyboardButton(text="🎁 Выдать подписку", callback_data="admin_grant")],
        [InlineKeyboardButton(text="❌ Снять подписку", callback_data="admin_revoke")],
        [InlineKeyboardButton(text="🎟 Создать промокод", callback_data="promo_create")],
        [InlineKeyboardButton(text="📋 Список промокодов", callback_data="promo_list")]
    ]
    if is_root(uid):
        rows += [
            [InlineKeyboardButton(text="➕ Выдать админ-права", callback_data="admin_add")],
            [InlineKeyboardButton(text="➖ Снять админ-права", callback_data="admin_remove")],
            [InlineKeyboardButton(text="🛡 Список администраторов", callback_data="admin_list")],
            [InlineKeyboardButton(text="📜 Журнал действий", callback_data="admin_logs")]
        ]
    return InlineKeyboardMarkup(inline_keyboard=rows)

async def channel_member(uid):
    try:
        member = await bot.get_chat_member(CHANNEL_ID, uid)
        return member.status in ("creator", "administrator", "member", "restricted") and (
            member.status != "restricted" or getattr(member, "is_member", False)
        )
    except Exception as e:
        print("CHANNEL CHECK ERROR:", repr(e), flush=True)
        return False

def subscription_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📢 Подписаться на канал", url=CHANNEL_URL)],
        [InlineKeyboardButton(text="🔄 Проверить подписку", callback_data="check_sub")]
    ])

class RequiredChannelMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        user = getattr(event, "from_user", None)
        if not user:
            return await handler(event, data)

        # Payment updates must always be processed, even if channel membership changed.
        if isinstance(event, Message) and event.successful_payment:
            return await handler(event, data)

        # Let the user press the check button while gated.
        if isinstance(event, CallbackQuery) and event.data == "check_sub":
            return await handler(event, data)

        if await channel_member(user.id):
            return await handler(event, data)

        msg = (
            "🔒 Для использования XAOS AI необходимо подписаться "
            "на наш Telegram-канал.\n\n"
            "Подпишись и нажми «Проверить подписку»."
        )
        if isinstance(event, Message):
            await event.answer(msg, reply_markup=subscription_keyboard())
        elif isinstance(event, CallbackQuery):
            await event.answer("Сначала подпишись на канал @xaos_info.", show_alert=True)
            if event.message:
                await event.message.answer(msg, reply_markup=subscription_keyboard())
        return None

dp.message.outer_middleware(RequiredChannelMiddleware())
dp.callback_query.outer_middleware(RequiredChannelMiddleware())

# ============================================================
# CHANNEL GATE + START
# ============================================================

@dp.callback_query(F.data == "check_sub")
async def check_subscription_callback(call: CallbackQuery):
    if is_admin(call.from_user.id) or await channel_member(call.from_user.id):
        await call.answer("✅ Подписка подтверждена!")
        await call.message.answer(
            "🤖 Добро пожаловать в XAOS AI!",
            reply_markup=main_menu(call.from_user.id)
        )
    else:
        await call.answer("❌ Подписка пока не найдена. Подпишись и проверь ещё раз.", show_alert=True)

@dp.message(CommandStart())
async def start(message: Message):
    get_user(message.from_user.id)
    await message.answer(
        "🤖 Добро пожаловать в XAOS AI!\n\n"
        "Твой персональный искусственный интеллект. "
        "Общайся, задавай вопросы и создавай изображения!",
        reply_markup=main_menu(message.from_user.id)
    )

@dp.message(Command("cancel"))
async def cancel(message: Message):
    pending_actions.pop(message.from_user.id, None)
    await message.answer("❌ Действие отменено.")

@dp.message(Command("clear"))
async def clear(message: Message):
    history.pop(message.from_user.id, None)
    await message.answer("🧹 История диалога очищена.")

# ============================================================
# CHAT + IMAGE GENERATION
# ============================================================

@dp.callback_query(F.data == "chat")
async def chat_callback(call: CallbackQuery):
    await call.message.answer("💬 Напиши свой вопрос. Я готов ответить!")
    await call.answer()

@dp.callback_query(F.data == "image")
async def image_callback(call: CallbackQuery):
    plan, used, limit = image_usage(call.from_user.id)
    if not CLOUDFLARE_ACCOUNT_ID or not CLOUDFLARE_API_TOKEN:
        await call.message.answer(
            "⚠️ Генерация изображений ещё не настроена.\n"
            "Администратору нужно проверить CLOUDFLARE_ACCOUNT_ID и CLOUDFLARE_API_TOKEN в Render."
        )
    else:
        image_prompt_mode.add(call.from_user.id)
        await call.message.answer(
            f"🎨 Напиши описание изображения.\n\n"
            f"Тариф: {plan}\n"
            f"Использовано сегодня: {used}/{limit}\n\n"
            "Пример: реалистичный космический город на закате."
        )
    await call.answer()

async def generate_image(prompt, uid):
    """Generate a detailed image with FLUX.2 Dev through Cloudflare Workers AI."""
    url = (
        "https://api.cloudflare.com/client/v4/accounts/"
        f"{CLOUDFLARE_ACCOUNT_ID}/ai/run/{IMAGE_MODEL}"
    )
    headers = {
        "Authorization": f"Bearer {CLOUDFLARE_API_TOKEN}"
    }

    # Respect an explicitly requested art style. Otherwise default to realistic
    # photography while preserving the user's subject, colors and composition.
    lowered = prompt.lower()
    stylized_words = (
        "аниме", "мультфильм", "мультяш", "рисунок", "иллюстрац",
        "пиксель", "pixel art", "cartoon", "anime", "comic",
        "digital painting", "watercolor", "акварел", "скетч", "3d render"
    )
    if any(word in lowered for word in stylized_words):
        final_prompt = (
            "Create an image matching the user's description. Preserve the exact "
            "subject, requested colors, objects, pose, setting and artistic style. "
            "Do not replace or invent the main subject. User description: " + prompt
        )
    else:
        final_prompt = (
            "Create a highly photorealistic image matching the user's description. "
            "Preserve the exact subject, requested colors, objects, pose and setting. "
            "Natural realistic colors, lifelike anatomy and proportions, detailed "
            "textures, physically accurate lighting, professional photography, "
            "sharp subject, realistic depth of field. Do not change the requested "
            "subject or its color. User description: " + prompt
        )

    # FLUX.2 Dev requires multipart form data, not JSON.
    form = aiohttp.FormData()
    form.add_field("prompt", final_prompt)
    form.add_field("steps", "12")
    form.add_field("width", "1024")
    form.add_field("height", "1024")

    timeout = aiohttp.ClientTimeout(total=360)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(url, headers=headers, data=form) as response:
            content_type = response.headers.get("Content-Type", "")
            if response.status != 200:
                try:
                    data = await response.json()
                    detail = data.get("errors") or data.get("messages") or data
                except Exception:
                    detail = (await response.text())[:1000]
                raise RuntimeError(f"Cloudflare Image API {response.status}: {detail}")

            if content_type.startswith("image/"):
                return await response.read()

            data = await response.json()
            result = data.get("result", data)
            encoded = result.get("image") if isinstance(result, dict) else result
            if not encoded and isinstance(data.get("image"), str):
                encoded = data["image"]
            if not encoded:
                raise RuntimeError(f"Cloudflare returned no image data: {str(data)[:1000]}")
            try:
                return base64.b64decode(encoded)
            except Exception as exc:
                raise RuntimeError("Cloudflare returned invalid base64 image data") from exc

async def enhance_image_prompt(prompt):
    """Turn a short user request into a clear, detailed image prompt using Groq."""
    if not GROQ_KEY:
        return prompt

    system_prompt = (
        "You are an expert visual prompt writer for an image-generation model. "
        "Rewrite the user's image idea as one concise, detailed prompt in English. "
        "Preserve the exact subject, requested objects, colors, actions, setting, "
        "composition, and any explicitly requested art style. Add useful visual "
        "details such as lighting, camera perspective, materials, textures, and "
        "background only when they fit the request. If the user asks for a drawing, "
        "anime, cartoon, illustration, 3D render, or another stylized result, keep "
        "that style and do not turn it into a photograph. Otherwise aim for natural, "
        "believable photorealism. Do not add unrelated objects, text, logos, or "
        "watermarks. Do not explain your work, use headings, or include quotation marks. "
        "Return only the final image prompt, under 900 characters."
    )

    try:
        timeout = aiohttp.ClientTimeout(total=45)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={
                    "Authorization": f"Bearer {GROQ_KEY}",
                    "Content-Type": "application/json"
                },
                json={
                    "model": GROQ_MODEL,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": prompt[:2000]}
                    ],
                    "temperature": 0.4,
                    "max_tokens": 350
                }
            ) as response:
                data = await response.json()
                if response.status != 200:
                    raise RuntimeError(str(data)[:500])
                result = data["choices"][0]["message"]["content"].strip()
                return result[:1200] if result else prompt
    except Exception as e:
        print("PROMPT ENHANCEMENT ERROR:", repr(e), flush=True)
        # Keep image generation available even if the prompt helper is unavailable.
        return prompt

@dp.message(F.text, lambda m: m.from_user.id in pending_actions)
async def admin_input(message: Message):
    uid = message.from_user.id
    action = pending_actions.get(uid)
    if not is_admin(uid):
        pending_actions.pop(uid, None)
        await message.answer("⛔ Нет доступа.")
        return

    raw = message.text.strip()
    try:
        if action == "grant":
            parts = raw.split()
            if len(parts) != 3:
                raise ValueError("Формат: ID PRO 30")
            target_id = int(parts[0])
            plan = parts[1].upper()
            duration = parts[2].lower()
            if target_id <= 0 or plan not in ("PRO", "ULTRA"):
                raise ValueError("Неверный ID или тариф")
            if duration == "forever":
                expires, duration_text = 0, "навсегда"
            else:
                days = int(duration)
                if days not in (7, 30, 90):
                    raise ValueError("Дни: 7, 30 или 90")
                expires, duration_text = int(time.time()) + days * 86400, f"{days} дней"
            get_user(target_id)
            db.execute("UPDATE users SET plan=?, expires=?, used=0 WHERE user_id=?",
                       (plan, expires, target_id))
            db.commit()
            log_admin_action(uid, "Выдача подписки", target_id, f"{plan}, {duration_text}")
            await message.answer(f"✅ Выдана подписка {plan} пользователю {target_id} на {duration_text}.")
            try:
                await bot.send_message(target_id, f"🎉 Тебе выдана подписка {plan} на {duration_text}.")
            except Exception:
                pass

        elif action == "revoke":
            target_id = int(raw)
            if target_id <= 0 or target_id == ROOT_ADMIN_ID:
                raise ValueError("Нельзя снять подписку у главного администратора.")
            get_user(target_id)
            db.execute("UPDATE users SET plan='FREE', expires=0, used=0 WHERE user_id=?", (target_id,))
            db.commit()
            log_admin_action(uid, "Снятие подписки", target_id, "Тариф FREE")
            await message.answer(f"✅ Подписка пользователя {target_id} снята.")

        elif action == "add_admin":
            if not is_root(uid):
                raise PermissionError()
            target_id = int(raw)
            if target_id <= 0 or target_id == ROOT_ADMIN_ID:
                raise ValueError("Неверный ID")
            db.execute("INSERT OR IGNORE INTO admins(user_id, added_by, added_at) VALUES(?,?,?)",
                       (target_id, uid, int(time.time())))
            db.commit()
            log_admin_action(uid, "Выдача админ-прав", target_id)
            await message.answer(f"✅ Пользователь {target_id} теперь администратор.")

        elif action == "remove_admin":
            if not is_root(uid):
                raise PermissionError()
            target_id = int(raw)
            if target_id <= 0 or target_id == ROOT_ADMIN_ID:
                raise ValueError("Нельзя снять права главного администратора.")
            db.execute("DELETE FROM admins WHERE user_id=?", (target_id,))
            db.commit()
            log_admin_action(uid, "Снятие админ-прав", target_id)
            await message.answer(f"✅ Админ-права пользователя {target_id} сняты.")

        elif action == "create_promo":
            parts = raw.split()
            if len(parts) != 3:
                raise ValueError("Формат: PRO 30 100")
            plan = parts[0].upper()
            duration_text = parts[1].lower()
            max_uses = int(parts[2])
            if plan not in ("PRO", "ULTRA") or max_uses < 1:
                raise ValueError("Проверь тариф и число активаций")
            if duration_text == "forever":
                days = 0
            else:
                days = int(duration_text)
                if days not in (7, 30, 90):
                    raise ValueError("Срок: 7, 30, 90 или forever")
            alphabet = string.ascii_uppercase + string.digits
            code = "XAOS-" + "".join(secrets.choice(alphabet) for _ in range(8))
            db.execute(
                """INSERT INTO promo_codes(code, plan, duration_days, max_uses,
                   used_count, active, created_by, created_at)
                   VALUES(?,?,?,?,0,1,?,?)""",
                (code, plan, days, max_uses, uid, int(time.time()))
            )
            db.commit()
            log_admin_action(uid, "Создание промокода", 0,
                             f"{code}; {plan}; {duration_text}; max={max_uses}")
            await message.answer(
                f"🎟 Промокод создан!\n\nКод: <code>{code}</code>\n"
                f"Тариф: {plan}\nСрок: {'навсегда' if days == 0 else str(days) + ' дней'}\n"
                f"Активаций: {max_uses}",
                parse_mode="HTML"
            )
        else:
            await message.answer("Неизвестное действие.")
    except PermissionError:
        await message.answer("⛔ Недостаточно прав.")
    except (ValueError, TypeError, sqlite3.IntegrityError) as e:
        await message.answer(f"⚠️ Неверные данные: {e}")
    except Exception as e:
        print("ADMIN INPUT ERROR:", repr(e), flush=True)
        await message.answer("⚠️ Ошибка. Проверь логи Render.")
    finally:
        pending_actions.pop(uid, None)

@dp.message(F.text, ~F.text.startswith("/"))
async def ai_or_image_prompt(message: Message):
    uid = message.from_user.id
    text = message.text.strip()
    if text.startswith("/"):
        return

    # Image generation is selected by the image menu and next prompt.
    if uid in image_prompt_mode:
        image_prompt_mode.discard(uid)
        if not CLOUDFLARE_ACCOUNT_ID or not CLOUDFLARE_API_TOKEN:
            await message.answer("⚠️ Не заданы CLOUDFLARE_ACCOUNT_ID или CLOUDFLARE_API_TOKEN в Render.")
            return
        plan, used, limit = image_usage(uid)
        if not is_admin(uid) and used >= limit:
            await message.answer(f"⛔ Лимит изображений исчерпан: {used}/{limit} за сегодня.")
            return
        status = await message.answer("✨ Улучшаю описание и готовлю изображение…")
        try:
            enhanced_prompt = await enhance_image_prompt(text)
            await status.edit_text("🎨 Создаю изображение. Это может занять несколько минут…")
            image_bytes = await generate_image(enhanced_prompt, uid)
            await message.answer_photo(
                BufferedInputFile(image_bytes, filename="xaos_image.png"),
                caption=f"✨ Готово!\nТариф: {plan}"
            )
            if not is_admin(uid):
                db.execute("UPDATE users SET image_day=?, image_used=image_used+1 WHERE user_id=?",
                           (today_utc(), uid))
                db.commit()
            await status.delete()
        except Exception as e:
            print("IMAGE GENERATION ERROR:", repr(e), flush=True)
            await status.edit_text(
                "⚠️ Не удалось создать изображение. Попробуй ещё раз позже.\n"
                "Если ошибка повторяется, проверь Cloudflare Workers AI в Render Logs."
            )
        return

    plan, used, limit = check_user(uid)
    if limit != "∞" and used >= limit:
        await message.answer("⛔ Дневной лимит сообщений исчерпан. Открой 💎 Подписки.")
        return
    if not GROQ_KEY:
        await message.answer("⚠️ ИИ-чат пока не настроен.")
        return

    await bot.send_chat_action(message.chat.id, "typing")
    messages = history.get(uid, []).copy()
    messages.append({"role": "user", "content": text})
    messages = messages[-12:]
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={"Authorization": f"Bearer {GROQ_KEY}", "Content-Type": "application/json"},
                json={
                    "model": GROQ_MODEL,
                    "messages": [
                        {"role": "system", "content": "Ты XAOS AI, дружелюбный и умный ИИ-ассистент. Отвечай на языке пользователя."},
                        *messages
                    ]
                },
                timeout=aiohttp.ClientTimeout(total=90)
            ) as response:
                data = await response.json()
                if response.status != 200:
                    raise RuntimeError(str(data))
                answer = data["choices"][0]["message"]["content"]
        messages.append({"role": "assistant", "content": answer})
        history[uid] = messages
        db.execute("UPDATE users SET used=used+1 WHERE user_id=?", (uid,))
        db.commit()
        await message.answer(answer[:4000])
    except Exception as e:
        print("GROQ ERROR:", repr(e), flush=True)
        await message.answer("⚠️ Сейчас ИИ недоступен. Попробуй ещё раз.")

# Track users who have selected image generation.
image_prompt_mode = set()

# ============================================================
# PROMOCODES
# ============================================================

@dp.message(Command("promo"))
async def activate_promo(message: Message):
    parts = message.text.split(maxsplit=1)
    if len(parts) != 2:
        await message.answer("Использование: /promo КОД")
        return
    code = parts[1].strip().upper()
    uid = message.from_user.id
    now = int(time.time())

    try:
        db.execute("BEGIN IMMEDIATE")
        promo = db.execute("SELECT * FROM promo_codes WHERE code=?", (code,)).fetchone()
        if not promo or not promo["active"]:
            db.rollback()
            await message.answer("❌ Промокод не найден или отключён.")
            return
        if promo["used_count"] >= promo["max_uses"]:
            db.rollback()
            await message.answer("❌ Лимит активаций этого промокода исчерпан.")
            return
        if db.execute("SELECT 1 FROM promo_uses WHERE code=? AND user_id=?", (code, uid)).fetchone():
            db.rollback()
            await message.answer("❌ Ты уже активировал этот промокод.")
            return

        db.execute("INSERT OR IGNORE INTO users(user_id) VALUES(?)", (uid,))
        current = db.execute("SELECT * FROM users WHERE user_id=?", (uid,)).fetchone()
        if current["plan"] != "FREE" and current["expires"] == 0:
            db.rollback()
            await message.answer("У тебя уже бессрочная подписка. Этот промокод не требуется.")
            return

        days = promo["duration_days"]
        if days == 0:
            new_expiry = 0
        else:
            start_at = max(now, current["expires"] if current["plan"] != "FREE" else now)
            new_expiry = start_at + days * 86400

        db.execute("UPDATE users SET plan=?, expires=?, used=0 WHERE user_id=?",
                   (promo["plan"], new_expiry, uid))
        db.execute("INSERT INTO promo_uses(code, user_id, used_at) VALUES(?,?,?)",
                   (code, uid, now))
        db.execute("UPDATE promo_codes SET used_count=used_count+1 WHERE code=?", (code,))
        db.commit()
        await message.answer(
            f"🎉 Промокод активирован!\nТариф: {promo['plan']}\n"
            f"Срок: {'навсегда' if days == 0 else str(days) + ' дней'}."
        )
    except Exception as e:
        db.rollback()
        print("PROMO ERROR:", repr(e), flush=True)
        await message.answer("⚠️ Не удалось активировать промокод. Попробуй позже.")

@dp.callback_query(F.data == "promo_howto")
async def promo_howto(call: CallbackQuery):
    await call.message.answer("🎟 Чтобы активировать промокод, отправь команду:\n/promo КОД")
    await call.answer()

@dp.callback_query(F.data == "promo_create")
async def promo_create(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer("Нет доступа.", show_alert=True)
        return
    pending_actions[call.from_user.id] = "create_promo"
    await call.message.answer(
        "🎟 Отправь параметры промокода:\n\n"
        "<code>PRO 30 100</code>\n"
        "<code>ULTRA 7 50</code>\n"
        "<code>ULTRA forever 1</code>\n\n"
        "Формат: ТАРИФ СРОК КОЛИЧЕСТВО_АКТИВАЦИЙ\n"
        "Срок: 7, 30, 90 или forever.\n/cancel — отмена",
        parse_mode="HTML"
    )
    await call.answer()

@dp.callback_query(F.data == "promo_list")
async def promo_list(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer("Нет доступа.", show_alert=True)
        return
    rows = db.execute(
        "SELECT code, plan, duration_days, max_uses, used_count, active FROM promo_codes ORDER BY created_at DESC LIMIT 30"
    ).fetchall()
    if not rows:
        await call.message.answer("Промокодов пока нет.")
    else:
        for row in rows:
            state = "активен" if row["active"] else "отключён"
            duration = "навсегда" if row["duration_days"] == 0 else f"{row['duration_days']} дн."
            text = (
                f"🎟 <code>{row['code']}</code>\n{row['plan']} · {duration}\n"
                f"Активации: {row['used_count']}/{row['max_uses']}\nСтатус: {state}"
            )
            buttons = []
            if row["active"]:
                buttons = [[
                    InlineKeyboardButton(
                        text="⛔ Отключить",
                        callback_data=f"promo_off:{row['code']}"
                    ),
                    InlineKeyboardButton(
                        text="🗑 Удалить",
                        callback_data=f"promo_del:{row['code']}"
                    )
                ]]
            else:
                buttons = [[InlineKeyboardButton(
                    text="🗑 Удалить",
                    callback_data=f"promo_del:{row['code']}"
                )]]
            await call.message.answer(text, parse_mode="HTML",
                                      reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons) if buttons else None)
    await call.answer()

@dp.callback_query(F.data.startswith("promo_del:"))
async def promo_delete(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer("Нет доступа.", show_alert=True)
        return
    code = call.data.split(":", 1)[1]
    db.execute("DELETE FROM promo_uses WHERE code=?", (code,))
    cur = db.execute("DELETE FROM promo_codes WHERE code=?", (code,))
    db.commit()
    if cur.rowcount:
        log_admin_action(call.from_user.id, "Удаление промокода", 0, code)
        await call.answer("Промокод удалён.")
        await call.message.edit_reply_markup(reply_markup=None)
    else:
        await call.answer("Промокод не найден.", show_alert=True)

@dp.callback_query(F.data.startswith("promo_off:"))
async def promo_deactivate(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer("Нет доступа.", show_alert=True)
        return
    code = call.data.split(":", 1)[1]
    cur = db.execute("UPDATE promo_codes SET active=0 WHERE code=?", (code,))
    db.commit()
    if cur.rowcount:
        log_admin_action(call.from_user.id, "Отключение промокода", 0, code)
        await call.answer("Промокод отключён.")
        await call.message.edit_reply_markup(reply_markup=None)
    else:
        await call.answer("Промокод не найден.", show_alert=True)

# ============================================================
# PROFILE + PLANS + TELEGRAM STARS
# ============================================================

@dp.callback_query(F.data == "profile")
async def profile(call: CallbackQuery):
    uid = call.from_user.id
    plan, used, chat_limit = check_user(uid)
    _, img_used, img_limit = image_usage(uid)
    row = get_user(uid)
    expires = row["expires"]
    if plan != "FREE" and expires == 0:
        expiry = "♾ Навсегда"
    elif plan == "FREE":
        expiry = "Нет подписки"
    else:
        expiry = time.strftime("%d.%m.%Y %H:%M", time.localtime(expires))
    await call.message.answer(
        f"👤 Профиль XAOS AI\n\n💎 Тариф: {plan}\n"
        f"💬 Сообщений сегодня: {used}/{chat_limit}\n"
        f"🎨 Изображений сегодня: {img_used}/{img_limit}\n"
        f"📅 Подписка до: {expiry}\n🆔 ID: {uid}"
    )
    await call.answer()

@dp.callback_query(F.data == "plans")
async def plans(call: CallbackQuery):
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"💎 PRO — {PRO_STARS} ⭐", callback_data="buy_PRO")],
        [InlineKeyboardButton(text=f"👑 ULTRA — {ULTRA_STARS} ⭐", callback_data="buy_ULTRA")],
        [InlineKeyboardButton(text="💳 Купить за гривны", url="https://t.me/xaosAI")]
    ])
    await call.message.answer("💎 Выбери подписку на 30 дней:", reply_markup=kb)
    await call.answer()

def parse_invoice_payload(payload):
    parts = payload.split(":")
    if len(parts) != 4 or parts[0] != "xaos":
        return None
    _, plan, uid_text, nonce = parts
    try:
        return plan, int(uid_text), nonce
    except ValueError:
        return None

@dp.callback_query(F.data.startswith("buy_"))
async def buy(call: CallbackQuery):
    plan = call.data.split("_", 1)[1]
    if plan not in ("PRO", "ULTRA"):
        await call.answer("Неизвестный тариф.", show_alert=True)
        return
    amount = PRO_STARS if plan == "PRO" else ULTRA_STARS
    payload = f"xaos:{plan}:{call.from_user.id}:{secrets.token_hex(5)}"
    try:
        await bot.send_invoice(
            chat_id=call.from_user.id,
            title=f"XAOS AI {plan}",
            description=f"Подписка {plan} на 30 дней",
            payload=payload,
            provider_token="",
            currency="XTR",
            prices=[LabeledPrice(label=f"{plan} на 30 дней", amount=amount)]
        )
        await call.answer()
    except Exception as e:
        print("INVOICE ERROR:", repr(e), flush=True)
        await call.answer("Не удалось создать счёт. Попробуй позже.", show_alert=True)

@dp.pre_checkout_query()
async def checkout(query: PreCheckoutQuery):
    parsed = parse_invoice_payload(query.invoice_payload)
    if not parsed:
        await query.answer(ok=False, error_message="Неизвестная подписка.")
        return
    plan, uid, _ = parsed
    expected = PRO_STARS if plan == "PRO" else ULTRA_STARS if plan == "ULTRA" else None
    if uid != query.from_user.id or expected is None or query.currency != "XTR" or query.total_amount != expected:
        await query.answer(ok=False, error_message="Не удалось проверить оплату.")
        return
    await query.answer(ok=True)

@dp.message(F.successful_payment)
async def successful_payment(message: Message):
    info = message.successful_payment
    parsed = parse_invoice_payload(info.invoice_payload)
    if not parsed:
        await message.answer("Ошибка: неизвестный платёж.")
        return
    plan, uid, _ = parsed
    expected = PRO_STARS if plan == "PRO" else ULTRA_STARS if plan == "ULTRA" else None
    if uid != message.from_user.id or expected is None or info.currency != "XTR" or info.total_amount != expected:
        await message.answer("Ошибка проверки платежа. Обратись к администратору.")
        return
    charge_id = info.telegram_payment_charge_id
    if db.execute("SELECT 1 FROM payments WHERE charge_id=?", (charge_id,)).fetchone():
        await message.answer("Этот платёж уже был обработан.")
        return

    now = int(time.time())
    row = get_user(uid)
    start_at = max(now, row["expires"] if row["plan"] != "FREE" else now)
    expires = start_at + 30 * 86400
    db.execute(
        "INSERT INTO payments(charge_id,user_id,plan,amount,created_at) VALUES(?,?,?,?,?)",
        (charge_id, uid, plan, info.total_amount, now)
    )
    db.execute("UPDATE users SET plan=?, expires=?, used=0 WHERE user_id=?", (plan, expires, uid))
    db.commit()
    await message.answer(f"🎉 Оплата прошла успешно!\nТариф: {plan}\nСрок: 30 дней.")

# ============================================================
# ADMIN PANEL
# ============================================================

@dp.message(Command("admin"))
async def admin_command(message: Message):
    if not is_admin(message.from_user.id):
        await message.answer("⛔ У тебя нет доступа.")
        return
    await message.answer("🛠 Админ-панель XAOS AI", reply_markup=admin_keyboard(message.from_user.id))

@dp.callback_query(F.data == "admin_panel")
async def admin_panel(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer("Нет доступа.", show_alert=True)
        return
    await call.message.answer("🛠 Админ-панель XAOS AI", reply_markup=admin_keyboard(call.from_user.id))
    await call.answer()

@dp.callback_query(F.data == "admin_stats")
async def admin_stats(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer("Нет доступа.", show_alert=True)
        return
    total = db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    free = db.execute("SELECT COUNT(*) FROM users WHERE plan='FREE'").fetchone()[0]
    pro = db.execute("SELECT COUNT(*) FROM users WHERE plan='PRO'").fetchone()[0]
    ultra = db.execute("SELECT COUNT(*) FROM users WHERE plan='ULTRA'").fetchone()[0]
    admins_count = db.execute("SELECT COUNT(*) FROM admins").fetchone()[0] + 1
    payments_count = db.execute("SELECT COUNT(*) FROM payments").fetchone()[0]
    promos_count = db.execute("SELECT COUNT(*) FROM promo_codes").fetchone()[0]
    await call.message.answer(
        f"📊 Статистика XAOS AI\n\n👥 Пользователей: {total}\n"
        f"🆓 FREE: {free}\n💎 PRO: {pro}\n👑 ULTRA: {ultra}\n"
        f"🛡 Администраторов: {admins_count}\n💳 Платежей: {payments_count}\n"
        f"🎟 Промокодов: {promos_count}"
    )
    await call.answer()

@dp.callback_query(F.data == "admin_users")
async def admin_users(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer("Нет доступа.", show_alert=True)
        return
    rows = db.execute("SELECT user_id, plan, expires FROM users ORDER BY user_id DESC LIMIT 20").fetchall()
    if not rows:
        await call.message.answer("Пользователей пока нет.")
    else:
        lines = ["👥 Последние 20 пользователей:"]
        for row in rows:
            expiry = "Навсегда" if row["plan"] != "FREE" and row["expires"] == 0 else (
                time.strftime("%d.%m.%Y", time.localtime(row["expires"])) if row["expires"] else "—"
            )
            lines.append(f"\n🆔 {row['user_id']}\nТариф: {row['plan']}\nДо: {expiry}")
        await call.message.answer("\n".join(lines)[:4000])
    await call.answer()

@dp.callback_query(F.data == "admin_grant")
async def admin_grant(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer("Нет доступа.", show_alert=True)
        return
    pending_actions[call.from_user.id] = "grant"
    await call.message.answer(
        "Отправь данные:\n<code>ID PRO 30</code>\n<code>ID ULTRA 90</code>\n"
        "<code>ID ULTRA forever</code>\nСрок: 7, 30, 90 или forever.\n/cancel — отмена",
        parse_mode="HTML"
    )
    await call.answer()

@dp.callback_query(F.data == "admin_revoke")
async def admin_revoke(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer("Нет доступа.", show_alert=True)
        return
    pending_actions[call.from_user.id] = "revoke"
    await call.message.answer("Отправь Telegram ID пользователя, у которого снять подписку.\n/cancel — отмена")
    await call.answer()

@dp.callback_query(F.data == "admin_add")
async def admin_add(call: CallbackQuery):
    if not is_root(call.from_user.id):
        await call.answer("Только главный администратор.", show_alert=True)
        return
    pending_actions[call.from_user.id] = "add_admin"
    await call.message.answer("Отправь Telegram ID нового администратора.\n/cancel — отмена")
    await call.answer()

@dp.callback_query(F.data == "admin_remove")
async def admin_remove(call: CallbackQuery):
    if not is_root(call.from_user.id):
        await call.answer("Только главный администратор.", show_alert=True)
        return
    pending_actions[call.from_user.id] = "remove_admin"
    await call.message.answer("Отправь Telegram ID администратора для удаления.\n/cancel — отмена")
    await call.answer()

@dp.callback_query(F.data == "admin_list")
async def admin_list(call: CallbackQuery):
    if not is_root(call.from_user.id):
        await call.answer("Нет доступа.", show_alert=True)
        return
    rows = db.execute("SELECT user_id FROM admins ORDER BY added_at DESC").fetchall()
    text = f"🛡 Главный администратор: {ROOT_ADMIN_ID}\n\n"
    text += "\n".join(str(r["user_id"]) for r in rows) if rows else "Других администраторов нет."
    await call.message.answer(text[:4000])
    await call.answer()

@dp.callback_query(F.data == "admin_logs")
async def admin_logs(call: CallbackQuery):
    if not is_root(call.from_user.id):
        await call.answer("Только главный администратор.", show_alert=True)
        return
    rows = db.execute(
        "SELECT admin_id, action, target_id, details, created_at FROM admin_logs ORDER BY id DESC LIMIT 30"
    ).fetchall()
    if not rows:
        await call.message.answer("📜 Журнал действий пока пуст.")
    else:
        lines = ["📜 Журнал действий:"]
        for r in rows:
            date = time.strftime("%d.%m.%Y %H:%M", time.localtime(r["created_at"]))
            lines.append(f"\n👮 {r['admin_id']} · {r['action']}\n👤 {r['target_id']}\n{r['details']}\n🕒 {date}")
        joined = "\n".join(lines)
        for i in range(0, len(joined), 3900):
            await call.message.answer(joined[i:i+3900])
    await call.answer()

# ============================================================
# WEBHOOK / RENDER
# ============================================================

async def on_startup(app):
    base_url = os.getenv("RENDER_EXTERNAL_URL")
    if not base_url:
        raise RuntimeError("RENDER_EXTERNAL_URL is missing")
    await bot.set_webhook(f"{base_url}/webhook")
    print("XAOS AI webhook started", flush=True)

async def on_shutdown(app):
    await bot.delete_webhook()
    await bot.session.close()
    db.close()

def main():
    app = web.Application()
    app.router.add_get("/", lambda request: web.Response(text="XAOS AI is running"))
    webhook_handler = SimpleRequestHandler(dispatcher=dp, bot=bot)
    webhook_handler.register(app, path="/webhook")
    setup_application(app, dp, bot=bot)
    app.on_startup.append(on_startup)
    app.on_shutdown.append(on_shutdown)
    web.run_app(app, host="0.0.0.0", port=int(os.getenv("PORT", "10000")))

if __name__ == "__main__":
    main()
