import aiosqlite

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


async def update_deal(deal_id: int, **kw):
    keys = ", ".join(f"{k}=?" for k in kw)
    await execute(f"UPDATE deals SET {keys} WHERE id=?", (*kw.values(), deal_id))
