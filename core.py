"""Persistent bookkeeping and conservative CSDN message parsing."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit


RETURN_ARTICLE_ZERO_SECONDS = 60 * 60
RETURN_ARTICLE_CONTACT_SECONDS = 5 * 60


def ordinary_contact(name: str, relation: str) -> bool:
    return bool(name.strip()) and relation.strip() not in {"官方", "服务"} and not re.match(r"^(?:CSDN系统|CSDN官方|系统通知|官方通知)", name.strip(), re.I)


def same_account(left: str, right: str) -> bool:
    return bool(left and right) and left.casefold() == right.casefold()


def normalize_article(url: str) -> tuple[str, str] | None:
    try:
        parts = urlsplit(url.strip())
        host = (parts.hostname or "").lower()
        if parts.scheme != "https" or parts.username or parts.password or parts.port:
            return None
        if host == "blog.csdn.net":
            match = re.fullmatch(r"/([A-Za-z0-9_-]+)/article/details/(\d+)/?", parts.path)
            if not match:
                return None
            return match.group(2), f"https://{host}/{match.group(1)}/article/details/{match.group(2)}"
        if re.fullmatch(r"[a-z0-9_-]+\.blog\.csdn\.net", host):
            match = re.fullmatch(r"/article/details/(\d+)/?", parts.path)
            if match:
                return match.group(1), f"https://{host}/article/details/{match.group(1)}"
    except ValueError:
        return None
    return None


def text_urls(text: str) -> list[str]:
    return [url.rstrip(".") for url in re.findall(r"https://[^\s，。！!】,;；）)\]>]+", text)]


def article_links(text: str, links: list[str], own_user: str) -> list[tuple[str, str]]:
    marker = re.search(r"推荐好友|推荐博主|顺序推友|推友[：:]|好友推荐|推荐一(?:位|名)博主", text)
    body = text[:marker.start()] if marker else text
    plain = re.findall(
        r"https?://(?:blog\.csdn\.net/[A-Za-z0-9_-]+|[A-Za-z0-9_-]+\.blog\.csdn\.net)"
        r"/article/details/\d+/?(?![\dA-Za-z_/-])", body)
    result: dict[str, str] = {}
    for link in links + plain:
        item = normalize_article(("https://" + link[7:]) if link.startswith("http://") else link)
        if not item:
            continue
        article_id, canonical = item
        parts = urlsplit(canonical)
        author = parts.path.strip('/').split('/', 1)[0] if parts.hostname == 'blog.csdn.net' else ''
        if same_account(author, own_user):
            continue
        if marker:
            offset = text.find(link)
            if offset >= marker.start():
                continue
        result.setdefault(article_id, canonical)
    return list(result.items())


def receipt_count(text: str) -> int | None:
    value = text.strip()
    if re.search(r"请发|新文", value):
        return None
    value = re.split(r"https?://", value, maxsplit=1)[0].strip()
    match = re.match(r"^(13|26|39)(?:\D|$)", value)
    if match and not re.match(r"^(?:[:：.]\s*\d|[年月日号岁篇次])", value[match.end(1):].lstrip()):
        return {"13": 1, "26": 2, "39": 3}[match.group(1)]
    match = re.search(r"(\d+)\s*篇.*(?:13|已完成|均已完成|都已完成)", value)
    return int(match.group(1)) if match else None


def receipt_text(count: int) -> str:
    if count < 1:
        raise ValueError("完成篇数必须大于零")
    return f"{ {1: '13', 2: '26', 3: '39'}.get(count, str(count) + '篇13')}，期待您的回访！"


PRIVATE_MESSAGE_LIMIT = 500


def private_message_length(text: str) -> int:
    # CSDN escapes angle brackets and multipart form submission converts newlines to CRLF.
    escaped = text.replace('<', '&lt;').replace('>', '&gt;')
    return len(re.sub(r'\r\n?|\n', '\r\n', escaped).encode('utf-16-le')) // 2


def _pack_message_parts(heading: str, blocks: list[str], continuation: str) -> list[str]:
    parts = [heading]
    for block in blocks:
        candidate = parts[-1] + '\n' + block
        if private_message_length(candidate) <= PRIVATE_MESSAGE_LIMIT:
            parts[-1] = candidate
        else:
            candidate = continuation + '\n' + block
            if parts[-1] == heading or private_message_length(candidate) > PRIVATE_MESSAGE_LIMIT:
                raise ValueError("文章链接超过私信长度限制")
            parts.append(candidate)
    return parts


def _message_parts(count: int, links: list[str], heading: str) -> list[str]:
    normalized = [normalize_article(link) for link in links]
    if count < 1 or len(links) != count or any(item is None for item in normalized) or len({item[0] for item in normalized}) != count:
        raise ValueError("回访篇数与本人文章链接不一致")
    blocks = [f"【{i}】{item[1]}" for i, item in enumerate(normalized, 1)]
    return _pack_message_parts(heading, blocks, "续上，期待您的回访！")


def receipt_parts(count: int, links: list[str], unavailable: int = 0) -> list[str]:
    text = receipt_text(count)
    if unavailable:
        text += f" 另有 {unavailable} 篇链接显示 404。"
    return _message_parts(count, links, text)


def supplement_parts(count: int, links: list[str]) -> list[str]:
    return _message_parts(count, links, f"补充之前互访的 {count} 篇文章，期待您的回访！")


def reciprocal_parts(count: int, links: list[str], visited: list[tuple[str, str]],
                     unavailable: int = 0, supplement: bool = False) -> list[str]:
    own = [normalize_article(link) for link in links]
    theirs = [(normalize_article(url), stamp) for url, stamp in visited]
    if (count < 1 or len(own) != count or len(theirs) != count or any(item is None for item in own)
            or any(item is None for item, _ in theirs)):
        raise ValueError("回访文章与本人文章数量不一致")
    ids = [item[0] for item in own] + [item[0] for item, _ in theirs]
    if len(set(ids)) != len(ids):
        raise ValueError("回访文章链接重复")
    dates = []
    for _, stamp in theirs:
        try:
            dates.append(datetime.fromisoformat(stamp).strftime('%Y年%m月%d日'))
        except (TypeError, ValueError):
            raise ValueError("对方分享日期无法确认") from None
    heading = (f"补充之前互访的 {count} 篇文章，期待您的回访！" if supplement else receipt_text(count))
    if unavailable:
        heading += f" 另有 {unavailable} 篇链接显示 404。"
    other_lines = [f"【您的文章{i}】{dates[i-1]}分享，文章 {item[0]}\n{item[1]}"
                   for i, (item, _) in enumerate(theirs, 1)]
    own_lines = [f"【我的文章{i}】{item[1]}" for i, item in enumerate(own, 1)]
    other_lines[0] = "以下是您分享、我已回访的文章：\n" + other_lines[0]
    own_lines[0] = "期待您回访我的文章：\n" + own_lines[0]
    return _pack_message_parts(heading, other_lines + own_lines, '续上：')


def receipt_with_links(count: int, links: list[str], unavailable: int = 0) -> str:
    parts = receipt_parts(count, links, unavailable)
    if len(parts) != 1:
        raise ValueError("回执超过私信长度限制")
    return parts[0]


def supplement_text(count: int, links: list[str]) -> str:
    parts = supplement_parts(count, links)
    if len(parts) != 1:
        raise ValueError("补发消息超过私信长度限制")
    return parts[0]


def parse_time(value: str, now: datetime) -> datetime | None:
    value = value.strip()
    for fmt in ("%Y-%m-%d %H:%M", "%m-%d %H:%M", "%Y-%m-%d", "%m-%d"):
        try:
            date = datetime.strptime(value, fmt) if "%Y" in fmt else datetime.strptime(f"{now.year}-{value}", f"%Y-{fmt}")
        except ValueError:
            continue
        if "%Y" not in fmt:
            if date > now + timedelta(days=1):
                try:
                    date = date.replace(year=now.year - 1)
                except ValueError:
                    return None
        return date
    match = re.fullmatch(r"(今天|昨天|前天)\s*(\d{1,2}):(\d{2})", value)
    if match:
        days = {"今天": 0, "昨天": 1, "前天": 2}[match.group(1)]
        return (now - timedelta(days=days)).replace(hour=int(match.group(2)), minute=int(match.group(3)), second=0, microsecond=0)
    return None


@dataclass
class Batch:
    key: str
    contact: str
    session: str
    when: str
    links: list[tuple[str, str]]
    receipt: str = "none"
    receipt_index: int | None = None


def batches_from_messages(contact: str, session: str, messages: list[dict], own_user: str, now: datetime) -> list[Batch]:
    batches: list[Batch] = []
    occurrences: dict[str, int] = {}
    uncertain_receipts: set[str] = set()
    inherited: datetime | None = None
    for message_index, message in enumerate(messages):
        if message.get("time"):
            value = message["time"].strip()
            parsed = parse_time(value, now)
            if parsed is not None:
                inherited = parsed
            elif re.match(r"^(?:\d{1,4}[-/]\d|今天|昨天|前天)", value):
                inherited = None
        text = message.get("text", "")
        if message.get("own"):
            count = receipt_count(text)
            available = [batch for batch in batches if batch.receipt == "none"]
            if count and "以下是您分享、我已回访的文章" in text:
                references = set(re.findall(r"【(?:您的|对方)文章\d+】\s*(\d{4}年\d{2}月\d{2}日)分享[，,]\s*文章\s+(\d+)", text))
                return_count = len(re.findall(r"【我的文章\d+】\s*https://", text))
                proven = []
                for batch in available:
                    date = datetime.fromisoformat(batch.when).strftime("%Y年%m月%d日")
                    source = {(date, article_id) for article_id, _ in batch.links}
                    if source & references:
                        uncertain_receipts.add(batch.key)
                        if source <= references and len(references) == return_count == count:
                            proven.append(batch)
                available = proven
            if count and count <= sum(len(batch.links) for batch in available):
                combinations: dict[int, tuple[int, set[int]]] = {0: (1, set())}
                for index, batch in enumerate(available):
                    for subtotal, (ways, indexes) in list(combinations.items()):
                        total = subtotal + len(batch.links)
                        if total > count:
                            continue
                        prior_ways, prior_indexes = combinations.get(total, (0, set()))
                        combinations[total] = (min(2, prior_ways + ways), prior_indexes | indexes | {index})
                ways, indexes = combinations.get(count, (0, set()))
                for index in indexes:
                    batch = available[index]
                    if message.get("delivery", "visible") != "visible":
                        uncertain_receipts.add(batch.key)
                    else:
                        batch.receipt = "sent" if ways == 1 else "ambiguous"
                        if ways == 1:
                            batch.receipt_index = message_index
                            uncertain_receipts.discard(batch.key)
            continue
        links = article_links(text, message.get("links", []), own_user)
        if links:
            stamp = inherited.isoformat() if inherited else "unknown"
            anchor = json.dumps([session, stamp, [x[0] for x in links]], ensure_ascii=False)
            ordinal = occurrences.get(anchor, 0)
            occurrences[anchor] = ordinal + 1
            key = hashlib.sha256(f"{anchor}|{ordinal}".encode("utf-8")).hexdigest()[:24]
            batches.append(Batch(key, contact, session, stamp[:16], links, "none" if inherited else "ambiguous"))
    for batch in batches:
        if batch.key in uncertain_receipts and batch.receipt == "none":
            batch.receipt = "ambiguous"
    return batches


def unsupplemented_receipts(contact: str, session: str, messages: list[dict], own_user: str, now: datetime, receipt_attempts=None) -> list[list[Batch]]:
    last_link = -1
    for index, message in enumerate(messages):
        if message.get("own") and any(normalize_article(link) for link in message.get("links", []) + text_urls(message.get("text", ""))):
            last_link = index
    groups: dict[int, list[Batch]] = {}
    for batch in batches_from_messages(contact, session, messages, own_user, now):
        if batch.receipt == "sent" and batch.receipt_index is not None and batch.receipt_index > last_link:
            groups.setdefault(batch.receipt_index, []).append(batch)
    included = {batch.key for group in groups.values() for batch in group}
    recorded_texts = {attempt.get('text', '').strip() for attempt in (receipt_attempts or {}).values()
                      if attempt.get('state') == 'sent'}
    for index, message in enumerate(messages):
        text = message.get('text', '').strip()
        if index <= last_link or not message.get('own') or message.get('delivery') != 'visible' or not text or text not in recorded_texts:
            continue
        if sum(bool(item.get('own')) and item.get('text', '').strip() == text for item in messages) != 1:
            continue
        for batch in batches_from_messages(contact, session, messages[:index], own_user, now):
            attempt = (receipt_attempts or {}).get(batch.key, {})
            if batch.key not in included and attempt.get('state') == 'sent' and attempt.get('text', '').strip() == text:
                groups.setdefault(index, []).append(batch)
                included.add(batch.key)
    return list(groups.values())


class Store:
    def __init__(self, path: str | Path, cooldown: int = 10):
        if cooldown != 0 and cooldown < 10:
            raise ValueError("评论间隔至少等待10秒")
        self.path = str(path)
        self.cooldown = cooldown
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS article (
                    id TEXT PRIMARY KEY, url TEXT NOT NULL, contact TEXT NOT NULL,
                    liked INTEGER, collected INTEGER, comment_state TEXT NOT NULL DEFAULT 'unknown',
                    comment_id TEXT, comment_text TEXT, updated REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS batch (
                    key TEXT PRIMARY KEY, contact TEXT NOT NULL, session TEXT NOT NULL,
                    source_time TEXT NOT NULL, urls TEXT NOT NULL, receipt_state TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS attempts (id INTEGER PRIMARY KEY, article_id TEXT NOT NULL, at REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS comment_daily_limit (day TEXT PRIMARY KEY, observed REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS confirmed_comments (article_id TEXT PRIMARY KEY, at REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS receipt_attempt (batch_key TEXT PRIMARY KEY, text TEXT NOT NULL, state TEXT NOT NULL, at REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS supplement_attempt (batch_key TEXT PRIMARY KEY, text TEXT NOT NULL, state TEXT NOT NULL, at REAL NOT NULL, before_count INTEGER NOT NULL DEFAULT -1);
                CREATE TABLE IF NOT EXISTS source_article (batch_key TEXT NOT NULL, article_id TEXT NOT NULL, ownership TEXT NOT NULL, PRIMARY KEY(batch_key,article_id));
                CREATE TABLE IF NOT EXISTS daily_batch (day TEXT PRIMARY KEY, articles TEXT NOT NULL, recipients TEXT NOT NULL, created REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS daily_send (day TEXT NOT NULL, session TEXT NOT NULL, contact TEXT NOT NULL, text TEXT NOT NULL, state TEXT NOT NULL, updated REAL NOT NULL, PRIMARY KEY(day,session));
                CREATE TABLE IF NOT EXISTS activity_revisit (
                    key TEXT PRIMARY KEY, details TEXT NOT NULL, state TEXT NOT NULL,
                    before_count INTEGER NOT NULL DEFAULT -1
                );
                CREATE TABLE IF NOT EXISTS image_delivery (
                    session TEXT NOT NULL, content TEXT NOT NULL, state TEXT NOT NULL,
                    PRIMARY KEY(session,content)
                );
                CREATE TABLE IF NOT EXISTS daily_scan (
                    day TEXT NOT NULL, contact TEXT NOT NULL, avatar TEXT NOT NULL, session TEXT NOT NULL,
                    selected TEXT NOT NULL, deferred TEXT NOT NULL, incoming INTEGER NOT NULL, seen TEXT NOT NULL,
                    PRIMARY KEY(day,contact,avatar)
                );
                CREATE TABLE IF NOT EXISTS quiet_reminder (
                    session TEXT PRIMARY KEY, incoming TEXT NOT NULL, state TEXT NOT NULL,
                    before_count INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS return_article_check (
                    article_id TEXT NOT NULL, session TEXT NOT NULL, url TEXT NOT NULL,
                    eligible INTEGER NOT NULL, checked REAL NOT NULL,
                    follower_only INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(article_id,session)
                );
                CREATE TABLE IF NOT EXISTS long_message_plan (
                    id INTEGER PRIMARY KEY, kind TEXT NOT NULL, contact TEXT NOT NULL, session TEXT NOT NULL,
                    parts TEXT NOT NULL, part INTEGER NOT NULL, state TEXT NOT NULL, before_count INTEGER NOT NULL, history_hash TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS long_message_key (
                    kind TEXT NOT NULL, batch_key TEXT NOT NULL, plan_id INTEGER NOT NULL, PRIMARY KEY(kind,batch_key)
                );
            """)
            columns = {row[1] for row in db.execute("PRAGMA table_info(return_article_check)")}
            if "follower_only" not in columns:
                db.execute("ALTER TABLE return_article_check ADD COLUMN follower_only INTEGER NOT NULL DEFAULT 0")
            columns = {row[1] for row in db.execute("PRAGMA table_info(supplement_attempt)")}
            if "before_count" not in columns:
                db.execute("ALTER TABLE supplement_attempt ADD COLUMN before_count INTEGER NOT NULL DEFAULT -1")
            columns = {row[1] for row in db.execute("PRAGMA table_info(daily_scan)")}
            if "preview_hash" not in columns:
                db.execute("ALTER TABLE daily_scan ADD COLUMN preview_hash TEXT NOT NULL DEFAULT ''")
            if "supplement_keys" not in columns:
                db.execute("ALTER TABLE daily_scan ADD COLUMN supplement_keys TEXT NOT NULL DEFAULT '[]'")

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def save_batch(self, batch: Batch):
        with self.connect() as db:
            previous = db.execute("SELECT receipt_state FROM batch WHERE key=?", (batch.key,)).fetchone()
            active_plan = db.execute("""SELECT 1 FROM long_message_key k JOIN long_message_plan p ON p.id=k.plan_id
                WHERE k.kind='receipt' AND k.batch_key=? AND p.state!='sent'""", (batch.key,)).fetchone()
            receipt = "pending" if active_plan else batch.receipt
            if previous and previous["receipt_state"] == "pending" and receipt == "sent":
                if db.execute("UPDATE receipt_attempt SET state='sent' WHERE batch_key=? AND state='pending'", (batch.key,)).rowcount != 1:
                    raise ValueError("回执待确认记录不一致")
            db.execute("""INSERT INTO batch VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET receipt_state=CASE
                  WHEN batch.receipt_state='sent' THEN 'sent'
                  WHEN batch.receipt_state='pending' AND excluded.receipt_state='sent' THEN 'sent'
                  WHEN batch.receipt_state='pending' THEN 'pending'
                  ELSE excluded.receipt_state END""",
                (batch.key, batch.contact, batch.session, batch.when, json.dumps(batch.links, ensure_ascii=False), receipt))
            for article_id, url in batch.links:
                db.execute("INSERT OR IGNORE INTO article(id,url,contact,updated) VALUES(?,?,?,?)",
                           (article_id, url, batch.contact, time.time()))

    def set_article(self, article_id: str, **fields):
        allowed = {"liked", "collected", "comment_state", "comment_id", "comment_text"}
        if not fields or not set(fields) <= allowed:
            raise ValueError("无效文章状态")
        fields["updated"] = time.time()
        with self.connect() as db:
            db.execute("UPDATE article SET " + ", ".join(f"{key}=?" for key in fields) + " WHERE id=?", (*fields.values(), article_id))

    def articles(self):
        with self.connect() as db:
            return [dict(row) for row in db.execute("SELECT * FROM article ORDER BY rowid")]

    def batches(self):
        with self.connect() as db:
            return [dict(row) for row in db.execute("SELECT * FROM batch ORDER BY rowid")]

    def image_delivery(self, session: str, content: str):
        with self.connect() as db:
            row = db.execute("SELECT state FROM image_delivery WHERE session=? AND content=?",
                             (session.casefold(), content)).fetchone()
        return row["state"] if row else None

    def begin_image_delivery(self, session: str, content: str):
        with self.connect() as db:
            return db.execute("INSERT OR IGNORE INTO image_delivery VALUES (?,?,'pending')",
                              (session.casefold(), content)).rowcount == 1

    def finish_image_delivery(self, session: str, content: str):
        with self.connect() as db:
            if db.execute("UPDATE image_delivery SET state='sent' WHERE session=? AND content=? AND state='pending'",
                          (session.casefold(), content)).rowcount != 1:
                raise ValueError("批量发图记录不一致")

    def daily_scans(self, day: str):
        with self.connect() as db:
            return [dict(row) for row in db.execute("SELECT * FROM daily_scan WHERE day=?", (day,))]

    def save_daily_scan(self, day: str, contact: str, avatar: str, session: str,
                        selected: list[str], deferred: list[str], incoming: bool, seen: list[str], preview_hash="",
                        supplement_keys=()):
        with self.connect() as db:
            db.execute("INSERT OR REPLACE INTO daily_scan VALUES (?,?,?,?,?,?,?,?,?,?)",
                       (day, contact, avatar, session, json.dumps(selected), json.dumps(deferred), int(incoming),
                        json.dumps(seen), preview_hash, json.dumps(supplement_keys)))

    def quiet_reminder(self, session: str):
        with self.connect() as db:
            row = db.execute("SELECT * FROM quiet_reminder WHERE session=?", (session.casefold(),)).fetchone()
            return dict(row) if row else None

    def begin_quiet_reminder(self, session: str, incoming: str, before_count: int):
        with self.connect() as db:
            return db.execute("""INSERT INTO quiet_reminder VALUES (?,?,'pending',?)
                ON CONFLICT(session) DO UPDATE SET incoming=excluded.incoming, state='pending',
                    before_count=excluded.before_count
                WHERE quiet_reminder.state='sent' AND quiet_reminder.incoming<>excluded.incoming""",
                (session.casefold(), incoming, before_count)).rowcount == 1

    def finish_quiet_reminder(self, session: str, incoming: str):
        with self.connect() as db:
            return db.execute("UPDATE quiet_reminder SET state='sent' WHERE session=? AND incoming=? AND state='pending'",
                              (session.casefold(), incoming)).rowcount == 1

    def return_article_checks(self, session: str, *, now=None):
        now = time.time() if now is None else now
        with self.connect() as db:
            rows = db.execute("""SELECT article_id, session, url, eligible, follower_only FROM return_article_check
                WHERE session IN ('',?) AND checked <= ?
                  AND checked > ? - CASE WHEN session='' THEN ? ELSE ? END
                ORDER BY session <> '', checked""",
                (session.casefold(), now, now, RETURN_ARTICLE_ZERO_SECONDS, RETURN_ARTICLE_CONTACT_SECONDS))
            return {row["article_id"]: dict(row) for row in rows}

    def save_return_article_check(self, article_id: str, session: str, url: str, eligible: bool, *, follower_only=False):
        if not session and not eligible:
            raise ValueError("只有确认零评论的核验结果可跨会话复用")
        now = time.time()
        with self.connect() as db:
            db.execute("""DELETE FROM return_article_check
                WHERE checked <= ? - CASE WHEN session='' THEN ? ELSE ? END""",
                (now, RETURN_ARTICLE_ZERO_SECONDS, RETURN_ARTICLE_CONTACT_SECONDS))
            if not session:
                db.execute("DELETE FROM return_article_check WHERE article_id=?", (article_id,))
            else:
                db.execute("DELETE FROM return_article_check WHERE article_id=? AND session=''", (article_id,))
            db.execute("""INSERT OR REPLACE INTO return_article_check
                       (article_id,session,url,eligible,checked,follower_only) VALUES (?,?,?,?,?,?)""",
                       (article_id, session.casefold(), url, int(eligible), now, int(follower_only)))

    def set_source_ownership(self, key: str, article_id: str, ownership: str):
        if ownership not in {"own", "other", "unavailable"}:
            raise ValueError("无效的文章归属状态")
        with self.connect() as db:
            db.execute("INSERT OR REPLACE INTO source_article VALUES(?,?,?)", (key, article_id, ownership))

    def source_ownership(self):
        with self.connect() as db:
            return {(row["batch_key"], row["article_id"]): row["ownership"] for row in db.execute("SELECT * FROM source_article")}

    def wait_seconds(self, now: float | None = None) -> float:
        now = time.time() if now is None else now
        with self.connect() as db:
            return self._wait_seconds(db, now)

    def _wait_seconds(self, db, now: float) -> float:
        waits = [0.0]
        for table in ("attempts", "confirmed_comments"):
            count, last = db.execute(f"SELECT COUNT(*), MAX(at) FROM {table}").fetchone()
            if count:
                waits.append(float(last) + self.cooldown - now)
                if table == "attempts" and count % 3 == 0:
                    waits.append(float(last) + 60 - now)
        return max(waits)

    def mark_comment_limit(self, now: float | None = None):
        now = time.time() if now is None else now
        day = datetime.fromtimestamp(now, timezone(timedelta(hours=8))).date().isoformat()
        with self.connect() as db:
            db.execute("INSERT OR REPLACE INTO comment_daily_limit VALUES (?, ?)", (day, now))

    def comment_limit_active(self, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        day = datetime.fromtimestamp(now, timezone(timedelta(hours=8))).date().isoformat()
        with self.connect() as db:
            return db.execute("SELECT 1 FROM comment_daily_limit WHERE day=?", (day,)).fetchone() is not None

    @staticmethod
    def _last_comment_attempt(db, article_id: str) -> int:
        return db.execute("SELECT COALESCE(MAX(id), 0) FROM attempts WHERE article_id=?", (article_id,)).fetchone()[0]

    def last_comment_attempt(self, article_id: str) -> int:
        with self.connect() as db:
            return self._last_comment_attempt(db, article_id)

    def has_comment_attempt(self, article_id: str) -> bool:
        return self.last_comment_attempt(article_id) != 0

    def record_attempt(self, article_id: str, now: float | None = None, *,
                       text: str | None = None, retry_of: int | None = None) -> bool:
        """Claim a single click. A manual retry applies only to the attempt the user reviewed."""
        now = time.time() if now is None else now
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            day = datetime.fromtimestamp(now, timezone(timedelta(hours=8))).date().isoformat()
            if db.execute("SELECT 1 FROM comment_daily_limit WHERE day=?", (day,)).fetchone():
                raise RuntimeError("今日评论已达到平台上限")
            row = db.execute("SELECT comment_state, comment_id FROM article WHERE id=?", (article_id,)).fetchone()
            if (text is not None and not row) or (row and (row[0] == 'confirmed' or row[1])):
                return False
            if db.execute("SELECT 1 FROM confirmed_comments WHERE article_id=?", (article_id,)).fetchone():
                return False
            prior = self._last_comment_attempt(db, article_id)
            if prior or (row and row[0] == 'pending'):
                if retry_of != prior:
                    return False
            elif retry_of is not None:
                return False
            if self._wait_seconds(db, now) > 0:
                raise RuntimeError("评论等待时间尚未结束")
            db.execute("INSERT INTO attempts(article_id,at) VALUES(?,?)", (article_id, now))
            db.execute("UPDATE article SET comment_state='pending', comment_text=COALESCE(?, comment_text), updated=? WHERE id=?",
                       (text, now, article_id))
            return True

    def confirm_comment(self, article_id: str, comment_id: str, text: str, now: float | None = None):
        now = time.time() if now is None else now
        with self.connect() as db:
            db.execute("INSERT OR IGNORE INTO confirmed_comments(article_id,at) VALUES(?,?)", (article_id, now))
            db.execute("UPDATE article SET comment_state='confirmed', comment_id=?, comment_text=?, updated=? WHERE id=?",
                       (comment_id, text, now, article_id))

    def record_receipt(self, key: str, text: str, state: str):
        self.record_receipts([key], text, state)

    def receipt_attempts(self):
        with self.connect() as db:
            return {row['batch_key']: dict(row) for row in db.execute('SELECT * FROM receipt_attempt')}

    def record_receipts(self, keys: list[str], text: str, state: str):
        if state not in {"pending", "sent"}:
            raise ValueError("无效回执状态")
        if not keys:
            raise ValueError("回执批次不能为空")
        with self.connect() as db:
            for key in keys:
                db.execute("INSERT OR REPLACE INTO receipt_attempt VALUES(?,?,?,?)", (key, text, state, time.time()))
                if db.execute("UPDATE batch SET receipt_state=? WHERE key=?", (state, key)).rowcount != 1:
                    raise ValueError("回执批次不存在")

    def supplements(self):
        with self.connect() as db:
            return {row["batch_key"]: dict(row) for row in db.execute("SELECT * FROM supplement_attempt")}

    def record_supplements(self, keys: list[str], text: str, state: str, before_count: int = 0):
        if (state not in {"pending", "sent"} or not keys or len(set(keys)) != len(keys) or not text
                or not isinstance(before_count, int) or before_count < 0):
            raise ValueError("无效补发记录")
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            for key in keys:
                if state == "pending":
                    row = db.execute("SELECT receipt_state FROM batch WHERE key=?", (key,)).fetchone()
                    if not row or row["receipt_state"] != "sent" or db.execute("SELECT 1 FROM supplement_attempt WHERE batch_key=?", (key,)).fetchone():
                        raise ValueError("补发批次不存在、回执未确认或已有补发记录")
                    db.execute("INSERT INTO supplement_attempt(batch_key,text,state,at,before_count) VALUES(?,?,?,?,?)", (key, text, state, time.time(), before_count))
                elif db.execute("UPDATE supplement_attempt SET state='sent' WHERE batch_key=? AND state='pending' AND text=?", (key, text)).rowcount != 1:
                    raise ValueError("补发待确认记录不一致")

    def create_long_message(self, kind: str, contact: str, session: str, keys: list[str], parts: list[str], history_hash: str):
        if (kind not in {"receipt", "supplement"} or not contact or not session or not keys or len(set(keys)) != len(keys)
                or len(parts) < 2 or any(not text or private_message_length(text) > PRIVATE_MESSAGE_LIMIT for text in parts)
                or not re.fullmatch(r"[0-9a-f]{64}", history_hash)):
            raise ValueError("无效的分段私信计划")
        urls = [link for text in parts for link in text_urls(text)]
        articles = [normalize_article(link) for link in urls]
        if (not articles or any(not item for item in articles) or any(not text_urls(text) for text in parts)
                or len({item[0] for item in articles}) != len(articles)):
            raise ValueError("分段私信文章链接无效或重复")
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            cursor = db.execute("INSERT INTO long_message_plan(kind,contact,session,parts,part,state,before_count,history_hash) VALUES(?,?,?,?,0,'ready',-1,?)",
                                (kind, contact, session, json.dumps(parts, ensure_ascii=False), history_hash))
            plan_id = cursor.lastrowid
            for key in keys:
                row = db.execute("SELECT receipt_state,contact,session FROM batch WHERE key=?", (key,)).fetchone()
                expected = "none" if kind == "receipt" else "sent"
                if not row or (row["receipt_state"], row["contact"], row["session"]) != (expected, contact, session):
                    raise ValueError("分段私信批次或联系人不一致")
                db.execute("INSERT INTO long_message_key VALUES(?,?,?)", (kind, key, plan_id))
                if kind == "receipt":
                    if db.execute("""INSERT INTO receipt_attempt VALUES(?,?,?,?)
                        ON CONFLICT(batch_key) DO UPDATE SET text=excluded.text, state=excluded.state, at=excluded.at
                        WHERE receipt_attempt.state='rejected_length'""",
                        (key, parts[0], "pending", time.time())).rowcount != 1:
                        raise ValueError("分段私信已有需核验的发送记录")
                    db.execute("UPDATE batch SET receipt_state='pending' WHERE key=?", (key,))
                else:
                    db.execute("INSERT INTO supplement_attempt(batch_key,text,state,at,before_count) VALUES(?,?,?,?,?)",
                               (key, parts[0], "pending", time.time(), -1))
        return plan_id

    def long_messages(self):
        with self.connect() as db:
            rows = [dict(row) for row in db.execute("SELECT * FROM long_message_plan WHERE state!='sent' ORDER BY id")]
            for row in rows:
                row["parts"] = json.loads(row["parts"])
                row["keys"] = [item[0] for item in db.execute("SELECT batch_key FROM long_message_key WHERE plan_id=? ORDER BY rowid", (row["id"],))]
            return rows

    def start_long_part(self, plan_id: int, part: int, before_count: int, history_hash: str):
        if before_count < 0:
            raise ValueError("无效的私信计数")
        with self.connect() as db:
            if db.execute("""UPDATE long_message_plan SET state='pending',before_count=?
                WHERE id=? AND part=? AND state='ready' AND history_hash=?""", (before_count, plan_id, part, history_hash)).rowcount != 1:
                raise ValueError("分段私信状态发生变化")

    def finish_long_part(self, plan_id: int, part: int, history_hash: str):
        if not re.fullmatch(r"[0-9a-f]{64}", history_hash):
            raise ValueError("无效的聊天记录摘要")
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM long_message_plan WHERE id=? AND part=? AND state='pending'", (plan_id, part)).fetchone()
            if not row:
                raise ValueError("分段私信待确认状态不一致")
            parts = json.loads(row["parts"])
            if part < 0 or part >= len(parts):
                raise ValueError("分段私信序号无效")
            done = part + 1 == len(parts)
            if done:
                keys = [item[0] for item in db.execute("SELECT batch_key FROM long_message_key WHERE plan_id=?", (plan_id,))]
                if not keys:
                    raise ValueError("分段私信缺少来源批次")
                for key in keys:
                    table = "receipt_attempt" if row["kind"] == "receipt" else "supplement_attempt"
                    if db.execute(f"UPDATE {table} SET state='sent' WHERE batch_key=? AND state='pending'", (key,)).rowcount != 1:
                        raise ValueError("分段私信来源状态不一致")
                    if row["kind"] == "receipt" and db.execute("UPDATE batch SET receipt_state='sent' WHERE key=? AND receipt_state='pending'", (key,)).rowcount != 1:
                        raise ValueError("分段回执批次状态不一致")
            db.execute("UPDATE long_message_plan SET part=?,state=?,before_count=-1,history_hash=? WHERE id=?",
                       (part + 1, "sent" if done else "ready", history_hash, plan_id))

    def daily_batch(self, day: str):
        with self.connect() as db:
            row = db.execute("SELECT * FROM daily_batch WHERE day=?", (day,)).fetchone()
            if not row:
                return None
            return {"day": row["day"], "articles": json.loads(row["articles"]), "recipients": json.loads(row["recipients"])}

    def save_daily_batch(self, day: str, articles: list[dict], recipients: list[dict]):
        datetime.fromisoformat(day)
        if len(articles) != 6 or len({article["id"] for article in articles}) != 6:
            raise ValueError("每日批次必须包含六篇不同文章")
        if not recipients or len({recipient["session"] for recipient in recipients}) != len(recipients):
            raise ValueError("每日收件名单为空或存在重复会话")
        with self.connect() as db:
            db.execute("INSERT INTO daily_batch VALUES(?,?,?,?)", (day, json.dumps(articles, ensure_ascii=False), json.dumps(recipients, ensure_ascii=False), time.time()))

    def recent_daily_article_ids(self, before: str):
        with self.connect() as db:
            rows = db.execute("SELECT articles FROM daily_batch WHERE day<? ORDER BY day DESC LIMIT 7", (before,)).fetchall()
            return {item["id"] for row in rows for item in json.loads(row["articles"])}

    def daily_send(self, day: str, session: str):
        with self.connect() as db:
            row = db.execute("SELECT * FROM daily_send WHERE day=? AND session=?", (day, session)).fetchone()
            return dict(row) if row else None

    def begin_daily_send(self, day: str, session: str, contact: str, text: str):
        with self.connect() as db:
            row = db.execute("SELECT recipients FROM daily_batch WHERE day=?", (day,)).fetchone()
            if not row or not any(item["session"] == session and item["contact"] == contact for item in json.loads(row["recipients"])):
                raise ValueError("联系人不在当日固定名单中")
            db.execute("INSERT INTO daily_send VALUES(?,?,?,?,?,?)", (day, session, contact, text, "pending", time.time()))

    def finish_daily_send(self, day: str, session: str, state: str):
        if state not in {"sent", "already"}:
            raise ValueError("无效推送状态")
        with self.connect() as db:
            if db.execute("UPDATE daily_send SET state=?,updated=? WHERE day=? AND session=? AND state='pending'", (state, time.time(), day, session)).rowcount != 1:
                raise ValueError("没有待确认的推送记录")
