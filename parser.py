import asyncio
import logging
import random
import re
from typing import Awaitable, Callable
from urllib.parse import urlparse

import aiohttp
from bs4 import BeautifulSoup

import config
import database as db

log = logging.getLogger("parser")

USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,31}$")
RARITY_RE = re.compile(r"\s*([\d]+(?:[.,]\d+)?)\s*%\s*$")


class Unavailable(Exception):
    """Сеть/лимиты: страницу нельзя считать отсутствующей."""


def _split_trait(text: str) -> tuple[str, float | None]:
    match = RARITY_RE.search(text)
    if not match:
        return text.strip(), None
    return text[: match.start()].strip(), float(match.group(1).replace(",", "."))


def _username_from(cell) -> str | None:
    for a in cell.find_all("a", href=True):
        url = urlparse(a["href"])
        if url.scheme in ("http", "https") and url.netloc in ("t.me", "telegram.me"):
            name = url.path.strip("/")
            if USERNAME_RE.match(name):
                return name
    return None


def parse_gift(html: str, slug: str, num: int) -> dict | None:
    """None — страницы подарка нет. owner_username=None — профиль скрыт."""
    soup = BeautifulSoup(html, "html.parser")
    rows = {}
    for tr in soup.find_all("tr"):
        th, td = tr.find("th"), tr.find("td")
        if th and td:
            rows[th.get_text(strip=True).lower()] = td
    if "model" not in rows:
        return None

    def meta(prop: str) -> str:
        tag = soup.find("meta", property=prop)
        return (tag.get("content") or "").strip() if tag else ""

    title = re.sub(r"\s*#\s*\d+\s*$", "", meta("og:title")) or re.sub(r"(?<=[a-z])(?=[A-Z])", " ", slug)
    lot = {
        "slug": slug,
        "num": num,
        "title": title,
        "image": f"https://nft.fragment.com/gift/{slug.lower()}-{num}.medium.jpg",
        "owner_username": None,
        "owner_name": None,
    }
    for key in ("model", "backdrop", "symbol"):
        cell = rows.get(key)
        lot[key], lot[f"{key}_rarity"] = _split_trait(cell.get_text(" ", strip=True)) if cell else ("", None)

    owner = rows.get("owner")
    if owner:
        lot["owner_username"] = _username_from(owner)
        lot["owner_name"] = owner.get_text(" ", strip=True)
    return lot


class GiftParser:
    def __init__(self, on_new_lot: Callable[[dict], Awaitable[None]]):
        self.on_new_lot = on_new_lot
        self.session: aiohttp.ClientSession | None = None

    async def fetch(self, slug: str, num: int) -> dict | None:
        headers = {"User-Agent": random.choice(config.USER_AGENTS), "Accept-Language": "en-US,en;q=0.9"}
        try:
            async with self.session.get(
                f"https://t.me/nft/{slug}-{num}", headers=headers, allow_redirects=False
            ) as resp:
                if resp.status == 429 or resp.status >= 500:
                    raise Unavailable(f"HTTP {resp.status}")
                if resp.status != 200:
                    return None
                html = await resp.text()
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            raise Unavailable(repr(e)) from e
        return parse_gift(html, slug, num)

    async def _exists_near(self, slug: str, num: int) -> int | None:
        """Первый существующий номер из num..num+2 (сожжённые подарки дают дыры)."""
        for n in range(num, num + 3):
            found = await self.fetch(slug, n)
            await asyncio.sleep(0.3)
            if found:
                return n
        return None

    async def find_latest(self, slug: str, hint: int) -> int | None:
        """Экспоненциальный + бинарный поиск последнего выпущенного номера."""
        low = await self._exists_near(slug, 1)
        if low is None:
            return None
        high = None
        hint = max(hint, low + 1)
        found = await self._exists_near(slug, hint)
        if found:
            low, step = found, 16
            while high is None:
                probe = low + step
                found = await self._exists_near(slug, probe)
                if found:
                    low, step = found, step * 2
                else:
                    high = probe
        else:
            high = hint
        while high - low > 1:
            mid = (low + high) // 2
            found = await self._exists_near(slug, mid)
            if found and found < high:
                low = found
            else:
                high = mid
        return low

    async def _start_position(self, slug: str, hint: int) -> int:
        delay = 5
        while True:
            saved = await db.get_position(slug)
            if saved is not None:
                return saved
            try:
                latest = await self.find_latest(slug, hint)
                if latest is not None:
                    await db.set_position(slug, latest)
                    log.info("%s: последний номер %s", slug, latest)
                    return latest
                log.error("%s: страницы не найдены, проверьте slug", slug)
            except Unavailable as e:
                log.warning("%s: калибровка отложена: %s", slug, e)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 600)

    async def _handle(self, lot: dict) -> None:
        if lot["owner_username"]:
            lot_id = await db.add_lot(lot)
            if lot_id:
                lot["id"] = lot_id
                log.info("новый лот %s #%s", lot["slug"], lot["num"])
                await self.on_new_lot(lot)
        await db.set_position(lot["slug"], lot["num"])

    async def _watch(self, slug: str, hint: int) -> None:
        current = await self._start_position(slug, hint)
        misses, backoff = 0, config.CHECK_INTERVAL
        while True:
            started = asyncio.get_running_loop().time()
            try:
                lot = await self.fetch(slug, current + 1)
                if lot is None:
                    misses += 1
                    if misses % config.HOLE_PROBE_EVERY == 0:
                        for n in range(current + 2, current + 5):
                            lot = await self.fetch(slug, n)
                            if lot:
                                break
                if lot:
                    await self._handle(lot)
                    current, misses = lot["num"], 0
                backoff = config.CHECK_INTERVAL
            except Unavailable as e:
                backoff = min(backoff * 2, 60)
                log.warning("%s: %s, пауза %.0f c", slug, e, backoff)
            except Exception:
                log.exception("%s: ошибка парсера", slug)
                backoff = min(backoff * 2, 60)
            elapsed = asyncio.get_running_loop().time() - started
            await asyncio.sleep(max(0.1, backoff - elapsed))

    async def run(self) -> None:
        timeout = aiohttp.ClientTimeout(total=8)
        async with aiohttp.ClientSession(timeout=timeout) as self.session:
            await asyncio.gather(*(self._watch(s, n) for s, n in config.COLLECTIONS.items()))
