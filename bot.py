import asyncio
import html
import json
import logging
import os
import time
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BufferedInputFile, CallbackQuery, KeyboardButton, Message, ReplyKeyboardMarkup, WebAppInfo
from dotenv import load_dotenv

import db
import web_app
from contract import RULES, build_contract
from emoji import B, BACK, e, kb

load_dotenv()
TOKEN = os.getenv("BOT_TOKEN", "")
ADMINS = {int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x}
FEE = Decimal(os.getenv("FEE_PERCENT", "8"))
AUTO_H = int(os.getenv("AUTO_RELEASE_HOURS", "24"))
SUPPORT = os.getenv("SUPPORT_USERNAME", "").lstrip("@")
NO_REQ = "реквизиты не заданы (.env)"
PAY = {
    "RUB": os.getenv("PAY_RUB", NO_REQ),
    "UAH": os.getenv("PAY_UAH", NO_REQ),
    "USD": os.getenv("PAY_USDT", NO_REQ),
    "USDT": os.getenv("PAY_USDT", NO_REQ),
}
PAY_NOTE = {"RUB": "Перевод на карту (₽)", "UAH": "Перевод на карту (₴)",
            "USD": "USDT TRC20 (1 USD = 1 USDT)", "USDT": "USDT, сеть TRC20"}
CURS = ["RUB", "UAH", "USD", "USDT"]
STATUS = {
    "open": "ожидает вторую сторону", "awaiting_payment": "ожидает оплаты",
    "payment_check": "платёж на проверке", "funded": "оплачена, исполняется",
    "delivered": "ждёт подтверждения покупателя", "dispute": "спор",
    "payout_details": "ожидает реквизиты для выплаты", "payout_wait": "выплата в обработке",
    "closed": "завершена", "cancelled": "отменена",
}

r = Router()
h = html.escape


class New(StatesGroup):
    title = State()
    amount = State()


class Proof(StatesGroup):
    wait = State()


class Disp(StatesGroup):
    reason = State()


class Payout(StatesGroup):
    details = State()


# ---------- утилиты ----------
def fmt(minor: int, cur: str) -> str:
    return f"{Decimal(minor) / 100:,.2f} {cur}".replace(",", " ")


def fee_of(amount: int) -> int:
    return int((Decimal(amount) * FEE / 100).quantize(Decimal(1), ROUND_HALF_UP))


async def touch(u):
    await db.execute(
        "INSERT INTO users(id,username,name,created) VALUES(?,?,?,?) "
        "ON CONFLICT(id) DO UPDATE SET username=excluded.username, name=excluded.name",
        (u.id, u.username, u.full_name, int(time.time())),
    )


async def ulabel(uid) -> str:
    if not uid:
        return "—"
    u = await db.fetch("SELECT username,name FROM users WHERE id=?", (uid,), one=True)
    if u and u["username"]:
        return "@" + u["username"]
    return f"{u['name'] if u else 'user'} (ID {uid})"


async def safe_send(bot: Bot, uid: int, text: str, markup=None):
    try:
        await bot.send_message(uid, text, reply_markup=markup)
    except Exception as ex:  # пользователь мог заблокировать бота
        logging.warning("send to %s failed: %s", uid, ex)


async def report_chat_id() -> int | None:
    value = await db.get_setting("reports_chat_id")
    return int(value) if value else None


async def report_targets() -> list[int]:
    chat_id = await report_chat_id()
    return [chat_id] if chat_id is not None else sorted(ADMINS)


async def notify_admins(bot: Bot, text: str, markup=None):
    for target in await report_targets():
        await safe_send(bot, target, text, markup)


async def show(cb: CallbackQuery, text: str, markup=None):
    try:
        await cb.message.edit_text(text, reply_markup=markup)
    except Exception:
        await cb.message.answer(text, reply_markup=markup)


def menu_kb():
    rows = [
        [B("Создать сделку", "write", "new")],
        [B("Мои сделки", "box", "my")],
        [B("Правила", "file", "rules")],
    ]
    if SUPPORT:
        rows.append([B("Поддержка", "info", url=f"https://t.me/{SUPPORT}")])
    return kb(*rows)


MENU_TEXT = (
    f"{e('lock')} <b>SAFEDEAL — безопасные сделки</b>\n\n"
    f"{e('money')} Деньги покупателя хранятся у гаранта, пока услуга не выполнена.\n"
    f"{e('user_ok')} Защита обеих сторон, спор решает арбитр.\n"
    f"{e('file')} Для каждой сделки автоматически создаётся договорённость с правилами.\n\n"
    f"Валюты: RUB, UAH, USD, USDT (TRC20)."
)


async def deal_text(d) -> str:
    total = d["amount"] + d["fee"]
    return (
        f"{e('box')} <b>Сделка #{d['id']}</b> — {STATUS.get(d['status'], d['status'])}\n\n"
        f"{e('pencil')} <b>Предмет:</b> {h(d['title'])}\n"
        f"{e('money')} <b>Сумма:</b> {fmt(d['amount'], d['currency'])}\n"
        f"{e('tag')} <b>Комиссия {FEE}% (платит покупатель):</b> {fmt(d['fee'], d['currency'])}\n"
        f"{e('wallet')} <b>Покупатель вносит:</b> {fmt(total, d['currency'])}\n\n"
        f"{e('profile')} Покупатель: {h(await ulabel(d['buyer_id']))}\n"
        f"{e('profile')} Исполнитель: {h(await ulabel(d['seller_id']))}"
    )


async def deal_kb(d, uid: int, bot_name: str):
    s, buyer, seller = d["status"], d["buyer_id"] == uid, d["seller_id"] == uid
    rows = []
    if s == "open":
        rows.append([B("Ссылка-приглашение", "link", f"invite:{d['id']}")])
    if s == "awaiting_payment" and buyer:
        rows.append([B("Оплатить", "send_money", f"pay:{d['id']}")])
    if s in ("funded", "delivered") and (buyer or seller):
        buyer_confirmed = d["buyer_confirmed"] if "buyer_confirmed" in d.keys() else 0
        seller_confirmed = d["seller_confirmed"] if "seller_confirmed" in d.keys() else 0
        confirmed = buyer_confirmed if buyer else seller_confirmed
        if not confirmed:
            rows.append([B("Подтвердить выполнение", "ok", f"ok:{d['id']}")])
    if s in ("funded", "delivered") and (buyer or seller):
        rows.append([B("Открыть спор", "no", f"disp:{d['id']}")])
    if s == "payout_details" and d["payout_to"] == uid:
        rows.append([B("Указать реквизиты", "wallet", f"payout:{d['id']}")])
    if s in ("open", "awaiting_payment") and (buyer or seller or d["creator_id"] == uid):
        rows.append([B("Отменить сделку", "trash", f"cancel:{d['id']}")])
    if s not in ("open",):
        rows.append([B("Договорённость (файл)", "download", f"contract:{d['id']}")])
    rows.append([BACK("my")])
    return kb(*rows)


async def send_contract(bot: Bot, d):
    buyer, seller = await ulabel(d["buyer_id"]), await ulabel(d["seller_id"])
    cur = d["currency"]
    text = build_contract(d, buyer, seller, FEE, AUTO_H, fmt(d["amount"], cur),
                          fmt(d["fee"], cur), fmt(d["amount"] + d["fee"], cur))
    doc = BufferedInputFile(text.encode("utf-8"), filename=f"safedeal_{d['id']}.txt")
    for uid in (d["buyer_id"], d["seller_id"]):
        try:
            await bot.send_document(uid, doc, caption=f"{e('file')} <b>Договорённость по сделке #{d['id']}</b>")
        except Exception as ex:
            logging.warning("contract send failed: %s", ex)


async def admin_card(d):
    base = await deal_text(d)
    s = d["status"]
    if s == "payment_check":
        total = fmt(d["amount"] + d["fee"], d["currency"])
        return (f"{e('bell')} <b>Проверка платежа</b>\nОжидается: <b>{total}</b>, комментарий SD{d['id']}\n\n{base}",
                kb([B("Платёж получен", "ok", f"apay:{d['id']}:1"), B("Не найден", "no", f"apay:{d['id']}:0")]))
    if s == "dispute":
        return (f"{e('megaphone')} <b>Спор</b> (открыл {h(await ulabel(d['dispute_by']))})\n"
                f"Причина: {h(d['dispute_reason'] or '—')}\n\n{base}",
                kb([B("Выплатить исполнителю", "send_money", f"ares:{d['id']}:s")],
                   [B("Вернуть покупателю", "recv_money", f"ares:{d['id']}:b")]))
    if s == "payout_wait":
        who = "исполнителю" if d["payout_to"] == d["seller_id"] else "покупателю (возврат)"
        return (f"{e('wallet')} <b>Выплата {who}</b>: {fmt(d['payout_amount'], d['currency'])}\n"
                f"Реквизиты: <code>{h(d['payout_details'] or '')}</code>\n\n{base}",
                kb([B("Выплачено", "ok", f"apaid:{d['id']}")]))
    return base, None


async def deal_event_notification_loop(bot: Bot):
    while True:
        await asyncio.sleep(3)
        if not ADMINS:
            continue
        try:
            for target_id in await report_targets():
                events = await db.fetch(
                    "SELECT e.id event_id,e.event_type,e.from_status,e.to_status,e.actor_id,e.created event_created,"
                    "d.id,d.title,d.amount,d.fee,d.currency,d.buyer_id,d.seller_id "
                    "FROM deal_events e JOIN deals d ON d.id=e.deal_id "
                    "LEFT JOIN deal_event_notifications n ON n.event_id=e.id AND n.admin_id=? "
                    "WHERE e.event_type IN ('created','status_changed') AND n.event_id IS NULL "
                    "ORDER BY e.id LIMIT 50",
                    (target_id,),
                )
                for event in events:
                    occurred = time.strftime("%d.%m.%Y %H:%M UTC", time.gmtime(event["event_created"]))
                    if event["event_type"] == "created":
                        change = "Создана новая сделка"
                    else:
                        previous = STATUS.get(event["from_status"], event["from_status"])
                        current = STATUS.get(event["to_status"], event["to_status"])
                        change = f"Статус: <b>{h(previous)}</b> → <b>{h(current)}</b>"
                    buyer = await ulabel(event["buyer_id"]) if event["buyer_id"] else "ещё не присоединился"
                    seller = await ulabel(event["seller_id"]) if event["seller_id"] else "—"
                    actor = await ulabel(event["actor_id"]) if event["actor_id"] else "автоматически"
                    text = (
                        f"📋 <b>Событие по сделке #{event['id']}</b>\n"
                        f"{change}\n"
                        f"Время: {occurred}\n"
                        f"Предмет: {h(event['title'][:200])}\n"
                        f"Сумма: <b>{fmt(event['amount'], event['currency'])}</b> "
                        f"(комиссия {fmt(event['fee'], event['currency'])})\n"
                        f"Покупатель: {h(buyer)}\n"
                        f"Исполнитель: {h(seller)}\n"
                        f"Действие: {h(actor)}"
                    )
                    try:
                        await bot.send_message(target_id, text)
                    except Exception:
                        logging.exception(
                            "deal event notification failed: event=%s target=%s",
                            event["event_id"],
                            target_id,
                        )
                        continue
                    await db.execute(
                        "INSERT OR IGNORE INTO deal_event_notifications(event_id,admin_id,sent_at) "
                        "VALUES(?,?,?)",
                        (event["event_id"], target_id, int(time.time())),
                    )
        except Exception:
            logging.exception("deal event notification loop failed")


# ---------- старт и меню ----------
GATE = (
    f"{e('lock')} <b>SAFEDEAL</b>\n\n"
    f"Сервис только для совершеннолетних. Нажимая кнопку ниже, вы подтверждаете, что вам исполнилось 18 лет, "
    f"вы действуете добровольно и принимаете правила сервиса."
)


async def route(m: Message, payload: str):
    if payload.startswith("d") and payload[1:].isdigit():
        await join_page(m, int(payload[1:]), m.chat.id)
    else:
        webapp_url = os.getenv("WEBAPP_URL", "")
        if webapp_url.lower().startswith("https://"):
            await m.answer(
                "Откройте Mini App кнопкой ниже. Созданные сделки бот сохранит и пришлёт ссылку покупателю.",
                reply_markup=ReplyKeyboardMarkup(
                    keyboard=[[KeyboardButton(
                        text="Открыть SAFEDEAL",
                        web_app=WebAppInfo(url=webapp_url),
                    )]],
                    resize_keyboard=True,
                    is_persistent=True,
                ),
            )
        await m.answer(MENU_TEXT, reply_markup=menu_kb())


@r.message(F.web_app_data)
async def webapp_data(m: Message, bot: Bot):
    await touch(m.from_user)
    user = await db.fetch("SELECT age_ok FROM users WHERE id=?", (m.from_user.id,), one=True)
    if not user or not user["age_ok"]:
        await m.answer("Сначала подтвердите возраст и правила через /start.")
        return
    try:
        data = json.loads(m.web_app_data.data)
        if data.get("action") != "createDeal":
            raise ValueError("Неизвестное действие")
        title = str(data.get("title", "")).strip()[:300]
        currency = str(data.get("currency", "")).upper()
        amount_value = Decimal(str(data.get("amount", "")).replace(",", ".").replace(" ", ""))
        if not title or currency not in CURS or amount_value <= 0 or amount_value > 1_000_000:
            raise ValueError("Проверьте предмет сделки, сумму и валюту")
        amount = int((amount_value * 100).quantize(Decimal(1), ROUND_HALF_UP))
    except (TypeError, ValueError, InvalidOperation, json.JSONDecodeError):
        await m.answer("Не удалось создать сделку. Проверьте сумму, валюту и описание, затем попробуйте снова.")
        logging.warning("Invalid Mini App create payload from user %s", m.from_user.id)
        return

    deal_id = await db.create_deal(
        buyer_id=None,
        seller_id=m.from_user.id,
        creator_id=m.from_user.id,
        title=title,
        amount=amount,
        currency=currency,
        fee=fee_of(amount),
        status="open",
        created=int(time.time()),
    )
    deal = await db.get_deal(deal_id)
    me = await bot.get_me()
    invite_url = f"https://t.me/{me.username}?start=d{deal_id}"
    await m.answer(
        f"{e('ok')} <b>Сделка #{deal_id} создана</b>\n\n{await deal_text(deal)}\n\n"
        f"Отправьте покупателю ссылку-приглашение.",
        reply_markup=kb([B("Открыть сделку", "box", f"deal:{deal_id}")],
                        [B("Скопировать приглашение", "link", url=invite_url)]),
    )


@r.message(CommandStart())
async def start(m: Message, command: CommandObject, state: FSMContext):
    await state.clear()
    await touch(m.from_user)
    u = await db.fetch("SELECT age_ok FROM users WHERE id=?", (m.from_user.id,), one=True)
    payload = command.args or ""
    if not u["age_ok"]:
        await m.answer(GATE, reply_markup=kb([B("Мне есть 18 лет, принимаю правила", "ok", f"agree:{payload}")],
                                             [B("Читать правила", "file", "rules")]))
        return
    await route(m, payload)


@r.callback_query(F.data.startswith("agree:"))
async def agree(cb: CallbackQuery):
    await touch(cb.from_user)
    await db.execute("UPDATE users SET age_ok=1 WHERE id=?", (cb.from_user.id,))
    await cb.answer("Принято")
    await route(cb.message, cb.data.split(":", 1)[1] if ":" in cb.data else "")


@r.callback_query(F.data == "menu")
async def menu(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await show(cb, MENU_TEXT, menu_kb())
    await cb.answer()


@r.callback_query(F.data == "rules")
async def rules(cb: CallbackQuery):
    await cb.message.answer(f"{e('file')} <b>Правила сервиса</b>\n\n<pre>{h(RULES)}</pre>", reply_markup=kb([BACK("menu")]))
    await cb.answer()


# ---------- создание сделки ----------
@r.callback_query(F.data == "new")
async def new_deal(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await state.set_state(New.title)
    await show(cb, f"{e('write')} <b>Коротко опишите предмет сделки</b>\n"
                   f"Формат, длительность, условия. Не отправляйте сами материалы.", kb([BACK("menu")]))
    await cb.answer()


@r.message(New.title, F.text)
async def new_title(m: Message, state: FSMContext):
    await state.update_data(title=m.text.strip()[:300])
    await state.set_state(New.amount)
    await m.answer(f"{e('money')} <b>Введите сумму сделки</b> (например 1500 или 49.90)")


@r.message(New.amount, F.text)
async def new_amount(m: Message, state: FSMContext):
    try:
        val = Decimal(m.text.replace(",", ".").replace(" ", ""))
        if val <= 0 or val > 1_000_000:
            raise InvalidOperation
        minor = int((val * 100).quantize(Decimal(1), ROUND_HALF_UP))
    except InvalidOperation:
        await m.answer(f"{e('no')} Введите корректную сумму числом.")
        return
    await state.update_data(amount=minor)
    rows = [[B(c, "wallet", f"cur:{c}") for c in CURS[:2]], [B(c, "wallet", f"cur:{c}") for c in CURS[2:]]]
    await m.answer(f"{e('tag')} <b>Выберите валюту</b>", reply_markup=kb(*rows))


@r.callback_query(F.data.startswith("cur:"))
async def new_cur(cb: CallbackQuery, state: FSMContext, bot: Bot):
    data = await state.get_data()
    if "amount" not in data:
        await cb.answer()
        return
    cur, uid = cb.data.split(":")[1], cb.from_user.id
    buyer, seller = None, uid
    deal_id = await db.create_deal(
        buyer_id=buyer,
        seller_id=seller,
        creator_id=uid,
        title=data["title"],
        amount=data["amount"],
        currency=cur,
        fee=fee_of(data["amount"]),
        status="open",
        created=int(time.time()),
    )
    await state.clear()
    d = await db.get_deal(deal_id)
    me = await bot.get_me()
    link = f"https://t.me/{me.username}?start=d{deal_id}"
    await show(cb, f"{await deal_text(d)}\n\n{e('link')} <b>Отправьте вторую сторону эту ссылку:</b>\n<code>{link}</code>",
               await deal_kb(d, uid, me.username))
    await cb.answer("Сделка создана")


@r.callback_query(F.data.startswith("invite:"))
async def invite(cb: CallbackQuery, bot: Bot):
    me = await bot.get_me()
    await cb.message.answer(f"{e('link')} <code>https://t.me/{me.username}?start=d{cb.data.split(':')[1]}</code>")
    await cb.answer()


async def join_page(m: Message, deal_id: int, uid: int):
    d = await db.get_deal(deal_id)
    if not d or d["status"] != "open":
        await m.answer(f"{e('no')} Сделка недоступна.", reply_markup=kb([BACK("menu")]))
        return
    if d["creator_id"] == uid:
        await m.answer(await deal_text(d), reply_markup=await deal_kb(d, uid, ""))
        return
    my_role = "исполнитель" if d["buyer_id"] else "покупатель"
    await m.answer(f"{await deal_text(d)}\n\n{e('info')} Вам предлагают войти в сделку как <b>{my_role}</b>. "
                   f"Нажимая «Принимаю», вы подтверждаете 18+ и согласие с правилами.",
                   reply_markup=kb([B("Принимаю условия", "ok", f"join:{deal_id}")], [B("Правила", "file", "rules")]))


@r.callback_query(F.data.startswith("join:"))
async def join(cb: CallbackQuery, bot: Bot):
    await touch(cb.from_user)
    d = await db.get_deal(int(cb.data.split(":")[1]))
    uid = cb.from_user.id
    if not d or d["status"] != "open" or d["creator_id"] == uid:
        await cb.answer("Сделка недоступна", show_alert=True)
        return
    field = "seller_id" if d["buyer_id"] else "buyer_id"
    await db.update_deal(d["id"], actor_id=uid, **{field: uid}, status="awaiting_payment")
    d = await db.get_deal(d["id"])
    await send_contract(bot, d)
    me = await bot.get_me()
    await safe_send(bot, d["creator_id"], f"{e('party')} Вторая сторона присоединилась.\n\n{await deal_text(d)}",
                    await deal_kb(d, d["creator_id"], me.username))
    await show(cb, f"{e('party')} Вы в сделке.\n\n{await deal_text(d)}", await deal_kb(d, uid, me.username))
    await cb.answer()


# ---------- мои сделки ----------
@r.callback_query(F.data == "my")
async def my(cb: CallbackQuery):
    uid = cb.from_user.id
    rows = await db.fetch("SELECT * FROM deals WHERE buyer_id=? OR seller_id=? OR creator_id=? ORDER BY id DESC LIMIT 15",
                          (uid, uid, uid))
    if not rows:
        await show(cb, f"{e('box')} У вас пока нет сделок.", kb([B("Создать сделку", "write", "new")], [BACK("menu")]))
    else:
        btns = [[B(f"#{d['id']} · {fmt(d['amount'], d['currency'])} · {STATUS[d['status']]}", "box", f"deal:{d['id']}")] for d in rows]
        await show(cb, f"{e('box')} <b>Ваши сделки</b>", kb(*btns, [BACK("menu")]))
    await cb.answer()


async def party_deal(cb: CallbackQuery):
    d = await db.get_deal(int(cb.data.split(":")[1]))
    uid = cb.from_user.id
    if not d or uid not in (d["buyer_id"], d["seller_id"], d["creator_id"]) and uid not in ADMINS:
        await cb.answer("Нет доступа", show_alert=True)
        return None
    return d


@r.callback_query(F.data.startswith("deal:"))
async def deal_view(cb: CallbackQuery, bot: Bot):
    d = await party_deal(cb)
    if d:
        me = await bot.get_me()
        await show(cb, await deal_text(d), await deal_kb(d, cb.from_user.id, me.username))
        await cb.answer()


@r.callback_query(F.data.startswith("contract:"))
async def contract_cb(cb: CallbackQuery):
    d = await party_deal(cb)
    if d:
        cur = d["currency"]
        text = build_contract(d, await ulabel(d["buyer_id"]), await ulabel(d["seller_id"]), FEE, AUTO_H,
                              fmt(d["amount"], cur), fmt(d["fee"], cur), fmt(d["amount"] + d["fee"], cur))
        await cb.message.answer_document(BufferedInputFile(text.encode(), filename=f"safedeal_{d['id']}.txt"))
        await cb.answer()


@r.callback_query(F.data.startswith("cancel:"))
async def cancel(cb: CallbackQuery, bot: Bot):
    d = await party_deal(cb)
    if d and d["status"] in ("open", "awaiting_payment"):
        await db.update_deal(d["id"], actor_id=cb.from_user.id, status="cancelled")
        for u in {d["buyer_id"], d["seller_id"]} - {None, cb.from_user.id}:
            await safe_send(bot, u, f"{e('no')} Сделка #{d['id']} отменена второй стороной.")
        await show(cb, f"{e('no')} Сделка #{d['id']} отменена.", kb([BACK("my")]))
    await cb.answer()


# ---------- оплата ----------
@r.callback_query(F.data.startswith("pay:"))
async def pay(cb: CallbackQuery):
    d = await party_deal(cb)
    if not d or d["buyer_id"] != cb.from_user.id or d["status"] != "awaiting_payment":
        await cb.answer()
        return
    cur = d["currency"]
    await show(cb,
               f"{e('send_money')} <b>Оплата сделки #{d['id']}</b>\n\n"
               f"Сумма к оплате: <b>{fmt(d['amount'] + d['fee'], cur)}</b>\n"
               f"Способ: {PAY_NOTE[cur]}\nРеквизиты: <code>{h(PAY[cur])}</code>\n"
               f"Комментарий к платежу: <code>SD{d['id']}</code>\n\n"
               f"{e('info')} Переводите точную сумму. После оплаты нажмите кнопку ниже.",
               kb([B("Я оплатил", "ok", f"paid:{d['id']}")], [BACK(f"deal:{d['id']}")]))
    await cb.answer()


@r.callback_query(F.data.startswith("paid:"))
async def paid(cb: CallbackQuery, state: FSMContext):
    d = await party_deal(cb)
    if d and d["buyer_id"] == cb.from_user.id and d["status"] == "awaiting_payment":
        await state.set_state(Proof.wait)
        await state.update_data(deal_id=d["id"])
        await cb.message.answer(f"{e('photo')} Отправьте скриншот чека или хэш транзакции (TXID) одним сообщением.")
    await cb.answer()


@r.message(Proof.wait)
async def proof(m: Message, state: FSMContext, bot: Bot):
    deal_id = (await state.get_data())["deal_id"]
    await state.clear()
    d = await db.get_deal(deal_id)
    if not d or d["status"] != "awaiting_payment":
        return
    await db.update_deal(deal_id, actor_id=m.from_user.id, status="payment_check")
    d = await db.get_deal(deal_id)
    caption = (
        f"🧾 Подтверждение оплаты по сделке #{deal_id}\n"
        f"Статус: {STATUS['payment_check']}"
    )
    has_caption = any((m.photo, m.document, m.video, m.animation, m.audio))
    for target_id in await report_targets():
        try:
            if has_caption:
                await bot.copy_message(
                    target_id,
                    m.chat.id,
                    m.message_id,
                    caption=caption,
                )
            else:
                await bot.send_message(target_id, caption)
                await bot.copy_message(target_id, m.chat.id, m.message_id)
        except Exception:
            logging.exception(
                "payment proof delivery failed: deal=%s target=%s",
                deal_id,
                target_id,
            )
    text, markup = await admin_card(d)
    await notify_admins(bot, text, markup)
    await m.answer(f"{e('clock')} Платёж отправлен на проверку. Мы сообщим, когда он будет подтверждён.",
                   reply_markup=kb([BACK(f"deal:{deal_id}")]))


@r.callback_query(F.data.startswith("apay:"))
async def apay(cb: CallbackQuery, bot: Bot):
    if cb.from_user.id not in ADMINS:
        return await cb.answer()
    _, did, ok = cb.data.split(":")
    d = await db.get_deal(int(did))
    if not d or d["status"] != "payment_check":
        return await cb.answer("Уже обработано", show_alert=True)
    me = await bot.get_me()
    if ok == "1":
        await db.update_deal(d["id"], actor_id=cb.from_user.id, status="funded", funded=int(time.time()))
        d = await db.get_deal(d["id"])
        await safe_send(bot, d["buyer_id"], f"{e('ok')} Платёж по сделке #{d['id']} подтверждён. Деньги в защите.",
                        await deal_kb(d, d["buyer_id"], me.username))
        await safe_send(bot, d["seller_id"], f"{e('ok')} Сделка #{d['id']} оплачена и защищена. Можно приступать. "
                        f"После выполнения нажмите «Услуга оказана».", await deal_kb(d, d["seller_id"], me.username))
        await cb.message.edit_text(f"{e('ok')} Сделка #{d['id']}: платёж подтверждён.")
    else:
        await db.update_deal(d["id"], actor_id=cb.from_user.id, status="awaiting_payment")
        await safe_send(bot, d["buyer_id"], f"{e('no')} Платёж по сделке #{d['id']} не найден. Проверьте и отправьте подтверждение снова.",
                        kb([B("Оплатить", "send_money", f"pay:{d['id']}")]))
        await cb.message.edit_text(f"{e('no')} Сделка #{d['id']}: платёж отклонён.")
    await cb.answer()


# ---------- выполнение, подтверждение, споры ----------
@r.callback_query(F.data.startswith("ok:"))
async def confirm(cb: CallbackQuery, bot: Bot):
    d = await party_deal(cb)
    if not d or d["status"] not in ("funded", "delivered"):
        return await cb.answer("Сейчас подтвердить нельзя", show_alert=True)
    uid = cb.from_user.id
    if uid not in (d["buyer_id"], d["seller_id"]):
        return await cb.answer("Нет доступа", show_alert=True)

    field = "buyer_confirmed" if uid == d["buyer_id"] else "seller_confirmed"
    if d[field]:
        return await cb.answer("Вы уже подтвердили выполнение")

    await db.update_deal(d["id"], actor_id=uid, **{field: 1})
    d = await db.get_deal(d["id"])
    if d["buyer_confirmed"] and d["seller_confirmed"]:
        await release(bot, d["id"], "seller", actor_id=uid)
        await show(cb, f"{e('party')} Спасибо! Выплата исполнителю запущена.", kb([BACK("my")]))
        return await cb.answer("Подтверждение получено")

    if d["status"] == "funded":
        await db.update_deal(d["id"], actor_id=uid, status="delivered", deadline=int(time.time()) + AUTO_H * 3600)
        d = await db.get_deal(d["id"])

    me = await bot.get_me()
    other = d["seller_id"] if uid == d["buyer_id"] else d["buyer_id"]
    await safe_send(bot, other,
                    f"{e('bell')} Вторая сторона подтвердила выполнение сделки #{d['id']}.\n"
                    f"Подтвердите выполнение с вашей стороны.",
                    await deal_kb(d, other, me.username))
    await show(cb, f"{e('clock')} Подтверждение сохранено. Ожидаем вторую сторону.",
              kb([BACK(f"deal:{d['id']}")]))
    await cb.answer("Подтверждение сохранено")


@r.callback_query(F.data.startswith("disp:"))
async def disp(cb: CallbackQuery, state: FSMContext):
    d = await party_deal(cb)
    if d and cb.from_user.id in (d["buyer_id"], d["seller_id"]) and d["status"] in ("funded", "delivered"):
        await state.set_state(Disp.reason)
        await state.update_data(deal_id=d["id"])
        await cb.message.answer(f"{e('write')} Опишите причину спора одним сообщением. Арбитр свяжется с обеими сторонами.")
    await cb.answer()


@r.message(Disp.reason, F.text)
async def disp_reason(m: Message, state: FSMContext, bot: Bot):
    deal_id = (await state.get_data())["deal_id"]
    await state.clear()
    d = await db.get_deal(deal_id)
    if not d or d["status"] not in ("funded", "delivered"):
        return
    await db.update_deal(deal_id, actor_id=m.from_user.id, status="dispute", dispute_by=m.from_user.id, dispute_reason=m.text[:1000])
    d = await db.get_deal(deal_id)
    other = d["seller_id"] if m.from_user.id == d["buyer_id"] else d["buyer_id"]
    await safe_send(bot, other, f"{e('megaphone')} По сделке #{deal_id} открыт спор. Подготовьте доказательства, арбитр свяжется с вами.")
    text, markup = await admin_card(d)
    await notify_admins(bot, text, markup)
    await m.answer(f"{e('megaphone')} Спор открыт. Сделка заморожена до решения арбитра.", reply_markup=kb([BACK("my")]))


async def release(bot: Bot, deal_id: int, to: str, auto: bool = False, actor_id: int | None = None):
    d = await db.get_deal(deal_id)
    if not d or d["status"] not in ("delivered", "dispute"):
        return
    if to == "seller":
        uid, amount = d["seller_id"], d["amount"]
    else:
        uid, amount = d["buyer_id"], d["amount"] + d["fee"]
    await db.update_deal(deal_id, actor_id=actor_id, status="payout_details", result="released" if to == "seller" else "refunded",
                         payout_to=uid, payout_amount=amount)
    what = "Выплата" if to == "seller" else "Возврат"
    prefix = "Срок подтверждения истёк, сделка закрыта автоматически. " if auto else ""
    await safe_send(bot, uid, f"{e('party')} {prefix}{what} по сделке #{deal_id}: <b>{fmt(amount, d['currency'])}</b>.\n"
                    f"Укажите реквизиты для получения.", kb([B("Указать реквизиты", "wallet", f"payout:{deal_id}")]))
    other = d["buyer_id"] if uid == d["seller_id"] else d["seller_id"]
    await safe_send(bot, other, f"{e('info')} Сделка #{deal_id} завершена: {'выплата исполнителю' if to == 'seller' else 'возврат покупателю'}.")


@r.callback_query(F.data.startswith("ares:"))
async def ares(cb: CallbackQuery, bot: Bot):
    if cb.from_user.id not in ADMINS:
        return await cb.answer()
    _, did, who = cb.data.split(":")
    d = await db.get_deal(int(did))
    if not d or d["status"] != "dispute":
        return await cb.answer("Уже обработано", show_alert=True)
    await release(bot, d["id"], "seller" if who == "s" else "buyer", actor_id=cb.from_user.id)
    await cb.message.edit_text(f"{e('ok')} Спор по сделке #{d['id']} решён: {'исполнителю' if who == 's' else 'покупателю'}.")
    await cb.answer()


# ---------- выплаты ----------
@r.callback_query(F.data.startswith("payout:"))
async def payout(cb: CallbackQuery, state: FSMContext):
    d = await party_deal(cb)
    if d and d["payout_to"] == cb.from_user.id and d["status"] == "payout_details":
        hint = {"RUB": "номер карты и банк", "UAH": "номер карты и банк", "USD": "адрес USDT TRC20", "USDT": "адрес USDT TRC20"}[d["currency"]]
        await state.set_state(Payout.details)
        await state.update_data(deal_id=d["id"])
        await cb.message.answer(f"{e('wallet')} Отправьте одним сообщением: {hint}. Проверьте внимательно, ошибка в реквизитах необратима.")
    await cb.answer()


@r.message(Payout.details, F.text)
async def payout_details(m: Message, state: FSMContext, bot: Bot):
    deal_id = (await state.get_data())["deal_id"]
    await state.clear()
    d = await db.get_deal(deal_id)
    if not d or d["status"] != "payout_details" or d["payout_to"] != m.from_user.id:
        return
    await db.update_deal(deal_id, actor_id=m.from_user.id, payout_details=m.text[:300], status="payout_wait")
    d = await db.get_deal(deal_id)
    text, markup = await admin_card(d)
    await notify_admins(bot, text, markup)
    await m.answer(f"{e('clock')} Реквизиты получены. Выплата в обработке.", reply_markup=kb([BACK("my")]))


@r.callback_query(F.data.startswith("apaid:"))
async def apaid(cb: CallbackQuery, bot: Bot):
    if cb.from_user.id not in ADMINS:
        return await cb.answer()
    d = await db.get_deal(int(cb.data.split(":")[1]))
    if not d or d["status"] != "payout_wait":
        return await cb.answer("Уже обработано", show_alert=True)
    await db.update_deal(d["id"], actor_id=cb.from_user.id, status="closed")
    await safe_send(bot, d["payout_to"], f"{e('party')} Выплата по сделке #{d['id']} отправлена: <b>{fmt(d['payout_amount'], d['currency'])}</b>. Спасибо, что пользуетесь SAFEDEAL!")
    await cb.message.edit_text(f"{e('ok')} Сделка #{d['id']} закрыта, выплата отмечена.")
    await cb.answer()


# ---------- админка ----------
@r.message(Command("setreports"))
async def set_reports(m: Message, bot: Bot):
    if m.from_user.id not in ADMINS:
        return
    if m.chat.type not in ("group", "supergroup"):
        await m.answer("Добавьте бота в закрытую группу отчётов и выполните там /setreports.")
        return

    previous = await db.get_setting("reports_chat_id")
    await db.set_setting("reports_chat_id", str(m.chat.id))
    try:
        await bot.send_message(
            m.chat.id,
            "✅ SAFEDEAL подключён к этому чату. Сводки, карточки проверки и подтверждения оплаты будут приходить сюда.",
        )
    except Exception:
        if previous is None:
            await db.delete_setting("reports_chat_id")
        else:
            await db.set_setting("reports_chat_id", previous)
        logging.exception("could not configure reports chat %s", m.chat.id)
        await safe_send(
            bot,
            m.from_user.id,
            "Не удалось отправить сообщение в группу. Проверьте, что бот добавлен и ему разрешено писать.",
        )


@r.message(Command("unsetreports"))
async def unset_reports(m: Message):
    if m.from_user.id not in ADMINS:
        return
    await db.delete_setting("reports_chat_id")
    await m.answer("Чат отчётов отключён. Уведомления снова будут отправляться администраторам лично.")


@r.message(Command("admin"))
async def admin(m: Message):
    if m.from_user.id not in ADMINS:
        return
    rows = await db.fetch("SELECT status, COUNT(*) c FROM deals GROUP BY status")
    stats = "\n".join(f"• {STATUS[x['status']]}: <b>{x['c']}</b>" for x in rows) or "Сделок пока нет."
    users = (await db.fetch("SELECT COUNT(*) c FROM users", one=True))["c"]
    reports_chat = await report_chat_id()
    reports_status = f"Чат отчётов: <code>{reports_chat}</code>" if reports_chat else "Чат отчётов не настроен."
    await m.answer(f"{e('stats')} <b>Админ-панель</b>\n\nПользователей: <b>{users}</b>\n{stats}\n\n{reports_status}",
                   reply_markup=kb([B("Показать задачи", "bell", "adm:pending")]))


@r.callback_query(F.data == "adm:pending")
async def adm_pending(cb: CallbackQuery):
    if cb.from_user.id not in ADMINS:
        return await cb.answer()
    rows = await db.fetch("SELECT * FROM deals WHERE status IN ('payment_check','dispute','payout_wait') ORDER BY id")
    if not rows:
        await cb.message.answer(f"{e('ok')} Задач нет.")
    for d in rows:
        text, markup = await admin_card(d)
        await cb.message.answer(text, reply_markup=markup)
    await cb.answer()


# ---------- автозавершение ----------
async def auto_release_loop(bot: Bot):
    while True:
        await asyncio.sleep(60)
        try:
            rows = await db.fetch("SELECT id FROM deals WHERE status='delivered' AND deadline<?", (int(time.time()),))
            for x in rows:
                await release(bot, x["id"], "seller", auto=True)
        except Exception:
            logging.exception("auto release failed")


async def main():
    logging.basicConfig(level=logging.INFO)
    if not TOKEN:
        raise SystemExit("Укажите BOT_TOKEN в .env")
    await db.init()
    bot = Bot(TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.include_router(r)
    await web_app.start_web_app(bot)
    asyncio.create_task(auto_release_loop(bot))
    asyncio.create_task(deal_event_notification_loop(bot))
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
