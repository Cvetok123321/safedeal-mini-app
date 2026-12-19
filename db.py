import aiosqlite
import time

DB_PATH = "safedeal.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
    id INTEGER PRIMARY KEY, username TEXT, name TEXT, age_ok INTEGER DEFAULT 0, created INTEGER
);
CREATE TABLE IF NOT EXISTS deals(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    buyer_id INTEGER, seller_id INTEGER, creator_id INTEGER,
    title TEXT, amount INTEGER, currency TEXT, fee INTEGER,
    status TEXT, result TEXT, created INTEGER, funded INTEGER, deadline INTEGER,
    payout_to INTEGER, payout_amount INTEGER, payout_details TEXT,
    dispute_by INTEGER, dispute_reason TEXT,
    buyer_confirmed INTEGER DEFAULT 0, seller_confirmed INTEGER DEFAULT 0,
    proof_text TEXT
);
CREATE TABLE IF NOT EXISTS deal_events(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    deal_id INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    from_status TEXT,
    to_status TEXT,
    actor_id INTEGER,
    created INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_deal_events_pending
    ON deal_events(event_type, id);
CREATE TABLE IF NOT EXISTS deal_event_notifications(
    event_id INTEGER NOT NULL,
    admin_id INTEGER NOT NULL,
    sent_at INTEGER NOT NULL,
    PRIMARY KEY(event_id, admin_id)
);
CREATE TABLE IF NOT EXISTS settings(
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


async def init():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.executescript(SCHEMA)
        cur = await db.execute("PRAGMA table_info(deals)")
        columns = {row[1] for row in await cur.fetchall()}
        if "buyer_confirmed" not in columns:
            await db.execute("ALTER TABLE deals ADD COLUMN buyer_confirmed INTEGER DEFAULT 0")
        if "seller_confirmed" not in columns:
            await db.execute("ALTER TABLE deals ADD COLUMN seller_confirmed INTEGER DEFAULT 0")
        if "proof_text" not in columns:
            await db.execute("ALTER TABLE deals ADD COLUMN proof_text TEXT")
        await db.execute(
            "INSERT INTO deal_events(deal_id,event_type,to_status,actor_id,created) "
            "SELECT id,'snapshot',status,creator_id,? FROM deals "
            "WHERE NOT EXISTS (SELECT 1 FROM deal_events e WHERE e.deal_id=deals.id)",
            (int(time.time()),),
        )
        await db.commit()


async def execute(sql, args=()):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(sql, args)
        await db.commit()
        return cur.lastrowid


async def fetch(sql, args=(), one=False):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(sql, args)
        rows = await cur.fetchall()
    if one:
        return rows[0] if rows else None
    return rows


async def get_deal(deal_id: int):
    return await fetch("SELECT * FROM deals WHERE id=?", (deal_id,), one=True)


async def get_setting(key: str) -> str | None:
    row = await fetch("SELECT value FROM settings WHERE key=?", (key,), one=True)
    return row["value"] if row else None


async def set_setting(key: str, value: str):
    await execute(
        "INSERT INTO settings(key,value) VALUES(?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )


async def delete_setting(key: str):
    await execute("DELETE FROM settings WHERE key=?", (key,))


async def create_deal(
    buyer_id: int | None,
    seller_id: int | None,
    creator_id: int,
    title: str,
    amount: int,
    currency: str,
    fee: int,
    status: str,
    created: int,
    buyer_confirmed: int = 0,
    seller_confirmed: int = 0,
) -> int:
    async with aiosqlite.connect(DB_PATH) as conn:
        await conn.execute("BEGIN IMMEDIATE")
        cur = await conn.execute(
            "INSERT INTO deals(buyer_id,seller_id,creator_id,title,amount,currency,fee,status,created,"
            "buyer_confirmed,seller_confirmed) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                buyer_id,
                seller_id,
                creator_id,
                title,
                amount,
                currency,
                fee,
                status,
                created,
                buyer_confirmed,
                seller_confirmed,
            ),
        )
        deal_id = cur.lastrowid
        await conn.execute(
            "INSERT INTO deal_events(deal_id,event_type,to_status,actor_id,created) "
            "VALUES(?,'created',?,?,?)",
            (deal_id, status, creator_id, int(time.time())),
        )
        await conn.commit()
        return deal_id


async def update_deal(deal_id: int, *, actor_id: int | None = None, **kw):
    if not kw:
        return
    keys = ", ".join(f"{k}=?" for k in kw)
    async with aiosqlite.connect(DB_PATH) as conn:
        await conn.execute("BEGIN IMMEDIATE")
        cur = await conn.execute("SELECT status FROM deals WHERE id=?", (deal_id,))
        row = await cur.fetchone()
        if not row:
            await conn.commit()
            return
        previous_status = row[0]
        await conn.execute(
            f"UPDATE deals SET {keys} WHERE id=?",
            (*kw.values(), deal_id),
        )
        next_status = kw.get("status", previous_status)
        if next_status != previous_status:
            await conn.execute(
                "INSERT INTO deal_events(deal_id,event_type,from_status,to_status,actor_id,created) "
                "VALUES(?,'status_changed',?,?,?,?)",
                (deal_id, previous_status, next_status, actor_id, int(time.time())),
            )
        await conn.commit()
