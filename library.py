"""Immutable image files and per-generation snapshots, separate from live settings."""

import asyncio
import base64
import hashlib
import json
import time
import uuid
from pathlib import Path

import aiosqlite

from .images import IDENTITY, Problem, endpoint, field, inspect_image


def uid():
    return uuid.uuid4().hex


def pack(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


class Library:
    def __init__(self, root: Path):
        self.root = root
        self.media = root / "media"
        self.media.mkdir(exist_ok=True, mode=0o700)
        self.db = None
        self.index = None

    async def open(self):
        path = self.root / "studio.sqlite3"
        path.touch(mode=0o600, exist_ok=True)
        self.db = await aiosqlite.connect(path, isolation_level=None)
        self.db.row_factory = aiosqlite.Row
        await self.db.executescript("""
        PRAGMA foreign_keys=ON;
        CREATE TABLE IF NOT EXISTS providers (
            id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE,
            base TEXT NOT NULL, model TEXT NOT NULL, key TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS settings (name TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS jobs (
            id TEXT PRIMARY KEY, created REAL NOT NULL, finished REAL,
            state TEXT NOT NULL, detail TEXT NOT NULL, error TEXT DEFAULT '');
        CREATE TABLE IF NOT EXISTS assets (
            id TEXT PRIMARY KEY, job TEXT REFERENCES jobs(id), created REAL NOT NULL,
            info TEXT NOT NULL, favorite INTEGER NOT NULL DEFAULT 0);
        CREATE INDEX IF NOT EXISTS assets_by_job ON assets(job);
        CREATE INDEX IF NOT EXISTS assets_newest ON assets(created DESC);
        CREATE TABLE IF NOT EXISTS chat_outputs (
            asset TEXT PRIMARY KEY REFERENCES assets(id) ON DELETE CASCADE,
            scope TEXT NOT NULL);
        UPDATE jobs SET state='interrupted',finished=unixepoch(),error='任务中断，已保留完成的图片，未自动重试。'
        WHERE state IN ('queued','running');
        """)

    async def rows(self, query, params=()):
        async with self.db.execute(query, params) as cur:
            return [dict(row) async for row in cur]

    async def first(self, query, params=()):
        return next(iter(await self.rows(query, params)), None)

    async def setting(self, name):
        row = await self.first("SELECT value FROM settings WHERE name=?", (name,))
        return row["value"] if row else ""

    @staticmethod
    def chat_scope(origin, bot_id, conversation_id, sender_id, group_id=""):
        fields = [origin, bot_id, conversation_id, sender_id]
        if not all(fields):
            return ""
        if group_id:
            # Separate namespace even if a group and a private sender share an ID.
            fields = [origin, bot_id, conversation_id, "group", group_id]
        return (
            "recent:"
            + hashlib.sha256(pack(list(map(str, fields))).encode()).hexdigest()
        )

    async def remember(self, scope, image_id):
        if scope:
            await self.db.execute(
                "INSERT OR IGNORE INTO chat_outputs(asset,scope) VALUES (?,?)",
                (image_id, scope),
            )
            await self.db.execute(
                "INSERT OR REPLACE INTO settings VALUES (?,?)", (scope, image_id)
            )

    async def recent_image(self, scope):
        return await self.setting(scope) if scope else ""

    async def check_output(self, scope, image_id, *, legacy_scope=None):
        if not scope or not await self.first(
            "SELECT 1 FROM chat_outputs WHERE asset=? AND scope IN (?,?)",
            (image_id, scope, legacy_scope),
        ):
            raise Problem("当前会话无法使用这张作品，请确认编号或直接附图。")
        return image_id

    async def save_reply(self, job, text, opening=""):
        changes = {}
        if opening:
            changes["start_message"] = {"text": opening, "source": "agent"}
        if text:
            changes["afterword"] = {
                "text": text,
                "time": time.time(),
                "source": "agent",
            }
        await self.db.execute(
            "UPDATE jobs SET detail=json_patch(detail,?) WHERE id=?",
            (pack(changes), job),
        )

    async def select(self, name, value):
        if name == "provider":
            await self.provider(value)
        elif name == "bot" and value:
            await self.asset(value)
        elif name != "bot":
            raise Problem("未知配置。")
        await self.db.execute(
            "INSERT OR REPLACE INTO settings VALUES (?,?)", (name, value)
        )

    async def provider(self, value):
        row = await self.first("SELECT * FROM providers WHERE id=?", (value,))
        if not row:
            raise Problem("请先在工作台添加并选择供应商。")
        return row

    async def save_provider(self, body):
        key_id = field(body, "id")
        old = await self.provider(key_id) if key_id else None
        name, model = field(body, "name", 64), field(body, "model", 180)
        base, key = endpoint(field(body, "base", 500)), field(body, "key", 2048)
        if not name or not model:
            raise Problem("请填写连接名称和模型编号。")
        if old and old["base"] == base and not key:
            key = old["key"]
        if not key or not key.isascii() or not key.isprintable():
            raise Problem("新增连接或更换地址时需要提供有效的密钥。")
        if key in name or key in model or key in base:
            raise Problem("密钥只能填在密钥栏。")
        key_id = key_id or uid()
        try:
            await self.db.execute(
                """
            INSERT INTO providers VALUES (?,?,?,?,?)
            ON CONFLICT(id) DO UPDATE SET name=excluded.name,base=excluded.base,
            model=excluded.model,key=excluded.key""",
                (key_id, name, base, model, key),
            )
        except aiosqlite.IntegrityError:
            raise Problem("连接名称重复，请换一个名称。") from None
        if not await self.setting("provider") or body.get("default") is True:
            await self.select("provider", key_id)
        return key_id

    async def identity(self, asset_id):
        return await self.setting("identity:" + asset_id) or IDENTITY

    async def save_identity(self, asset_id, prompt):
        await self.asset(asset_id)
        if await self.first("SELECT 1 FROM providers WHERE instr(?, key)>0", (prompt,)):
            raise Problem("请勿在形象提示词中填写密钥。")
        await self.db.execute(
            "INSERT OR REPLACE INTO settings VALUES (?,?)",
            ("identity:" + asset_id, prompt),
        )

    async def settings(self):
        bot = await self.setting("bot")
        return {
            "providers": await self.rows(
                "SELECT id,name,model,base FROM providers ORDER BY rowid"
            ),
            "provider": await self.setting("provider"),
            "bot": bot,
            "identity": await self.identity(bot),
            "default_identity": IDENTITY,
            "refs": [
                json.loads(r["info"]) | {"created": r["created"]}
                for r in await self.rows(
                    """SELECT info,created FROM assets WHERE job IS NULL
                    AND json_extract(info,'$.edit_input') IS NULL ORDER BY created DESC"""
                )
            ],
        }

    async def connect_media(self, index):
        if not index or index is self.index:
            return
        async with self.db.execute("SELECT info FROM assets") as cursor:
            assets = [json.loads(row[0]) for row in await cursor.fetchall()]

        def backfill():
            for info in assets:
                alias = "art/" + info["id"]
                path = self.path(info)
                if not index.get(alias) and path.is_file() and not path.is_symlink():
                    with path.open("rb") as source:
                        index.register(
                            "P",
                            hashlib.file_digest(source, "sha256").hexdigest(),
                            alias,
                        )

        await asyncio.to_thread(backfill)
        self.index = index

    async def store(self, raw, job=None, response=None, *, edit_input=False):
        info = await asyncio.to_thread(inspect_image, raw, self.media, uid())
        if self.index:
            info["uid"] = await asyncio.to_thread(
                self.index.register,
                "P",
                hashlib.sha256(raw).hexdigest(),
                "art/" + info["id"],
            )
        if edit_input:
            info["edit_input"] = True
        if response is not None:
            info["response"] = response
        await self.db.execute(
            "INSERT INTO assets(id,job,created,info) VALUES (?,?,?,?)",
            (info["id"], job, time.time(), pack(info)),
        )
        return info

    async def asset(self, asset_id):
        row = await self.first("SELECT * FROM assets WHERE id=?", (asset_id,))
        if not row:
            raise Problem("找不到这张图片。")
        info = json.loads(row.pop("info"))
        if self.index:
            info["uid"] = self.index.get("art/" + asset_id)
        return row | info

    def path(self, asset, thumb=False):
        return self.media / (
            asset["id"] + "." + ("thumb.webp" if thumb else asset["ext"])
        )

    async def preview(self, asset_id, full):
        asset = await self.asset(asset_id)
        path = self.path(asset, not full)

        def encode():
            mime = {"jpg": "jpeg"}.get(path.suffix[1:], path.suffix[1:])
            return (
                f"data:image/{mime};base64,"
                + base64.b64encode(path.read_bytes()).decode()
            )

        return await asyncio.to_thread(encode)

    async def enqueue(self, detail):
        job = uid()
        await self.db.execute(
            "INSERT INTO jobs(id,created,state,detail) VALUES (?,?,?,?)",
            (job, time.time(), "queued", pack(detail)),
        )
        return job

    async def finish(self, job, detail, state, error=""):
        await self.db.execute(
            "UPDATE jobs SET detail=?,state=?,error=?,finished=? WHERE id=?",
            (pack(detail), state, error, time.time(), job),
        )

    async def job(self, job):
        row = await self.first("SELECT * FROM jobs WHERE id=?", (job,))
        if not row:
            raise Problem("未找到任务。")
        detail = row["detail"] = json.loads(row["detail"])
        if self.index:
            inputs = [detail.get("ref"), *(detail.get("reference_images") or [])]
            detail["media_ids"] = [
                self.index.get("art/" + key) or "已失效"
                for key in inputs
                if isinstance(key, str) and key
            ]
        row["items"] = [
            r["id"]
            for r in await self.rows(
                "SELECT id FROM assets WHERE job=? ORDER BY created", (job,)
            )
        ]
        return row

    async def gallery(self, args):
        term = field(args, "q", 256).lower()
        mode = field(args, "mode")
        where = ["a.job IS NOT NULL"]
        params = []
        if term:
            keys = (
                [k[4:] for k in self.index.keys(term.upper()) if k.startswith("art/")]
                if self.index
                else []
            )
            match = "instr(lower(j.detail || a.info),?) > 0"
            params.append(term)
            if keys:
                match += " OR a.id IN (SELECT value FROM json_each(?))"
                params.append(pack(keys))
            where.append("(" + match + ")")
        if mode:
            where.append("json_extract(j.detail,'$.mode')=?")
            params.append(mode)
        if args.get("favorite") == "1":
            where.append("a.favorite=1")
        offset = min(10000000, max(0, int(args.get("offset", 0))))
        suffix = " FROM assets a JOIN jobs j ON a.job=j.id WHERE " + " AND ".join(where)
        count = await self.first("SELECT count(*) AS total" + suffix, params)
        items = await self.rows(
            """
            SELECT a.id,a.job,a.created,a.favorite,
            json_extract(a.info,'$.width') AS width,json_extract(a.info,'$.height') AS height,
            json_extract(j.detail,'$.mode') AS mode,json_extract(j.detail,'$.prompt') AS prompt,
            json_extract(j.detail,'$.provider.name') AS provider,json_extract(j.detail,'$.provider.model') AS model
            """
            + suffix
            + " ORDER BY a.created DESC LIMIT 24 OFFSET ?",
            (*params, offset),
        )
        return count | {"items": items}

    async def recent(self):
        return await self.rows("""
            SELECT j.id,j.created,j.finished,j.error,j.state,json_extract(j.detail,'$.prompt') AS prompt,
            json_extract(j.detail,'$.provider.model') AS model,
            (SELECT id FROM assets WHERE job=j.id ORDER BY created LIMIT 1) AS cover
            FROM jobs j ORDER BY j.created DESC LIMIT 20""")
