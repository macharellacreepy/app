import asyncio
import hashlib
import hmac
import html
import json
import os
import time
from urllib.parse import parse_qsl

from aiohttp import web
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    MenuButtonWebApp,
    Message,
    WebAppInfo,
)

# ---------------------------------------------------------------
# НАСТРОЙКИ. Секреты берутся из переменных хостинга, не из кода.
# ---------------------------------------------------------------
BOT_TOKEN = os.environ["BOT_TOKEN"]
MAIN_CHAT_ID = int(os.environ.get("MAIN_CHAT_ID", "0"))    # основной чат
ADMIN_CHAT_ID = int(os.environ.get("ADMIN_CHAT_ID", "0"))  # админский чат
WEBAPP_URL = os.environ.get("WEBAPP_URL", "")     # адрес сайта после выкладки
PORT = int(os.environ.get("PORT", "8080"))

# ЭТО МОЖНО МЕНЯТЬ: роли и правила, которые видит новичок в анкете.
ROLES = ["Роль 1", "Роль 2", "Роль 3", "Роль 4"]
RULES = [
    "Правило 1",
    "Правило 2",
    "Раз в неделю неактивные участники (меньше 100 сообщений) могут попасть в рулетку чистки.",
]

LAST_APPLY = {}  # когда человек последний раз отправлял заявку

router = Router()


# ---------------------------------------------------------------
# Проверка, что данные пришли именно из Telegram (подпись initData)
# ---------------------------------------------------------------
def check_init_data(init_data):
    try:
        pairs = dict(parse_qsl(init_data, strict_parsing=True))
        received_hash = pairs.pop("hash", None)
        if not received_hash:
            return None
        data_check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
        secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        calc = hmac.new(secret, data_check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calc, received_hash):
            return None
        if time.time() - int(pairs.get("auth_date", "0")) > 86400:
            return None
        return json.loads(pairs["user"])
    except (ValueError, KeyError):
        return None


# ---------------------------------------------------------------
# Определение роли: admin / member / newbie
# ---------------------------------------------------------------
async def get_role(bot, user_id):
    try:
        m = await bot.get_chat_member(MAIN_CHAT_ID, user_id)
    except TelegramBadRequest:
        return "newbie"
    if m.status in ("creator", "administrator"):
        return "admin"
    if m.status == "member":
        return "member"
    if m.status == "restricted" and getattr(m, "is_member", False):
        return "member"
    return "newbie"


# ---------------------------------------------------------------
# Бот
# ---------------------------------------------------------------
@router.message(Command("id"))
async def chat_id(message: Message):
    await message.answer(f"ID этого чата: <code>{message.chat.id}</code>")


@router.message(CommandStart())
async def start(message: Message):
    if message.chat.type != "private":
        return
    if not WEBAPP_URL:
        await message.answer("Приложение ещё не настроено.")
        return
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Открыть приложение", web_app=WebAppInfo(url=WEBAPP_URL))]
        ]
    )
    await message.answer("Привет! Нажми кнопку ниже.", reply_markup=kb)


@router.callback_query(F.data.startswith(("ok:", "no:")))
async def decide(call: CallbackQuery, bot: Bot):
    admin = await bot.get_chat_member(ADMIN_CHAT_ID, call.from_user.id)
    if admin.status not in ("creator", "administrator"):
        await call.answer("Решать могут только админы", show_alert=True)
        return

    action, uid = call.data.split(":")
    uid = int(uid)
    who = html.escape(call.from_user.full_name)

    if action == "ok":
        try:
            link = await bot.create_chat_invite_link(
                MAIN_CHAT_ID, member_limit=1, expire_date=int(time.time()) + 3 * 86400
            )
        except TelegramBadRequest:
            await call.answer("Не получилось создать ссылку. Проверь права бота в основном чате.", show_alert=True)
            return
        try:
            await bot.send_message(
                uid, f"Заявка одобрена! Твоя ссылка в чат (действует 3 дня):\n{link.invite_link}"
            )
        except TelegramForbiddenError:
            await call.answer("Человек не запускал бота, написать ему нельзя.", show_alert=True)
            return
        verdict = f"Принято: {who}"
    else:
        try:
            await bot.send_message(uid, "К сожалению, заявка отклонена.")
        except TelegramForbiddenError:
            pass
        verdict = f"Отклонено: {who}"

    await call.message.edit_text(call.message.html_text + f"\n\n<b>{verdict}</b>", reply_markup=None)
    await call.answer("Готово")


# ---------------------------------------------------------------
# Сайт и API для мини-приложения
# ---------------------------------------------------------------
async def index(request):
    return web.FileResponse(os.path.join(os.path.dirname(__file__), "index.html"))


async def read_request(request):
    try:
        data = await request.json()
    except ValueError:
        return None, None
    user = check_init_data(str(data.get("initData", "")))
    return user, data


async def api_me(request):
    user, _ = await read_request(request)
    if not user:
        return web.json_response({"error": "auth"}, status=401)
    role = await get_role(request.app["bot"], user["id"])
    return web.json_response(
        {"role": role, "name": user.get("first_name", ""), "roles": ROLES, "rules": RULES}
    )


async def api_apply(request):
    user, data = await read_request(request)
    if not user:
        return web.json_response({"error": "auth"}, status=401)
    bot = request.app["bot"]

    if await get_role(bot, user["id"]) != "newbie":
        return web.json_response({"error": "already_in"}, status=400)

    chosen = data.get("role")
    if chosen not in ROLES:
        return web.json_response({"error": "bad_role"}, status=400)
    wish = html.escape(str(data.get("wish", ""))[:500])

    now = time.time()
    if now - LAST_APPLY.get(user["id"], 0) < 60:
        return web.json_response({"error": "too_fast"}, status=429)
    LAST_APPLY[user["id"]] = now

    name = html.escape((user.get("first_name", "") + " " + user.get("last_name", "")).strip())
    username = f"@{user['username']}" if user.get("username") else "без username"
    text = (
        "<b>Новая заявка</b>\n"
        f'Имя: <a href="tg://user?id={user["id"]}">{name}</a> ({username})\n'
        f"Роль: {html.escape(chosen)}\n"
        f"Пожелания: {wish}"
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="Принять", callback_data=f"ok:{user['id']}"),
                InlineKeyboardButton(text="Отклонить", callback_data=f"no:{user['id']}"),
            ]
        ]
    )
    await bot.send_message(ADMIN_CHAT_ID, text, reply_markup=kb)
    return web.json_response({"ok": True})


async def main():
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
    dp = Dispatcher()
    dp.include_router(router)

    app = web.Application()
    app["bot"] = bot
    app.add_routes(
        [
            web.get("/", index),
            web.post("/api/me", api_me),
            web.post("/api/apply", api_apply),
        ]
    )
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()

    if WEBAPP_URL:
        await bot.set_chat_menu_button(
            menu_button=MenuButtonWebApp(text="Открыть", web_app=WebAppInfo(url=WEBAPP_URL))
        )
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
