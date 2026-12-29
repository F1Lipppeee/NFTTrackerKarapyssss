import asyncio
import hashlib
import hmac
import json
import logging
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qsl

import uvicorn
from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import bot as tg
import config
import database as db
from parser import GiftParser

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("main")
STATIC_DIR = Path(__file__).parent / "static"
INDEX = STATIC_DIR / "index.html"


def validate_init_data(init_data: str, token: str) -> dict | None:
    try:
        data = dict(parse_qsl(init_data, keep_blank_values=True, strict_parsing=True))
        received = data.pop("hash")
        check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
        secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
        expected = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected.encode(), received.encode()):
            return None
        if time.time() - int(data["auth_date"]) > config.INIT_DATA_MAX_AGE:
            return None
        return json.loads(data["user"])
    except (KeyError, ValueError):
        return None


async def current_user(authorization: str = Header(default="")) -> dict:
    scheme, _, init_data = authorization.partition(" ")
    tg_user = validate_init_data(init_data, config.BOT_TOKEN) if scheme == "tma" else None
    if not tg_user:
        raise HTTPException(401, "Откройте приложение из Telegram заново")
    return await db.ensure_user(tg_user["id"], tg_user.get("username"))


def mask_num(num: int) -> str:
    s = str(num)
    if len(s) <= 2:
        return "*" * len(s)
    if len(s) == 3:
        return s[0] + "**"
    return s[:2] + "*" * (len(s) - 2)


def public_lot(lot: dict, user: dict) -> dict:
    """Полный номер, картинка, username и ссылка t.me/nft отдаются только победителю захвата с доступом."""
    mine = lot["claimed_by"] == user["id"]
    unlocked = mine and db.has_access(user)
    keys = ("id", "slug", "title", "model", "model_rarity", "backdrop", "backdrop_rarity",
            "symbol", "symbol_rarity", "created_at")
    out = {k: lot[k] for k in keys}
    out["state"] = "mine" if mine else "taken" if lot["claimed_by"] else "available"
    if unlocked:
        out["num"] = lot["num"]
        out["image"] = lot["image"]
        out["owner_username"] = lot["owner_username"]
        out["owner_name"] = lot["owner_name"]
        out["username"] = lot["owner_username"]
        out["nft_url"] = f"https://t.me/nft/{lot['slug']}-{lot['num']}"
        out["contacted"] = lot["contacted_at"] is not None
        out["expires_at"] = lot["claimed_at"] + config.CLAIM_TTL
    else:
        out["num"] = mask_num(lot["num"])
        out["image"] = None
        out["owner_username"] = None
        out["owner_name"] = None
        out["username"] = None
        out["nft_url"] = None
        if mine:
            out["contacted"] = lot["contacted_at"] is not None
            out["expires_at"] = lot["claimed_at"] + config.CLAIM_TTL
    return out


async def forever(name: str, factory) -> None:
    """Перезапускает фоновую задачу, если она упала."""
    while True:
        try:
            await factory()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("задача %s упала", name)
        await asyncio.sleep(5)


@asynccontextmanager
async def lifespan(app: FastAPI):
    await db.init()
    app.state.bot = Bot(config.BOT_TOKEN)
    dp = await tg.setup(app.state.bot)
    pending: set[asyncio.Task] = set()

    async def on_new_lot(lot: dict) -> None:
        task = asyncio.create_task(tg.send_alerts(app.state.bot, lot))  # не тормозим парсер
        pending.add(task)
        task.add_done_callback(pending.discard)

    async def releaser() -> None:
        while True:
            await db.release_expired()
            await asyncio.sleep(5)

    async def polling() -> None:
        await app.state.bot.delete_webhook()
        await dp.start_polling(app.state.bot, handle_signals=False, close_bot_session=False)

    jobs = [
        asyncio.create_task(forever("polling", polling)),
        asyncio.create_task(forever("parser", GiftParser(on_new_lot).run)),
        asyncio.create_task(forever("releaser", releaser)),
    ]
    try:
        yield
    finally:
        for job in [*jobs, *pending]:
            job.cancel()
        await asyncio.gather(*jobs, *pending, return_exceptions=True)
        await app.state.bot.session.close()
        await db.close()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/")
async def index():
    return FileResponse(INDEX, headers={"Cache-Control": "no-cache"})


@app.get("/health")
async def health_check():
    return {"status": "ok"}


@app.get("/healthz")
async def health():
    return {"ok": True}


@app.get("/api/me")
async def me(user: dict = Depends(current_user)):
    return {
        "trial_until": user["trial_until"],
        "sub_until": user["sub_until"],
        "access": db.has_access(user),
        "price": config.SUB_PRICE_STARS,
        "server_time": int(time.time()),
        "today": await db.count_today(),
        "collections": [
            {"slug": s, **config.COLLECTION_META.get(s, {"title": s, "icon": "🎁", "color": "#E8EDEB"})}
            for s in config.COLLECTIONS
        ],
    }


@app.get("/api/lots")
async def lots(collection: str = "", q: str = "", user: dict = Depends(current_user)):
    cleaned_q = q.strip()[:64]
    if cleaned_q.lstrip("#").isdigit():
        return {"lots": [], "today": await db.count_today()}
    rows = await db.list_lots(collection, cleaned_q)
    return {"lots": [public_lot(r, user) for r in rows], "today": await db.count_today()}


@app.get("/api/lots/{lot_id}")
async def lot_details(lot_id: int, user: dict = Depends(current_user)):
    lot = await db.get_lot(lot_id)
    if not lot:
        raise HTTPException(404, "Лот не найден")
    return public_lot(lot, user)


@app.post("/api/lots/{lot_id}/claim")
async def claim(lot_id: int, user: dict = Depends(current_user)):
    if not db.has_access(user):
        raise HTTPException(402, "Триал закончился — оформите подписку")
    won = await db.claim_lot(lot_id, user["id"])
    lot = await db.get_lot(lot_id)
    if not lot:
        raise HTTPException(404, "Лот не найден")
    if not won and lot["claimed_by"] != user["id"]:
        if lot["claimed_by"]:
            raise HTTPException(409, "Забрали раньше вас")
        raise HTTPException(429, f"Сначала напишите по уже захваченным лотам (максимум {config.MAX_PENDING_CLAIMS})")
    return public_lot(lot, user)


@app.post("/api/lots/{lot_id}/contact")
async def contact(lot_id: int, user: dict = Depends(current_user)):
    if not db.has_access(user):
        raise HTTPException(402, "Триал закончился — оформите подписку")
    if not await db.mark_contacted(lot_id, user["id"]):
        raise HTTPException(409, "Время захвата истекло")
    return public_lot(await db.get_lot(lot_id), user)


class SubscriptionIn(BaseModel):
    collection: str = ""
    backdrop: str = Field(default="", max_length=40)
    max_rarity: float | None = Field(default=None, gt=0, le=100)


@app.get("/api/subscriptions")
async def subscriptions(user: dict = Depends(current_user)):
    return await db.list_subscriptions(user["id"])


@app.post("/api/subscriptions")
async def add_subscription(body: SubscriptionIn, user: dict = Depends(current_user)):
    if body.collection and body.collection not in config.COLLECTIONS:
        raise HTTPException(400, "Неизвестная коллекция")
    if len(await db.list_subscriptions(user["id"])) >= 20:
        raise HTTPException(400, "Не больше 20 схем")
    await db.add_subscription(user["id"], body.collection, body.backdrop.strip(), body.max_rarity)
    return await db.list_subscriptions(user["id"])


@app.delete("/api/subscriptions/{sub_id}")
async def remove_subscription(sub_id: int, user: dict = Depends(current_user)):
    await db.delete_subscription(user["id"], sub_id)
    return await db.list_subscriptions(user["id"])


@app.post("/api/subscribe")
async def subscribe(user: dict = Depends(current_user)):
    try:
        await tg.send_subscription_invoice(app.state.bot, user["id"])
    except TelegramAPIError:
        raise HTTPException(409, "Откройте чат с ботом, нажмите Start и повторите")
    return {"ok": True}


if __name__ == "__main__":
    if not config.BOT_TOKEN or not config.WEBAPP_URL.startswith("https://"):
        sys.exit("Задайте BOT_TOKEN и WEBAPP_URL (https://...)")
    uvicorn.run(app, host="0.0.0.0", port=config.PORT)
