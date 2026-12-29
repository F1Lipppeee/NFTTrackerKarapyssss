import time
from datetime import datetime, timezone
from pathlib import Path

import aiosqlite

import config

_db: aiosqlite.Connection | None = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    username TEXT,
    trial_until INTEGER NOT NULL,
    sub_until INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS lots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    slug TEXT NOT NULL,
    num INTEGER NOT NULL,
    title TEXT NOT NULL,
    model TEXT, model_rarity REAL,
    backdrop TEXT, backdrop_rarity REAL,
    symbol TEXT, symbol_rarity REAL,
    image TEXT,
    owner_username TEXT NOT NULL,
    owner_name TEXT,
    status TEXT NOT NULL DEFAULT 'available',
    claimed_by INTEGER,
    claimed_at INTEGER,
    contacted_at INTEGER,
    created_at INTEGER NOT NULL,
    UNIQUE (slug, num)
);
CREATE TABLE IF NOT EXISTS subscriptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    collection TEXT NOT NULL DEFAULT '',
    backdrop TEXT NOT NULL DEFAULT '',
    max_rarity REAL,
    UNIQUE (user_id, collection, backdrop, max_rarity)
);
CREATE TABLE IF NOT EXISTS parser_state (slug TEXT PRIMARY KEY, current_num INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS payments (
    charge_id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    stars INTEGER NOT NULL,
    created_at INTEGER NOT NULL
);
"""


async def init() -> None:
    global _db
    Path(config.DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    # autocommit: каждый UPDATE атомарен сам по себе
    _db = await aiosqlite.connect(config.DB_PATH, isolation_level=None)
    _db.row_factory = aiosqlite.Row
    await _db.execute("PRAGMA journal_mode=WAL")
    await _db.executescript(SCHEMA)


async def close() -> None:
    if _db:
        await _db.close()


async def _all(sql: str, args: tuple = ()) -> list[dict]:
    async with _db.execute(sql, args) as cur:
        return [dict(r) for r in await cur.fetchall()]


async def _one(sql: str, args: tuple = ()) -> dict | None:
    rows = await _all(sql, args)
    return rows[0] if rows else None


async def _exec(sql: str, args: tuple = ()) -> int:
    async with _db.execute(sql, args) as cur:
        return cur.rowcount


# ---------- пользователи и доступ ----------

async def ensure_user(user_id: int, username: str | None) -> dict:
    await _exec(
        "INSERT INTO users (id, username, trial_until) VALUES (?, ?, ?) "
        "ON CONFLICT(id) DO UPDATE SET username = excluded.username",
        (user_id, username, int(time.time()) + config.TRIAL_SECONDS),
    )
    return await _one("SELECT * FROM users WHERE id = ?", (user_id,))


def has_access(user: dict) -> bool:
    return max(user["trial_until"], user["sub_until"]) > time.time()


async def add_payment(user_id: int, username: str | None, charge_id: str, stars: int) -> int:
    """Идемпотентно продлевает подписку, возвращает новый sub_until."""
    await ensure_user(user_id, username)
    now = int(time.time())
    inserted = await _exec(
        "INSERT OR IGNORE INTO payments VALUES (?, ?, ?, ?)", (charge_id, user_id, stars, now)
    )
    if inserted:
        await _exec(
            "UPDATE users SET sub_until = MAX(sub_until, ?) + ? WHERE id = ?",
            (now, config.SUB_SECONDS, user_id),
        )
    return (await _one("SELECT sub_until FROM users WHERE id = ?", (user_id,)))["sub_until"]


# ---------- лоты ----------

async def add_lot(lot: dict) -> int | None:
    cols = ("slug", "num", "title", "model", "model_rarity", "backdrop", "backdrop_rarity",
            "symbol", "symbol_rarity", "image", "owner_username", "owner_name")
    async with _db.execute(
        f"INSERT OR IGNORE INTO lots ({', '.join(cols)}, created_at) "
        f"VALUES ({', '.join('?' * len(cols))}, ?)",
        tuple(lot.get(c) for c in cols) + (int(time.time()),),
    ) as cur:
        return cur.lastrowid if cur.rowcount else None


async def list_lots(collection: str = "", query: str = "", limit: int = 60) -> list[dict]:
    where, args = [], []
    if collection:
        where.append("slug = ?")
        args.append(collection)
    query = query.strip().lstrip("#")
    if query.isdigit():
        where.append("CAST(num AS TEXT) LIKE ?")
        args.append(f"%{query}%")
    elif query:
        where.append("(title LIKE ? OR model LIKE ? OR backdrop LIKE ? OR symbol LIKE ?)")
        args += [f"%{query}%"] * 4
    sql = "SELECT * FROM lots"
    if where:
        sql += " WHERE " + " AND ".join(where)
    return await _all(sql + " ORDER BY id DESC LIMIT ?", (*args, limit))


async def get_lot(lot_id: int) -> dict | None:
    return await _one("SELECT * FROM lots WHERE id = ?", (lot_id,))


async def count_today() -> int:
    start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    row = await _one("SELECT COUNT(*) AS c FROM lots WHERE created_at >= ?", (int(start.timestamp()),))
    return row["c"]


async def release_expired() -> None:
    await _exec(
        "UPDATE lots SET claimed_by = NULL, claimed_at = NULL, status = 'available' "
        "WHERE claimed_by IS NOT NULL AND contacted_at IS NULL AND claimed_at <= ?",
        (int(time.time()) - config.CLAIM_TTL,),
    )


async def claim_lot(lot_id: int, user_id: int) -> bool:
    await release_expired()
    return await _exec(
        "UPDATE lots SET claimed_by = ?, claimed_at = ?, status = 'claimed' "
        "WHERE id = ? AND claimed_by IS NULL AND "
        "(SELECT COUNT(*) FROM lots WHERE claimed_by = ? AND contacted_at IS NULL) < ?",
        (user_id, int(time.time()), lot_id, user_id, config.MAX_PENDING_CLAIMS),
    ) == 1


async def mark_contacted(lot_id: int, user_id: int) -> bool:
    now = int(time.time())
    return await _exec(
        "UPDATE lots SET contacted_at = COALESCE(contacted_at, ?), status = 'contacted' "
        "WHERE id = ? AND claimed_by = ? AND (contacted_at IS NOT NULL OR claimed_at > ?)",
        (now, lot_id, user_id, now - config.CLAIM_TTL),
    ) == 1


# ---------- схемы (уведомления) ----------

async def list_subscriptions(user_id: int) -> list[dict]:
    return await _all("SELECT * FROM subscriptions WHERE user_id = ? ORDER BY id DESC", (user_id,))


async def add_subscription(user_id: int, collection: str, backdrop: str, max_rarity: float | None) -> None:
    # NULL в UNIQUE не сравнивается, поэтому дубли проверяем явно
    exists = await _one(
        "SELECT 1 AS x FROM subscriptions WHERE user_id = ? AND collection = ? AND backdrop = ? "
        "AND max_rarity IS ?",
        (user_id, collection, backdrop, max_rarity),
    )
    if not exists:
        await _exec(
            "INSERT INTO subscriptions (user_id, collection, backdrop, max_rarity) VALUES (?, ?, ?, ?)",
            (user_id, collection, backdrop, max_rarity),
        )


async def delete_subscription(user_id: int, sub_id: int) -> None:
    await _exec("DELETE FROM subscriptions WHERE id = ? AND user_id = ?", (sub_id, user_id))


async def matching_users(lot: dict) -> list[int]:
    """Только пользователи с активным триалом или подпиской."""
    now = int(time.time())
    rows = await _all(
        "SELECT DISTINCT s.user_id FROM subscriptions s JOIN users u ON u.id = s.user_id "
        "WHERE (u.trial_until > ? OR u.sub_until > ?) "
        "AND (s.collection = '' OR s.collection = ?) "
        "AND (s.backdrop = '' OR instr(lower(?), lower(s.backdrop)) > 0) "
        "AND (s.max_rarity IS NULL OR ? <= s.max_rarity)",
        (now, now, lot["slug"], lot.get("backdrop") or "", lot.get("backdrop_rarity")),
    )
    return [r["user_id"] for r in rows]


# ---------- состояние парсера ----------

async def get_position(slug: str) -> int | None:
    row = await _one("SELECT current_num FROM parser_state WHERE slug = ?", (slug,))
    return row["current_num"] if row else None


async def set_position(slug: str, num: int) -> None:
    await _exec(
        "INSERT INTO parser_state VALUES (?, ?) "
        "ON CONFLICT(slug) DO UPDATE SET current_num = excluded.current_num",
        (slug, num),
    )
