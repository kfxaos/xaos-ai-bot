
import os
import time
import sqlite3
import aiohttp

from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart, Command
from aiogram.types import (
    Message,
    CallbackQuery,
    LabeledPrice,
    PreCheckoutQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton
)
from aiogram.webhook.aiohttp_server import (
    SimpleRequestHandler,
    setup_application
)

# ==========================================
# НАСТРОЙКИ
# ==========================================

TOKEN = os.getenv("BOT_TOKEN")
GROQ_KEY = os.getenv("GROQ_API_KEY")
GROQ_MODEL = os.getenv(
    "GROQ_MODEL",
    "llama-3.3-70b-versatile"
)

ROOT_ADMIN_ID = int(
    os.getenv("ADMIN_ID", "8742558037")
)

PRO_STARS = int(os.getenv("PRO_STARS", "100"))
ULTRA_STARS = int(os.getenv("ULTRA_STARS", "250"))

if not TOKEN:
    raise RuntimeError("BOT_TOKEN is missing")

bot = Bot(TOKEN)
dp = Dispatcher()

# ==========================================
# БАЗА ДАННЫХ
# ==========================================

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

db.commit()

history = {}
pending_actions = {}


# ==========================================
# ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ
# ==========================================

def get_user(uid):
    db.execute(
        "INSERT OR IGNORE INTO users(user_id) VALUES(?)",
        (uid,)
    )
    db.commit()

    return db.execute(
        """
        SELECT plan, expires, day, used
        FROM users
        WHERE user_id=?
        """,
        (uid,)
    ).fetchone()


def is_root(uid):
    return uid == ROOT_ADMIN_ID


def is_admin(uid):
    if is_root(uid):
        return True

    result = db.execute(
        "SELECT 1 FROM admins WHERE user_id=?",
        (uid,)
    ).fetchone()

    return result is not None


def log_admin_action(admin_id, action, target_id, details=""):
    db.execute(
        """
        INSERT INTO admin_logs
        (admin_id, action, target_id, details, created_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (
            admin_id,
            action,
            target_id,
            details,
            int(time.time())
        )
    )
    db.commit()


def check_user(uid):
    plan, expires, day, used = get_user(uid)
    now = int(time.time())

    # Главный администратор: ULTRA без ограничений
    if is_root(uid):
        db.execute(
            """
            UPDATE users
            SET plan='ULTRA', expires=0
            WHERE user_id=?
            """,
            (uid,)
        )
        db.commit()

        return "ULTRA", used, "∞"

    # Проверка срока подписки
    if plan != "FREE" and expires != 0 and expires <= now:
        plan = "FREE"

        db.execute(
            """
            UPDATE users
            SET plan='FREE', expires=0
            WHERE user_id=?
            """,
            (uid,)
        )
        db.commit()

    today = time.strftime("%Y-%m-%d", time.gmtime())

    if day != today:
        used = 0

        db.execute(
            """
            UPDATE users
            SET day=?, used=0
            WHERE user_id=?
            """,
            (today, uid)
        )
        db.commit()

    limits = {
        "FREE": 10,
        "PRO": 100,
        "ULTRA": 300
    }

    return plan, used, limits.get(plan, 10)


def menu(uid):
    buttons = [
        [
            InlineKeyboardButton(
                text="💬 Общаться с ИИ",
                callback_data="chat"
            )
        ],
        [
            InlineKeyboardButton(
                text="🎨 Генерация изображений",
                callback_data="image"
            )
        ],
        [
            InlineKeyboardButton(
                text="💎 Подписки",
                callback_data="plans"
            )
        ],
        [
            InlineKeyboardButton(
                text="💳 Покупка за гривны",
                url="https://t.me/xaosAI"
            )
        ],
        [
            InlineKeyboardButton(
                text="👤 Мой профиль",
                callback_data="profile"
            )
        ]
    ]

    if is_admin(uid):
        buttons.append([
            InlineKeyboardButton(
                text="🛠 Админ-панель",
                callback_data="admin_panel"
            )
        ])

    return InlineKeyboardMarkup(inline_keyboard=buttons)


def admin_keyboard(uid):
    buttons = [
        [
            InlineKeyboardButton(
                text="📊 Статистика",
                callback_data="admin_stats"
            )
        ],
        [
            InlineKeyboardButton(
                text="👥 Пользователи",
                callback_data="admin_users"
            )
        ],
        [
            InlineKeyboardButton(
                text="🎁 Выдать подписку",
                callback_data="admin_grant"
            )
        ],
        [
            InlineKeyboardButton(
                text="❌ Снять подписку",
                callback_data="admin_revoke"
            )
        ]
    ]

    if is_root(uid):
        buttons.extend([
            [
                InlineKeyboardButton(
                    text="➕ Выдать админ-права",
                    callback_data="admin_add"
                )
            ],
            [
                InlineKeyboardButton(
                    text="➖ Снять админ-права",
                    callback_data="admin_remove"
                )
            ],
            [
                InlineKeyboardButton(
                    text="🛡 Список администраторов",
                    callback_data="admin_list"
                )
            ],
            [
                InlineKeyboardButton(
                    text="📜 Журнал действий",
                    callback_data="admin_logs"
                )
            ]
        ])

    return InlineKeyboardMarkup(inline_keyboard=buttons)


# ==========================================
# СТАРТ И ПОЛЬЗОВАТЕЛЬСКОЕ МЕНЮ
# ==========================================

@dp.message(CommandStart())
async def start(message: Message):
    get_user(message.from_user.id)

    await message.answer(
        "🤖 Добро пожаловать в XAOS AI!\n\n"
        "Твой персональный искусственный интеллект.\n"
        "Общайся, задавай вопросы и изучай возможности ИИ!",
        reply_markup=menu(message.from_user.id)
    )


@dp.message(Command("clear"))
async def clear(message: Message):
    history.pop(message.from_user.id, None)

    await message.answer(
        "🧹 История диалога очищена!"
    )


@dp.message(Command("cancel"))
async def cancel(message: Message):
    pending_actions.pop(message.from_user.id, None)

    await message.answer(
        "❌ Действие отменено."
    )


@dp.callback_query(F.data == "chat")
async def chat(call: CallbackQuery):
    await call.message.answer(
        "💬 Напиши свой вопрос. Я готов ответить!"
    )

    await call.answer()


@dp.callback_query(F.data == "image")
async def image(call: CallbackQuery):
    await call.message.answer(
        "🎨 Генерация изображений пока не подключена."
    )

    await call.answer()


@dp.callback_query(F.data == "profile")
async def profile(call: CallbackQuery):
    uid = call.from_user.id

    plan, used, limit = check_user(uid)
    row = get_user(uid)
    expires = row[1]

    if expires == 0 and plan != "FREE":
        expiry_text = "♾ Навсегда"
    elif plan == "FREE":
        expiry_text = "Нет подписки"
    else:
        expiry_text = time.strftime(
            "%d.%m.%Y %H:%M",
            time.localtime(expires)
        )

    await call.message.answer(
        "👤 Твой профиль XAOS AI\n\n"
        f"💎 Тариф: {plan}\n"
        f"📊 Использовано сегодня: {used}/{limit}\n"
        f"📅 Действует до: {expiry_text}\n"
        f"🆔 ID: {uid}"
    )

    await call.answer()


# ==========================================
# ПОДПИСКИ И TELEGRAM STARS
# ==========================================

@dp.callback_query(F.data == "plans")
async def plans(call: CallbackQuery):
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text=f"💎 PRO — {PRO_STARS} ⭐",
                callback_data="buy_PRO"
            )
        ],
        [
            InlineKeyboardButton(
                text=f"👑 ULTRA — {ULTRA_STARS} ⭐",
                callback_data="buy_ULTRA"
            )
        ],
        [
            InlineKeyboardButton(
                text="💳 Купить за гривны",
                url="https://t.me/xaosAI"
            )
        ]
    ])

    await call.message.answer(
        "💎 Выбери подписку на 30 дней:",
        reply_markup=kb
    )

    await call.answer()


@dp.callback_query(F.data.startswith("buy_"))
async def buy(call: CallbackQuery):
    plan = call.data.split("_", 1)[1]

    if plan not in ("PRO", "ULTRA"):
        await call.answer(
            "Неизвестный тариф.",
            show_alert=True
        )
        return

    amount = PRO_STARS if plan == "PRO" else ULTRA_STARS

    await bot.send_invoice(
        chat_id=call.from_user.id,
        title=f"XAOS AI {plan}",
        description=f"Подписка {plan} на 30 дней",
        payload=f"subscription_{plan}",
        provider_token="",
        currency="XTR",
        prices=[
            LabeledPrice(
                label=f"{plan} на 30 дней",
                amount=amount
            )
        ],
        subscription_period=2592000
    )

    await call.answer()


@dp.pre_checkout_query()
async def checkout(query: PreCheckoutQuery):
    payload = query.invoice_payload

    if payload == "subscription_PRO":
        expected = PRO_STARS
    elif payload == "subscription_ULTRA":
        expected = ULTRA_STARS
    else:
        await query.answer(
            ok=False,
            error_message="Неизвестная подписка."
        )
        return

    if (
        query.currency != "XTR"
        or query.total_amount != expected
    ):
        await query.answer(
            ok=False,
            error_message="Не удалось проверить оплату."
        )
        return

    await query.answer(ok=True)


@dp.message(F.successful_payment)
async def payment(message: Message):
    payment_info = message.successful_payment
    payload = payment_info.invoice_payload

    if payload == "subscription_PRO":
        plan = "PRO"
        expected = PRO_STARS
    elif payload == "subscription_ULTRA":
        plan = "ULTRA"
        expected = ULTRA_STARS
    else:
        await message.answer(
            "Ошибка: неизвестный тариф."
        )
        return

    if (
        payment_info.currency != "XTR"
        or payment_info.total_amount != expected
    ):
        await message.answer(
            "Ошибка проверки платежа. Обратись к администратору."
        )
        return

    charge_id = payment_info.telegram_payment_charge_id

    existing = db.execute(
        "SELECT 1 FROM payments WHERE charge_id=?",
        (charge_id,)
    ).fetchone()

    if existing:
        await message.answer(
            "Этот платёж уже был обработан."
        )
        return

    expires = int(time.time()) + 30 * 86400

    db.execute(
        """
        INSERT INTO payments
        (charge_id, user_id, plan, amount, created_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (
            charge_id,
            message.from_user.id,
            plan,
            payment_info.total_amount,
            int(time.time())
        )
    )

    db.execute(
        """
        UPDATE users
        SET plan=?, expires=?, used=0
        WHERE user_id=?
        """,
        (plan, expires, message.from_user.id)
    )

    db.commit()

    await message.answer(
        "🎉 Оплата прошла успешно!\n\n"
        f"💎 Твой тариф: {plan}\n"
        "📅 Срок действия: 30 дней."
    )


# ==========================================
# АДМИН-ПАНЕЛЬ
# ==========================================

@dp.message(Command("admin"))
async def admin_command(message: Message):
    uid = message.from_user.id

    if not is_admin(uid):
        await message.answer(
            "⛔ У тебя нет доступа."
        )
        return

    await message.answer(
        "🛠 Админ-панель XAOS AI",
        reply_markup=admin_keyboard(uid)
    )


@dp.callback_query(F.data == "admin_panel")
async def admin_panel(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer(
            "Нет доступа.",
            show_alert=True
        )
        return

    await call.message.answer(
        "🛠 Админ-панель XAOS AI",
        reply_markup=admin_keyboard(call.from_user.id)
    )

    await call.answer()


# ==========================================
# СТАТИСТИКА
# ==========================================

@dp.callback_query(F.data == "admin_stats")
async def admin_stats(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer(
            "Нет доступа.",
            show_alert=True
        )
        return

    total = db.execute(
        "SELECT COUNT(*) FROM users"
    ).fetchone()[0]

    free = db.execute(
        "SELECT COUNT(*) FROM users WHERE plan='FREE'"
    ).fetchone()[0]

    pro = db.execute(
        "SELECT COUNT(*) FROM users WHERE plan='PRO'"
    ).fetchone()[0]

    ultra = db.execute(
        "SELECT COUNT(*) FROM users WHERE plan='ULTRA'"
    ).fetchone()[0]

    admins_count = db.execute(
        "SELECT COUNT(*) FROM admins"
    ).fetchone()[0] + 1

    payments_count = db.execute(
        "SELECT COUNT(*) FROM payments"
    ).fetchone()[0]

    await call.message.answer(
        "📊 Статистика XAOS AI\n\n"
        f"👥 Всего пользователей: {total}\n"
        f"🆓 FREE: {free}\n"
        f"💎 PRO: {pro}\n"
        f"👑 ULTRA: {ultra}\n"
        f"🛡 Администраторов: {admins_count}\n"
        f"💳 Успешных платежей: {payments_count}"
    )

    await call.answer()


# ==========================================
# СПИСОК ПОЛЬЗОВАТЕЛЕЙ
# ==========================================

@dp.callback_query(F.data == "admin_users")
async def admin_users(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer(
            "Нет доступа.",
            show_alert=True
        )
        return

    rows = db.execute(
        """
        SELECT user_id, plan, expires
        FROM users
        ORDER BY user_id DESC
        LIMIT 20
        """
    ).fetchall()

    if not rows:
        await call.message.answer(
            "Пользователей пока нет."
        )
        await call.answer()
        return

    text = "👥 Последние 20 пользователей:\n\n"

    for uid, plan, expires in rows:
        if expires == 0 and plan != "FREE":
            expiry = "Навсегда"
        elif expires > 0:
            expiry = time.strftime(
                "%d.%m.%Y",
                time.localtime(expires)
            )
        else:
            expiry = "—"

        text += (
            f"🆔 {uid}\n"
            f"Тариф: {plan}\n"
            f"До: {expiry}\n\n"
        )

    await call.message.answer(text)
    await call.answer()


# ==========================================
# ВЫДАЧА И СНЯТИЕ ПОДПИСОК
# ==========================================

@dp.callback_query(F.data == "admin_grant")
async def admin_grant(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer(
            "Нет доступа.",
            show_alert=True
        )
        return

    pending_actions[call.from_user.id] = "grant"

    await call.message.answer(
        "🎁 Отправь данные в таком формате:\n\n"
        "<code>ID PRO 30</code>\n"
        "<code>ID ULTRA 90</code>\n"
        "<code>ID ULTRA forever</code>\n\n"
        "Сроки: 7, 30, 90 или forever.\n"
        "Для отмены отправь /cancel.",
        parse_mode="HTML"
    )

    await call.answer()


@dp.callback_query(F.data == "admin_revoke")
async def admin_revoke(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer(
            "Нет доступа.",
            show_alert=True
        )
        return

    pending_actions[call.from_user.id] = "revoke"

    await call.message.answer(
        "❌ Отправь Telegram ID пользователя,\n"
        "у которого нужно снять подписку.\n\n"
        "Для отмены отправь /cancel."
    )

    await call.answer()


# ==========================================
# УПРАВЛЕНИЕ АДМИНИСТРАТОРАМИ
# ==========================================

@dp.callback_query(F.data == "admin_add")
async def admin_add(call: CallbackQuery):
    if not is_root(call.from_user.id):
        await call.answer(
            "Только главный администратор может это делать.",
            show_alert=True
        )
        return

    pending_actions[call.from_user.id] = "add_admin"

    await call.message.answer(
        "➕ Отправь Telegram ID пользователя,\n"
        "которому нужно выдать админ-права.\n\n"
        "Для отмены отправь /cancel."
    )

    await call.answer()


@dp.callback_query(F.data == "admin_remove")
async def admin_remove(call: CallbackQuery):
    if not is_root(call.from_user.id):
        await call.answer(
            "Только главный администратор может это делать.",
            show_alert=True
        )
        return

    pending_actions[call.from_user.id] = "remove_admin"

    await call.message.answer(
        "➖ Отправь Telegram ID администратора,\n"
        "у которого нужно снять права.\n\n"
        "Для отмены отправь /cancel."
    )

    await call.answer()


@dp.callback_query(F.data == "admin_list")
async def admin_list(call: CallbackQuery):
    if not is_root(call.from_user.id):
        await call.answer(
            "Нет доступа.",
            show_alert=True
        )
        return

    rows = db.execute(
        """
        SELECT user_id
        FROM admins
        ORDER BY added_at DESC
        """
    ).fetchall()

    text = (
        "🛡 Администраторы XAOS AI\n\n"
        f"👑 Главный администратор: {ROOT_ADMIN_ID}\n\n"
    )

    if rows:
        for row in rows:
            text += f"🛡 {row[0]}\n"
    else:
        text += "Других администраторов пока нет."

    await call.message.answer(text)
    await call.answer()


# ==========================================
# ЖУРНАЛ ДЕЙСТВИЙ
# ==========================================

@dp.callback_query(F.data == "admin_logs")
async def admin_logs(call: CallbackQuery):
    if not is_root(call.from_user.id):
        await call.answer(
            "Только главный администратор.",
            show_alert=True
        )
        return

    rows = db.execute(
        """
        SELECT admin_id, action, target_id, details, created_at
        FROM admin_logs
        ORDER BY id DESC
        LIMIT 30
        """
    ).fetchall()

    if not rows:
        await call.message.answer(
            "📜 Журнал действий пока пуст."
        )
        await call.answer()
        return

    text = "📜 Журнал действий (последние 30):\n\n"

    for admin_id, action, target_id, details, created_at in rows:
        date = time.strftime(
            "%d.%m.%Y %H:%M",
            time.localtime(created_at)
        )

        text += (
            f"👮 Администратор: {admin_id}\n"
            f"⚙️ Действие: {action}\n"
            f"👤 Пользователь: {target_id}\n"
            f"📝 {details}\n"
            f"🕒 {date}\n\n"
        )

    # Telegram ограничивает длину одного сообщения
    chunks = [
        text[i:i + 4000]
        for i in range(0, len(text), 4000)
    ]

    for chunk in chunks:
        await call.message.answer(chunk)

    await call.answer()


# ==========================================
# ОБРАБОТКА КОМАНД АДМИНИСТРАТОРОВ
# ==========================================

@dp.message(
    F.text,
    lambda message: message.from_user.id in pending_actions
)
async def admin_input(message: Message):
    uid = message.from_user.id
    action = pending_actions.get(uid)

    if not is_admin(uid):
        pending_actions.pop(uid, None)
        await message.answer("⛔ Нет доступа.")
        return

    text = message.text.strip()

    try:

        # ВЫДАЧА ПОДПИСКИ
        if action == "grant":
            parts = text.split()

            if len(parts) != 3:
                raise ValueError()

            target_id = int(parts[0])
            plan = parts[1].upper()
            duration = parts[2].lower()

            if target_id <= 0:
                raise ValueError()

            if plan not in ("PRO", "ULTRA"):
                raise ValueError()

            if duration == "forever":
                expires = 0
                duration_text = "навсегда"
            else:
                days = int(duration)

                if days not in (7, 30, 90):
                    raise ValueError()

                expires = int(time.time()) + days * 86400
                duration_text = f"{days} дней"

            get_user(target_id)

            db.execute(
                """
                UPDATE users
                SET plan=?, expires=?, used=0
                WHERE user_id=?
                """,
                (plan, expires, target_id)
            )
            db.commit()

            log_admin_action(
                uid,
                "Выдача подписки",
                target_id,
                f"{plan}, срок: {duration_text}"
            )

            await message.answer(
                "✅ Подписка выдана!\n\n"
                f"🆔 Пользователь: {target_id}\n"
                f"💎 Тариф: {plan}\n"
                f"📅 Срок: {duration_text}"
            )

            try:
                await bot.send_message(
                    target_id,
                    f"🎉 Тебе выдана подписка {plan}!\n"
                    f"Срок действия: {duration_text}."
                )
            except Exception:
                pass

        # СНЯТИЕ ПОДПИСКИ
        elif action == "revoke":
            target_id = int(text)

            if target_id <= 0:
                raise ValueError()

            if target_id == ROOT_ADMIN_ID:
                await message.answer(
                    "⛔ Нельзя снять подписку главного администратора."
                )
                return

            get_user(target_id)

            db.execute(
                """
                UPDATE users
                SET plan='FREE', expires=0, used=0
                WHERE user_id=?
                """,
                (target_id,)
            )
            db.commit()

            log_admin_action(
                uid,
                "Снятие подписки",
                target_id,
                "Тариф FREE"
            )

            await message.answer(
                f"✅ Подписка пользователя {target_id} снята."
            )

            try:
                await bot.send_message(
                    target_id,
                    "ℹ️ Твоя платная подписка была снята администратором."
                )
            except Exception:
                pass

        # ВЫДАЧА АДМИН-ПРАВ
        elif action == "add_admin":
            if not is_root(uid):
                raise PermissionError()

            target_id = int(text)

            if target_id <= 0:
                raise ValueError()

            if target_id == ROOT_ADMIN_ID:
                await message.answer(
                    "Этот пользователь уже главный администратор."
                )
                return

            db.execute(
                """
                INSERT OR IGNORE INTO admins
                (user_id, added_by, added_at)
                VALUES (?, ?, ?)
                """,
                (target_id, uid, int(time.time()))
            )
            db.commit()

            log_admin_action(
                uid,
                "Выдача админ-прав",
                target_id,
                "Пользователь назначен администратором"
            )

            await message.answer(
                f"✅ Пользователь {target_id} теперь администратор."
            )

            try:
                await bot.send_message(
                    target_id,
                    "🛡 Тебе выданы права администратора XAOS AI."
                )
            except Exception:
                pass

        # СНЯТИЕ АДМИН-ПРАВ
        elif action == "remove_admin":
            if not is_root(uid):
                raise PermissionError()

            target_id = int(text)

            if target_id <= 0:
                raise ValueError()

            if target_id == ROOT_ADMIN_ID:
                await message.answer(
                    "⛔ Нельзя снять права главного администратора."
                )
                return

            db.execute(
                "DELETE FROM admins WHERE user_id=?",
                (target_id,)
            )
            db.commit()

            log_admin_action(
                uid,
                "Снятие админ-прав",
                target_id,
                "Администратор лишён прав"
            )

            await message.answer(
                f"✅ Админ-права пользователя {target_id} сняты."
            )

            try:
                await bot.send_message(
                    target_id,
                    "ℹ️ Твои права администратора XAOS AI сняты."
                )
            except Exception:
                pass

    except PermissionError:
        await message.answer(
            "⛔ Недостаточно прав."
        )

    except (ValueError, TypeError):
        await message.answer(
            "⚠️ Неверный формат.\n\n"
            "Выдача подписки:\n"
            "123456789 PRO 30\n"
            "123456789 ULTRA forever\n\n"
            "Для других действий отправляй только ID."
        )

    except Exception as e:
        print(
            "ADMIN ERROR:",
            repr(e),
            flush=True
        )

        await message.answer(
            "⚠️ Произошла ошибка. Проверь логи Render."
        )

    finally:
        pending_actions.pop(uid, None)


# ==========================================
# ИИ GROQ
# ==========================================

@dp.message(F.text)
async def ai_chat(message: Message):
    uid = message.from_user.id

    plan, used, limit = check_user(uid)

    if limit != "∞" and used >= limit:
        await message.answer(
            "⛔ Дневной лимит исчерпан.\n"
            "Открой 💎 Подписки для увеличения лимита."
        )
        return

    if not GROQ_KEY:
        await message.answer(
            "⚠️ ИИ пока не настроен. Попробуй позже."
        )
        return

    await bot.send_chat_action(
        message.chat.id,
        "typing"
    )

    messages = history.get(uid, []).copy()

    messages.append({
        "role": "user",
        "content": message.text
    })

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
                    "model": GROQ_MODEL,
                    "messages": [
                        {
                            "role": "system",
                            "content": (
                                "Ты XAOS AI, дружелюбный и умный "
                                "ИИ-ассистент. Отвечай на языке пользователя."
                            )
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

        messages.append({
            "role": "assistant",
            "content": answer
        })

        history[uid] = messages

        db.execute(
            "UPDATE users SET used=used+1 WHERE user_id=?",
            (uid,)
        )
        db.commit()

        await message.answer(answer[:4000])

    except Exception as e:
        print(
            "GROQ ERROR:",
            repr(e),
            flush=True
        )

        await message.answer(
            "⚠️ Сейчас ИИ недоступен. Попробуй ещё раз."
        )


# ==========================================
# WEBHOOK / RENDER
# ==========================================

async def on_startup(app):
    base_url = os.getenv("RENDER_EXTERNAL_URL")

    if not base_url:
        raise RuntimeError(
            "RENDER_EXTERNAL_URL is missing"
        )

    await bot.set_webhook(
        f"{base_url}/webhook"
    )

    print(
        "XAOS AI webhook started",
        flush=True
    )


def main():
    app = web.Application()

    app.router.add_get(
        "/",
        lambda request: web.Response(
            text="XAOS AI is running"
        )
    )

    webhook_handler = SimpleRequestHandler(
        dispatcher=dp,
        bot=bot
    )

    webhook_handler.register(
        app,
        path="/webhook"
    )

    setup_application(
        app,
        dp,
        bot=bot
    )

    app.on_startup.append(on_startup)

    web.run_app(
        app,
        host="0.0.0.0",
        port=int(os.getenv("PORT", "10000"))
    )


if __name__ == "__main__":
    main()
