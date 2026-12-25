"""Explicitly started daily delivery of six verified follower-only CSDN articles."""

from __future__ import annotations

import re
import time
from datetime import datetime
from urllib.parse import parse_qs, urljoin, urlsplit

from core import normalize_article, ordinary_contact, same_account
from daily import SHANGHAI, choose_articles, daily_sent_in_history, daily_text, now_shanghai
from workflow import BrowserError, BrowserTimeout, CandidateUnavailable, DeliveryUnconfirmed, HistoryUnavailable, Uncertain, Workflow


class NoVisibleProfileArticles(CandidateUnavailable):
    """The other author's article tab has loaded its empty state."""


class DailyWorkflow(Workflow):
    def recipients(self):
        self.page.locator(".msg-item_inner .who-msg").first.wait_for(state="visible", timeout=30000)
        rows = self.page.locator(".msg-item_inner").evaluate_all("""nodes => nodes.map(e => ({
          name:e.querySelector('.who-msg')?.innerText?.trim() || '',
          relation:e.querySelector('.msg-relation')?.innerText?.trim() || ''
        }))""")
        names = [row["name"] for row in rows if ordinary_contact(row["name"], row["relation"])]
        recipients, seen = [], set()
        for name in names:
            if names.count(name) != 1:
                self.log(f"{name} 存在同名会话，未纳入每日推送。")
                continue
            self.open_chat(name)
            session = urlsplit(self.page.url).path.rsplit("/", 1)[-1]
            if not re.fullmatch(r"[A-Za-z0-9_-]+", session) or session == "ichat" or same_account(session, self.own):
                self.log(f"{name} 的会话账号无法确认，未纳入每日推送。")
                continue
            if session not in seen:
                seen.add(session)
                recipients.append({"contact": name, "session": session})
        if not recipients:
            raise Uncertain("当前列表没有可确认的普通会话。")
        self.log(f"本次固定 {len(recipients)} 个当前列表联系人。")
        return recipients

    def candidate_urls(self, recent: set[str], minimum: int, *, account=None, scan=None):
        own_profile = account is None
        home_label = "本人主页" if own_profile else "对方主页"
        account = account or self.own
        last_page_change = scan.get("last_page_change") if scan is not None else None

        def pace_pagination():
            nonlocal last_page_change
            if not own_profile:
                return
            if last_page_change is not None:
                remaining = 2 - (time.monotonic() - last_page_change)
                if remaining > 0:
                    self.bridge.stop.wait(remaining)
                    self.stopped()
            last_page_change = time.monotonic()
            if scan is not None:
                scan["last_page_change"] = last_page_change
            self.research_action(profile, "本人文章列表翻页")

        profile = scan.get("page") if scan is not None else None
        if profile is None:
            profile = self.context.new_page()
            if scan is not None:
                scan["page"] = profile
        preserve = False
        step = "打开主页"
        observe_list = not own_profile and (scan is None or "found" not in scan)
        list_response = None

        def observe_profile_list(response):
            nonlocal list_response
            address = urlsplit(response.url)
            if (address.scheme, address.netloc, address.path) != (
                    "https", "blog.csdn.net", "/community/home-api/v1/get-business-list"):
                return
            query = parse_qs(address.query)
            users = query.get("username", [])
            if (response.request.method == "GET" and query.get("page") == ["1"]
                    and query.get("businessType") == ["blog"] and len(users) == 1
                    and same_account(users[0], account)):
                list_response = response

        if observe_list:
            profile.on("response", observe_profile_list)
        try:
            selector = "article.blog-list-box, #articleMeList-blog .article-list .article-item-box"
            if scan is None or "found" not in scan:
                profile.bring_to_front()
                response = self.goto_checked(profile, f"https://blog.csdn.net/{account}?type=blog", home_label)
                if not response or response.status != 200:
                    raise Uncertain(f"{home_label}无法确认访问状态。")
                step = "等待文章列表"
                article_list = profile.locator(selector).first

                def wait_for_articles():
                    nonlocal list_response
                    if own_profile:
                        article_list.wait_for(state="visible", timeout=15000)
                        return
                    originals = profile.locator(".user-profile-head-info-r-c a").filter(
                        has=profile.get_by_text("原创", exact=True))
                    zero = originals.locator(".user-profile-statistics-num").filter(
                        has_text=re.compile(r"^\s*(?:0|暂无)\s*$"), visible=True)
                    active = profile.locator("li.active").filter(has_text=re.compile(r"^\s*文章\s*$"), visible=True)
                    article_tab = profile.locator("#navList-box").filter(has=active)
                    empty = article_tab.locator(".no-data-writeguide-con .no-data").filter(
                        has_text="创作属于自己的第一篇文章", visible=True)
                    deadline = time.monotonic() + 15
                    article_list.filter(visible=True).or_(empty).first.wait_for(state="visible", timeout=15000)
                    response_empty = False
                    while not article_list.is_visible():
                        self.stopped()
                        if list_response is not None:
                            observed, list_response = list_response, None
                            try:
                                payload = observed.json() if observed.status == 200 else {}
                                data = payload["data"]
                                response_empty = payload["code"] == 200 and data["total"] == 0 and data["list"] == []
                            except (BrowserError, ValueError, KeyError, TypeError):
                                response_empty = False
                        if empty.is_visible() and (response_empty or zero.is_visible()):
                            self.guard(profile)
                            current = urlsplit(profile.url)
                            if (current.scheme != "https" or current.netloc != "blog.csdn.net"
                                    or not same_account(current.path.strip("/"), account)):
                                raise Uncertain("对方主页账号无法确认。")
                            if empty.is_visible() and not profile.locator(selector).count():
                                raise NoVisibleProfileArticles("对方主页没有可见文章，已跳过回访。")
                        if time.monotonic() >= deadline:
                            raise BrowserTimeout("对方主页文章列表未就绪")
                        profile.wait_for_timeout(250)

                try:
                    wait_for_articles()
                except BrowserTimeout:
                    self.guard(profile)
                    self.log(f"{home_label}文章列表加载超时，正在刷新原页面并重试。")
                    step = "刷新后等待文章列表"
                    try:
                        list_response = None
                        response = self.reload_checked(profile, home_label, wait_for_network=False)
                        if not response or response.status != 200:
                            preserve = True
                            raise CandidateUnavailable(f"{home_label}刷新后仍未正常加载，页面已保留。")
                        wait_for_articles()
                        self.guard(profile)
                    except BrowserError as exc:
                        self.guard(profile)
                        preserve = True
                        raise CandidateUnavailable(f"{home_label}刷新后文章列表仍未加载，页面已保留。") from exc
                    self.log(f"{home_label}文章列表已恢复，继续选文。")
            found = scan.setdefault("found", {}) if scan is not None else {}
            visited_pages = scan.setdefault("visited_pages", set()) if scan is not None else set()
            stable = 0
            for _ in range(40):
                self.guard(profile)
                step = "读取文章列表"
                rows = profile.locator(selector).evaluate_all("""nodes => nodes.map(e => ({
                  href:e.querySelector(':scope > a[href], :scope > h4 > a[href]')?.href || '',
                  pinned:!!e.querySelector(':scope > .settop') || (e.querySelector('.blog-list-footer-left')?.innerText || '').includes('置顶'),
                  legacy:e.classList.contains('article-item-box'),
                  zeroComments:/^0\\s*评论(?:\\s|$|·)/.test(e.querySelector('.comment-num')?.textContent.trim() || '')
                }))""")
                legacy = any(row.get('legacy') for row in rows)
                if legacy:
                    owner = profile.locator('#uid [username]').first
                    if not owner.count() or not same_account(owner.get_attribute('username') or '', account):
                        raise Uncertain('本人文章列表的账号无法确认。')
                before = len(found)
                for row in rows:
                    normalized = normalize_article(row["href"])
                    if normalized:
                        found.setdefault(normalized[0], row)
                if sum(not row['pinned'] and article_id not in recent for article_id, row in found.items()) >= minimum:
                    return found, False
                if legacy:
                    next_page = profile.locator('#articleMeList-blog .pagination-box .js-page-next').first
                    if not next_page.is_visible():
                        raise Uncertain('本人文章分页无法确认，页面已保留。')
                    if 'ui-pager-disabled' in (next_page.get_attribute('class') or '').split():
                        return found, True
                    current = profile.locator('#articleMeList-blog .pagination-box [data-page].focus').first
                    number = current.get_attribute('data-page') if current.count() else ''
                    if not number or not number.isdigit():
                        raise Uncertain('本人文章当前页码无法确认。')
                    fingerprint = ('legacy', number, tuple(row['href'] for row in rows))
                    if fingerprint in visited_pages:
                        raise Uncertain('本人文章分页未产生新结果，无法确认是否加载完整。')
                    visited_pages.add(fingerprint)
                    step = "加载本人文章下一页"
                    pace_pagination()
                    next_page.click(timeout=10000)
                    for _ in range(15):
                        self.guard(profile)
                        try:
                            profile.wait_for_function("""([number, seen]) => {
                              const current = document.querySelector('#articleMeList-blog .pagination-box [data-page].focus')?.getAttribute('data-page');
                              const links = [...document.querySelectorAll('#articleMeList-blog .article-list .article-item-box > h4 > a[href]')].map(a => a.href);
                              return current === number && links.some(link => !seen.includes(link));
                            }""", arg=[str(int(number) + 1), [row['href'] for row in rows]], timeout=1000)
                            break
                        except BrowserTimeout:
                            continue
                    else:
                        raise Uncertain('本人文章分页尚未加载完成，无法确认列表范围。')
                    continue
                more = profile.locator('.item-loading a').filter(has_text='加载更多').first
                if more.is_visible():
                    target = urljoin(profile.url, more.get_attribute('href') or '')
                    try:
                        parts = urlsplit(target)
                        valid = (parts.scheme == 'https' and parts.hostname == 'blog.csdn.net' and not parts.username
                                 and not parts.password and not parts.port
                                 and re.fullmatch(r'/' + re.escape(account) + r'/article/list/\d+/?', parts.path))
                    except ValueError:
                        valid = False
                    if not valid:
                        raise Uncertain('本人文章列表的下一页地址无法确认。')
                    fingerprint = (target, tuple(sorted(row['href'] for row in rows)))
                    if fingerprint in visited_pages:
                        raise Uncertain('本人文章分页未产生新结果，无法确认是否加载完整。')
                    visited_pages.add(fingerprint)
                    step = "加载本人文章下一页"
                    pace_pagination()
                    more.click(timeout=10000)
                    for _ in range(15):
                        self.guard(profile)
                        try:
                            profile.wait_for_function("""seen => {
                              const links = [...document.querySelectorAll('article.blog-list-box > a[href]')].map(a => a.href);
                              const message = document.querySelector('.item-loading')?.innerText || '';
                              return links.some(link => !seen.includes(link)) || /没有更多|已加载全部|全部加载完成/.test(message);
                            }""", arg=[row['href'] for row in rows], timeout=1000)
                            break
                        except BrowserTimeout:
                            continue
                    else:
                        raise Uncertain('本人文章分页尚未加载完成，无法确认列表范围。')
                    stable = 0
                    continue
                loading = profile.locator('.item-loading').filter(has_text=re.compile(r'加载中|正在加载|请稍候')).first.is_visible()
                if any(re.search(r'没有更多|已加载全部|全部加载完成', text)
                       for text in profile.locator('.item-loading').all_text_contents()):
                    return found, True
                stable = stable + 1 if len(found) == before and not loading else 0
                if stable >= 10:
                    raise CandidateUnavailable("本人文章列表未继续加载，尚不能确认是否到达末尾。")
                profile.bring_to_front()
                size = profile.evaluate("() => ({width: window.innerWidth, height: window.innerHeight})")
                profile.mouse.move(size['width'] // 2, size['height'] // 2)
                pace_pagination()
                if own_profile:
                    profile.mouse.wheel(0, 2900)
                    profile.wait_for_timeout(2000)
                else:
                    profile.mouse.wheel(0, 2300)
                    profile.wait_for_timeout(500)
                    profile.mouse.wheel(0, 600)
                    profile.wait_for_timeout(1000)
            raise Uncertain("本人文章列表尚未加载完，无法确认可用的新旧文章。")
        except CandidateUnavailable:
            raise
        except BrowserError as exc:
            preserve = True
            raise Uncertain(f"本人文章列表加载失败（{step}），页面已保留。") from exc
        except Uncertain:
            preserve = True
            raise
        finally:
            if observe_list and not profile.is_closed():
                profile.remove_listener("response", observe_profile_list)
            if scan is not None:
                if preserve:
                    scan["preserve"] = True
            elif not preserve:
                profile.close()

    def verify_article(self, page, article_id: str, *, allow_followers=False):
        url = f"https://blog.csdn.net/{self.own}/article/details/{article_id}"
        response = self.goto_checked(page, url, f"本人文章 {article_id}")
        if (response and response.status == 404) or page.title().strip() == "404":
            return None
        if not response or response.status != 200:
            raise Uncertain(f"本人文章 {article_id} 无法确认公开访问。")
        if not same_account(self.article_author(page, article_id), self.own):
            raise Uncertain(f"文章 {article_id} 的作者账号无法确认。")
        info = page.locator(".article-info-box")
        details = info.first.inner_text() if info.count() else ""
        if re.search(r"私密|仅自己可见|仅我可见|VIP可(?:读|见)|审核中|已下架|未公开", details, re.I):
            return None
        follower_only = bool(re.search(r"粉丝可(?:见|读)", details))
        if follower_only and not allow_followers:
            return None
        if not follower_only and "公开" not in details:
            raise Uncertain(f"文章 {article_id} 的公开状态无法确认。")
        published = page.locator('meta[property="article:published_time"]')
        value = published.first.get_attribute("content") if published.count() else ""
        try:
            parsed = datetime.fromisoformat((value or "").replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                raise ValueError()
        except ValueError:
            raise Uncertain(f"文章 {article_id} 的发布时间无法确认。")
        title = page.locator("#articleContentId").first.inner_text().strip()
        author = page.locator(".simple-author-profile").first
        host = urlsplit(author.get_attribute("href") or "").hostname if author.count() else ""
        alias = host if host and host.endswith(".blog.csdn.net") else ""
        return {"id": article_id, "url": url, "title": title, "published": parsed.astimezone(SHANGHAI).isoformat(),
                "alias": alias, "follower_only": follower_only}

    def select_articles(self, day: str):
        recent = self.store.recent_daily_article_ids(day)
        page = self.context.new_page()
        verified, checked = [], set()
        previous_unpinned = None
        available_unpinned = 0
        preserve = False
        try:
            minimum = 6
            while True:
                urls, exhausted = self.candidate_urls(recent, minimum)
                for article_id in urls:
                    if article_id in checked:
                        continue
                    checked.add(article_id)
                    article = self.verify_article(page, article_id)
                    if article:
                        published = datetime.fromisoformat(article["published"])
                        if not urls[article_id]["pinned"]:
                            if previous_unpinned and published > previous_unpinned:
                                raise Uncertain("本人文章列表并非按发布时间倒序，无法可靠选择最新文章。")
                            previous_unpinned = published
                        if published <= now_shanghai():
                            verified.append(article)
                            if not urls[article_id]['pinned'] and article_id not in recent:
                                available_unpinned += 1
                if available_unpinned >= 6 or exhausted:
                    break
                minimum = sum(not row['pinned'] and article_id not in recent for article_id, row in urls.items()) + 6 - available_unpinned
            try:
                return choose_articles(verified, now_shanghai(), recent)
            except ValueError as exc:
                raise Uncertain(str(exc)) from exc
        except BrowserError as exc:
            preserve = True
            raise Uncertain("本人文章核验失败，页面已保留。") from exc
        except Uncertain:
            preserve = True
            raise
        finally:
            if not preserve:
                page.close()

    def select_follower_articles(self, day: str):
        recent = self.store.recent_daily_article_ids(day)
        manage = self.context.new_page()
        article_page = None
        last_check = None
        candidates, verified, rejected = {}, {}, set()
        now = now_shanghai()
        preserve = False
        try:
            for available, scheduled, has_next in self.published_article_pages(manage, now, followers_only=True):
                rejected.update(scheduled)
                for article_id, row in available.items():
                    candidates.setdefault(article_id, row)
                while True:
                    possible = [row for key, row in candidates.items() if key not in rejected]
                    preferred = sum(row['id'] not in recent or datetime.fromisoformat(row['published']).date() == now.date()
                                    for row in possible)
                    if has_next and preferred < 6:
                        break
                    if len(possible) < 6:
                        raise CandidateUnavailable(f"已发布的粉丝可见文章中，可核验的仅 {len(possible)} 篇，未凑齐六篇。")
                    chosen = choose_articles(possible, now, recent)
                    for row in chosen:
                        article_id = row['id']
                        if article_id in verified:
                            continue
                        if last_check is not None:
                            self.bridge.stop.wait(max(0, 3 - (time.monotonic() - last_check)))
                            self.stopped()
                        if article_page is None:
                            article_page = self.context.new_page()
                        last_check = time.monotonic()
                        article = self.verify_article(article_page, article_id, allow_followers=True)
                        if not article or not article['follower_only'] or datetime.fromisoformat(article['published']) > now:
                            rejected.add(article_id)
                            break
                        verified[article_id] = article
                        candidates[article_id] = article
                        if article['published'] != row['published']:
                            break
                    else:
                        return [verified[row['id']] for row in chosen]
            raise Uncertain("粉丝可见文章列表尚未核验完整。")
        except CandidateUnavailable:
            raise
        except (BrowserError, Uncertain) as exc:
            preserve = True
            if isinstance(exc, BrowserError):
                raise Uncertain("粉丝可见文章列表或原文加载失败，页面已保留。") from exc
            raise
        finally:
            if not preserve:
                if article_page is not None:
                    article_page.close()
                manage.close()

    def recheck_articles(self, articles):
        manage = self.context.new_page()
        page = None
        preserve = False
        try:
            missing = {article['id'] for article in articles}
            now = now_shanghai()
            for available, scheduled, _ in self.published_article_pages(manage, now, followers_only=True):
                if blocked := missing & scheduled:
                    raise Uncertain(f"固定批次中的文章 {'、'.join(sorted(blocked))} 仍为定时发布，已暂停续推。")
                missing.difference_update(available)
                if not missing:
                    break
            if missing:
                raise Uncertain(f"固定批次中的文章 {'、'.join(sorted(missing))} 未确认已发布且粉丝可见，已暂停续推。")
            page = self.context.new_page()
            for saved in articles:
                follower_only = saved.get("follower_only", False)
                current = self.verify_article(page, saved["id"], allow_followers=follower_only)
                if (not current or current.get("follower_only", False) != follower_only
                        or current["url"] != saved["url"] or current["published"] != saved["published"]
                        or datetime.fromisoformat(current["published"]) > now):
                    raise Uncertain(f"固定批次中的文章 {saved['id']} 未确认已发布或信息发生变化。")
        except BrowserError as exc:
            preserve = True
            raise Uncertain("固定文章重新核验失败，页面已保留。") from exc
        except Uncertain:
            preserve = True
            raise
        finally:
            if not preserve:
                if page is not None:
                    page.close()
                manage.close()

    def send_one(self, day, recipient, articles, text):
        name, session = recipient["contact"], recipient["session"]
        if not self.open_chat_or_skip(name, session):
            return
        if urlsplit(self.page.url).path.rsplit("/", 1)[-1] != session:
            raise Uncertain(f"{name} 的会话账号发生变化，未发送。")
        if not self.load_history_or_skip(name):
            return
        if not same_account(self.current_user(self.page), self.own) or urlsplit(self.page.url).path.rsplit("/", 1)[-1] != session:
            raise Uncertain(f"{name} 的登录账号或会话发生变化，未发送。")
        messages = self.read_messages()
        if self.message_limit_active(messages):
            self.log(f"{name}：对方尚未回复且会话受发送限制，暂不推送。")
            return
        history = self.history_snapshot(messages)
        record = self.store.daily_send(day, session)
        aliases = {article["alias"] for article in articles if article.get("alias")}
        status = daily_sent_in_history(messages, now_shanghai(), self.own, aliases)
        if status == "sent":
            if not record:
                self.store.begin_daily_send(day, session, name, text)
            if not record or record["state"] == "pending":
                self.store.finish_daily_send(day, session, "already")
            self.log(f"{name}：当天已发送六篇文章，跳过。")
            return
        if record and record["state"] in ("sent", "already"):
            self.log(f"{name}：本地记录显示当天已发送，跳过。")
            return
        if status == "ambiguous" or record:
            self.log(f"{name} 的当天推送记录或历史时间不明，保留待核验，不自动重发。")
            return
        if now_shanghai().date().isoformat() != day:
            raise Uncertain("推送过程中日期已变化，当前批次已暂停。")
        self.guard(self.page)
        if (not same_account(self.current_user(self.page), self.own) or urlsplit(self.page.url).path.rsplit("/", 1)[-1] != session
                or not self.contact_matches(name)):
            raise Uncertain("登录账号或会话发生变化，未发送。")
        editor = self.page.locator("#messageText")
        if not editor.is_enabled() or editor.input_value().strip():
            raise Uncertain(f"{name} 的私信输入框不可用或已有草稿。")
        sent = self.page.locator(".chatMsg .msg-item-right .text-box .msg").get_by_text(text, exact=True)
        before = sent.count()
        editor.fill(text)
        if editor.input_value() != text:
            raise Uncertain(f"{name} 的推送正文未完整写入。")
        self.verify_send_target(editor, session, text, history, name)
        if now_shanghai().date().isoformat() != day:
            raise Uncertain("推送过程中日期已变化，当前批次已暂停。")
        self.stopped()
        self.store.begin_daily_send(day, session, name, text)
        self.verify_send_target(editor, session, text, history, name)
        self.research_action(self.page, '发送私信')
        editor.press("Enter")
        try:
            self.page.wait_for_function("([text, before]) => [...document.querySelectorAll('.chatMsg .msg-item-right .text-box .msg')].filter(e => e.innerText.trim() === text).length > before", arg=[text, before], timeout=10000)
        except BrowserTimeout:
            self.guard(self.page)
            if sent.count() <= before:
                raise Uncertain(f"{name} 的推送发送结果待确认，不自动重发。")
        try:
            bubble = self.confirm_sent_bubble(sent, session, before, name)
        except (DeliveryUnconfirmed, HistoryUnavailable) as exc:
            self.log(f"{name}：发送后回读待核验。{exc}")
            return
        ids = {item[0] for link in bubble["links"] if (item := normalize_article(link))}
        if bubble["text"] != text or ids != {article["id"] for article in articles} or bubble["failed"]:
            self.log(f"{name} 的消息气泡或六篇链接未能完整回读，保留待确认，不自动重发。")
            return
        self.store.finish_daily_send(day, session, "sent")
        self.log(f"{name}：六篇文章推送已发送并回读。")
        self.bridge.stop.wait(3)

    def run_batch(self):
        now = now_shanghai()
        day = now.date().isoformat()
        self.bridge.progress("每日六篇推送", 0, 0, "正在核对文章和收件人")
        batch = self.store.daily_batch(day)
        if not batch:
            recipients = self.recipients()
            articles = self.select_follower_articles(day)
            if now_shanghai().date().isoformat() != day:
                raise Uncertain("准备批次时日期已变化，请重新开始。")
            self.store.save_daily_batch(day, articles, recipients)
        else:
            articles, recipients = batch["articles"], batch["recipients"]
            if any(not article.get("follower_only") for article in articles):
                raise Uncertain("当天已固定的旧批次含非粉丝可见文章，已保留发送记录并暂停续推。")
            self.recheck_articles(articles)
        try:
            text = daily_text(articles, now)
        except ValueError as exc:
            raise Uncertain(str(exc)) from exc
        fresh = sum(datetime.fromisoformat(a["published"]).astimezone(SHANGHAI).date() == now.date() for a in articles)
        self.log(f"{day} 固定六篇：新文 {fresh} 篇、旧文 {6 - fresh} 篇；收件人 {len(recipients)} 位。")
        total = len(recipients)
        for index, recipient in enumerate(recipients, 1):
            self.stopped()
            self.bridge.progress("每日六篇推送", index - 1, total,
                                 f"第 {index}/{total} 位 {recipient['contact']}")
            self.send_one(day, recipient, articles, text)
        results = [self.store.daily_send(day, recipient["session"]) for recipient in recipients]
        sent = sum(row is not None and row["state"] == "sent" for row in results)
        already = sum(row is not None and row["state"] == "already" for row in results)
        remaining = total - sent - already
        self.bridge.progress("每日六篇推送", sent + already, total,
                             f"本批已确认 {sent} 位 · 当天已发 {already} 位 · 待核验 {remaining} 位")
        self.log(f"每日推送统计：本批已确认 {sent} 位，当天已发跳过 {already} 位，待核验 {remaining} 位。")
        self.log("每日六篇批次处理结束。")

    def execute(self):
        self.run_batch()
