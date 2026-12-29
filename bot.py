import asyncio
import html
import logging
import time

from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter
from aiogram.filters import Command, CommandStart
from aiogram.types import (InlineKeyboardButton, InlineKeyboardMarkup, LabeledPrice,
                           MenuButtonWebApp, Message, PreCheckoutQuery, WebAppInfo)

import config
import database as db

log = logging.getLogger("bot")
router = Router()
PAYLOAD = "sub_30d"


def open_app_kb(text: str = "Открыть радар", query: str = "") -> InlineKeyboardMarkup:
    url = f"{config.WEBAPP_URL}/{query}"
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=text, web_app=WebAppInfo(url=url))]])


@router.message(CommandStart())
async def start(message: Message) -> None:
    await message.answer(
        "Радар новых NFT-подарков. При первом входе в приложение — 24 часа бесплатно.",
        reply_markup=open_app_kb(),
    )


@router.message(Command("paysupport"))
async def pay_support(message: Message) -> None:
    await message.answer("Вопросы по оплате: опишите проблему ответным сообщением владельцу бота. "
                         "Возврат Stars рассматривается по запросу.")


@router.message(Command("terms"))
async def terms(message: Message) -> None:
    await message.answer(f"Подписка на 30 дней стоит {config.SUB_PRICE_STARS} ⭐. Сервис показывает "
                         "публичные данные и не гарантирует сделку или согласие владельца продать подарок.")


async def send_subscription_invoice(bot: Bot, user_id: int) -> None:
    await bot.send_invoice(
        chat_id=user_id,
        title="Gift Sniper — 30 дней",
        description="Захват лотов и уведомления на 30 дней",
        payload=PAYLOAD,
        currency="XTR",
        prices=[LabeledPrice(label="30 дней", amount=config.SUB_PRICE_STARS)],
        provider_token="",
    )


@router.pre_checkout_query()
async def pre_checkout(query: PreCheckoutQuery) -> None:
    ok = (query.invoice_payload == PAYLOAD and query.currency == "XTR"
          and query.total_amount == config.SUB_PRICE_STARS)
    await query.answer(ok=ok, error_message=None if ok else "Счёт устарел, запросите новый.")


@router.message(F.successful_payment)
async def paid(message: Message) -> None:
    payment = message.successful_payment
    until = await db.add_payment(message.from_user.id, message.from_user.username,
                                 payment.telegram_payment_charge_id, payment.total_amount)
    date = time.strftime("%d.%m.%Y", time.gmtime(until))
    await message.answer(f"Оплата получена. Доступ до {date}.", reply_markup=open_app_kb())


async def send_alerts(bot: Bot, lot: dict) -> None:
    text = (f"🎯 <b>{html.escape(lot['title'])} #{lot['num']}</b>\n"
            f"Model: {html.escape(lot['model'])}\n"
            f"Backdrop: {html.escape(lot['backdrop'])}"
            + (f" ({lot['backdrop_rarity']}%)" if lot["backdrop_rarity"] is not None else "")
            + f"\nSymbol: {html.escape(lot['symbol'])}")
    keyboard = open_app_kb("Забрать лот", f"?lot={lot['id']}")
    for user_id in await db.matching_users(lot):
        for _ in range(2):
            try:
                await bot.send_message(user_id, text, parse_mode="HTML", reply_markup=keyboard)
                break
            except TelegramRetryAfter as e:
                await asyncio.sleep(e.retry_after)
            except TelegramAPIError as e:
                log.info("алерт %s не доставлен: %s", user_id, e)
                break
        await asyncio.sleep(0.05)


async def setup(bot: Bot) -> Dispatcher:
    dp = Dispatcher()
    dp.include_router(router)
    await bot.set_chat_menu_button(
        menu_button=MenuButtonWebApp(text="Радар", web_app=WebAppInfo(url=config.WEBAPP_URL)))
    return dp
