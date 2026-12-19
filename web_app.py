import hashlib
import hmac
import json
import os
import time
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import parse_qs

from aiohttp import web

import db


ROOT = Path(__file__).resolve().parent
WEB_ROOT = ROOT / "webapp"


def verify_init_data(init_data: str, bot_token: str) -> dict | None:
    if not init_data:
        return None
    params = dict(parse_qs(init_data, keep_blank_values=True))
    params = {key: values[0] for key, values in params.items()}
    received_hash = params.pop("hash", "")
    if not received_hash:
        return None
    data_check_string = "\n".join(
        f"{key}={value}" for key, value in sorted(params.items())
    )
    secret_key = hmac.new(
        b"WebAppData", bot_token.encode(), hashlib.sha256
    ).digest()
    calculated_hash = hmac.new(
        secret_key, data_check_string.encode(), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(calculated_hash, received_hash):
        return None
    try:
        user = json.loads(params["user"])
    except (KeyError, json.JSONDecodeError):
        return None
    if "auth_date" in params:
        try:
            age = int(time.time()) - int(params["auth_date"])
            if age > 24 * 3600:
                return None
        except (TypeError, ValueError):
            return None
    return user


def get_fee(amount: int) -> int:
    fee_percent = Decimal(os.getenv("FEE_PERCENT", "8"))
    return int((Decimal(amount) * fee_percent / 100).quantize(Decimal(1), ROUND_HALF_UP))


def minor_amount(value) -> int:
    text = str(value).replace(",", ".").replace(" ", "")
    amount = Decimal(text)
    if amount <= 0 or amount > 1_000_000:
        raise ValueError
    return int((amount * 100).quantize(Decimal(1), ROUND_HALF_UP))


def public_deal(deal, user_id: int, bot_username: str = "") -> dict:
    if not deal:
        return {}
    amount = deal["amount"]
    fee = deal["fee"]
    return {
        "id": deal["id"],
        "title": deal["title"],
        "amount": amount,
        "amountText": f"{Decimal(amount) / 100:,.2f}".replace(",", " "),
        "fee": fee,
        "feeText": f"{Decimal(fee) / 100:,.2f}".replace(",", " "),
        "totalText": f"{Decimal(amount + fee) / 100:,.2f}".replace(",", " "),
        "currency": deal["currency"],
        "status": deal["status"],
        "created": deal["created"],
        "buyerId": deal["buyer_id"],
        "sellerId": deal["seller_id"],
        "creatorId": deal["creator_id"],
        "buyerConfirmed": bool(deal["buyer_confirmed"]),
        "sellerConfirmed": bool(deal["seller_confirmed"]),
        "payoutTo": deal["payout_to"],
        "payoutAmount": deal["payout_amount"],
        "role": "buyer" if deal["buyer_id"] == user_id else "seller" if deal["seller_id"] == user_id else None,
        "inviteUrl": f"https://t.me/{bot_username}?start=d{deal['id']}" if bot_username else "",
    }


async def get_bot_user(request):
    init_data = request.headers.get("X-Telegram-Init-Data", "")
    token = request.app["bot_token"]
    user = verify_init_data(init_data, token)
    if not user and os.getenv("WEBAPP_DEV", "0") == "1":
        user = {
            "id": int(os.getenv("WEBAPP_DEV_USER_ID", "1232216710")),
            "first_name": "Local",
            "last_name": "Tester",
            "username": "local_tester",
        }
    if not user:
        raise web.HTTPUnauthorized(text=json.dumps({"error": "Invalid Telegram session"}))
    return user


async def notify_admins(bot, bot_token, text):
    admins = {
        int(value)
        for value in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",")
        if value
    }
    for admin_id in admins:
        try:
            await bot.send_message(admin_id, text)
        except Exception:
            pass


def register_routes(app: web.Application, bot):
    bot_token = os.getenv("BOT_TOKEN", "")

    async def health(request):
        return web.json_response({"ok": True})

    async def auth(request):
        user = await get_bot_user(request)
        await db.execute(
            "INSERT INTO users(id,username,name,created) VALUES(?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET username=excluded.username, name=excluded.name",
            (
                user["id"],
                user.get("username"),
                " ".join(filter(None, [user.get("first_name"), user.get("last_name")])).strip(),
                int(time.time()),
            ),
        )
        row = await db.fetch("SELECT age_ok FROM users WHERE id=?", (user["id"],), one=True)
        return web.json_response({
            "user": {
                "id": user["id"],
                "name": " ".join(filter(None, [user.get("first_name"), user.get("last_name")])).strip(),
                "username": user.get("username"),
                "ageOk": bool(row["age_ok"] if row else 0),
            }
        })

    async def consent(request):
        user = await get_bot_user(request)
        await db.execute("UPDATE users SET age_ok=1 WHERE id=?", (user["id"],))
        return web.json_response({"ok": True})

    async def deals(request):
        user = await get_bot_user(request)
        rows = await db.fetch(
            "SELECT * FROM deals WHERE buyer_id=? OR seller_id=? OR creator_id=? "
            "ORDER BY id DESC LIMIT 30",
            (user["id"], user["id"], user["id"]),
        )
        me = await bot.get_me()
        return web.json_response([
            public_deal(row, user["id"], me.username) for row in rows
        ])

    async def create_deal(request):
        user = await get_bot_user(request)
        data = await request.json()
        title = str(data.get("title", "")).strip()[:300]
        currency = str(data.get("currency", "RUB")).upper()
        if not title:
            raise web.HTTPBadRequest(text=json.dumps({"error": "Введите предмет сделки"}))
        if currency not in ("RUB", "UAH", "USD", "USDT"):
            raise web.HTTPBadRequest(text=json.dumps({"error": "Недопустимая валюта"}))
        try:
            amount = minor_amount(data.get("amount"))
        except (InvalidOperation, ValueError):
            raise web.HTTPBadRequest(text=json.dumps({"error": "Введите корректную сумму"}))

        deal_id = await db.create_deal(
            buyer_id=None,
            seller_id=user["id"],
            creator_id=user["id"],
            title=title,
            amount=amount,
            currency=currency,
            fee=get_fee(amount),
            status="open",
            created=int(time.time()),
        )
        deal = await db.get_deal(deal_id)
        me = await bot.get_me()
        return web.json_response(public_deal(deal, user["id"], me.username), status=201)

    async def deal_detail(request):
        user = await get_bot_user(request)
        deal_id = int(request.match_info["deal_id"])
        deal = await db.get_deal(deal_id)
        if not deal or user["id"] not in (deal["buyer_id"], deal["seller_id"], deal["creator_id"]):
            raise web.HTTPForbidden()
        me = await bot.get_me()
        return web.json_response(public_deal(deal, user["id"], me.username))

    async def join_deal(request):
        user = await get_bot_user(request)
        deal_id = int(request.match_info["deal_id"])
        deal = await db.get_deal(deal_id)
        if not deal or deal["status"] != "open" or deal["creator_id"] == user["id"]:
            raise web.HTTPBadRequest(text=json.dumps({"error": "Сделка недоступна"}))
        await db.update_deal(deal_id, actor_id=user["id"], buyer_id=user["id"], status="awaiting_payment")
        deal = await db.get_deal(deal_id)
        me = await bot.get_me()
        try:
            await bot.send_message(
                deal["seller_id"],
                f"К сделке #{deal_id} присоединился покупатель. Ожидаем оплату.",
            )
        except Exception:
            pass
        return web.json_response(public_deal(deal, user["id"], me.username))

    async def confirm_deal(request):
        user = await get_bot_user(request)
        deal_id = int(request.match_info["deal_id"])
        deal = await db.get_deal(deal_id)
        if not deal or deal["status"] not in ("funded", "delivered"):
            raise web.HTTPBadRequest(text=json.dumps({"error": "Сделку сейчас подтвердить нельзя"}))
        uid = user["id"]
        if uid not in (deal["buyer_id"], deal["seller_id"]):
            raise web.HTTPForbidden()
        field = "buyer_confirmed" if uid == deal["buyer_id"] else "seller_confirmed"
        if deal[field]:
            raise web.HTTPBadRequest(text=json.dumps({"error": "Вы уже подтвердили выполнение"}))
        await db.update_deal(deal_id, actor_id=uid, **{field: 1})
        deal = await db.get_deal(deal_id)
        if deal["buyer_confirmed"] and deal["seller_confirmed"]:
            amount = deal["amount"]
            await db.update_deal(
                deal_id,
                actor_id=uid,
                status="payout_details",
                result="released",
                payout_to=deal["seller_id"],
                payout_amount=amount,
            )
            deal = await db.get_deal(deal_id)
            await bot.send_message(deal["seller_id"], f"Сделка #{deal_id} подтверждена обеими сторонами. Укажите реквизиты для выплаты.")
        elif deal["status"] == "funded":
            await db.update_deal(
                deal_id,
                actor_id=uid,
                status="delivered",
                deadline=int(time.time()) + int(os.getenv("AUTO_RELEASE_HOURS", "24")) * 3600,
            )
            deal = await db.get_deal(deal_id)
        me = await bot.get_me()
        return web.json_response(public_deal(deal, uid, me.username))

    async def submit_proof(request):
        user = await get_bot_user(request)
        deal_id = int(request.match_info["deal_id"])
        data = await request.json()
        deal = await db.get_deal(deal_id)
        if not deal or deal["buyer_id"] != user["id"] or deal["status"] != "awaiting_payment":
            raise web.HTTPBadRequest(text=json.dumps({"error": "Отправить чек сейчас нельзя"}))
        proof = str(data.get("proof", "")).strip()[:1000]
        if not proof:
            raise web.HTTPBadRequest(text=json.dumps({"error": "Укажите хэш или данные чека"}))
        await db.update_deal(deal_id, actor_id=user["id"], status="payment_check", proof_text=proof)
        deal = await db.get_deal(deal_id)
        await notify_admins(
            bot,
            bot_token,
            f"Проверка платежа по сделке #{deal_id}\n"
            f"Сумма: {Decimal(deal['amount'] + deal['fee']) / 100:.2f} {deal['currency']}\n"
            f"Доказательство: {proof}",
        )
        me = await bot.get_me()
        return web.json_response(public_deal(deal, user["id"], me.username))

    async def cancel_deal(request):
        user = await get_bot_user(request)
        deal_id = int(request.match_info["deal_id"])
        deal = await db.get_deal(deal_id)
        if not deal or deal["status"] not in ("open", "awaiting_payment"):
            raise web.HTTPBadRequest(text=json.dumps({"error": "Сделку нельзя отменить"}))
        if user["id"] not in (deal["buyer_id"], deal["seller_id"], deal["creator_id"]):
            raise web.HTTPForbidden()
        await db.update_deal(deal_id, actor_id=user["id"], status="cancelled")
        me = await bot.get_me()
        deal = await db.get_deal(deal_id)
        return web.json_response(public_deal(deal, user["id"], me.username))

    async def payout_details(request):
        user = await get_bot_user(request)
        deal_id = int(request.match_info["deal_id"])
        data = await request.json()
        details = str(data.get("details", "")).strip()[:300]
        deal = await db.get_deal(deal_id)
        if not deal or deal["status"] != "payout_details" or deal["payout_to"] != user["id"]:
            raise web.HTTPBadRequest(text=json.dumps({"error": "Указать реквизиты сейчас нельзя"}))
        if not details:
            raise web.HTTPBadRequest(text=json.dumps({"error": "Введите реквизиты"}))
        await db.update_deal(deal_id, actor_id=user["id"], payout_details=details, status="payout_wait")
        deal = await db.get_deal(deal_id)
        await notify_admins(
            bot,
            bot_token,
            f"Выплата по сделке #{deal_id}: {Decimal(deal['payout_amount']) / 100:.2f} {deal['currency']}\n"
            f"Реквизиты: {details}",
        )
        me = await bot.get_me()
        return web.json_response(public_deal(deal, user["id"], me.username))

    app.router.add_get("/api/health", health)
    app.router.add_get("/api/auth", auth)
    app.router.add_post("/api/consent", consent)
    app.router.add_get("/api/deals", deals)
    app.router.add_post("/api/deals", create_deal)
    app.router.add_get("/api/deals/{deal_id}", deal_detail)
    app.router.add_post("/api/deals/{deal_id}/join", join_deal)
    app.router.add_post("/api/deals/{deal_id}/confirm", confirm_deal)
    app.router.add_post("/api/deals/{deal_id}/proof", submit_proof)
    app.router.add_post("/api/deals/{deal_id}/cancel", cancel_deal)
    app.router.add_post("/api/deals/{deal_id}/payout", payout_details)
    app.router.add_get("/", lambda request: web.FileResponse(WEB_ROOT / "index.html"))
    app.router.add_static("/", WEB_ROOT, show_index=True)


async def start_web_app(bot):
    @web.middleware
    async def cors(request, handler):
        if request.method == "OPTIONS":
            response = web.Response()
        else:
            response = await handler(request)
        response.headers["Access-Control-Allow-Origin"] = "https://cvetok123321.github.io"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type, X-Telegram-Init-Data"
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        return response

    app = web.Application(middlewares=[cors])
    app["bot_token"] = os.getenv("BOT_TOKEN", "")
    register_routes(app, bot)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.getenv("WEBAPP_PORT", "8080"))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    return runner
