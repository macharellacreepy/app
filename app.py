
import hashlib
import hmac
import html
import json
import os
import time
from pathlib import Path
from urllib.parse import parse_qsl

from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import FileResponse, JSONResponse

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
    Update,
)

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
MAIN_CHAT_ID = int(os.getenv("MAIN_CHAT_ID", "0"))
ADMIN_CHAT_ID = int(os.getenv("ADMIN_CHAT_ID", "0"))
WEBAPP_URL = os.getenv("WEBAPP_URL", "").rstrip("/")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "")
SETUP_SECRET = os.getenv("SETUP_SECRET", "")

ROLES = ["Роль 1", "Роль 2", "Роль 3", "Роль 4"]

RULES = [
    "Правило 1",
    "Правило 2",
    "Раз в неделю неактивные участники (меньше 100 сообщений) могут попасть в рулетку чистки.",
]

LAST_APPLY = {}

router = Router()
dp = Dispatcher()
dp.include_router(router)

app = FastAPI()


def create_bot():
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN_EMPTY")

    try:
        return Bot(
            BOT_TOKEN,
            default=DefaultBotProperties(parse_mode="HTML")
        )
    except Exception as e:
        raise RuntimeError(
            f"BOT_TOKEN_ERROR: {type(e).__name__}"
        )




def check_init_data(init_data):
    try:
        pairs = dict(parse_qsl(init_data, strict_parsing=True))
        received_hash = pairs.pop("hash", None)

        if not received_hash:
            return None

        data_check = "\n".join(
            f"{k}={v}" for k, v in sorted(pairs.items())
        )

        secret = hmac.new(
            b"WebAppData",
            BOT_TOKEN.encode(),
            hashlib.sha256
        ).digest()

        calc = hmac.new(
            secret,
            data_check.encode(),
            hashlib.sha256
        ).hexdigest()

        if not hmac.compare_digest(calc, received_hash):
            return None

        auth_date = int(pairs.get("auth_date", "0"))

        if time.time() - auth_date > 86400:
            return None

        return json.loads(pairs["user"])

    except (ValueError, KeyError, TypeError):
        return None


async def get_role(bot, user_id):
    try:
        member = await bot.get_chat_member(MAIN_CHAT_ID, user_id)
    except TelegramBadRequest:
        return "newbie"

    if member.status in ("creator", "administrator"):
        return "admin"

    if member.status == "member":
        return "member"

    if member.status == "restricted" and getattr(member, "is_member", False):
        return "member"

    return "newbie"


async def read_request(request):
    try:
        data = await request.json()
    except (ValueError, json.JSONDecodeError):
        return None, None

    if not isinstance(data, dict):
        return None, None

    user = check_init_data(str(data.get("initData", "")))
    return user, data


# ---------------- БОТ ----------------

@router.message(Command("id"))
async def chat_id(message: Message):
    await message.answer(
        f"ID этого чата: <code>{message.chat.id}</code>"
    )


@router.message(CommandStart())
async def start(message: Message):
    if message.chat.type != "private":
        return

    if not WEBAPP_URL:
        await message.answer("Приложение ещё не настроено.")
        return

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Открыть приложение",
                    web_app=WebAppInfo(url=WEBAPP_URL)
                )
            ]
        ]
    )

    await message.answer(
        "Привет! Нажми кнопку ниже.",
        reply_markup=kb
    )


@router.callback_query(F.data.startswith(("ok:", "no:")))
async def decide(call: CallbackQuery, bot: Bot):
    admin = await bot.get_chat_member(
        ADMIN_CHAT_ID,
        call.from_user.id
    )

    if admin.status not in ("creator", "administrator"):
        await call.answer(
            "Решать могут только админы",
            show_alert=True
        )
        return

    action, uid = call.data.split(":")
    uid = int(uid)
    who = html.escape(call.from_user.full_name)

    if action == "ok":
        try:
            link = await bot.create_chat_invite_link(
                MAIN_CHAT_ID,
                member_limit=1,
                expire_date=int(time.time()) + 3 * 86400
            )
        except TelegramBadRequest:
            await call.answer(
                "Не получилось создать ссылку. Проверь права бота.",
                show_alert=True
            )
            return

        try:
            await bot.send_message(
                uid,
                "Заявка одобрена! Твоя ссылка в чат "
                f"(действует 3 дня):\n{link.invite_link}"
            )
        except TelegramForbiddenError:
            await call.answer(
                "Человек не запускал бота, написать ему нельзя.",
                show_alert=True
            )
            return

        verdict = f"Принято: {who}"

    else:
        try:
            await bot.send_message(
                uid,
                "К сожалению, заявка отклонена."
            )
        except TelegramForbiddenError:
            pass

        verdict = f"Отклонено: {who}"

    if call.message:
        await call.message.edit_text(
            call.message.html_text + f"\n\n<b>{verdict}</b>",
            reply_markup=None
        )

    await call.answer("Готово")


# ---------------- САЙТ ----------------

@app.get("/")
async def index():
    return FileResponse(
        Path(__file__).parent / "index.html"
    )


@app.post("/api/me")
async def api_me(request: Request):
    user, _ = await read_request(request)

    if not user:
        raise HTTPException(status_code=401, detail="auth")

    async with create_bot() as bot:
        role = await get_role(bot, user["id"])

    return {
        "role": role,
        "name": user.get("first_name", ""),
        "roles": ROLES,
        "rules": RULES
    }


@app.post("/api/apply")
async def api_apply(request: Request):
    user, data = await read_request(request)

    if not user:
        raise HTTPException(status_code=401, detail="auth")

    async with create_bot() as bot:
        if await get_role(bot, user["id"]) != "newbie":
            raise HTTPException(status_code=400, detail="already_in")

        chosen = data.get("role")

        if chosen not in ROLES:
            raise HTTPException(status_code=400, detail="bad_role")

        wish = html.escape(str(data.get("wish", ""))[:500])

        now = time.time()

        if now - LAST_APPLY.get(user["id"], 0) < 60:
            raise HTTPException(status_code=429, detail="too_fast")

        LAST_APPLY[user["id"]] = now

        name = html.escape(
            (
                user.get("first_name", "")
                + " "
                + user.get("last_name", "")
            ).strip()
        )

        username = (
            f"@{user['username']}"
            if user.get("username")
            else "без username"
        )

        text = (
            "<b>Новая заявка</b>\n"
            f'Имя: <a href="tg://user?id={user["id"]}">'
            f'{name}</a> ({username})\n'
            f"Роль: {html.escape(chosen)}\n"
            f"Пожелания: {wish}"
        )

        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="Принять",
                        callback_data=f"ok:{user['id']}"
                    ),
                    InlineKeyboardButton(
                        text="Отклонить",
                        callback_data=f"no:{user['id']}"
                    )
                ]
            ]
        )

        await bot.send_message(
            ADMIN_CHAT_ID,
            text,
            reply_markup=kb
        )

    return {"ok": True}


# ---------------- TELEGRAM WEBHOOK ----------------

@app.post("/api/webhook")
async def telegram_webhook(request: Request):
    received_secret = request.headers.get(
        "X-Telegram-Bot-Api-Secret-Token", ""
    )

    if not WEBHOOK_SECRET or not hmac.compare_digest(
        received_secret,
        WEBHOOK_SECRET
    ):
        raise HTTPException(status_code=403, detail="Forbidden")

    try:
        data = await request.json()
    except (ValueError, json.JSONDecodeError):
        raise HTTPException(status_code=400, detail="Invalid JSON")

    async with create_bot() as bot:
        update = Update.model_validate(
            data,
            context={"bot": bot}
        )

        await dp.feed_update(bot, update)

    return {"ok": True}


# ---------------- ПОДКЛЮЧЕНИЕ WEBHOOK ----------------


@app.get("/api/setup")
async def setup(key: str):
    if not SETUP_SECRET or not hmac.compare_digest(
        key, SETUP_SECRET
    ):
        raise HTTPException(status_code=403, detail="Forbidden")

    try:
        async with create_bot() as bot:
            webhook_url = WEBAPP_URL + "/api/webhook"

            try:
                await bot.set_webhook(
                    url=webhook_url,
                    secret_token=WEBHOOK_SECRET,
                    allowed_updates=["message", "callback_query"]
                )
            except Exception as e:
                return JSONResponse({
                    "ok": False,
                    "step": "set_webhook",
                    "error": type(e).__name__,
                    "details": str(e)[:300]
                }, status_code=500)

            try:
                await bot.set_chat_menu_button(
                    menu_button=MenuButtonWebApp(
                        text="Открыть",
                        web_app=WebAppInfo(url=WEBAPP_URL)
                    )
                )
            except Exception as e:
                return JSONResponse({
                    "ok": False,
                    "step": "set_chat_menu_button",
                    "error": type(e).__name__,
                    "details": str(e)[:300]
                }, status_code=500)

        return {"ok": True, "webhook": webhook_url}

    except Exception as e:
        return JSONResponse({
            "ok": False,
            "step": "create_bot",
            "error": type(e).__name__,
            "details": str(e)[:300]
        }, status_code=500)
        
