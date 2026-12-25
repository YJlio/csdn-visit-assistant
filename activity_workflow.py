"""Return visits triggered by individually attributable CSDN notices."""

import json
import re
from datetime import date, datetime, timedelta
from html import escape
from urllib.parse import parse_qs, urlsplit

from core import (
    PRIVATE_MESSAGE_LIMIT, batches_from_messages, normalize_article, ordinary_contact,
    parse_time, private_message_length, same_account, text_urls, unsupplemented_receipts,
)
from daily import now_shanghai
from daily_workflow import DailyWorkflow, NoVisibleProfileArticles
from workflow import (
    ArticleUnconfirmed, BrowserError, BrowserTimeout, CommentListUnconfirmed, DeliveryUnconfirmed, Stopped,
    InteractionPaused, Uncertain, Workflow, browser_error_diagnostic,
)


QUIET_REMINDER = "期待你的新文发布哦"


NOTICE_ACTIONS = {
    "点赞了你的博文": "点赞", "点赞了你的文章": "点赞",
    "收藏了你的博客": "收藏", "收藏了你的博文": "收藏", "收藏了你的文章": "收藏",
    "评论了你的博文": "评论", "评论了你的博客": "评论", "评论了你的文章": "评论",
    "回复了你的评论": "回复评论",
}
NOTICE_ROWS = r"""rows => rows.map(row => {
    const title = row.querySelector('.msg-title.item-title');
    const actor = title?.querySelector('a[href]');
    const action = [...title?.childNodes || []]
        .filter(node => node.nodeType === 3).map(node => node.textContent.trim()).join('');
    const group = /等\s*(?:[2-9]|[1-9]\d+)\s*人\s*(.+)$/.exec(action);
    const first = [...title?.childNodes || []].find(node => node.textContent.trim());
    const lead = !!group && !!actor && first?.contains(actor)
        && first.textContent.trim() === actor.innerText.trim();
    const article = row.querySelector('.comment-content-title a[href], .msg-text > .bb-span-wrap > a[href]');
    return {name: actor?.innerText.trim() || '', actor: actor?.href || '',
        action: group?.[1] || action, article: article?.href || '',
        stamp: row.querySelector('.msg-text em')?.innerText.trim() || '',
        single: !group && !!actor && title.querySelectorAll('a, b').length === 1, lead};
})"""


MANAGED_COMMENT_ROWS = """rows => rows.map(row => ({
    name: row.querySelector('.user-name')?.innerText.trim() || '',
    avatar: row.querySelector(':scope > .img-avatar-box img')?.src || '',
    actor: row.querySelector(':scope > .img-avatar-box img')?.closest('a[href]')?.href || '',
    text: row.querySelector('.comment-item-box')?.innerText.trim() || '',
    article: row.querySelector(':scope > a.article-info')?.href || '',
    stamp: row.querySelector('time[title]')?.getAttribute('title') || ''
}))"""

PUBLIC_COMMENT_ROWS = """rows => rows.map(row => {
    const author = row.querySelector('a.name-href');
    return {
        actor: author?.href || '', name: author?.innerText.trim() || '',
        account: row.getAttribute('data-replyname') || '',
        avatar: row.querySelector('img.avatar')?.src || '',
        text: row.querySelector('.new-comment')?.innerText.trim() || ''
    };
})"""


def comment_avatar(name, avatar_url):
    avatar = urlsplit(avatar_url)
    if (not name or avatar.scheme != "https" or not avatar.path.strip("/")
            or avatar.hostname not in ("i-avatar.csdnimg.cn", "profile-avatar.csdnimg.cn")):
        return None
    return name, avatar.path.split("!", 1)[0]


def comment_signature(row):
    identity = comment_avatar(row["name"], row["avatar"])
    text = " ".join(row["text"].split())
    return (identity, text) if identity and text else None


def managed_comment_accounts(response, page_number):
    accounts = {}
    try:
        payload = response.json() if response is not None and response.status == 200 else {}
        data = payload["data"]
        entries = data["list"]
        if payload["code"] != 200 or data["page"] != page_number or not isinstance(entries, list):
            return accounts
    except (BrowserError, ValueError, KeyError, TypeError):
        return accounts
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("status") != 1 or entry.get("openStatus") != 1:
            continue
        article, name, avatar, text, stamp, account = (
            entry.get(key) for key in ("articleUrl", "nickname", "avatar", "content", "postTime", "userName"))
        if not all(isinstance(value, str) and value for value in (article, name, avatar, text, stamp, account)):
            continue
        link = normalize_article(article)
        if not link or str(entry.get("articleId")) != link[0] or not re.fullmatch(r"[A-Za-z0-9_-]+", account):
            continue
        try:
            signature = comment_signature({"name": name.strip(), "avatar": avatar, "text": text})
        except ValueError:
            continue
        if signature:
            accounts.setdefault((link[0], stamp, signature), set()).add(account.casefold())
    return accounts


def managed_comment_notice(row, actor):
    return {
        "name": row["name"], "actor": actor, "action": "评论了你的文章",
        "article": row["article"], "stamp": row["stamp"], "single": True,
    }


def verified_managed_comments(managed, published):
    profiles = {}
    for row in published:
        signature = comment_signature(row)
        actor = urlsplit(row["actor"])
        account = re.fullmatch(r"/([A-Za-z0-9_-]+)/?", actor.path)
        if (signature and actor.scheme == "https" and actor.netloc == "blog.csdn.net"
                and account and (not row["account"] or same_account(account[1], row["account"]))):
            profiles.setdefault(signature, set()).add(f"https://blog.csdn.net/{account[1]}")
    notices = []
    for row in managed:
        actors = profiles.get(comment_signature(row), set())
        if len(actors) == 1:
            notices.append(managed_comment_notice(row, next(iter(actors))))
    return notices


def notice_date(stamp, now):
    parts = re.fullmatch(r"(\d+)(分钟|小时|秒)前", stamp)
    if parts:
        field = {"分钟": "minutes", "小时": "hours", "秒": "seconds"}[parts[2]]
        when = now - timedelta(**{field: int(parts[1])})
        return when.date() if when.date() == (when - timedelta(**{field: 1})).date() else None
    if stamp == "刚刚":
        return now.date() if now.hour or now.minute else None
    if re.fullmatch(r"昨天(?:\s+\d{1,2}:\d{2})?", stamp):
        return now.date() - timedelta(days=1)
    try:
        return date.fromisoformat(stamp)
    except ValueError:
        return None


def recent_notices(rows, owner, now):
    contacts = {}
    for row in rows:
        kind = NOTICE_ACTIONS.get(row["action"])
        try:
            actor = urlsplit(row["actor"])
        except ValueError:
            continue
        peer = re.fullmatch(r"/([A-Za-z0-9_-]+)/?", actor.path)
        article = normalize_article(row["article"])
        stamp = notice_date(row["stamp"], now)
        if (not kind or not (row["single"] or row.get("lead")) or actor.scheme != "https" or actor.netloc != "blog.csdn.net"
                or not peer or same_account(peer[1], owner) or not ordinary_contact(row["name"], "")
                or not article or not stamp or not 0 <= (now.date() - stamp).days < 7
                or urlsplit(article[1]).netloc != "blog.csdn.net"
                or not same_account(urlsplit(article[1]).path.split("/")[1], owner)):
            continue
        account = peer[1].casefold()
        data = {"session": peer[1], "contact": row["name"], "date": stamp.isoformat(),
                "source": article[1], "kinds": [kind]}
        current = contacts.get(account)
        if current is None or data["date"] > current["date"]:
            contacts[account] = data
        elif data["date"] == current["date"] and data["source"] == current["source"] and kind not in current["kinds"]:
            current["kinds"].append(kind)
    return contacts


def activity_actions(event):
    kinds = event["kinds"]
    return [action for action in ("点赞", "收藏", "评论")
            if action in kinds or (action == "评论" and "回复评论" in kinds)]


def activity_receipt(event, target):
    stamp = date.fromisoformat(event["date"])
    incoming = "、".join(event["kinds"])
    returned = "、".join(activity_actions(event))
    return (
        f"感谢您在{stamp:%Y年%m月%d日}与我的文章互动（{incoming}）：\n{event['source']}\n"
        f"我已回访您的文章，确认完成{returned}：\n{target}\n欢迎下次与您互访！"
    )


class ActivityWorkflow(Workflow):
    def __init__(self, *args, comments_only=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.comments_only = comments_only
        self.scan_issues = []
        self.activity_notes = {}
        self.recent_notice_sessions = set()

    def verify_login(self, page):
        page.locator('a.hasAvatar[href*="blog.csdn.net/"],a.csdn-profile-avatar[href*="blog.csdn.net/"]').first.wait_for(
            state="attached", timeout=8000)
        if not same_account(self.current_user(page), self.own):
            raise Uncertain("页面登录账号与任务账号不一致。")

    def managed_comment_rows(self):
        page = self.context.new_page()
        url = "https://mp.csdn.net/mp_blog/manage/comment"
        today = now_shanghai().date()
        cutoff = today - timedelta(days=6)
        by_article = {}
        verified = []
        known_contacts = {}
        matched_history = 0
        matched_console = 0
        responses = {}

        def observe_console(response):
            address = urlsplit(response.url)
            if (address.scheme != "https" or address.netloc != "bizapi.csdn.net"
                    or address.path != "/blog/phoenix/console/v1/comment/list" or response.request.method != "GET"):
                return
            query = parse_qs(address.query)
            pages = query.get("page", [])
            if query.get("type") == ["in"] and len(pages) == 1 and pages[0] in {"1", "2", "3", "4", "5"}:
                responses[int(pages[0])] = response

        for saved in self.store.daily_scans(today.isoformat()):
            identity = comment_avatar(saved["contact"], saved["avatar"])
            account = saved["session"]
            if identity and re.fullmatch(r"[A-Za-z0-9_-]+", account):
                known_contacts.setdefault(identity, set()).add(account.casefold())
        number = 1
        page.on("response", observe_console)
        try:
            response = self.goto_checked(page, url, "创作中心评论管理")
            if not response or response.status != 200:
                issue = "创作中心评论管理访问状态待核验"
                self.scan_issues.append(issue)
                self.log(issue)
                return []
            page.locator(".comment-nav-item.active").filter(has_text="我的文章评论").wait_for(timeout=15000)
            items = page.locator(".comment-tab-content .comment-list-box")
            items.first.or_(page.get_by_text(re.compile(r"^暂无(?:任何)?(?:相关)?(?:评论|数据)$"))).first.wait_for(
                state="visible", timeout=15000)
            while number <= 5:
                self.guard(page)
                self.verify_login(page)
                read = items.evaluate_all(MANAGED_COMMENT_ROWS)
                console_accounts = managed_comment_accounts(responses.pop(number, None), number)
                first_stamp = read[0]["stamp"] if read else ""
                older = False
                for row in read:
                    article = normalize_article(row["article"])
                    try:
                        stamp = datetime.fromisoformat(row["stamp"]).date()
                    except ValueError:
                        continue
                    older |= stamp < cutoff
                    if not cutoff <= stamp <= today or row["name"] == "我" or not article:
                        continue
                    source = urlsplit(article[1])
                    if source.netloc == "blog.csdn.net" and same_account(source.path.split("/")[1], self.own):
                        from_console = console_accounts.get((article[0], row["stamp"], comment_signature(row)), set())
                        row["article"] = article[1]
                        row["stamp"] = stamp.isoformat()
                        actor = row["actor"]
                        if re.fullmatch(r"https://blog\.csdn\.net/[A-Za-z0-9_-]+/?", actor):
                            verified.append(managed_comment_notice(row, actor))
                            continue
                        accounts = known_contacts.get(comment_avatar(row["name"], row["avatar"]), set())
                        if from_console:
                            if len(from_console) == 1 and (not accounts or from_console <= accounts):
                                account = next(iter(from_console))
                                verified.append(managed_comment_notice(row, f"https://blog.csdn.net/{account}"))
                                matched_console += 1
                            else:
                                by_article.setdefault(article[1], []).append(row)
                            continue
                        if len(accounts) == 1:
                            account = next(iter(accounts))
                            verified.append(managed_comment_notice(row, f"https://blog.csdn.net/{account}"))
                            matched_history += 1
                        else:
                            by_article.setdefault(article[1], []).append(row)
                more = page.locator('.pagination-wrapper button[aria-label="下一页"]').first
                if number == 5 or older or not more.is_visible() or not more.is_enabled() or not read:
                    break
                number += 1
                more.click(timeout=8000)
                page.wait_for_function(
                    """([number, previous]) => {
                        const active = document.querySelector('.pagination-wrapper [aria-current="true"]');
                        const first = document.querySelector('.comment-tab-content .comment-list-box time[title]');
                        return active?.textContent.trim() === number && first &&
                            first.getAttribute('title') !== previous;
                    }""", arg=[str(number), first_stamp], timeout=15000)
        except BrowserTimeout:
            self.guard(page)
            issue = f"评论管理第 {number} 页读取超时"
            self.scan_issues.append(issue)
            self.log(f"{issue}，继续核对已读取的评论。")
        finally:
            if not page.is_closed():
                page.remove_listener("response", observe_console)
                page.close()
        if matched_console:
            self.log(f"评论管理：已从页面加载数据核对 {matched_console} 条评论的作者账号。")
        if matched_history:
            self.log(f"评论管理：{matched_history} 条评论与本轮已核验的私信头像及账号匹配。")
        if not by_article:
            self.log(f"评论管理：{len(verified)} 条评论已确认账号。")
            return verified

        count = len(verified) + sum(len(group) for group in by_article.values())
        page = self.context.new_page()
        try:
            for url, rows in by_article.items():
                self.stopped()
                article_id = normalize_article(url)[0]
                try:
                    response = self.goto_checked(page, url, "打开我的文章核对评论者")
                    current = normalize_article(page.url)
                    if not response or response.status != 200 or not current or current[0] != article_id:
                        self.log(f"文章 {article_id} 的原文访问状态待核验。")
                        continue
                    self.verify_login(page)
                    if not same_account(self.article_author(page, article_id), self.own):
                        self.log(f"文章 {article_id} 的作者账号待核验。")
                        continue
                    try:
                        self.find_comment(page, "")
                    except CommentListUnconfirmed as exc:
                        self.log(f"文章 {article_id}：{exc} 核对已加载的评论。")
                    published = page.locator(
                        ".comment-list-box .comment-line-box, .comment-fold-content .comment-line-box"
                    ).evaluate_all(PUBLIC_COMMENT_ROWS)
                    matches = verified_managed_comments(rows, published)
                    verified.extend(matches)
                    self.log(f"文章 {article_id} 的评论区已核对 {len(matches)}/{len(rows)} 条评论，读取到 {len(published)} 条可比对记录。")
                except BrowserTimeout:
                    self.guard(page)
                    self.log(f"文章 {article_id} 的公开评论加载超时，评论者待核对。")
                except BrowserError as exc:
                    if not re.search(r"net::ERR_(SSL_PROTOCOL_ERROR|CONNECTION_(RESET|CLOSED)|TIMED_OUT)", str(exc)):
                        raise
                    issue = f"文章 {article_id} 的评论因网络连接错误待核对"
                    self.scan_issues.append(issue)
                    self.log(issue)
        finally:
            if not page.is_closed():
                page.close()
        remaining = count - len(verified)
        if remaining:
            self.scan_issues.append(f"评论管理仍有 {remaining} 条评论者账号待核验")
        self.log(f"评论管理：已核对 {len(verified)}/{count} 条评论的账号，{remaining} 条待核验。")
        return verified

    def notification_rows(self):
        rows = []
        now = now_shanghai()
        cutoff = now.date() - timedelta(days=6)
        for route, marker in (("index", ".msg-text.comment-text"), ("like", ".msg-text:not(.comment-text)")):
            self.stopped()
            page = self.context.new_page()
            number = 1
            label = "评论" if route == "index" else "赞和收藏"
            try:
                self.goto_checked(page, f"https://i.csdn.net/#/msg/{route}", "互动通知")
                items = page.locator(f".msg-list li.msg-item:has({marker})")
                items.first.or_(
                    page.get_by_text(re.compile(r"^(暂无(?:任何)?(?:消息|内容)|共\s*0\s*条(?:内容)?)$"))
                ).first.wait_for(state="visible", timeout=15000)
                # shortcut: 每类最多五页，扩大范围时应改为可续扫的通知索引。
                while number <= 5:
                    self.stopped()
                    self.verify_login(page)
                    loaded = items.evaluate_all(NOTICE_ROWS)
                    rows.extend(loaded)
                    next_page = page.locator(".page-box .page-next:not(.disabled)").first
                    if (number == 5 or not next_page.is_visible() or any(
                            (stamp := notice_date(row["stamp"], now)) and stamp < cutoff for row in loaded)):
                        break
                    previous = items.all_text_contents()
                    number += 1
                    next_page.click(timeout=8000)
                    page.wait_for_function(
                        """([number, marker, previous]) => {
                            const active = document.querySelector('.page-box .number-page.active');
                            const items = [...document.querySelectorAll('.msg-list li.msg-item:has(' + marker + ')')];
                            return active?.textContent.trim() === number && items.length &&
                                JSON.stringify(items.map(row => row.textContent)) !== JSON.stringify(previous);
                        }""", arg=[str(number), marker, previous], timeout=15000)
                    self.guard(page)
            except BrowserTimeout:
                self.guard(page)
                issue = f"{label}通知第 {number} 页读取超时"
                self.scan_issues.append(issue)
                self.log(f"{issue}，继续处理已读取的通知和本地断点。")
            finally:
                if not page.is_closed():
                    page.close()
        return rows

    def chat_history(self, event):
        session = event["session"]
        if not re.fullmatch(r"[A-Za-z0-9_-]+", session) or same_account(session, self.own):
            raise Uncertain("通知里的收件人账号无法确认。")
        target = f"https://im.csdn.net/ichat/{session}"
        if self.page.url != target:
            self.goto_checked(self.page, target, "互动回访私信")
        self.page.locator("header .user-name").filter(
            has_text=re.compile(r"^\s*" + re.escape(event["contact"]) + r"\s*$")
        ).wait_for(state="visible", timeout=8000)
        self.page.get_by_text("加载中...", exact=True).wait_for(state="hidden", timeout=10000)
        self.load_history()
        self.verify_login(self.page)
        if self.page.url != target or not self.contact_matches(event["contact"]):
            raise Uncertain("私信账号或会话发生变化。")
        return self.read_messages()

    def has_recent_share(self, event, messages):
        now = now_shanghai().replace(tzinfo=None)
        cutoff = (now.date() - timedelta(days=6)).isoformat()
        return any(batch.when == "unknown" or batch.when >= cutoff
                   for batch in batches_from_messages(event["contact"], event["session"], messages, self.own, now))

    def checked_article(self, page, url, session):
        article_id = normalize_article(url)[0]
        if normalize_article(page.url) != normalize_article(url):
            response = self.goto_checked(page, url, "互动回访文章")
            if not response or response.status != 200:
                return False
        self.guard(page)
        current = normalize_article(page.url)
        if not current or current[0] != article_id:
            return False
        details = page.locator(".article-info-box").first
        details.wait_for(state="visible", timeout=8000)
        self.verify_login(page)
        return same_account(self.article_author(page, article_id), session) and not re.search(
            r"私密|仅自己可见|粉丝可见|审核中|已下架|未公开", details.inner_text())

    def pick_article(self, event, page):
        actions = activity_actions(event)
        finished = {row["id"] for row in self.store.articles()
                    if ("点赞" not in actions or row["liked"] == 1)
                    and ("收藏" not in actions or row["collected"] == 1)
                    and ("评论" not in actions or self.comment_verified(row))}
        candidates, _ = DailyWorkflow.candidate_urls(self, finished, 1, account=event["session"])
        for article_id, candidate in sorted(candidates.items(), key=lambda item: item[1]["pinned"]):
            self.stopped()
            if article_id in finished:
                continue
            url = normalize_article(candidate["href"])[1]
            if any(tab != page and (item := normalize_article(tab.url)) and item[0] == article_id
                   for tab in self.context.pages):
                continue
            try:
                if not self.checked_article(page, url, event["session"]):
                    continue
                state = self.article_state(page) if "点赞" in actions or "收藏" in actions else {}
                if (("点赞" not in actions or state["like"] is True)
                        and ("收藏" not in actions or state["collect"] is True)
                        and ("评论" not in actions or self.find_comment(page))):
                    continue
            except (ArticleUnconfirmed, BrowserError):
                self.guard(page)
                continue
            return url
        raise Uncertain(f"主页当前列表没有找到可确认且尚需{'、'.join(actions)}的文章。")

    def record_state(self, key, before, after, count=-1, *, details=None):
        with self.store.connect() as db:
            updated = db.execute(
                "UPDATE activity_revisit SET state=?,before_count=?,details=COALESCE(?,details) WHERE key=? AND state=?",
                (after, count, json.dumps(details, ensure_ascii=False) if details is not None else None, key, before),
            ).rowcount
            if updated != 1:
                raise Uncertain("互动回访的本地状态已变化。")

    def send_receipt(self, key, event, messages, state, before_count):
        text = event["receipt"]
        expected = set(text_urls(text))

        def verified(shown):
            return expected == {item[1] for url in shown if (item := normalize_article(url))}

        matches = [item for item in messages if item.get("own") and item.get("text", "").strip() == text]
        if matches and matches[-1].get("delivery") == "visible" and verified(matches[-1].get("links", [])):
            if state != "pending" or len(matches) > before_count:
                self.record_state(key, state, "sent")
                return
        if state == "pending" or matches:
            raise Uncertain("旧回执仍待回读。")
        target = normalize_article(event.get("target", ""))
        if target and target[0] in self.unconfirmed_articles:
            raise Uncertain(f"文章 {target[0]} 本轮仍待核验，暂不发送互动回执。")
        editor = self.page.locator("#messageText")
        if not editor.is_enabled() or editor.input_value() not in ("", text):
            raise Uncertain("私信编辑框不可用或已有其他草稿。")
        sent = self.page.locator(".chatMsg .msg-item-right .text-box .msg").get_by_text(text, exact=True)
        before = sent.count()
        editor.fill(text)
        history = self.history_snapshot(messages)
        self.verify_send_target(editor, event["session"], text, history, event["contact"])
        self.record_state(key, state, "pending", before)
        try:
            self.verify_send_target(editor, event["session"], text, history, event["contact"])
        except (BrowserError, Stopped, Uncertain):
            self.record_state(key, "pending", state)
            raise
        editor.press("Enter")
        sent.nth(before).wait_for(timeout=10000)
        bubble = self.confirm_sent_bubble(sent, event["session"], before, event["contact"])
        if bubble.get("failed") or bubble.get("text") != text or not verified(bubble.get("links", [])):
            raise Uncertain("回执气泡与发送内容不一致。")
        self.record_state(key, "pending", "sent")

    def save_plan(self, key, event, state):
        with self.store.connect() as db:
            db.execute("INSERT INTO activity_revisit(key,details,state) VALUES (?,?,?)",
                       (key, json.dumps(event, ensure_ascii=False), state))

    def completed_private_visit(self, event):
        # Preserve the duplicate check on old queued plans, but don't let a past
        # exchange permanently exclude a new arrival in the notification window.
        cutoff = (now_shanghai().date() - timedelta(days=6)).isoformat()
        batches = [batch for batch in self.store.batches()
                   if same_account(batch["session"], event["session"]) and batch["receipt_state"] == "sent"
                   and (event["date"] < cutoff or batch["source_time"] == "unknown" or batch["source_time"] >= cutoff)]
        if not batches:
            return False
        ownership = self.store.source_ownership()
        completed = {row["id"] for row in self.store.articles()
                     if row["id"] not in self.unconfirmed_articles
                     and row["liked"] == row["collected"] == 1 and self.comment_verified(row)}
        for batch in batches:
            links = json.loads(batch["urls"])
            owned = {aid for aid, _ in links if ownership.get((batch["key"], aid)) == "own"}
            if owned and owned <= completed and all(
                    ownership.get((batch["key"], aid)) in ("own", "other", "unavailable") for aid, _ in links):
                return True
        return False

    def defer_to_private_message(self, key, event, state, detail):
        if state:
            self.record_state(key, state, "shared")
        else:
            self.save_plan(key, event, "shared")
        self.log(f"{event['contact']}：{detail}")
        return False

    def revisit(self, key, event, plan):
        state = plan["state"] if plan else None
        if state in (None, "queued") and self.completed_private_visit(event):
            return self.defer_to_private_message(key, event, state, "私信互访已完成，跳过主页回访。")
        messages = self.chat_history(event)
        if state == "pending":
            self.send_receipt(key, event, messages, state, plan["before_count"])
            return
        if state in (None, "queued") and self.has_recent_share(event, messages):
            return self.defer_to_private_message(key, event, state, "近期已私信发过文章，交由互访回执处理。")
        if self.message_limit_active(messages):
            raise Uncertain("该会话有平台发送限制。")
        if state != "interacted":
            try:
                self.complete_visit(key, event, state)
            except NoVisibleProfileArticles as exc:
                if state:
                    self.record_state(key, state, "no_articles")
                else:
                    self.save_plan(key, event, "no_articles")
                self.log(f"{event['contact']}：{exc}")
                return "no_articles"
            messages = self.chat_history(event)
            if self.message_limit_active(messages):
                raise Uncertain("该会话有平台发送限制，回执待核验。")
        self.send_receipt(key, event, messages, "interacted", -1)

    def complete_visit(self, key, event, state):
        actions = activity_actions(event)
        if not actions:
            raise Uncertain("通知中的互动动作无法确认。")
        url = event.get("target")
        opened = [page for page in self.context.pages if normalize_article(page.url) == normalize_article(url)] if url else []
        if len(opened) > 1:
            raise Uncertain("待核验文章打开了多个标签页。")
        page = opened[0] if opened else self.new_article_page()
        keep = bool(opened)
        try:
            if url:
                if not self.checked_article(page, url, event["session"]):
                    raise Uncertain("续跑文章的作者或访问状态无法确认。")
            else:
                url = self.pick_article(event, page)
            receipt = activity_receipt(event, url)
            if private_message_length(receipt) > PRIVATE_MESSAGE_LIMIT:
                raise Uncertain("互动回执超过 500 字符。")
            if not event.get("target"):
                event.update(target=url, receipt=receipt, return_actions=actions)
                if state is None:
                    self.save_plan(key, event, "ready")
                else:
                    self.record_state(key, "queued", "ready", details=event)
            article_id = normalize_article(url)[0]
            keep = True
            with self.store.connect() as db:
                db.execute("INSERT OR IGNORE INTO article(id,url,contact,updated) VALUES(?,?,?,0)",
                           (article_id, url, event["contact"]))
            if article_id in self.unconfirmed_articles:
                raise Uncertain(f"文章 {article_id} 在本轮私信回访中仍待核验。")
            for action, control in (("收藏", "collect"), ("点赞", "like")):
                if action in actions:
                    result = self.interact(page, article_id, control, offer_recheck=True)
                    self.log(f"文章 {article_id}：{action}" + ("待核对。" if result is False else "已确认。"))
            if "评论" in actions:
                try:
                    self.ensure_comment(article_id, page)
                except ArticleUnconfirmed:
                    row = next(item for item in self.store.articles() if item["id"] == article_id)
                    if row["comment_state"] != "pending" or not self.reconcile_submitted_comment(article_id, page):
                        raise
            self.verify_visit_actions(page, article_id, actions)
            if "评论" in actions:
                self.resolve_manual_handoff(article_id, "confirmed")
            event.update(receipt=receipt, return_actions=actions)
            self.record_state(key, "ready", "interacted", details=event)
            self.log(f"文章 {article_id}：本次回访的{'、'.join(actions)}已确认。")
            keep = False
        finally:
            if not keep and not page.is_closed():
                page.close()

    def verify_visit_actions(self, page, article_id, actions):
        row = next(item for item in self.store.articles() if item["id"] == article_id)
        if "评论" in actions and not self.comment_verified(row):
            raise Uncertain(f"文章 {article_id} 的评论仍待核验。")
        if "点赞" not in actions and "收藏" not in actions:
            return
        state = self.article_state(page)
        if "点赞" in actions and (row["liked"] != 1 or state["like"] is not True):
            raise Uncertain(f"文章 {article_id} 的点赞仍待核验。")
        if "收藏" in actions:
            collected = state["collect"]
            if state["side"] and row["collected"] == 1:
                collected = True
            elif state["side"]:
                collected = self.collection_folder(page, article_id, True)
            if collected is not True:
                raise Uncertain(f"文章 {article_id} 的收藏仍待核验。")
            if row["collected"] != 1:
                self.store.set_article(article_id, collected=1)

    def execute(self):
        with self.store.connect() as db:
            pending = db.execute("""
                SELECT * FROM activity_revisit WHERE state IN ('pending','interacted','ready','queued')
                ORDER BY CASE state WHEN 'pending' THEN 0 WHEN 'interacted' THEN 1
                                    WHEN 'ready' THEN 2 ELSE 3 END, rowid
            """)
            plans = {row["key"]: dict(row) for row in pending}
        self.scan_started_at = now_shanghai()
        self.report_path = None
        self.scan_issues.clear()
        self.scan_finished = False
        tasks = {}
        in_progress, pending_dates = set(), {}
        for key, plan in plans.items():
            event = json.loads(plan["details"])
            session = event["session"].casefold()
            if plan["state"] == "pending":
                pending_dates[session] = max(pending_dates.get(session, ""), event["date"])
            else:
                in_progress.add(session)
            if not self.comments_only or "评论" in event["kinds"]:
                tasks[key] = event
        self.activity_notes = dict.fromkeys(tasks, "")
        self.bridge.progress("扫描评论区", 0, 0, "正在读取创作中心「我的文章评论」")
        rows = self.managed_comment_rows()
        if not self.comments_only:
            rows.extend(self.notification_rows())
        now = now_shanghai()
        contacts = recent_notices(rows, self.own, now)
        yesterday = (now.date() - timedelta(days=1)).isoformat()
        self.recent_notice_sessions = {session for session, event in contacts.items() if event["date"] >= yesterday}
        self.scan_finished = not self.scan_issues
        with self.store.connect() as db:
            for session, event in contacts.items():
                if session in in_progress or event["date"] <= pending_dates.get(session, ""):
                    continue
                key = session + ":" + event["date"]
                inserted = db.execute("""
                    INSERT INTO activity_revisit(key,details,state) VALUES (?,?,'queued')
                    ON CONFLICT(key) DO NOTHING
                """, (key, json.dumps(event, ensure_ascii=False))).rowcount
                if inserted:
                    plans[key] = {"state": "queued"}
                    tasks[key] = event
                    self.activity_notes[key] = ""
                    if session in pending_dates:
                        self.log(f"{event['contact']}：{event['date']} 的新互动已入队，旧回执单独核对。")
        done = skipped = skipped_empty = 0
        unit = "批" if len({event["session"].casefold() for event in tasks.values()}) < len(tasks) else "位"
        scan_status = "评论区扫描" if self.comments_only else "互动来源扫描"
        coverage = "完成" if self.scan_finished else "未完整"
        self.log(f"{scan_status}{coverage}，{len(contacts)} 位来源已核对，{len(tasks)} {unit}待检查。")
        for index, (key, event) in enumerate(tasks.items(), 1):
            self.stopped()
            self.bridge.progress("互动回访", done + skipped + skipped_empty, len(tasks),
                                 f"正在检查第 {index}/{len(tasks)} {unit} {event['contact']} · 已完成 {done} {unit}")
            try:
                result = self.revisit(key, event, plans.get(key))
            except InteractionPaused as exc:
                self.activity_notes[key] = str(exc)
                raise
            except (BrowserError, Uncertain) as exc:
                self.guard(self.page)
                detail = str(exc) if isinstance(exc, Uncertain) else "，".join(browser_error_diagnostic(exc))
                self.activity_notes[key] = detail
                self.log(f"{event['contact']}：{detail}")
                continue
            if result == "no_articles":
                skipped_empty += 1
            elif result is False:
                skipped += 1
            else:
                done += 1
                self.log(f"{event['contact']}：互动回访及私信回执已确认。")
        processed = done + skipped + skipped_empty
        waiting = len(tasks) - processed
        detail = (f"核验完成 {done} {unit} · 已有私信跳过 {skipped} {unit} · "
                  f"无可见文章跳过 {skipped_empty} {unit} · 待核验 {waiting} {unit}")
        self.log(f"互动回访：{detail}")
        if not self.scan_finished:
            stage = f"{scan_status}未完整" if self.comments_only else "通知扫描未完整"
        elif waiting:
            stage = "互动回访仍有待核验"
        elif done:
            stage = "互动回访及回执已确认"
        elif skipped_empty:
            stage = "互动回访检查完成"
        elif skipped:
            stage = "已按私信记录排除"
        else:
            stage = "未发现需要互动回访的人"
        self.bridge.progress(stage, processed, len(tasks), f"已检查 {len(tasks)}/{len(tasks)} {unit} · {detail}")
        return f"{stage} · {detail}"

    def write_report(self):
        statuses = {"queued": "待检查", "ready": "文章互动待核验", "interacted": "对应动作已确认，待发回执",
                    "pending": "回执已尝试，待回读", "sent": "互动及回执已确认", "shared": "已按私信记录排除",
                    "no_articles": "无可见文章，已跳过"}
        scan_label = "评论区扫描" if self.comments_only else "通知扫描"
        scan_status = "完成" if self.scan_finished else "未完整"
        lines = ["# 互动回访明细", "", self.task_state, "",
                 f"{scan_label}{scan_status}", *self.scan_issues]
        with self.store.connect() as db:
            for key, note in self.activity_notes.items():
                row = db.execute("SELECT details,state FROM activity_revisit WHERE key=?", (key,)).fetchone()
                if row is None:
                    continue
                event = json.loads(row["details"])
                contact = escape(" ".join(event["contact"].split()))
                lines.extend(["", f"- {contact}（{event['date']}） · {statuses[row['state']]}",
                              f"  - 收到的互动（{'、'.join(event['kinds'])}） {event['source']}"])
                if event.get("target"):
                    lines.append(f"  - 回访文章 {event['target']}")
                if event.get("return_actions"):
                    lines.append(f"  - 对应回访动作 {'、'.join(event['return_actions'])}")
                if note:
                    lines.append(f"  - 待核验原因 {escape(' '.join(note.split()))}")
        if self.report_path is None:
            self.report_path = self.root / f"互动回访明细-{self.own}-{self.scan_started_at:%Y%m%d-%H%M%S-%f}.md"
        tmp = self.report_path.with_suffix(".tmp")
        tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        tmp.replace(self.report_path)
        return self.report_path


class MutualVisitWorkflow(Workflow):
    def execute(self):
        super().execute()
        self.stopped()
        if self.limit_receipts:
            return f"今日评论已达上限，已处理可核验的回执 · {self.review_recent_chats()}"
        self.task_state = "私信列表处理结束，开始评论区补查"
        self.checkpoint_report()
        self.log(self.task_state)
        activity = ActivityWorkflow(self.root, self.browser, self.model, self.cooldown, self.bridge,
                                    cdp_url=self.cdp_url, comments_only=True)
        activity.context = self.context
        activity.page = self.page
        activity.store = self.store
        activity.own = self.own
        activity.local_comment_mode = self.local_comment_mode
        activity.unconfirmed_articles.update(self.unconfirmed_articles)
        try:
            activity.task_state = activity.execute()
        except Stopped:
            activity.task_state = "评论区补查已停止"
            raise
        except (BrowserError, Uncertain):
            activity.task_state = "评论区补查中断"
            raise
        finally:
            activity.checkpoint_report()
        pending = len(self.unconfirmed_articles)
        private_status = f"私信列表已处理，{pending} 篇待核验" if pending else "私信列表已处理"
        reminder_count = self.send_quiet_reminders(activity)
        reminder_status = f" · 主动提醒已确认 {reminder_count} 位" if reminder_count else ""
        review = self.review_recent_chats()
        return f"{private_status} · {activity.task_state}{reminder_status} · {review}"

    def review_recent_chats(self):
        stage = "结束复查"
        self.bridge.status("正在复查最近 20 个普通会话是否有遗漏")
        self.guard(self.page)
        if not same_account(self.current_user(self.page), self.own):
            raise Uncertain("结束复查时登录账号发生变化，无法核对。")
        ordinary = [row for row in self.chat_sidebar_rows() if ordinary_contact(row["name"], row["relation"])]
        entries = ordinary[:20]
        names = [row["name"] for row in ordinary]
        self.log(f"{stage}：固定最近 {len(entries)} 个普通会话，逐个回读聊天并对照本地互动和回执记录。")
        self.bridge.progress(stage, 0, len(entries), "最近普通会话")
        articles = {row["id"]: row for row in self.store.articles()}
        ownership = self.store.source_ownership()
        attempts, supplements = self.store.receipt_attempts(), self.store.supplements()
        stored = {}
        for batch in self.store.batches():
            stored.setdefault(batch["session"].casefold(), {})[batch["key"]] = batch
        with self.store.connect() as db:
            parts = {(row["kind"], row["batch_key"]): json.loads(row["parts"]) for row in db.execute("""
                SELECT k.kind, k.batch_key, p.parts FROM long_message_key k
                JOIN long_message_plan p ON p.id=k.plan_id WHERE p.state='sent'
            """)}
        current = set(self.batch_keys) | set(self.deferred_keys)
        now = datetime.now()
        cutoff = (now - timedelta(days=7)).isoformat(timespec="minutes")
        checked = visits = receipts = 0
        for entry in entries:
            self.stopped()
            name = entry["name"]
            chat = self.read_sidebar_chat(entry) if names.count(name) == 1 else None
            if chat is None:
                self.log(f"{stage} · {name}：会话未能核验。")
                continue
            session, messages = chat
            if not same_account(self.current_user(self.page), self.own):
                raise Uncertain("结束复查时登录账号发生变化，无法核对。")
            seen = {batch.key: batch for batch in batches_from_messages(name, session, messages, self.own, now)}
            saved = stored.get(session.casefold(), {})
            own_messages = {message.get("text", "").strip() for message in messages
                            if message.get("own") and message.get("delivery") == "visible"}
            needs_links = {batch.key for group in unsupplemented_receipts(name, session, messages, self.own, now, attempts)
                           for batch in group}
            pending_visit, pending_receipt = set(), set()
            for key in seen.keys() | saved.keys():
                source = seen.get(key)
                record = saved.get(key, {})
                stamp = source.when if source else record["source_time"]
                if (key not in current and key not in needs_links and stamp != "unknown" and stamp < cutoff
                        and record.get("receipt_state") not in ("none", "pending")
                        and supplements.get(key, {}).get("state") != "pending"):
                    continue
                links = source.links if source else json.loads(record["urls"])
                relevant = set()
                for aid, _ in links:
                    owner = ownership.get((key, aid))
                    article = articles.get(aid, {})
                    if owner == "other":
                        continue
                    relevant.add(aid)
                    if owner == "unavailable" and article.get("comment_state") == "unavailable":
                        continue
                    if (aid in self.unconfirmed_articles or owner != "own" or article.get("liked") != 1
                            or article.get("collected") != 1 or not self.comment_verified(article)):
                        pending_visit.add(aid)
                if not relevant:
                    continue
                attempt = attempts.get(key, {})
                sent = parts.get(("receipt", key), [attempt.get("text")])
                confirmed = source and (source.receipt == "sent" or
                                        (attempt.get("state") == "sent" and own_messages.issuperset(sent)))
                supplement = supplements.get(key, {})
                if key in needs_links or supplement.get("state") == "pending":
                    sent = parts.get(("supplement", key), [supplement.get("text")])
                    confirmed = confirmed and supplement.get("state") == "sent" and own_messages.issuperset(sent)
                if not confirmed:
                    pending_receipt.update(relevant)
            checked += 1
            visits += bool(pending_visit)
            receipts += bool(pending_receipt)
            if pending_visit or pending_receipt:
                self.log(f"{stage} · {name}：互动待核验 {', '.join(sorted(pending_visit)) or '无'}，"
                         f"回执待核验 {', '.join(sorted(pending_receipt)) or '无'}。")
            self.bridge.progress(stage, checked, len(entries), name)
        summary = f"最近会话复查 {checked}/{len(entries)}"
        if checked != len(entries) or visits or receipts:
            summary += f" · {len(entries) - checked} 位未核验 · 互动待核验 {visits} 位 · 回执待核验 {receipts} 位"
        else:
            summary += " · 未发现遗漏" if checked else " · 暂无可核验会话"
        self.bridge.progress(stage, checked, len(entries), summary)
        self.log(summary)
        return summary

    def send_quiet_reminders(self, activity):
        if not self.reminder_contacts:
            return 0
        with self.store.connect() as db:
            planned = db.execute("SELECT details FROM activity_revisit WHERE state IN ('queued','ready','interacted','pending')")
            blocked = {json.loads(row["details"])["session"].casefold() for row in planned}
        blocked.update(activity.recent_notice_sessions)
        blocked.update(plan["session"].casefold() for plan in self.store.long_messages())
        supplements = self.store.supplements()
        batches = self.store.batches()
        current_keys = set(self.batch_keys)
        blocked.update(batch["session"].casefold() for batch in batches
                       if batch["receipt_state"] == "pending"
                       or (batch["key"] in current_keys and batch["receipt_state"] != "sent")
                       or supplements.get(batch["key"], {}).get("state") == "pending")
        known = {batch["session"].casefold() for batch in batches if batch["receipt_state"] == "sent"}
        completed = 0
        today = now_shanghai().date().isoformat()
        for chat in self.store.daily_scans(today):
            self.stopped()
            signature = self.reminder_contacts.get((chat["contact"], chat["avatar"]))
            session = chat["session"]
            if (not signature or signature != chat.get("preview_hash")
                    or session.casefold() not in known or session.casefold() in blocked):
                continue
            if not self.open_chat_or_skip(chat["contact"], session) or not self.load_history_or_skip(chat["contact"]):
                continue
            try:
                completed += self.send_quiet_reminder_if_due(chat["contact"], session, self.read_messages())
            except DeliveryUnconfirmed as exc:
                self.log(f"{chat['contact']}：主动提醒待核验。{exc} 已跳过该联系人，继续其他会话。")
        if completed:
            self.log(f"主动提醒已发送并回读 {completed} 位。")
        return completed

    def send_quiet_reminder_if_due(self, contact, session, messages):
        matching = [row for row in messages if row.get("own") and row.get("text", "").strip() == QUIET_REMINDER]
        prior = self.store.quiet_reminder(session)
        if prior and prior["state"] == "pending":
            if len(matching) > prior["before_count"] and matching[-1].get("delivery") == "visible":
                return self.store.finish_quiet_reminder(session, prior["incoming"])
            return False
        if self.message_limit_active(messages):
            self.log(f"{contact}：私信有发送限制，主动提醒暂缓。")
            return False
        now = now_shanghai().replace(tzinfo=None)
        latest_time = stamp = None
        incoming = None
        reminded = False
        for row in messages:
            label = row.get("time", "")
            if label:
                parsed = parse_time(label, now)
                if parsed or re.match(r"^(?:\d{1,4}[-/]\d|今天|昨天|前天)", label):
                    stamp = parsed
            text = row.get("text", "").strip()
            if not text and not row.get("links"):
                continue
            latest_time = stamp
            if not row.get("own"):
                incoming = [stamp.isoformat() if stamp else "", text, row.get("links", [])]
                reminded = False
            elif text == QUIET_REMINDER:
                reminded = True
        if not incoming or not latest_time or reminded or now - latest_time <= timedelta(days=1):
            return False
        anchor = self.history_hash(incoming)
        if prior and prior["incoming"] == anchor:
            return False
        editor = self.page.locator("#messageText")
        if not editor.is_enabled() or editor.input_value().strip():
            return False
        sent = self.page.locator(".chatMsg .msg-item-right .text-box .msg").get_by_text(QUIET_REMINDER, exact=True)
        before = sent.count()
        editor.fill(QUIET_REMINDER)
        history = self.history_snapshot(messages)
        self.verify_send_target(editor, session, QUIET_REMINDER, history, contact)
        if not self.store.begin_quiet_reminder(session, anchor, before):
            return False
        self.verify_send_target(editor, session, QUIET_REMINDER, history, contact)
        self.research_action(self.page, "发送主动提醒")
        editor.press("Enter")
        try:
            sent.nth(before).wait_for(timeout=10000)
            bubble = self.confirm_sent_bubble(sent, session, before, contact)
        except BrowserTimeout as exc:
            self.guard(self.page)
            raise DeliveryUnconfirmed("未能回读新增消息。") from exc
        if bubble.get("failed") or bubble.get("text") != QUIET_REMINDER:
            raise DeliveryUnconfirmed("新增消息未通过核验。")
        return self.store.finish_quiet_reminder(session, anchor)
