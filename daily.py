"""Article selection and same-day deduplication for the daily message."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from core import PRIVATE_MESSAGE_LIMIT, normalize_article, parse_time, private_message_length, text_urls

SHANGHAI = timezone(timedelta(hours=8))


def now_shanghai():
    return datetime.now(SHANGHAI)


def choose_articles(articles: list[dict], now: datetime, recent_ids: set[str]) -> list[dict]:
    if now.tzinfo is None:
        raise ValueError("当前时间缺少时区")
    now = now.astimezone(SHANGHAI)
    unique = {}
    for article in articles:
        parsed = normalize_article(article.get("url", ""))
        if not parsed or parsed[0] != article.get("id"):
            raise ValueError("文章地址或编号不匹配")
        published = datetime.fromisoformat(article["published"].replace("Z", "+00:00"))
        if published.tzinfo is None:
            raise ValueError("文章发布时间缺少时区")
        published = published.astimezone(SHANGHAI)
        if published <= now:
            unique.setdefault(article["id"], (published, article))
    today = sorted((v for v in unique.values() if v[0].date() == now.date()), reverse=True, key=lambda v: v[0])
    older = [v for v in unique.values() if v[0].date() < now.date()]
    older.sort(reverse=True, key=lambda v: (v[1]["id"] not in recent_ids, v[0]))
    selected = [v[1] for v in (today + older)[:6]]
    if len(selected) != 6:
        raise ValueError("本人公开文章不足六篇或发布时间无法确认")
    return selected


def daily_text(articles: list[dict], now: datetime) -> str:
    if now.tzinfo is None:
        raise ValueError("当前时间缺少时区")
    if len(articles) != 6 or len({article["id"] for article in articles}) != 6:
        raise ValueError("每日推送必须是六篇不同的文章")
    if any(not (parsed := normalize_article(article.get("url", ""))) or parsed[0] != article["id"] for article in articles):
        raise ValueError("文章地址或编号不匹配")
    now = now.astimezone(SHANGHAI)
    dates = [datetime.fromisoformat(a["published"].replace("Z", "+00:00")) for a in articles]
    if any(date.tzinfo is None for date in dates):
        raise ValueError("文章发布时间缺少时区")
    is_new = all(date.astimezone(SHANGHAI).date() == now.date() for date in dates)
    lines = [f"{now.month}月{now.day}日{'新文' if is_new else '文章'}6篇，期待与您互访！"]
    lines.extend(f"【{index}】{article['url']}" for index, article in enumerate(articles, 1))
    result = "\n".join(lines)
    if private_message_length(result) > PRIVATE_MESSAGE_LIMIT:
        raise ValueError("六篇文章消息超过私信字数限制")
    return result


def daily_sent_in_history(messages: list[dict], now: datetime, own_user: str, aliases: set[str]) -> str:
    now = now.astimezone(SHANGHAI).replace(tzinfo=None)
    inherited = None
    today_ids = set()
    today_all_ids = set()
    unknown_ids = set()
    for message in messages:
        value = message.get("time", "").strip()
        if value:
            parsed = parse_time(value, now)
            if parsed is not None:
                inherited = parsed
            elif value[:1].isdigit() or value.startswith(("今天", "昨天", "前天")):
                inherited = None
        if not message.get("own"):
            continue
        ids, all_ids = set(), set()
        links = message.get("links", []) + text_urls(message.get("text", ""))
        for link in links:
            parsed = normalize_article(link)
            if not parsed:
                continue
            all_ids.add(parsed[0])
            parts = urlsplit(parsed[1])
            if (parts.hostname == "blog.csdn.net" and parts.path.split("/")[1] == own_user) or parts.hostname in aliases:
                ids.add(parsed[0])
        if inherited is None:
            unknown_ids.update(all_ids)
        elif inherited and inherited.date() == now.date():
            today_all_ids.update(all_ids)
            if message.get("delivery", "visible") == "visible":
                today_ids.update(ids)
    if len(today_ids) >= 6:
        return "sent"
    return "ambiguous" if len(today_all_ids | unknown_ids) >= 6 else "none"
