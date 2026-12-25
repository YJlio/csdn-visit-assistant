"""Offline browser checks against a synthetic collection dialog, never CSDN."""

import json
import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

from playwright.sync_api import Error as BrowserError, sync_playwright

from activity_workflow import ActivityWorkflow, activity_receipt, recent_notices
from core import Batch, Store, batches_from_messages, receipt_parts, receipt_with_links, supplement_text, reciprocal_parts
from daily import SHANGHAI, now_shanghai
from daily_workflow import DailyWorkflow, NoVisibleProfileArticles
from image_workflow import ImageWorkflow
from workflow import InteractionPaused, ArticleUnconfirmed, CandidateUnavailable, CommentListUnconfirmed, LOCAL_COMMENT, Stopped, Uncertain, Workflow


class CollectionBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.playwright = sync_playwright().start()
        try:
            cls.browser = cls.playwright.chromium.launch(channel='msedge', headless=True)
        except BrowserError as exc:
            cls.playwright.stop()
            raise unittest.SkipTest('Edge is unavailable for offline browser checks') from exc

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.context = self.browser.new_context(offline=True)
        self.addCleanup(self.context.close)
        self.page = self.context.new_page()
        self.store = Store(Path(self.temp.name) / 'test.sqlite3')
        self.store.save_batch(Batch('source', '作者', 'author', 'time',
                                    [('1', 'https://blog.csdn.net/author/article/details/1')]))
        self.task = Workflow(Path(self.temp.name), 'edge', 'gpt-6-luna', 60, MagicMock())
        self.task.store = self.store
        self.task.own = 'me'
        self.task.guard = MagicMock(return_value=False)
        self.task.stop_unconfirmed_action = MagicMock(side_effect=AssertionError('不应停止'))
        self.task.reload_checked = MagicMock(side_effect=lambda page, _: page.locator('#csdn-collection').evaluate("e => e.style.display = 'none'"))


    def test_managed_comments_follow_avatar_link_or_confirm_identity_on_own_article(self):
        task = ActivityWorkflow(Path(self.temp.name), "edge", "model", 0, MagicMock())
        task.bridge.stop = threading.Event()
        task.context, task.page, task.store, task.own = self.context, self.page, self.store, "me"
        source = "https://blog.csdn.net/me/article/details/10"
        avatar = "https://i-avatar.csdnimg.cn/abc123.jpg"
        stamp = now_shanghai().isoformat(timespec="seconds")
        self.store.save_daily_scan(stamp[:10], "会话作者", "https://profile-avatar.csdnimg.cn/abc123.jpg!0",
                                   "cached", [], [], True, [])
        login = '<a class="hasAvatar" href="https://blog.csdn.net/me">我</a>'
        entries = []
        for name, text, href in (("我", "自己的回复", ""),
                                 ("有链接", "评论甲", "https://blog.csdn.net/linked"),
                                 ("会话作者", "评论丙", ""),
                                 ("接口作者", "评论丁", ""),
                                 ("同名作者", "评论乙", ""),
                                 ("同名作者", "另一条评论", "")):
            image = f'<img src="{avatar}!1">'
            box = (f'<a class="img-avatar-box" href="{href}">{image}</a>' if href else
                   f'<div class="img-avatar-box">{image}</div>')
            entries.append(f"""<div class="comment-list-box">{box}
                <span class="user-name">{name}</span><time title="{stamp}"></time>
                <div class="comment-item-box">{text}</div><a class="article-info" href="{source}">文章</a></div>""")
        managed_api = "https://bizapi.csdn.net/blog/phoenix/console/v1/comment/list?type=in&page=1&size=20"
        managed = (login + '<div class="comment-nav-item active">我的文章评论</div>'
                   + '<div class="comment-tab-content" hidden>' + "".join(entries) + '</div>'
                   + f"""<script>fetch('{managed_api}').then(r => r.json()).then(() => {{
                       document.querySelector('.comment-tab-content').hidden = false;
                   }});</script>""")
        same_article = {"articleId": 10, "avatar": avatar + "!3", "articleUrl": source, "status": 1, "openStatus": 1}
        self.context.route(managed_api, lambda route: route.fulfill(
            headers={"Access-Control-Allow-Origin": "https://mp.csdn.net"},
            json={"code": 200, "data": {"page": 1, "list": [
                dict(same_article, nickname="接口作者", postTime=stamp, content="评论丁", userName="from-console"),
                dict(same_article, nickname="同名作者", postTime="2026-01-01 10:00:00",
                     content="另一条评论", userName="different-person"),
            ]}}))
        public = login + f"""
            <div id="uid" username="me"></div><div class="article-info-box">粉丝可见</div>
            <div class="comment-side-box-shadow">
              <div class="comment-side-tit">评论 2</div><textarea id="comment_content"></textarea>
              <div class="comment-list-box">
                <div class="comment-line-box" data-replyname="author" data-commentid="1">
                  <a class="name-href" href="https://blog.csdn.net/author">同名作者</a>
                  <img class="avatar" src="{avatar}!3"><div class="new-comment">评论乙</div>
                </div>
                <div class="comment-line-box" data-replyname="unrelated" data-commentid="2">
                  <a class="name-href" href="https://blog.csdn.net/unrelated">同名作者</a>
                  <img class="avatar" src="{avatar}!3"><div class="new-comment">无关正文</div>
                </div>
              </div>
            </div>"""
        self.context.route("https://mp.csdn.net/mp_blog/manage/comment",
                           lambda route: route.fulfill(content_type="text/html; charset=utf-8", body=managed))
        self.context.route(source,
                           lambda route: route.fulfill(content_type="text/html; charset=utf-8", body=public))
        records = task.managed_comment_rows()
        self.assertEqual(task.scan_issues, ["评论管理仍有 1 条评论者账号待核验"])
        self.assertEqual({r["actor"] for r in records},
                         {"https://blog.csdn.net/author", "https://blog.csdn.net/linked", "https://blog.csdn.net/cached",
                          "https://blog.csdn.net/from-console"})
        contacts = recent_notices(records, "me", now_shanghai())
        self.assertEqual(set(contacts), {"author", "linked", "cached", "from-console"})
        self.assertEqual(contacts["author"]["source"], source)
        self.assertEqual(contacts["author"]["kinds"], ["评论"])

    def test_activity_scan_pages_then_read_back_privately_sent_links(self):
        task = ActivityWorkflow(Path(self.temp.name), "edge", "model", 0, MagicMock())
        task.bridge.stop = threading.Event()
        task.context, task.page, task.store, task.own = self.context, self.page, self.store, "me"
        task.guard = MagicMock(return_value=False)
        notices = """<a class="hasAvatar" href="https://blog.csdn.net/me">我</a>
          <ul class="msg-list"></ul>
          <ul class="page-box"><li class="number-page active">1</li><li class="page-next">下一页</li></ul>
          <script>
          let number = 1;
          const next = document.querySelector('.page-next');
          function render() {
            const comment = location.hash === '#/msg/index';
            const actor = comment ? 'author' : 'other';
            const action = comment ? (number === 2 ? '回复了你的评论' : '评论了你的文章') : '点赞了你的博文';
            document.querySelector('.number-page').textContent = number;
            next.classList.toggle('disabled', number === 2);
            document.querySelector('.msg-list').innerHTML = '<li class="msg-item">' +
              '<div class="msg-title item-title"><a href="https://blog.csdn.net/' + (number === 2 ? 'lead-' + actor : actor) + '">作者</a> ' +
              (number === 2 ? (comment ? '<b>其他人</b>' : '其他人') + '等2人' : '') + action + '</div>' +
              '<div class="msg-text ' + (comment ? 'comment-text' : '') + '">' +
              '<span class="' + (comment ? 'comment-content-title' : 'bb-span-wrap') + '">' +
              '<a href="https://blog.csdn.net/me/article/details/10#comments">本人的文章</a></span>' +
              '<em>2小时前</em></div></li>';
          }
          next.onclick = () => { number++; setTimeout(render, 100); };
          window.onhashchange = () => { number = 1; setTimeout(render, 100); };
          render();
          </script>"""
        self.context.route("https://i.csdn.net/**", lambda route: route.fulfill(content_type="text/html; charset=utf-8", body=notices))
        result = task.notification_rows()
        self.assertEqual([row["single"] for row in result], [True, False, True, False])
        self.assertEqual([row["action"] for row in result],
                         ["评论了你的文章", "回复了你的评论", "点赞了你的博文", "点赞了你的博文"])
        contacts = recent_notices(result, "me", now_shanghai())
        self.assertEqual(set(contacts), {"author", "lead-author", "other", "lead-other"})
        self.assertEqual(contacts["lead-author"]["kinds"], ["回复评论"])
        chat = """<a class="hasAvatar" href="https://blog.csdn.net/me">我</a>
          <header><span class="user-name">作者</span></header>
          <style>.msg { white-space: pre-line; }</style>
          <div class="historyMenu"><div class="__panel"><div class="chatMsg"></div></div></div>
          <textarea id="messageText"></textarea>
          <script>
          function show(text) {
            const row = document.createElement('div');
            row.className = 'msg-item msg-item-right';
            row.innerHTML = '<div class="text-box"><div class="msg"></div></div>';
            const body = row.querySelector('.msg');
            for (const part of text.split(/(https:\\/\\/[^\\s]+)/)) {
              if (!part.startsWith('https://')) body.append(part);
              else {
                const anchor = document.createElement('a');
                anchor.href = anchor.textContent = part;
                body.append(anchor);
              }
            }
            document.querySelector('.chatMsg').append(row);
          }
          if (sessionStorage.receipt) show(sessionStorage.receipt);
          const editor = document.querySelector('#messageText');
          editor.onkeydown = event => {
            if (event.key !== 'Enter') return;
            event.preventDefault();
            sessionStorage.receipt = editor.value;
            show(editor.value);
            editor.value = '';
          };
          </script>"""
        self.context.route("https://im.csdn.net/**", lambda route: route.fulfill(content_type="text/html; charset=utf-8", body=chat))
        event = {"session": "author", "contact": "作者", "date": "2026-11-22", "kinds": ["评论"],
                 "source": "https://blog.csdn.net/me/article/details/10",
                 "target": "https://blog.csdn.net/author/article/details/22"}
        event["receipt"] = activity_receipt(event, event["target"])
        task.save_plan("author:2026-11-22", event, "interacted")
        task.notification_rows = MagicMock(return_value=[])
        task.managed_comment_rows = MagicMock(return_value=[])
        task.task_state = task.execute()
        self.assertIn("互动回访及回执已确认", task.task_state)
        first_report = task.write_report()
        self.assertIn(event["target"], first_report.read_text(encoding="utf-8"))
        task.task_state = task.execute()
        self.assertIn("未发现需要互动回访的人", task.task_state)
        self.assertNotEqual(task.write_report(), first_report)
        self.assertIn(event["target"], first_report.read_text(encoding="utf-8"))
        with task.store.connect() as db:
            self.assertEqual(db.execute("SELECT state FROM activity_revisit").fetchone()["state"], "sent")
        messages = task.read_messages()
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0]["links"], [event["source"], event["target"]])

    def test_image_then_caption_resume_without_duplicate(self):
        html = """<a class="hasAvatar" href="https://blog.csdn.net/me">我</a>
          <header><span class="user-name">作者</span></header>
          <div class="chatMsg"></div>
          <div class="chatToolBar"><input id="upload_file" type="file" hidden></div>
          <textarea id="messageText"></textarea>
          <script>
          const messages = JSON.parse(sessionStorage.messages || '[]');
          const output = document.querySelector('.chatMsg');
          function show(message) {
            const item = document.createElement('div');
            item.className = 'msg-item msg-item-right';
            item.innerHTML = '<div class="text-box"><div class="msg"><span></span></div></div>';
            if (message.image) {
              const picture = new Image();
              picture.src = message.image;
              item.firstElementChild.className = 'img-box';
              item.querySelector('span').className = 'csdn_img';
              item.querySelector('span').append(picture);
            } else item.querySelector('span').textContent = message.text;
            output.append(item);
          }
          function send(message) {
            messages.push(message);
            sessionStorage.messages = JSON.stringify(messages);
            show(message);
          }
          messages.forEach(show);
          document.querySelector('#upload_file').onchange = e => {
            const file = e.target.files[0];
            show({image:URL.createObjectURL(file)});
            messages.push({image:'https://example.test/' + file.name});
            sessionStorage.messages = JSON.stringify(messages);
            e.target.value = '';
          };
          document.querySelector('#messageText').onkeydown = e => {
            if (e.key !== 'Enter') return;
            e.preventDefault();
            send({text:e.target.value});
            e.target.value = '';
          };
          </script>"""
        self.context.route('https://im.csdn.net/**', lambda route: route.fulfill(
            status=200, content_type='text/html; charset=utf-8', body=html))
        self.page.goto('https://im.csdn.net/ichat/author')
        task = ImageWorkflow(Path(self.temp.name), 'chrome', '', 0, self.task.bridge)
        task.page, task.own, task.store = self.page, 'me', self.store
        task.guard = MagicMock(return_value=False)
        task.open_chat_or_skip = MagicMock(return_value=True)
        task.load_history = MagicMock()
        task.bridge.stop = threading.Event()
        files = {'image:a': {'name': 'fixture.png', 'mimeType': 'image/png', 'buffer': b'fixture'}}
        task.send_images('作者', files, '')
        task.store = Store(self.store.path)
        self.assertEqual(task.send_images('作者', files, '欢迎进入互访群'), 'sent')
        self.assertEqual(task.send_images('作者', files, '欢迎进入互访群'), 'already')
        self.assertEqual(self.page.evaluate('JSON.parse(sessionStorage.messages)'), [
            {'image': 'https://example.test/fixture.png'}, {'text': '欢迎进入互访群'}])
        self.store.begin_image_delivery('author', 'image:b')
        with self.assertRaisesRegex(Uncertain, '待确认'):
            task.send_images('作者', {'image:b': files['image:a']}, '')
        self.assertEqual(self.page.evaluate('JSON.parse(sessionStorage.messages).length'), 2)

    def test_scan_reads_unread_badge_and_prioritizes_possible_unanswered(self):
        html = '''<div class="msg-item_inner"><div class="headimg"></div><span class="who-msg">已回复</span>
          <span class="msg-relation">好友</span><div class="session-status"><i class="readed"></i></div></div>
          <div class="msg-item_inner"><div class="headimg"></div><span class="who-msg">待核对</span>
          <span class="msg-relation">好友</span><div class="session-status"></div></div>
          <div class="msg-item_inner"><div class="headimg"><div class="unread-num"> 3 </div></div>
          <span class="who-msg">未读</span><span class="msg-relation">好友</span></div>
          <div class="msg-item_inner"><div class="headimg"><div class="unread-num">99+</div></div>
          <span class="who-msg">CSDN商城</span><span class="msg-relation">官方</span></div>'''
        self.context.route('**/*', lambda route: route.fulfill(status=200, content_type='text/html; charset=utf-8', body=html))
        self.page.goto('https://im.csdn.net/ichat/user1')
        self.task.page = self.page
        self.task.bridge.stop = threading.Event()
        self.task.open_chat, self.task.load_history = MagicMock(), MagicMock()
        self.task.read_messages = MagicMock(return_value=[{'own': False, 'time': '', 'text': '你好', 'links': []}])
        self.task.scan()
        self.assertEqual([call.args[0] for call in self.task.open_chat.call_args_list], ['未读'])
        self.assertTrue(any('1 个未读会话，未读消息 3 条' in call.args[0] for call in self.task.bridge.log.call_args_list))

    def test_scan_checks_read_dom_as_fallback_and_when_badge_appears(self):
        html = '''<div class="msg-item_inner"><div class="headimg"><img src="avatar.png"></div>
          <span class="who-msg">作者</span><span class="msg-relation">好友</span></div>'''
        self.context.route('**/*', lambda route: route.fulfill(status=200, content_type='text/html; charset=utf-8', body=html))
        self.page.goto('https://im.csdn.net/ichat/author')
        self.task.page = self.page
        self.task.bridge.stop = threading.Event()
        self.task.open_chat, self.task.load_history = MagicMock(), MagicMock()
        self.task.read_messages = MagicMock(return_value=[{'own': False, 'time': '', 'text': '你好', 'links': []}])
        self.task.scan()
        self.task.open_chat.assert_called_once_with('作者')
        self.assertFalse(self.task.no_unread)
        self.assertTrue(any('未发现需要回访的人' in call.args[0] for call in self.task.bridge.log.call_args_list))
        self.page.locator('.headimg').evaluate("e => e.insertAdjacentHTML('beforeend', '<span class=unread-num>2</span>')")
        self.task.scan_checked = 0
        self.task.open_chat.reset_mock()
        self.task.scan()
        self.task.open_chat.assert_called_once_with('作者')
        self.assertFalse(self.task.no_unread)

    def test_scan_ignores_hidden_duplicate_at_start_of_session_list(self):
        html = '''<div style="display:none"><div class="msg-item_inner"><div class="headimg">
          <span class="unread-num">9</span></div><span class="who-msg">作者</span>
          <span class="msg-relation">好友</span></div></div>
          <div class="msg-item_inner"><div class="headimg"><img src="avatar.png"></div>
          <span class="who-msg">作者</span><span class="msg-relation">好友</span></div>'''
        self.context.route('**/*', lambda route: route.fulfill(status=200, content_type='text/html; charset=utf-8', body=html))
        self.page.goto('https://im.csdn.net/ichat/author')
        self.task.page = self.page
        self.task.bridge.stop = threading.Event()
        self.task.open_chat, self.task.load_history = MagicMock(), MagicMock()
        self.task.read_messages = MagicMock(return_value=[{'own': False, 'time': '', 'text': '你好', 'links': []}])

        self.task.scan()

        self.task.open_chat.assert_called_once_with('作者')
        self.assertTrue(any('0 个未读会话，未读消息 0 条；共 1 个会话' in call.args[0]
                            for call in self.task.bridge.log.call_args_list))

    def test_unread_total_counts_badges_and_excludes_official(self):
        html = '''<div class="msg-item_inner"><div class="headimg"><span class="unread-num">3</span></div>
          <span class="who-msg">甲</span><span class="msg-relation">好友</span></div>
          <div class="msg-item_inner"><div class="headimg"><span class="unread-num">99+</span></div>
          <span class="who-msg">乙</span><span class="msg-relation">好友</span></div>
          <div class="msg-item_inner"><div class="headimg"><span class="unread-num">5</span></div>
          <span class="who-msg">CSDN商城</span><span class="msg-relation">官方</span></div>'''
        self.context.route('**/*', lambda route: route.fulfill(status=200, content_type='text/html; charset=utf-8', body=html))
        self.page.goto('https://im.csdn.net/ichat/author')
        self.task.page = self.page
        self.task.bridge.stop = threading.Event()
        self.task.open_chat, self.task.load_history = MagicMock(), MagicMock()
        self.task.read_messages = MagicMock(return_value=[])
        self.task.scan()
        self.assertTrue(any('2 个未读会话，未读消息 至少 102 条' in call.args[0] for call in self.task.bridge.log.call_args_list))
        self.assertEqual([call.args[0] for call in self.task.open_chat.call_args_list], ['甲', '乙'])

    def test_open_chat_ignores_hidden_duplicate_name(self):
        self.page.set_content('''<header><span class="user-name">作者</span></header>
          <span class="who-msg" style="display:none">作者</span>
          <button class="who-msg" onclick="window.clicked = true">作者</button>''')
        self.task.page = self.page
        self.task.open_chat('作者')
        self.assertTrue(self.page.evaluate('window.clicked'))

    def test_open_chat_loads_missing_contact_from_scroll_list(self):
        self.page.set_content('''<header><span class="user-name">作者</span></header>
          <div class="chatListMenu"><div class="__panel" style="height:100px;overflow:auto">
          <div style="height:500px"></div></div></div>
          <script>
          document.querySelector('.__panel').addEventListener('scroll', e => {
            if (document.querySelector('.who-msg')) return;
            const b = document.createElement('button'); b.className = 'who-msg';
            b.textContent = '作者'; b.onclick = () => window.clicked = true; e.target.append(b);
          });</script>''')
        self.task.page = self.page
        self.task.open_chat('作者')
        self.assertTrue(self.page.evaluate('window.clicked'))

    def test_missing_contact_never_jumps_to_end_and_known_contact_opens_by_account(self):
        source = "https://im.csdn.net/ichat?mode=frame"
        target = "https://im.csdn.net/ichat/known-user"
        recent = """<div class="chatListMenu"><div class="__panel" style="height:100px;overflow:auto">
            <div style="height:5000px"></div></div></div>
            <script>
            const list = document.querySelector('.__panel');
            window.maxScroll = 0;
            list.addEventListener('scroll', () => window.maxScroll = Math.max(window.maxScroll, list.scrollTop));
            </script>"""
        verified = """<header><span class="user-name">已核验</span></header>"""
        self.context.route(lambda url: url == source, lambda route: route.fulfill(
            content_type="text/html; charset=utf-8", body=recent))
        self.context.route(target, lambda route: route.fulfill(
            content_type="text/html; charset=utf-8", body=verified))

        self.page.goto(source)
        self.task.page = self.page
        self.assertFalse(self.task.open_chat_or_skip("列表里没有的人"))
        self.assertLessEqual(self.page.evaluate("window.maxScroll"), 100)
        self.assertEqual(self.page.locator(".__panel").evaluate("e => e.scrollTop"), 0)

        self.assertTrue(self.task.open_chat_or_skip("已核验", "known-user"))
        self.assertEqual(self.page.url, target)

    def test_reuses_real_open_article_tab_without_another_navigation(self):
        url = 'https://blog.csdn.net/author/article/details/123'
        requests = []
        def serve(route):
            requests.append(route.request.url)
            route.fulfill(status=200, body='<html><title>文章</title></html>')
        self.page.route('**/*', serve)
        self.page.goto(url)
        self.store.save_batch(Batch('resume', '作者', 'author', 'time', [('123', url)]))
        self.task.context = self.context
        self.task.page = self.context.new_page()
        self.task.attached_to_browser = True
        self.task.bridge.stop = threading.Event()
        self.task.article_queue = [('123', {'urls': {url}, 'seen_urls': set(),
                                            'sources': [('resume', 'author', '作者')]})]
        self.task.current_user = MagicMock(return_value='me')
        self.task.article_author = MagicMock(return_value='author')
        self.task.article_state = MagicMock(return_value={'side': False, 'like': False, 'collect': False})

        self.task.open_articles()

        self.assertIs(self.task.pages['123'], self.page)
        self.assertEqual(requests, [url])
        self.assertEqual(len(self.context.pages), 2)
        self.assertFalse(self.page.is_closed())

    def test_existing_article_tabs_reduce_group_size_until_verified_tabs_close(self):
        links = [(str(n), f'https://blog.csdn.net/author/article/details/{n}') for n in range(101, 112)]
        self.store.save_batch(Batch('group', '作者', 'author', 'time', links))
        self.task.batch_keys = ['group']
        self.task.context, self.task.page = self.context, self.page
        self.task.current_user = MagicMock(return_value='me')
        self.task.article_author = MagicMock(return_value='author')
        self.task.generate_comment = MagicMock(return_value='本地测试评论')
        self.task.bridge.stop = threading.Event()
        self.task.bridge.stop.wait = MagicMock(return_value=False)
        self.task.receipts = MagicMock()
        self.task.supplement_receipts = MagicMock()
        html = '''<meta charset="utf-8"><title>本地测试文章</title>
            <div id="is-like"><button class="tool-item-href" onclick="liked.style.display='block'">赞</button></div>
            <div id="is-like-imgactive" style="display:none"></div>
            <div class="is-collection"><button class="tool-item-href" onclick="folder.style.display='block'">收藏</button></div>
            <div id="is-collection-imgactive" style="display:none"></div>
            <div id="csdn-collection" style="display:none"><button class="csdn-collection-close" onclick="folder.style.display='none'">关闭</button>
                <li data-folder-id="1">默认收藏夹<button class="collect-btn" onclick="this.textContent='已收藏'; saved.style.display='block'">收藏</button></li></div>
            <div class="comment-side-box-shadow"><div class="comment-side-tit">评论 0</div>
                <textarea id="comment_content"></textarea><button class="btn-comment-input" onclick="post()">评论</button>
                <div class="comment-list-box"></div></div>
            <script>
            const liked = document.querySelector('#is-like-imgactive'), saved = document.querySelector('#is-collection-imgactive');
            const folder = document.querySelector('#csdn-collection');
            function post() {
                document.querySelector('.comment-list-box').innerHTML = '<div class="comment-line-box" data-commentid="1" data-replyname="me"><span class="new-comment"></span></div>';
                document.querySelector('.new-comment').textContent = comment_content.value;
                document.querySelector('.comment-side-tit').textContent = '评论 1';
                comment_content.value = '';
            }
            </script>'''
        visits = []
        def serve(route):
            if route.request.is_navigation_request():
                confirmed = sum(row['liked'] == row['collected'] == 1 and self.task.comment_verified(row)
                                for row in self.store.articles())
                visits.append((route.request.url, len(self.context.pages) - 1, confirmed))
            route.fulfill(content_type='text/html; charset=utf-8', body=html)
        self.context.route('**/*', serve)
        unrelated = self.context.new_page()
        unrelated.goto('https://blog.csdn.net/other/article/details/999')
        existing = self.context.new_page()
        existing.goto(links[0][1])
        visits.clear()
        with patch.object(self.store, '_wait_seconds', return_value=0):
            self.task.process_batches()
        self.assertEqual([url for url, _, _ in visits], [url for _, url in links[1:]])
        self.assertEqual([active for _, active, _ in visits], list(range(3, 11)) + [2, 3])
        self.assertEqual(visits[8][2], 9)
        self.assertTrue(existing.is_closed())
        self.assertEqual(self.context.pages, [self.page, unrelated])
        self.task.receipts.assert_called_once()

    def test_article_author_accepts_the_legacy_profile_link(self):
        self.page.set_content('<div class="toolbox-left"><div class="profile-box">'
                              '<a class="profile-href" href="https://blog.csdn.net/author">作者</a>'
                              '</div></div>')
        self.assertEqual(self.task.article_author(self.page, '123'), 'author')

    def test_chat_link_metadata_detects_stale_conversation(self):
        metadata = json.dumps({'extra': json.dumps({'from': 'OTHER', 'to': 'me'})})
        self.page.set_content(f'''<div class="chatMsg"><div class="msg-item"><div class="text-box">
          <div class="msg"><a href="https://blog.csdn.net/other/article/details/1" data-report-click='{metadata}'>文章</a></div>
          </div></div></div>''')
        self.task.page = self.page
        messages = self.task.read_messages()
        self.assertEqual(messages[0]['participants'], [['OTHER', 'me']])
        self.assertTrue(self.task.history_matches_session(messages, 'me', 'other'))
        self.assertFalse(self.task.history_matches_session(messages, 'me', 'author'))

    def test_article_author_rejects_conflicting_identity_signals(self):
        self.page.set_content('<span id="uid" username="other"></span><div class="toolbox-left">'
                              '<div class="profile-box"><a class="profile-href" '
                              'href="https://blog.csdn.net/author">作者</a></div></div>')
        with self.assertRaises(Uncertain):
            self.task.article_author(self.page, '123')

    def test_article_author_accepts_matching_identity_with_different_case(self):
        self.page.set_content('<span id="uid" username="SAMPLE"></span><div class="toolbox-left">'
                              '<div class="profile-box"><a class="profile-href" '
                              'href="https://blog.csdn.net/sample">作者</a></div></div>')
        self.assertEqual(self.task.article_author(self.page, '123').lower(), 'sample')

    def test_comment_identity_matches_account_case_insensitively(self):
        self.page.set_content('<div class="comment-list-box"><div class="comment-line-box" '
                              'data-commentid="123" data-replyname="SAMPLE">'
                              '<a class="name-href" href="https://blog.csdn.net/sample">作者</a>'
                              '<div class="new-comment">已评论</div></div></div>')
        inventory = self.task.comment_inventory(self.page, 'sample')
        self.assertEqual(inventory['unknown'], 0)
        self.assertEqual(inventory['own'], [{'id': '123', 'text': '已评论'}])

    def test_verification_warning_split_across_elements_is_detected(self):
        self.page.set_content('<div>访问的网站已开启<strong>安全防御</strong>，请完成<strong>安全验证</strong>后继续访问</div>')
        self.assertTrue(self.task.verification_visible(self.page))

    def test_security_words_inside_article_or_chat_are_not_verification(self):
        self.page.set_content('<main><article><p>网站已开启安全防御</p></article></main>'
                              '<div class="chatListMenu"><p>请完成安全验证</p></div>')
        self.assertFalse(self.task.verification_visible(self.page))

    def test_delayed_security_page_waits_for_manual_verification_and_resumes(self):
        requests = []
        def serve(route):
            requests.append(route.request.url)
            if len(requests) == 1:
                html = '''<div id="notice"></div><script>setTimeout(() => {
                  document.querySelector('#notice').innerHTML = '网站已开启<strong>安全防御</strong>，请完成安全验证';
                }, 400)</script>'''
                route.fulfill(status=403, content_type='text/html; charset=utf-8', body=html)
            else:
                route.fulfill(status=200, content_type='text/html; charset=utf-8', body='<h1>文章已加载</h1>')
        self.context.route('**/*', serve)
        bridge = MagicMock()
        bridge.stop = threading.Event()
        bridge.wait_user.side_effect = lambda kind, detail: self.page.reload()
        task = Workflow(Path(self.temp.name), 'edge', 'model', 60, bridge)
        response = task.goto_checked(self.page, 'https://example.test/article', '文章')
        self.assertEqual(response.status, 200)
        self.assertEqual(bridge.wait_user.call_count, 1)
        self.assertEqual(bridge.wait_user.call_args.args[0], 'verification')
        self.assertEqual(len(requests), 3)

    def test_article_author_rejects_untrusted_profile_host(self):
        self.page.set_content('<div class="toolbox-left"><div class="profile-box">'
                              '<a class="profile-href" href="https://example.com/author">作者</a>'
                              '</div></div>')
        with self.assertRaises(Uncertain):
            self.task.article_author(self.page, '123')

    def test_article_author_accepts_legacy_subdomain_with_matching_canonical(self):
        url = 'https://testalias.blog.csdn.net/article/details/123'
        html = ('<link rel="canonical" href="https://blog.csdn.net/demo_writer/article/details/123">'
                '<div class="toolbox-left"><div class="profile-box">'
                '<a class="profile-href" href="https://testalias.blog.csdn.net">作者</a></div></div>')
        self.context.route('**/*', lambda route: route.fulfill(status=200, content_type='text/html', body=html))
        self.page.goto(url)
        self.assertEqual(self.task.article_author(self.page, '123'), 'demo_writer')

    def test_article_author_accepts_canonical_page_with_legacy_subdomain_profile(self):
        url = 'https://blog.csdn.net/demo_writer/article/details/123'
        html = (f'<link rel="canonical" href="{url}">'
                '<div class="toolbox-left"><div class="profile-box">'
                '<a class="profile-href" href="https://testalias.blog.csdn.net">作者</a></div></div>')
        self.context.route('**/*', lambda route: route.fulfill(status=200, content_type='text/html', body=html))
        self.page.goto(url)
        self.assertEqual(self.task.article_author(self.page, '123'), 'demo_writer')

    def test_article_author_rejects_canonical_for_another_article(self):
        url = 'https://testalias.blog.csdn.net/article/details/123'
        html = ('<link rel="canonical" href="https://blog.csdn.net/demo_writer/article/details/999">'
                '<div class="toolbox-left"><div class="profile-box">'
                '<a class="profile-href" href="https://testalias.blog.csdn.net">作者</a></div></div>')
        self.context.route('**/*', lambda route: route.fulfill(status=200, content_type='text/html', body=html))
        self.page.goto(url)
        with self.assertRaises(Uncertain):
            self.task.article_author(self.page, '123')

    def test_adjacent_platform_limit_keeps_delivery_unconfirmed(self):
        self.page.set_content('''<div class="chatMsg">
          <div class="msg-item msg-item-right"><div class="text-box"><div class="msg">旧消息</div></div></div>
          <div class="msg-item"><div class="system-prompt"><div class="pure-text">对方尚未回复你，你只能发送1条消息</div></div></div>
          <div class="msg-item msg-item-right"><div class="text-box"><div class="msg">13</div></div></div>
          <div class="msg-item"><div class="system-prompt"><div class="pure-text">对方尚未回复你，你只能发送1条消息</div></div></div>
        </div>''')
        self.task.page = self.page
        messages = self.task.read_messages()
        self.assertTrue(self.task.message_limit_active(messages))
        self.assertEqual(messages[0]['delivery'], 'unknown')
        self.assertEqual(messages[2]['delivery'], 'unknown')
        self.assertTrue(self.task.read_sent_bubble(self.page.locator('.msg').filter(has_text='13'))['failed'])
        self.page.locator('.chatMsg .msg-item').last.evaluate('e => e.remove()')
        self.assertEqual(self.task.read_messages()[2]['delivery'], 'visible')

    def show_fixture(self, selected, sidebar=False):
        controls = ('<div id="sidebar-like" class="active"></div><button id="sidebar-collect">收藏</button>'
                    if sidebar else '<img id="is-like-imgactive"><img id="is-collection-imgactive" style="display:none">'
                    '<div class="is-collection"><button class="tool-item-href">收藏</button></div>')
        self.page.set_content(f"""
          {controls}
          <div id="csdn-collection" style="display:none"><button class="csdn-collection-close">关闭</button><ul>
            <li data-folder-id="1">默认收藏夹 <button class="collect-btn">{'已收藏' if selected else '收藏'}</button></li>
          </ul></div>
          <script>
            window.writes = 0;
            window.folderOpens = 0;
            document.querySelector('{"#sidebar-collect" if sidebar else ".is-collection .tool-item-href"}').onclick = () => {{
              window.folderOpens++;
              document.querySelector('#csdn-collection').style.display = 'block';
            }};
            document.querySelector('.csdn-collection-close').onclick = () => {{
              document.querySelector('#csdn-collection').style.display = 'none';
            }};
            document.querySelector('.collect-btn').onclick = e => {{
              window.writes++;
              e.target.textContent = e.target.textContent === '收藏' ? '已收藏' : '收藏';
              const chosen = e.target.textContent === '已收藏';
              {'document.querySelector("#sidebar-collect").classList.toggle("active", chosen);' if sidebar else 'document.querySelector("#is-collection-imgactive").style.display = chosen ? "block" : "none";'}
            }};
          </script>
        """)

    def test_gray_legacy_icon_conflict_does_not_cancel_existing_collection(self):
        self.show_fixture(selected=True)
        with self.assertRaises(Uncertain):
            self.task.interact(self.page, '1', 'collect')
        self.assertEqual(self.page.evaluate('window.writes'), 0)
        self.assertIsNone(self.store.articles()[0]['collected'])

    def test_new_collection_is_read_back_from_the_icon(self):
        self.show_fixture(selected=False)
        self.task.interact(self.page, '1', 'collect')
        self.assertEqual(self.page.evaluate('window.writes'), 1)
        self.assertEqual(self.page.evaluate('window.folderOpens'), 1)
        self.assertEqual(self.store.articles()[0]['collected'], 1)
        self.task.reload_checked.assert_not_called()

    def test_favorite_notice_closes_article_after_only_favoriting(self):
        url = "https://blog.csdn.net/author/article/details/1"
        fixture = """<img id="is-like-imgactive" style="display:none"><button id="is-like-img">点赞</button>
          <img id="is-collection-imgactive" style="display:none">
          <div class="is-collection"><button class="tool-item-href">收藏</button></div>
          <div id="csdn-collection" style="display:none">
            <button class="csdn-collection-close">关闭</button>
            <ul><li data-folder-id="1">默认收藏夹 <button class="collect-btn">收藏</button></li></ul>
          </div>
          <script>
          const box = document.querySelector('#csdn-collection');
          document.querySelector('#is-like-img').onclick = () => window.traceAction('like');
          document.querySelector('.tool-item-href').onclick = () => box.style.display = 'block';
          document.querySelector('.csdn-collection-close').onclick = () => box.style.display = 'none';
          const button = document.querySelector('.collect-btn');
          const icon = document.querySelector('#is-collection-imgactive');
          if (localStorage.getItem('collected') === 'yes') {
            button.textContent = '已收藏';
            icon.style.display = 'block';
          }
          button.onclick = () => {
            localStorage.setItem('collected', 'yes');
            button.textContent = '已收藏';
            icon.style.display = 'block';
            window.traceAction('collect');
          };
          </script>"""
        actions = []
        self.context.expose_binding("traceAction", lambda _source, action: actions.append(action))
        self.context.route(url, lambda route: route.fulfill(content_type="text/html; charset=utf-8", body=fixture))
        task = ActivityWorkflow(Path(self.temp.name), "edge", "model", 0, MagicMock())
        task.context, task.page, task.own, task.store = self.context, self.page, "me", self.store
        task.bridge.stop = threading.Event()
        task.guard = MagicMock(return_value=False)
        task.chat_history = MagicMock(return_value=[])
        task.send_receipt = MagicMock()
        task.ensure_comment = MagicMock(side_effect=AssertionError("收藏通知不应打开评论"))

        def select_article(_event, page):
            page.goto(url)
            return url

        task.pick_article = select_article
        event = {"session": "author", "contact": "作者", "date": "2026-11-22",
                 "source": "https://blog.csdn.net/me/article/details/2", "kinds": ["收藏"]}
        task.revisit("author:2026-11-22", event, None)

        self.assertEqual(actions, ["collect"])
        row = self.store.articles()[0]
        self.assertEqual((row["liked"], row["collected"], row["comment_state"]), (None, 1, "unknown"))
        self.assertEqual(self.context.pages, [self.page])
        self.assertIn("确认完成收藏", task.send_receipt.call_args.args[1]["receipt"])

    def test_sidebar_folder_confirms_existing_collection_even_with_gray_icon(self):
        self.show_fixture(selected=True, sidebar=True)
        self.task.interact(self.page, '1', 'collect')
        self.assertEqual(self.page.evaluate('window.writes'), 0)
        self.assertEqual(self.page.evaluate('window.folderOpens'), 1)
        self.assertEqual(self.store.articles()[0]['collected'], 1)

    def test_sidebar_collect_uses_uncovered_part_when_toolbar_overlaps(self):
        self.show_fixture(selected=True, sidebar=True)
        self.page.evaluate("""() => {
          const target = document.querySelector('#sidebar-collect');
          target.style.cssText = 'position:fixed;left:100px;top:100px;width:40px;height:40px';
          document.body.insertAdjacentHTML('beforeend', '<div style="position:fixed;left:100px;top:100px;width:40px;height:28px;z-index:99"></div>');
        }""")
        self.assertTrue(self.task.collection_folder(self.page, '1', True))
        self.assertEqual(self.page.evaluate('window.folderOpens'), 1)
        self.assertEqual(self.page.evaluate('window.writes'), 0)

    def test_sidebar_collect_defers_when_entirely_obstructed(self):
        self.show_fixture(selected=True, sidebar=True)
        self.page.evaluate("""() => {
          const target = document.querySelector('#sidebar-collect');
          target.style.cssText = 'position:fixed;left:100px;top:100px;width:40px;height:40px';
          document.body.insertAdjacentHTML('beforeend', '<div style="position:fixed;left:100px;top:100px;width:40px;height:40px;z-index:99"></div>');
        }""")
        with self.assertRaises(ArticleUnconfirmed):
            self.task.collection_folder(self.page, '1', True)
        self.assertEqual(self.page.evaluate('window.folderOpens'), 0)
        self.assertEqual(self.page.evaluate('window.writes'), 0)

    def test_sidebar_folder_not_icon_decides_whether_to_collect(self):
        self.show_fixture(selected=False, sidebar=True)
        self.page.locator('#sidebar-collect').evaluate("e => e.classList.add('active')")
        self.task.interact(self.page, '1', 'collect')
        self.assertEqual(self.page.evaluate('window.writes'), 1)
        self.assertEqual(self.store.articles()[0]['collected'], 1)
        self.assertEqual(self.page.evaluate('window.folderOpens'), 1)
        self.task.reload_checked.assert_not_called()

    def test_silent_collection_is_only_read_again_at_batch_end(self):
        self.show_fixture(selected=False, sidebar=True)
        self.page.locator('.collect-btn').evaluate("e => e.onclick = () => window.writes++")
        self.task.defer_review = True
        result = self.task.interact(self.page, '1', 'collect', offer_recheck=True)
        self.assertIs(result, False)
        self.assertIsNone(self.store.articles()[0]['collected'])
        self.assertEqual(self.page.evaluate('[writes,folderOpens]'), [1, 1])
        self.task.bridge.wait_user.assert_not_called()
        with self.assertRaises(ArticleUnconfirmed):
            self.task.finish_article('1', self.page, collection_record=None, batch=True)
        self.assertEqual(self.page.evaluate('[writes,folderOpens]'), [1, 2])
        self.task.reload_checked.assert_not_called()

    def test_denied_collection_pauses_even_when_the_folder_shows_success(self):
        url = 'https://blog.csdn.net/author/article/details/1'
        self.context.route(url, lambda route: route.fulfill(body='<html></html>', content_type='text/html'))
        requests = []
        def deny(route):
            requests.append(route.request.method)
            route.fulfill(status=429, body='Too Many Requests')
        self.context.route('**/test/collect', deny)
        self.page.goto(url)
        self.show_fixture(selected=False, sidebar=True)
        self.page.locator('.collect-btn').evaluate("""e => e.addEventListener('click', () =>
            fetch('/test/collect', {method:'POST'}))""")
        self.task.defer_review = True
        self.task.bridge.stop = threading.Event()
        with self.assertRaisesRegex(InteractionPaused, 'HTTP 429'):
            self.task.interact(self.page, '1', 'collect', offer_recheck=True)
        self.assertEqual(requests, ['POST'])
        self.assertIsNone(self.store.articles()[0]['collected'])
        self.task.reload_checked.assert_not_called()

    def test_forbidden_collection_continues_after_a_read_only_folder_check(self):
        url = 'https://blog.csdn.net/author/article/details/1'
        self.context.route(url, lambda route: route.fulfill(body='<html></html>', content_type='text/html'))
        self.page.goto(url)
        self.show_fixture(selected=True, sidebar=True)
        confirmed = self.page.content()
        self.show_fixture(selected=False, sidebar=True)
        self.page.locator('.collect-btn').evaluate("""e => e.addEventListener('click', () =>
            fetch('/test/collect', {method:'POST'}))""")
        requests = []
        def deny(route):
            requests.append(route.request.method)
            route.fulfill(status=403, body='Forbidden')
        self.context.route('**/test/collect', deny)
        self.context.route(url, lambda route: route.fulfill(body=confirmed, content_type='text/html; charset=utf-8'))
        self.task.bridge.stop = threading.Event()
        self.task.reload_checked = Workflow.reload_checked.__get__(self.task)
        self.task.current_user = MagicMock(return_value='me')
        def verify_dialog(kind, detail):
            self.assertEqual(kind, 'interaction_403')
            self.assertIn('HTTP 403', detail)
            self.assertIsNone(self.store.articles()[0]['collected'])
        self.task.bridge.wait_user.side_effect = verify_dialog
        self.task.interact(self.page, '1', 'collect', offer_recheck=True)
        self.task.bridge.wait_user.assert_called_once()
        self.assertEqual(requests, ['POST'])
        self.assertEqual(self.store.articles()[0]['collected'], 1)
        self.assertEqual(self.page.evaluate('window.writes'), 0)

    def test_sidebar_uses_already_open_folder_without_reopening_or_refreshing(self):
        self.show_fixture(selected=True, sidebar=True)
        self.page.locator('#sidebar-collect').click()
        self.task.interact(self.page, '1', 'collect')
        self.assertEqual(self.page.evaluate('window.folderOpens'), 1)
        self.assertEqual(self.page.evaluate('window.writes'), 0)
        self.assertFalse(self.page.locator('#csdn-collection').is_visible())
        self.task.reload_checked.assert_not_called()

    def test_sidebar_waits_for_open_folder_to_finish_loading(self):
        self.show_fixture(selected=True, sidebar=True)
        self.page.locator('#sidebar-collect').click()
        self.page.locator('#csdn-collection li').evaluate("""e => {
          e.style.display = 'none'; setTimeout(() => { e.style.display = ''; }, 400);
        }""")
        self.task.interact(self.page, '1', 'collect')
        self.assertEqual(self.page.evaluate('window.folderOpens'), 1)
        self.assertEqual(self.page.evaluate('window.writes'), 0)
        self.assertEqual(self.store.articles()[0]['collected'], 1)

    def test_legacy_collect_closes_only_empty_comment_overlay(self):
        self.show_fixture(selected=False)
        self.page.evaluate("""() => {
          document.body.insertAdjacentHTML('beforeend', `<div class="comment-side-box-shadow"
            style="position:fixed;inset:0;z-index:100;background:white">
            <div class="comment-side-tit"><button class="comment-side-tit-close">关闭</button></div>
            <textarea id="comment_content"></textarea></div>`);
          document.querySelector('.comment-side-tit-close').onclick = () =>
            document.querySelector('.comment-side-box-shadow').style.display = 'none';
        }""")
        self.task.interact(self.page, '1', 'collect')
        self.assertEqual(self.page.evaluate('[window.folderOpens, window.writes]'), [1, 1])
        self.assertEqual(self.store.articles()[0]['collected'], 1)
        self.task.reload_checked.assert_not_called()

    def test_sidebar_collect_closes_empty_comment_panel_first(self):
        self.show_fixture(selected=True, sidebar=True)
        self.page.evaluate("""() => {
          document.body.insertAdjacentHTML('beforeend', `<div class="comment-side-box-shadow"
            style="position:fixed;inset:0;z-index:100;background:white">
            <div class="comment-side-tit"><button class="comment-side-tit-close">关闭</button></div>
            <textarea id="comment_content"></textarea></div>`);
          document.querySelector('.comment-side-tit-close').onclick = () =>
            document.querySelector('.comment-side-box-shadow').style.display = 'none';
        }""")
        self.assertTrue(self.task.collection_folder(self.page, '1', True))
        self.assertFalse(self.page.locator('.comment-side-box-shadow').is_visible())
        self.assertEqual(self.page.evaluate('window.writes'), 0)

    def test_sidebar_collect_preserves_comment_draft(self):
        self.show_fixture(selected=True, sidebar=True)
        self.page.evaluate("""() => {
          document.body.insertAdjacentHTML('beforeend', `<div class="comment-side-box-shadow"
            style="position:fixed;inset:0;z-index:100;background:white">
            <div class="comment-side-tit"><button class="comment-side-tit-close">关闭</button></div>
            <textarea id="comment_content">需要保留的草稿</textarea></div>`);
        }""")
        self.task.bridge.wait_user.side_effect = Stopped()
        with self.assertRaises(Stopped):
            self.task.collection_folder(self.page, '1', True)
        self.assertEqual(self.page.locator('#comment_content').input_value(), '需要保留的草稿')
        self.assertTrue(self.page.locator('.comment-side-box-shadow').is_visible())
        self.assertEqual(self.page.evaluate('window.writes'), 0)
        self.assertEqual(self.task.bridge.wait_user.call_args.args[0], 'panel')
        self.assertIn('草稿', self.task.bridge.wait_user.call_args.args[1])

    def test_missing_comment_editor_can_be_reviewed_and_resume_current_batch(self):
        self.show_fixture(selected=True, sidebar=True)
        self.page.evaluate("""() => {
          document.body.insertAdjacentHTML('beforeend', `<div class="comment-side-box-shadow"
            style="position:fixed;inset:0;z-index:100;background:white">加载评论中</div>`);
        }""")
        def review(kind, detail):
            self.assertEqual(kind, 'panel')
            self.assertIn('输入框', detail)
            self.assertTrue(self.page.locator('.comment-side-box-shadow').is_visible())
            self.assertEqual(self.page.evaluate('window.writes'), 0)
            self.page.locator('.comment-side-box-shadow').evaluate("e => e.style.display = 'none'")
        self.task.bridge.wait_user.side_effect = review
        self.assertTrue(self.task.collection_folder(self.page, '1', True))
        self.task.bridge.wait_user.assert_called_once()
        self.assertEqual(self.page.evaluate('window.writes'), 0)

    def test_unresolved_comment_panel_prompts_again_without_touching_draft(self):
        self.show_fixture(selected=True, sidebar=True)
        self.page.evaluate("""() => {
          document.body.insertAdjacentHTML('beforeend', `<div class="comment-side-box-shadow"
            style="position:fixed;inset:0;z-index:100;background:white">
            <textarea id="comment_content">需要保留的草稿</textarea></div>`);
        }""")
        self.task.bridge.wait_user.side_effect = [None, Stopped()]
        with self.assertRaises(Stopped):
            self.task.collection_folder(self.page, '1', True)
        self.assertEqual(self.task.bridge.wait_user.call_count, 2)
        self.assertEqual(self.page.locator('#comment_content').input_value(), '需要保留的草稿')
        self.assertEqual(self.page.evaluate('window.writes'), 0)

    def test_sidebar_does_not_add_again_when_another_folder_is_collected(self):
        self.show_fixture(selected=False, sidebar=True)
        self.page.locator('#csdn-collection ul').evaluate("""e => e.insertAdjacentHTML('beforeend',
          '<li data-folder-id="2">其他收藏夹 <button class="collect-btn">已收藏</button></li>')""")
        self.task.interact(self.page, '1', 'collect')
        self.assertEqual(self.page.evaluate('window.writes'), 0)
        self.assertEqual(self.store.articles()[0]['collected'], 1)

    def test_sidebar_recognizes_visible_saved_folder_without_default(self):
        self.show_fixture(selected=True, sidebar=True)
        self.page.locator('li').evaluate("e => e.firstChild.textContent = '技术资料'")
        self.task.interact(self.page, '1', 'collect', offer_recheck=True)
        self.assertEqual(self.page.evaluate('window.writes'), 0)
        self.assertEqual(self.store.articles()[0]['collected'], 1)
        self.assertFalse(self.page.locator('#csdn-collection').is_visible())

    def test_missing_default_folder_does_not_block_the_batch_or_trust_hidden_saved_status(self):
        self.show_fixture(selected=False, sidebar=True)
        self.page.locator('li').evaluate("""e => {
            e.firstChild.textContent = '技术资料';
            e.insertAdjacentHTML('afterend',
                '<li data-folder-id="2" hidden>旧列表<button class="collect-btn">已收藏</button></li>');
            document.body.insertAdjacentHTML('beforeend', '<textarea id="comment_content"></textarea>');
        }""")
        self.task.bridge.stop = threading.Event()
        self.task.pages = {'1': self.page}
        self.task.check_review_page = MagicMock()
        self.task.find_comment = MagicMock(return_value={'id': 'c1', 'text': '已有评论'})
        self.store.set_article('1', liked=1, collected=None, comment_state='confirmed', comment_id='c1')
        self.task.reconcile_unconfirmed_comments(whole_batch=True)
        self.assertEqual(self.page.evaluate('window.writes'), 0)
        self.assertFalse(self.page.is_closed())
        self.assertFalse(self.task.pages)
        self.assertIn('1', self.task.unconfirmed_articles)
        row, = self.store.articles()
        self.assertEqual((row['collected'], row['comment_id']), (None, 'c1'))
        self.assertTrue(any('默认收藏夹' in c.args[0] for c in self.task.bridge.log.call_args_list))

    def test_sidebar_unknown_folder_status_never_clicks_collect(self):
        self.show_fixture(selected=False, sidebar=True)
        self.page.locator('#csdn-collection ul').evaluate("""e => e.insertAdjacentHTML('beforeend',
          '<li data-folder-id="2">其他收藏夹 <button class="collect-btn">加载中</button></li>')""")
        with self.assertRaises(Uncertain):
            self.task.interact(self.page, '1', 'collect')
        self.assertEqual(self.page.evaluate('window.writes'), 0)
        self.assertIsNone(self.store.articles()[0]['collected'])

    def test_sidebar_known_collection_is_enough_when_another_folder_is_loading(self):
        self.show_fixture(selected=True, sidebar=True)
        self.page.locator('#csdn-collection ul').evaluate("""e => e.insertAdjacentHTML('beforeend',
          '<li data-folder-id="2">其他收藏夹 <button class="collect-btn">加载中</button></li>')""")
        self.task.interact(self.page, '1', 'collect')
        self.assertEqual(self.page.evaluate('window.writes'), 0)
        self.assertEqual(self.store.articles()[0]['collected'], 1)

    def test_sidebar_folder_is_rechecked_before_closing_commented_article(self):
        self.task.bridge.stop = threading.Event()
        self.show_fixture(selected=True, sidebar=True)
        self.task.pages = {'1': self.page}
        self.task.find_comment = MagicMock(return_value={'id': 'c1', 'text': '评论'})
        with patch.object(self.page, 'close') as close:
            self.task.comments()
        close.assert_called_once()
        row = self.store.articles()[0]
        self.assertEqual((row['collected'], row['comment_state'], row['comment_id']), (1, 'confirmed', 'c1'))
        self.assertEqual(self.page.evaluate('window.writes'), 0)

    def test_colored_legacy_icon_needs_no_folder_open(self):
        self.show_fixture(selected=True)
        self.page.locator('#is-collection-imgactive').evaluate("e => e.style.display = 'block'")
        self.task.interact(self.page, '1', 'collect')
        self.assertEqual(self.page.evaluate('window.folderOpens'), 0)
        self.assertEqual(self.store.articles()[0]['collected'], 1)

    def test_gray_colored_and_missing_indicators(self):
        self.page.set_content('<button id="sidebar-like"></button><button id="sidebar-collect"></button>')
        self.assertEqual(self.task.article_state(self.page), {'side': True, 'like': False, 'collect': False})
        self.page.locator('#sidebar-like, #sidebar-collect').evaluate_all("items => items.forEach(e => e.classList.add('active'))")
        self.assertEqual(self.task.article_state(self.page), {'side': True, 'like': True, 'collect': True})
        self.page.set_content('<img id="is-like-imgactive" style="display:none"><img id="is-collection-imgactive" style="display:none">')
        self.assertEqual(self.task.article_state(self.page), {'side': False, 'like': False, 'collect': False})
        self.page.locator('#is-like-imgactive, #is-collection-imgactive').evaluate_all("items => items.forEach(e => e.style.display = 'block')")
        self.assertEqual(self.task.article_state(self.page), {'side': False, 'like': True, 'collect': True})
        self.page.set_content('<main>没有互动控件</main>')
        self.assertEqual(self.task.article_state(self.page), {'side': False, 'like': None, 'collect': None})

    def test_daily_comment_limit_notice_is_detected_outside_article(self):
        self.page.set_content('<article>示例：您已达到当日发送上限，请明天尝试！</article>')
        self.assertFalse(self.task.comment_limit_visible(self.page))
        self.page.set_content('<article>正文</article><div class="toast">您已达到当日发送上限，请明天尝试！</div>')
        self.assertTrue(self.task.comment_limit_visible(self.page))
        self.page.set_content('<div class="blog-content-box"><article>正文</article><div class="toast">您已达到当日发送上限，请明天尝试！</div></div>')
        self.assertTrue(self.task.comment_limit_visible(self.page))

    def test_daily_limit_toast_stops_submission_and_survives_restart(self):
        self.task.check_review_page = MagicMock()
        self.page.set_content('''<article>正文</article><textarea id="comment_content"></textarea>
          <button class="btn-comment-input">评论</button><script>
            window.commentClicks = 0;
            document.querySelector('.btn-comment-input').onclick = () => {
              window.commentClicks++;
              const notice = document.createElement('div');
              notice.className = 'toast'; notice.textContent = '您已达到当日发送上限，请明天尝试！';
              document.body.append(notice);
            };
          </script>''')
        self.task.bridge.stop = threading.Event()
        self.task.find_comment = MagicMock(return_value=None)
        with self.assertRaisesRegex(Uncertain, '当日评论上限'):
            self.task.submit_comment(self.page, '1', '感谢分享，文章的思路很清晰。')
        self.assertEqual(self.page.evaluate('window.commentClicks'), 1)
        self.assertTrue(Store(self.store.path).comment_limit_active())
        self.assertEqual(self.store.articles()[0]['comment_state'], 'pending')
        self.task.stop_unconfirmed_action.assert_not_called()
        with self.assertRaises(RuntimeError):
            Store(self.store.path).record_attempt('1')

    def test_network_prompt_restores_draft_after_page_reload(self):
        html = '''<textarea id="comment_content"></textarea>
          <button class="btn-comment-input">评论</button>'''
        self.context.route('**/*', lambda route: route.fulfill(status=200, content_type='text/html', body=html))
        self.page.goto('https://blog.csdn.net/author/article/details/1')
        self.task.bridge.stop = threading.Event()
        self.task.bridge.stop.wait = MagicMock(return_value=False)
        self.task.find_comment = MagicMock(return_value=None)
        self.task.current_user = MagicMock(return_value='me')
        self.task.wait_comment_limit = MagicMock()
        self.task.reload_checked = Workflow.reload_checked.__get__(self.task)
        self.task.checkpoint_report = MagicMock()
        text = '文章的思路清晰，感谢分享。'

        def wait_user(kind, detail):
            self.assertEqual(kind, 'interaction_network')
            self.assertEqual(self.page.locator('#comment_content').input_value(), text)
            self.assertEqual(self.store.articles()[0]['comment_state'], 'pending')
            raise Uncertain('等待切换网络')

        self.task.bridge.wait_user = MagicMock(side_effect=wait_user)
        with patch('workflow.time', MagicMock(monotonic=MagicMock(side_effect=[0, 16] * 2))), self.assertRaisesRegex(Uncertain, '等待切换网络'):
            self.task.submit_comment(self.page, '1', text)

    def test_network_resume_finds_delayed_comment_without_resubmitting(self):
        html = '''<!doctype html><meta charset="utf-8">
          <div class="comment-side-box-shadow"><div class="comment-side-tit">评论 0</div>
            <textarea id="comment_content"></textarea><button class="btn-comment-input">评论</button>
            <div class="comment-list-box"><span>暂无评论</span></div></div>
          <script>
            const saved = localStorage.getItem('comment');
            if (saved) {
              document.querySelector('.comment-side-tit').textContent = '评论 1';
              const item = document.createElement('div'); item.className = 'comment-line-box';
              item.dataset.commentid = 'c1'; item.dataset.replyname = 'me';
              const body = document.createElement('div'); body.className = 'new-comment'; body.textContent = saved;
              item.append(body); document.querySelector('.comment-list-box').replaceChildren(item);
            }
            document.querySelector('.btn-comment-input').onclick = () => window.traceNoResponse();
          </script>'''
        self.context.route('**/*', lambda route: route.fulfill(status=200, content_type='text/html', body=html))
        clicks = []
        self.context.expose_binding('traceNoResponse', lambda source: clicks.append('clicked'))
        self.page.goto('https://blog.csdn.net/author/article/details/1')
        self.store.set_article('1', liked=1, collected=1, comment_state='unknown')
        self.task.pages = {'1': self.page}
        self.task.bridge.stop = threading.Event()
        self.task.bridge.stop.wait = MagicMock(return_value=False)
        self.task.wait_comment_limit = MagicMock()
        self.task.reload_checked = Workflow.reload_checked.__get__(self.task)
        self.task.checkpoint_report = MagicMock()
        text = '文章的思路清晰，感谢分享。'
        self.task.generate_comment = MagicMock(return_value=text)
        self.task.article_state = MagicMock(return_value={'side': False, 'like': True, 'collect': True})

        def switch_network(kind, detail):
            self.assertEqual(kind, 'interaction_network')
            self.assertEqual(clicks, ['clicked'])
            self.assertEqual(self.page.locator('#comment_content').input_value(), text)
            self.page.evaluate('(value) => localStorage.setItem("comment", value)', text)

        self.task.current_user = MagicMock(return_value='me')
        self.task.bridge.wait_user = MagicMock(side_effect=switch_network)
        with patch('workflow.time', MagicMock(monotonic=MagicMock(side_effect=[0, 16] * 2))):
            with patch.object(self.page, 'wait_for_timeout'), patch.object(self.page, 'close') as close:
                self.task.comments()
        self.assertEqual(clicks, ['clicked'])
        self.assertEqual(self.store.articles()[0]['comment_state'], 'confirmed')
        self.assertEqual(self.store.articles()[0]['comment_id'], 'c1')
        close.assert_called_once()

    def test_missing_api_key_submits_and_confirms_local_comment_once(self):
        self.task.current_user = MagicMock(return_value='me')
        html = '''<!doctype html><meta charset="utf-8"><h1>文章标题</h1>
          <article>这里是文章正文内容，介绍技术背景和具体实现方法。这里是文章正文内容，介绍技术背景和具体实现方法。</article>
          <textarea id="comment_content"></textarea><button class="btn-comment-input">评论</button>
          <script>document.querySelector('.btn-comment-input').onclick = () => {
            const box = document.querySelector('#comment_content'); window.traceLocalComment(box.value); box.value = '';
          };</script>'''
        self.context.route('**/*', lambda route: route.fulfill(status=200, content_type='text/html; charset=utf-8', body=html))
        submitted = []
        self.context.expose_binding('traceLocalComment', lambda source, text: submitted.append(text))
        self.page.goto('https://blog.csdn.net/author/article/details/1')
        self.store.set_article('1', liked=1, collected=1, comment_state='unknown')
        self.task.pages = {'1': self.page}
        self.task.bridge.stop = threading.Event()
        self.task.wait_comment_limit = MagicMock()
        self.task.reload_checked = Workflow.reload_checked.__get__(self.task)
        self.task.find_comment = MagicMock(side_effect=[None, None, {'id': 'c1', 'text': LOCAL_COMMENT}])
        self.task.article_state = MagicMock(return_value={'side': False, 'like': True, 'collect': True})
        with patch.dict('os.environ', {'OPENAI_API_KEY': ''}), patch('workflow.OpenAI') as client:
            self.task.comments()
        client.assert_not_called()
        self.assertEqual(submitted, [LOCAL_COMMENT])
        row = Store(self.store.path).articles()[0]
        self.assertEqual((row['comment_state'], row['comment_id'], row['comment_text']), ('confirmed', 'c1', LOCAL_COMMENT))

    def test_network_skip_preserves_pending_draft_and_continues_other_articles(self):
        html = '''<textarea id="comment_content"></textarea>
          <button class="btn-comment-input" onclick="window.clicks=(window.clicks||0)+1">评论</button>'''
        self.context.route('**/*', lambda route: route.fulfill(status=200, content_type='text/html', body=html))
        self.page.goto('https://blog.csdn.net/author/article/details/1')
        self.store.cooldown = 0
        self.store.set_article('1', liked=1, collected=1, comment_state='unknown')
        self.task.pages = {'1': self.page, '2': MagicMock()}
        self.task.bridge.stop = threading.Event()
        self.task.bridge.stop.wait = MagicMock(return_value=False)
        self.task.bridge.wait_user = MagicMock(return_value='skip')
        self.task.current_user = MagicMock(return_value='me')
        self.task.wait_comment_limit = MagicMock()
        self.task.reload_checked = Workflow.reload_checked.__get__(self.task)
        self.task.checkpoint_report = MagicMock()
        self.task.find_comment = MagicMock(return_value=None)
        text = '文章的思路清晰，感谢分享。'
        self.task.generate_comment = MagicMock(return_value=text)
        original = self.task.comment_article
        processed = []
        def visit(article_id, page):
            if article_id == '1':
                original(article_id, page)
            else:
                processed.append(article_id)
        self.task.comment_article = MagicMock(side_effect=visit)
        with patch('workflow.time', MagicMock(monotonic=MagicMock(side_effect=[0, 16] * 2))):
            self.task.comments()
        row = Store(self.store.path).articles()[0]
        self.assertEqual((row['comment_state'], row['comment_text']), ('pending', text))
        self.assertEqual(self.task.unconfirmed_articles, {'1'})
        self.assertEqual(processed, ['2'])
        self.assertFalse(self.page.is_closed())
        self.assertEqual(self.page.locator('#comment_content').input_value(), text)

    def test_incomplete_list_after_submission_keeps_pending_and_does_not_resend(self):
        html = '''<textarea id="comment_content"></textarea>
          <button class="btn-comment-input" onclick="window.clicks=(window.clicks||0)+1">评论</button>'''
        url = 'https://blog.csdn.net/author/article/details/1'
        self.context.route(url, lambda route: route.fulfill(content_type='text/html', body=html))
        self.page.goto(url)
        self.store.set_article('1', liked=1, collected=1, comment_state='unknown')
        self.task.pages = {'1': self.page, '2': MagicMock()}
        self.task.bridge.stop = threading.Event()
        self.task.bridge.stop.wait = MagicMock(return_value=False)
        self.task.current_user = MagicMock(return_value='me')
        self.task.wait_comment_limit = MagicMock()
        self.task.reload_checked = MagicMock(return_value=MagicMock(status=200))
        self.task.find_comment = MagicMock(side_effect=[None, None, CommentListUnconfirmed('评论未加载完整')])
        self.task.generate_comment = MagicMock(return_value='感谢分享')
        original = self.task.comment_article
        self.task.comment_article = MagicMock(side_effect=lambda article_id, page: original(article_id, page) if article_id == '1' else None)
        with patch('workflow.time', MagicMock(monotonic=MagicMock(side_effect=[0, 16]))):
            self.task.comments()
        self.assertEqual(self.page.evaluate('window.clicks'), 1)
        self.assertEqual(self.store.articles()[0]['comment_state'], 'pending')
        self.assertEqual(self.task.unconfirmed_articles, {'1'})
        self.assertEqual(self.task.comment_article.call_count, 2)
        self.assertFalse(self.page.is_closed())

    def test_pending_review_preserves_draft_if_reload_clears_editor(self):
        html = '''<div class="comment-side-box-shadow"><div class="comment-side-tit">评论 0</div>
          <textarea id="comment_content"></textarea><button class="btn-comment-input">评论</button>
          <div class="comment-list-box"></div></div>'''
        self.context.route('**/*', lambda route: route.fulfill(status=200, content_type='text/html; charset=utf-8', body=html))
        self.page.goto('https://blog.csdn.net/author/article/details/1')
        text = '文章的思路清晰，感谢分享。'
        self.page.locator('#comment_content').fill(text)
        self.store.set_article('1', liked=1, collected=1, comment_state='pending', comment_text=text)
        self.task.pages = {'1': self.page}
        self.task.bridge.stop = threading.Event()
        self.task.bridge.wait_user = MagicMock(return_value='check')
        self.task.reload_checked = Workflow.reload_checked.__get__(self.task)
        self.task.checkpoint_report = MagicMock()
        with patch.object(self.page, 'wait_for_timeout'):
            with self.assertRaisesRegex(Uncertain, '评论仍未确认'):
                self.task.comments()
        self.assertEqual(self.page.locator('#comment_content').input_value(), text)
        self.assertEqual(self.store.articles()[0]['comment_state'], 'pending')
        self.assertFalse(self.page.is_closed())

    def test_pending_review_can_be_skipped_after_restart(self):
        self.page.set_content('<textarea id="comment_content">保留的草稿</textarea>')
        self.store.set_article('1', liked=1, collected=1, comment_state='pending', comment_text='保留的草稿')
        self.task.pages = {'1': self.page}
        self.task.bridge.stop = threading.Event()
        self.task.bridge.wait_user = MagicMock(return_value='skip')
        self.task.checkpoint_report = MagicMock()
        self.task.find_comment = MagicMock(return_value=None)
        self.task.reload_checked = MagicMock()
        self.task.submit_comment = MagicMock()
        self.task.comments()
        self.assertEqual(self.task.unconfirmed_articles, {'1'})
        self.assertEqual(Store(self.store.path).articles()[0]['comment_state'], 'pending')
        self.assertEqual(self.page.locator('#comment_content').input_value(), '保留的草稿')
        self.task.reload_checked.assert_not_called()
        self.task.submit_comment.assert_not_called()
        self.assertFalse(self.page.is_closed())

    def test_pending_review_does_not_overwrite_user_edited_draft(self):
        html = '''<div class="comment-side-box-shadow"><div class="comment-side-tit">评论 0</div>
          <textarea id="comment_content"></textarea><div class="comment-list-box"></div></div>'''
        self.context.route('**/*', lambda route: route.fulfill(status=200, content_type='text/html; charset=utf-8', body=html))
        self.page.goto('https://blog.csdn.net/author/article/details/1')
        self.store.set_article('1', liked=1, collected=1, comment_state='pending', comment_text='原草稿')
        self.task.pages = {'1': self.page}
        self.task.bridge.stop = threading.Event()
        self.task.reload_checked = Workflow.reload_checked.__get__(self.task)
        self.task.checkpoint_report = MagicMock()

        def review(kind, detail):
            self.page.locator('#comment_content').fill('用户修改后的草稿')
            return 'check'

        self.task.bridge.wait_user = MagicMock(side_effect=review)
        with patch.object(self.page, 'wait_for_timeout'), self.assertRaisesRegex(Uncertain, '草稿已变化'):
            self.task.comments()
        self.assertEqual(self.page.locator('#comment_content').input_value(), '用户修改后的草稿')
        self.assertFalse(self.page.is_closed())

    def test_pending_comment_user_review_resumes_once_across_restart(self):
        self.task.current_user = MagicMock(return_value='me')
        html = '''<!doctype html><meta charset="utf-8">
          <button id="sidebar-like" class="active">赞</button><button id="sidebar-collect" class="active">收藏</button>
          <div class="comment-side-box-shadow"><div class="comment-side-tit">评论 0</div>
            <textarea id="comment_content"></textarea><button class="btn-comment-input">评论</button>
            <div class="comment-list-box">暂无评论</div></div>
          <script>
            const saved = localStorage.getItem('comment');
            if (saved) {
              document.querySelector('.comment-side-tit').textContent = '评论 1';
              const item = document.createElement('div'); item.className = 'comment-line-box';
              item.dataset.commentid = 'c1'; item.dataset.replyname = 'me';
              const body = document.createElement('div'); body.className = 'new-comment'; body.textContent = saved;
              item.append(body); document.querySelector('.comment-list-box').append(item);
            }
            document.querySelector('.btn-comment-input').onclick = () => {
              window.traceReviewComment();
              const input = document.querySelector('#comment_content');
              localStorage.setItem('comment', input.value); input.value = '';
            };
          </script>'''
        self.context.route('**/*', lambda route: route.fulfill(status=200, content_type='text/html', body=html))
        events = []
        self.context.expose_binding('traceReviewComment', lambda source: events.append('submitted'))
        self.page.goto('https://blog.csdn.net/author/article/details/1')
        self.store.set_article('1', liked=1, collected=1, comment_state='pending', comment_text='文章的思路清晰，感谢分享。')
        self.task.bridge.stop = threading.Event()
        def review(kind, detail):
            self.assertEqual(kind, 'review')
            self.assertEqual(events, [])
            return 'retry'
        self.task.bridge.wait_user = MagicMock(side_effect=review)
        self.task.reload_checked = Workflow.reload_checked.__get__(self.task)
        self.task.pages = {'1': self.page}
        with patch.object(self.page, 'close'):
            self.task.comments()
            self.page.reload()
            resumed = Workflow(Path(self.temp.name), 'edge', 'model', 60, self.task.bridge)
            resumed.store, resumed.own, resumed.pages = Store(self.store.path), 'me', {'1': self.page}
            resumed.guard = MagicMock(return_value=False)
            resumed.comments()
        self.assertEqual(events, ['submitted'])
        row = Store(self.store.path).articles()[0]
        self.assertEqual((row['comment_state'], row['comment_id']), ('confirmed', 'c1'))

    def test_single_confirmation_waits_for_slider_and_remaining_notice_to_disappear(self):
        self.page.set_content('<div class="nc-container">滑块</div><div id="notice">请完成安全验证</div>')
        bridge = MagicMock()
        bridge.stop = threading.Event()
        task = Workflow(Path(self.temp.name), 'edge', 'model', 60, bridge)
        def manual_confirmation(kind, detail):
            self.assertEqual(kind, 'verification')
            self.page.locator('.nc-container').evaluate("e => e.remove()")
            self.page.locator('#notice').evaluate("e => { setTimeout(() => e.remove(), 1500) }")
        bridge.wait_user.side_effect = manual_confirmation
        self.assertTrue(task.guard(self.page))
        bridge.wait_user.assert_called_once()
        self.assertEqual(self.page.locator('#notice').count(), 0)
        rows = [json.loads(line) for line in (Path(self.temp.name) / '滑块研究记录.jsonl').read_text(encoding='utf-8').splitlines()]
        self.assertEqual([row['event'] for row in rows], ['检测到验证', '确认后仍显示', '验证提示消失'])
        self.assertEqual(len({row['challenge'] for row in rows}), 1)

    def test_follow_prompt_selects_no_more_prompts_and_declines_following(self):
        self.page.set_content('''<div role="dialog">是否关注此人？
          <label><input type="checkbox">不再提示</label><button>否</button><button>是</button></div>
          <script>
            window.result = null;
            document.querySelector('button').onclick = () => {
              window.result = {checked:document.querySelector('input').checked, followed:false};
              document.querySelector('[role=dialog]').style.display = 'none';
            };
          </script>''')
        bridge = MagicMock()
        bridge.stop = threading.Event()
        task = Workflow(Path(self.temp.name), 'edge', 'model', 60, bridge)
        task.guard(self.page)
        self.assertEqual(self.page.evaluate('window.result'), {'checked': True, 'followed': False})

    def test_unrecognized_follow_prompt_is_not_clicked(self):
        self.page.set_content('<div role="dialog">是否关注此人？不再提示<button>否</button><button>是</button></div>')
        bridge = MagicMock()
        bridge.stop = threading.Event()
        task = Workflow(Path(self.temp.name), 'edge', 'model', 60, bridge)
        with self.assertRaises(Uncertain):
            task.guard(self.page)
        self.assertTrue(self.page.get_by_role('dialog').is_visible())

    def test_manual_resume_confirms_user_comment_on_offline_article(self):
        article_url = 'https://blog.csdn.net/author/article/details/1'
        html = """<!doctype html><meta charset="utf-8"><title>模拟文章</title>
          <div id="sidebar-like" class="active"></div><div id="sidebar-collect" class="active"></div>
          <div class="comment-side-box-shadow"><div class="comment-side-tit">评论 0</div>
            <textarea id="comment_content"></textarea><button class="btn-comment-input">评论</button>
            <div class="comment-list-box"><ul id="comments"></ul></div></div>
          <script>
            const saved = localStorage.getItem('comment');
            if (saved) {
              const li = document.createElement('li'); li.className = 'comment-line-box';
              li.dataset.commentid = 'c1'; li.dataset.replyname = 'me';
              const body = document.createElement('div'); body.className = 'new-comment'; body.textContent = saved;
              li.append(body); document.querySelector('#comments').append(li);
              document.querySelector('.comment-side-tit').textContent = '评论 1';
            }
            document.querySelector('.btn-comment-input').onclick = () => {
              const input = document.querySelector('#comment_content');
              localStorage.setItem('comment', input.value); input.value = '';
            };
          </script>"""
        self.context.route('**/*', lambda route: route.fulfill(status=200, content_type='text/html; charset=utf-8', body=html)
                           if route.request.url == article_url else route.abort())
        self.page.goto(article_url)
        path = Path(self.temp.name) / 'manual-handoff.json'
        draft = '这篇文章的思路清晰，感谢分享具体做法。'
        path.write_text(json.dumps({'account': 'me', 'article_id': '1', 'state': 'pending',
                                    'network_confirmed': True, 'comment_text': draft}), encoding='utf-8')
        self.store.set_article('1', comment_state='pending', comment_text=draft)
        bridge = MagicMock()
        bridge.stop = threading.Event()
        def user_publishes(kind, detail):
            self.assertEqual(kind, 'review')
            self.page.locator('#comment_content').fill(draft)
            self.page.locator('.btn-comment-input').click()
        bridge.wait_user.side_effect = user_publishes
        task = Workflow(Path(self.temp.name), 'edge', 'model', 60, bridge)
        task.store, task.own, task.pages = self.store, 'me', {'1': self.page}
        task.load_manual_handoff()
        task.comments()
        row = self.store.articles()[0]
        self.assertEqual((row['comment_state'], row['comment_id'], row['comment_text']), ('confirmed', 'c1', draft))
        self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['state'], 'resolved')
        self.assertTrue(self.page.is_closed())
        bridge.wait_user.assert_called_once()

    def test_comment_entry_avoids_overlay_and_opens_panel(self):
        self.page.set_content('''
          <button class="go-side-comment" style="position:fixed;left:100px;top:100px;width:60px;height:60px"
            onclick="document.querySelector('.comment-side-box-shadow').style.display='block'">评论</button>
          <button id="overlay" style="position:fixed;left:100px;top:100px;width:60px;height:36px;z-index:2"
            onclick="window.overlayClicked=true">悬浮按钮</button>
          <div class="comment-side-box-shadow" style="display:none">
            <div class="comment-side-tit">评论 0</div><textarea id="comment_content"></textarea>
            <div class="comment-list-box"><ul></ul></div>
          </div>
        ''')
        self.assertIsNone(self.task.find_comment(self.page))
        self.assertTrue(self.page.locator('.comment-side-box-shadow').is_visible())
        self.assertIsNone(self.page.evaluate('window.overlayClicked'))

    def test_fully_obstructed_comment_entry_is_deferred_without_click(self):
        self.page.set_content('''
          <button class="go-side-comment" style="position:fixed;left:100px;top:100px;width:60px;height:60px"
            onclick="window.commentClicked=true">评论</button>
          <button style="position:fixed;left:100px;top:100px;width:60px;height:60px;z-index:2"
            onclick="window.overlayClicked=true">悬浮按钮</button>
          <div class="comment-side-box-shadow" style="display:none"></div>
        ''')
        with self.assertRaises(CommentListUnconfirmed):
            self.task.find_comment(self.page)
        self.assertIsNone(self.page.evaluate('window.commentClicked'))
        self.assertIsNone(self.page.evaluate('window.overlayClicked'))

    def show_comments(self, normal, folded='', total=0, nested=False):
        fold = f'<div class="comment-fold-content" style="display:none"><ul>{folded}</ul></div>'
        self.page.set_content(f"""
          <div class="comment-side-box-shadow">
            <div class="comment-side-tit">评论 {total}</div>
            <textarea id="comment_content"></textarea>
            <div class="comment-list-box"><ul>{normal}</ul>{fold if nested else ''}</div>
            {'' if nested else fold}
            <button class="look-more-flodcomment" style="display:{'inline' if folded else 'none'}">展开</button>
            <button id="lookUnFlodComment" style="display:none">返回</button>
          </div>
          <script>
            document.querySelector('.look-more-flodcomment').onclick = () => {{
              document.querySelector('.comment-fold-content').style.display = 'block';
              document.querySelector('#lookUnFlodComment').style.display = 'inline';
            }};
          </script>
        """)

    @staticmethod
    def comment(author, comment_id):
        identifier = f' data-commentid="{comment_id}"' if comment_id else ''
        identity = f' data-replyname="{author}"' if author else ''
        return (f'<li class="comment-line-box"{identifier}{identity}>'
                f'<a class="name-href" href="https://blog.csdn.net/{author}">{author}</a>'
                '<div class="new-comment">评论正文</div></li>')

    def test_existing_own_comment_in_separate_folded_panel_is_found(self):
        self.show_comments(self.comment('other', '1'), self.comment('me', '2'), total=2)
        self.assertEqual(self.task.find_comment(self.page)['id'], '2')

    def test_delayed_own_comment_is_detected_in_incomplete_list(self):
        self.show_comments(self.comment('other', '1'), total=27)
        comment = self.comment('me', '2')
        self.page.evaluate("html => setTimeout(() => document.querySelector('.comment-list-box ul').insertAdjacentHTML('beforeend', html), 2500)", comment)
        self.assertEqual(self.task.find_comment(self.page)['id'], '2')

    def test_delayed_complete_list_without_own_comment_is_accepted(self):
        self.show_comments(self.comment('other', '1'), total=2)
        self.page.evaluate("html => setTimeout(() => document.querySelector('.comment-list-box ul').insertAdjacentHTML('beforeend', html), 2500)", self.comment('another', '2'))
        self.assertIsNone(self.task.find_comment(self.page))

    def test_delayed_comment_count_is_rechecked(self):
        self.show_comments(self.comment('other', '1'), total='加载中')
        self.page.evaluate("() => setTimeout(() => document.querySelector('.comment-side-tit').textContent = '评论 1', 2500)")
        self.assertIsNone(self.task.find_comment(self.page))

    def test_delayed_sidebar_count_is_rechecked_when_title_has_no_number(self):
        self.show_comments(self.comment('other', '1'), total=1)
        self.page.locator('.comment-side-tit').evaluate("e => e.textContent = '评论'")
        self.page.locator('.comment-side-box-shadow').evaluate("e => e.insertAdjacentHTML('beforeend', '<a class=go-side-comment>0</a>')")
        self.page.evaluate("() => setTimeout(() => document.querySelector('.go-side-comment').textContent = '1', 2500)")
        self.assertIsNone(self.task.find_comment(self.page))

    def test_comment_count_lower_than_loaded_list_remains_unconfirmed(self):
        self.show_comments(self.comment('other', '1'), total=0)
        with patch.object(self.page, 'wait_for_timeout'):
            with self.assertRaises(CommentListUnconfirmed):
                self.task.find_comment(self.page)

    def test_complete_comment_response_resolves_stale_toolbar_count(self):
        html = '''<button class="go-side-comment">0</button>
          <div class="comment-side-box-shadow" style="display:none">
            <div class="comment-side-tit">评论</div><textarea id="comment_content"></textarea>
            <div class="comment-list-box"></div>
          </div>
          <script>
            document.querySelector('.go-side-comment').onclick = async () => {
              document.querySelector('.comment-side-box-shadow').style.display = 'block';
              const result = await fetch('/phoenix/web/v1/comment/list/1?page=1&size=10&fold=unfold&commentId=');
              for (const {info} of (await result.json()).data.list) {
                const row = document.createElement('div');
                row.className = 'comment-line-box';
                row.dataset.commentid = info.commentId;
                row.dataset.replyname = info.userName;
                document.querySelector('.comment-list-box').append(row);
              }
            };
          </script>'''
        payload = {'code': 200, 'data': {'count': 1, 'floorCount': 1, 'pageCount': 1, 'foldCount': 0,
                   'list': [{'info': {'articleId': 1, 'commentId': 12, 'userName': 'other'}, 'sub': []}]}}
        self.context.route('**/article/details/1', lambda route: route.fulfill(content_type='text/html; charset=utf-8', body=html))
        self.context.route('**/phoenix/web/v1/comment/list/1?*', lambda route: route.fulfill(json=payload))
        self.page.goto('https://blog.csdn.net/author/article/details/1')
        self.assertIsNone(self.task.find_comment(self.page))
        self.assertIsNone(self.task.find_comment(self.page))
        self.page.locator('.comment-line-box').evaluate("row => row.dataset.commentid = '13'")
        with patch.object(self.page, 'wait_for_timeout'), self.assertRaises(CommentListUnconfirmed):
            self.task.find_comment(self.page)

    def test_late_comment_response_is_reconciled_with_the_rendered_list(self):
        self.task.bridge.stop = threading.Event()
        html = '''<button class="go-side-comment">__COUNT__</button>
          <div class="comment-side-box-shadow" hidden>
            <div class="comment-side-tit">评论</div><textarea id="comment_content"></textarea>
            <div class="comment-list-box"></div>
          </div>
          <script>
            document.querySelector('.go-side-comment').onclick = () => {
              document.querySelector('.comment-side-box-shadow').hidden = false;
              setTimeout(async () => {
                const response = await fetch('/phoenix/web/v1/comment/list/1?page=1&size=10&fold=unfold&commentId=',
                  {method: '__METHOD__'});
                const {info} = (await response.json()).data.list[0];
                const row = document.createElement('div');
                row.className = 'comment-line-box';
                row.dataset.commentid = info.commentId;
                row.dataset.replyname = info.userName;
                document.querySelector('.comment-list-box').append(row);
              }, 2100);
            };
          </script>'''
        payload = {'code': 200, 'data': {'count': 1, 'floorCount': 1, 'pageCount': 1, 'foldCount': 0,
                   'list': [{'info': {'articleId': 1, 'commentId': 12, 'userName': 'other'}, 'sub': []}]}}
        self.context.route('**/phoenix/web/v1/comment/list/1?*', lambda route: route.fulfill(json=payload))
        for count, method in (('0', 'POST'), ('', 'GET')):
            with self.subTest(toolbar=count, method=method):
                url = 'https://blog.csdn.net/author/article/details/1'
                self.context.route(url, lambda route: route.fulfill(
                    content_type='text/html; charset=utf-8',
                    body=html.replace('__COUNT__', count).replace('__METHOD__', method)))
                self.task.goto_checked(self.page, url, '测试文章')
                self.assertIsNone(self.task.find_comment(self.page))
                self.assertEqual(self.task.complete_comment_pages.get(self.page), ('1', {'12': 'other'}))
                self.assertEqual(self.page.locator('.comment-line-box').count(), 1)
                self.task.reload_checked.assert_not_called()
                self.context.unroute(url)

    def test_forbidden_comment_resumes_with_draft_and_one_submission(self):
        html = '''<div class="comment-side-box-shadow"><div class="comment-side-tit">评论 %s</div>
          <textarea id="comment_content"></textarea><div class="comment-list-box">%s</div>
          <button class="btn-comment-input"
            onclick="fetch('/phoenix/web/v1/comment/submit',{method:'POST'})">评论</button></div>'''
        text = 'Thanks for explaining the details.'
        saved = f'<div class="comment-line-box" data-commentid="saved" data-replyname="me"><span class="new-comment">{text}</span></div>'
        requests = []
        checked = []
        def deny(route):
            requests.append(route.request.method)
            route.fulfill(status=403, body='Forbidden')
        def serve(route):
            count, content = (1, saved) if len(checked) == 2 else (0, '暂无评论')
            route.fulfill(content_type='text/html; charset=utf-8', body=html % (count, content))
        self.context.route('**/article/details/1', serve)
        self.context.route('**/phoenix/web/v1/comment/submit', deny)
        self.page.goto('https://blog.csdn.net/author/article/details/1')
        self.task.bridge.stop = threading.Event()
        self.task.current_user = MagicMock(return_value='me')
        self.task.reload_checked = Workflow.reload_checked.__get__(self.task)
        def continue_from_dialog(kind, detail):
            self.assertEqual(kind, 'interaction_403')
            self.assertEqual(self.page.locator('#comment_content').input_value(), text)
            self.assertEqual(self.store.articles()[0]['comment_state'], 'pending')
            self.assertEqual(requests, ['POST'])
            checked.append(kind)
        self.task.bridge.wait_user.side_effect = continue_from_dialog
        result = self.task.submit_comment(self.page, '1', text)
        self.assertEqual(result['id'], 'saved')
        self.assertEqual(requests, ['POST'])
        self.assertEqual(len(checked), 2)

    def test_forbidden_like_skips_click_if_readback_already_shows_liked(self):
        url = 'https://blog.csdn.net/author/article/details/1'
        html = """<button id="sidebar-like" class="%s" onclick="this.classList.add('active');
            fetch('/test/like',{method:'POST'})">点赞</button>"""
        active = False
        requests = []
        def deny(route):
            requests.append(route.request.method)
            route.fulfill(status=403, body='Forbidden')
        self.context.route(url, lambda r: r.fulfill(content_type='text/html', body=html % ('active' if active else '')))
        self.context.route('**/test/like', deny)
        self.page.goto(url)
        self.task.bridge.stop = threading.Event()
        self.task.bridge.stop.wait = MagicMock(return_value=False)
        self.task.current_user = MagicMock(return_value='me')
        self.task.reload_checked = Workflow.reload_checked.__get__(self.task)
        details = []
        def continue_from_dialog(kind, detail):
            nonlocal active
            self.assertEqual(kind, 'interaction_403')
            self.assertEqual(requests, ['POST'])
            self.assertNotEqual(self.store.articles()[0]['liked'], 1)
            details.append(detail)
            active = True
        self.task.bridge.wait_user.side_effect = continue_from_dialog
        self.task.interact(self.page, '1', 'like', offer_recheck=True)
        self.assertEqual(requests, ['POST'])
        self.assertEqual(self.store.articles()[0]['liked'], 1)
        self.assertEqual(len(details), 1)
        self.assertIn('HTTP 403', details[0])

    def test_forbidden_like_retries_once_per_user_confirmation(self):
        url = 'https://blog.csdn.net/author/article/details/1'
        html = """<button id="sidebar-like" onclick="fetch('/test/like',{method:'POST'})
            .then(response => {if (response.ok) this.classList.add('active')})">点赞</button>"""
        statuses = iter([403, 403, 200])
        requests = []
        def respond(route):
            status = next(statuses)
            requests.append((route.request.method, status))
            route.fulfill(status=status, body='test response')
        self.context.route(url, lambda route: route.fulfill(content_type='text/html; charset=utf-8', body=html))
        self.context.route('**/test/like', respond)
        self.page.goto(url)
        self.task.bridge.stop = threading.Event()
        self.task.bridge.stop.wait = MagicMock(return_value=False)
        self.task.current_user = MagicMock(return_value='me')
        self.task.reload_checked = Workflow.reload_checked.__get__(self.task)
        acknowledged = []
        def continue_from_dialog(kind, detail):
            self.assertEqual(kind, 'interaction_403')
            self.assertIn('HTTP 403', detail)
            self.assertNotEqual(self.store.articles()[0]['liked'], 1)
            acknowledged.append(len(requests))
            self.assertEqual(len(requests), len(acknowledged))
        self.task.bridge.wait_user.side_effect = continue_from_dialog
        self.task.interact(self.page, '1', 'like', offer_recheck=True)
        self.assertEqual(acknowledged, [1, 2])
        self.assertEqual(requests, [('POST', 403), ('POST', 403), ('POST', 200)])
        self.assertEqual(self.store.articles()[0]['liked'], 1)

    def test_batch_prompts_after_two_silent_like_clicks(self):
        url = 'https://blog.csdn.net/author/article/details/1'
        html = ('<button id="sidebar-like" onclick="sessionStorage.writes++">点赞</button>'
                '<script>sessionStorage.writes ||= 0</script>')
        self.context.route(url, lambda route: route.fulfill(content_type='text/html; charset=utf-8', body=html))
        self.page.goto(url)
        self.task.reload_checked = MagicMock(wraps=Workflow.reload_checked.__get__(self.task))
        self.task.current_user = MagicMock(return_value='me')
        self.task.defer_review = True
        self.task.bridge.stop = threading.Event()
        self.task.bridge.stop.wait = MagicMock(return_value=False)
        self.task.wait_state = MagicMock(return_value=False)
        self.task.bridge.wait_user.side_effect = Stopped()
        with self.assertRaises(Stopped):
            self.task.interact(self.page, '1', 'like', offer_recheck=True)
        self.assertEqual(self.task.bridge.wait_user.call_args.args[0], 'interaction_network')
        self.assertEqual(self.page.evaluate('Number(sessionStorage.writes)'), 2)
        self.task.reload_checked.assert_called_once()

    def test_post_navigation_with_identical_draft_and_visible_comment_is_read_only(self):
        html = """<div class="comment-side-box-shadow"><div class="comment-side-tit">评论 0</div>
          <textarea id="comment_content"></textarea><button class="btn-comment-input">评论</button>
          <div class="comment-list-box"></div></div>
          <script>
            window.clicks = 0;
            document.querySelector('button').onclick = () => {
              window.clicks++;
              document.querySelector('.comment-side-tit').textContent = '评论 1';
              document.querySelector('.comment-list-box').innerHTML =
                '<div class="comment-line-box" data-commentid="posted" data-replyname="me"><span class="new-comment"></span></div>';
              document.querySelector('.new-comment').textContent = document.querySelector('textarea').value;
            };
          </script>"""
        self.context.route('**/*', lambda r: r.fulfill(content_type='text/html; charset=utf-8', body=html))
        self.page.goto('https://author.blog.csdn.net/article/details/1')
        self.task.current_user = MagicMock(return_value='me')
        self.task.pages = {'1': self.page}
        self.task.defer_review = True
        self.task.bridge.stop = threading.Event()
        self.task.article_state = MagicMock(return_value={'side': False, 'like': True, 'collect': True})
        self.task.generate_comment = MagicMock(return_value='本次提交的评论')
        self.task.check_comment_limit = MagicMock(side_effect=[None, BrowserError('Execution context was destroyed'), None])
        self.task.ensure_comment('1', self.page)
        self.assertEqual(self.page.locator('textarea').input_value(), '本次提交的评论')
        self.assertEqual(self.store.articles()[0]['comment_id'], 'posted')
        with self.assertRaises(ArticleUnconfirmed):
            self.task.submit_comment(self.page, '1', '本次提交的评论')
        with patch.object(self.page, 'close') as close:
            self.task.reconcile_unconfirmed_comments(whole_batch=True)
            close.assert_called_once()
        self.assertEqual(self.page.evaluate('window.clicks'), 1)
        self.task.bridge.wait_user.assert_not_called()
        self.task.reload_checked.assert_not_called()

    def test_batch_checks_silent_comment_twice_but_clicks_only_once(self):
        url = 'https://blog.csdn.net/author/article/details/1'
        html = ('<textarea id="comment_content"></textarea><button class="btn-comment-input" onclick="sessionStorage.writes++">评论</button>'
                '<script>sessionStorage.writes ||= 0</script>')
        self.context.route(url, lambda route: route.fulfill(content_type='text/html; charset=utf-8', body=html))
        self.page.goto(url)
        self.task.reload_checked = MagicMock(wraps=Workflow.reload_checked.__get__(self.task))
        self.task.current_user = MagicMock(return_value='me')
        self.task.defer_review = True
        self.task.bridge.stop = threading.Event()
        self.store.cooldown = 0
        self.task.find_comment = MagicMock(return_value=None)
        self.task.bridge.wait_user.side_effect = Stopped()
        with patch('workflow.time', MagicMock(monotonic=MagicMock(side_effect=[0, 16] * 2))), self.assertRaises(Stopped):
            self.task.submit_comment(self.page, '1', '这是一条模拟评论')
        self.assertEqual(self.task.bridge.wait_user.call_args.args[0], 'interaction_network')
        self.assertEqual(self.page.evaluate('Number(sessionStorage.writes)'), 1)
        self.assertEqual(self.page.locator('#comment_content').input_value(), '这是一条模拟评论')
        self.assertEqual(self.store.articles()[0]['comment_state'], 'pending')
        self.task.reload_checked.assert_called_once()

    def test_only_like_can_click_again_after_silent_submission(self):
        url = 'https://blog.csdn.net/author/article/details/1'
        html = '''<meta charset="utf-8">
          <button id="sidebar-like" onclick="if (++sessionStorage.likes === 2) this.classList.add('active')">点赞</button>
          <div class="comment-side-box-shadow"><div class="comment-side-tit">评论 0</div>
            <textarea id="comment_content"></textarea><div class="comment-list-box">暂无评论</div>
            <button class="btn-comment-input" onclick="if (++sessionStorage.comments === 2)
                document.querySelector('textarea').value = ''">评论</button></div>
          <script>sessionStorage.likes ||= 0; sessionStorage.comments ||= 0</script>'''
        self.context.route(url, lambda r: r.fulfill(content_type='text/html; charset=utf-8', body=html))
        self.page.goto(url)
        self.task.defer_review = True
        self.task.bridge.stop = threading.Event()
        self.task.bridge.stop.wait = MagicMock(return_value=False)
        self.task.wait_state = lambda page, key: self.task.article_state(page)[key]
        self.task.current_user = MagicMock(return_value='me')
        self.task.reload_checked = Workflow.reload_checked.__get__(self.task)
        self.store.cooldown = 0
        self.task.interact(self.page, '1', 'like')
        self.task.bridge.wait_user.return_value = 'continue'
        with patch('workflow.time', MagicMock(monotonic=MagicMock(side_effect=[0, 16, 30, 31]))), self.assertRaises(ArticleUnconfirmed):
            self.task.submit_comment(self.page, '1', '测试评论')
        self.assertEqual(self.page.evaluate('[+sessionStorage.likes, +sessionStorage.comments]'), [2, 1])
        row = self.store.articles()[0]
        self.assertEqual((row['liked'], row['comment_state']), (1, 'pending'))
        self.assertFalse(self.task.comment_verified(row))
        self.task.bridge.wait_user.assert_called_once()
        self.assertEqual(self.task.bridge.wait_user.call_args.args[0], 'interaction_network')

    def test_rate_limited_comment_preserves_draft_and_stops(self):
        self.task.current_user = MagicMock(return_value='me')
        html = '''<textarea id="comment_content"></textarea>
          <button class="btn-comment-input"
            onclick="fetch('/phoenix/web/v1/comment/submit',{method:'POST'})">评论</button>'''
        self.context.route('**/article/details/1', lambda route: route.fulfill(content_type='text/html; charset=utf-8', body=html))
        self.context.route('**/phoenix/web/v1/comment/submit', lambda route: route.fulfill(status=429, body='Too Many Requests'))
        self.page.goto('https://blog.csdn.net/author/article/details/1')
        self.task.bridge.stop = threading.Event()
        self.task.find_comment = MagicMock(return_value=None)
        with self.assertRaisesRegex(Uncertain, 'HTTP 429'):
            self.task.submit_comment(self.page, '1', 'comment')
        self.assertEqual(self.page.locator('#comment_content').input_value(), 'comment')
        self.task.bridge.wait_user.assert_not_called()

    def test_stale_zero_sidebar_count_does_not_authorize_comment(self):
        self.show_comments(self.comment('other', '1'), total=1)
        self.task.bridge.stop = threading.Event()
        self.page.locator('.comment-side-tit').evaluate("e => e.textContent = '评论'")
        self.page.locator('.comment-side-box-shadow').evaluate("e => e.insertAdjacentHTML('beforeend', '<a class=go-side-comment>0</a>')")
        self.task.pages = {'1': self.page}
        self.task.submit_comment = MagicMock()
        with patch.object(self.page, 'wait_for_timeout'):
            self.task.comments()
        self.assertEqual(self.task.unconfirmed_articles, {'1'})
        self.task.submit_comment.assert_not_called()

    def test_legacy_like_uses_visible_control_when_image_is_hidden(self):
        self.page.set_content('''<li id="is-like" class="is-like"><a class="tool-item-href">
          <img id="is-like-img" style="display:none"><img id="is-like-imgactive" style="display:none">
          <span>点赞</span></a></li>
          <script>document.querySelector('#is-like .tool-item-href').onclick = () => {
            document.querySelector('#is-like-imgactive').style.display = 'block';
          };</script>''')
        self.task.bridge.stop = MagicMock()
        self.task.bridge.stop.is_set.return_value = False
        self.task.bridge.stop.wait.return_value = False
        self.task.research_action = MagicMock()
        self.task.interact(self.page, '1', 'like')
        self.assertEqual(self.store.articles()[0]['liked'], 1)

    def test_incomplete_comment_list_defers_only_that_article(self):
        self.show_comments(self.comment('other', '1'), total=2)
        self.task.bridge.stop = threading.Event()
        self.task.pages = {'1': self.page, '2': MagicMock()}
        original = self.task.comment_article
        self.task.comment_article = MagicMock(side_effect=lambda article_id, page: original(article_id, page) if article_id == '1' else None)
        self.task.submit_comment = MagicMock()
        with patch.object(self.page, 'wait_for_timeout'):
            self.task.comments()
        self.assertEqual(self.task.unconfirmed_articles, {'1'})
        self.assertEqual(self.task.comment_article.call_count, 2)
        self.task.submit_comment.assert_not_called()
        self.assertFalse(self.page.is_closed())

    def test_comment_check_can_identify_a_specific_recipient(self):
        self.show_comments(self.comment('other', '1'), self.comment('recipient', '2'), total=2)
        self.assertEqual(self.task.find_comment(self.page, 'recipient')['id'], '2')
        self.assertIsNone(self.task.find_comment(self.page, 'someone_else'))

    def test_nested_folded_comments_are_not_double_counted_as_complete(self):
        self.show_comments(self.comment('other', '1'), self.comment('another', '2'), total=3, nested=True)
        with self.assertRaises(Uncertain):
            self.task.find_comment(self.page)

    def test_own_comment_without_identifier_does_not_count_as_confirmed(self):
        self.show_comments(self.comment('me', ''), total=1)
        with self.assertRaises(Uncertain):
            self.task.find_comment(self.page)

    def test_comment_without_identifiable_author_does_not_prove_absence(self):
        self.show_comments('<li class="comment-line-box" data-commentid="1">加载中</li>', total=1)
        with self.assertRaises(Uncertain):
            self.task.find_comment(self.page)

    def test_complete_other_authors_comments_do_not_block_new_comment(self):
        self.show_comments(self.comment('other', '1'), total=1)
        self.assertIsNone(self.task.find_comment(self.page))

    def test_zero_comments_can_be_confirmed_from_sidebar_count(self):
        self.show_comments('', total=0)
        self.page.locator('.comment-side-tit').evaluate("e => e.textContent = '评论'")
        self.page.locator('.comment-side-box-shadow').evaluate("e => e.insertAdjacentHTML('beforeend', '<button class=go-side-comment>0</button>')")
        self.assertIsNone(self.task.find_comment(self.page, 'recipient'))

    def test_header_without_number_uses_exact_toolbar_count(self):
        self.show_comments(self.comment('other', '1'), total=1)
        self.page.locator('.comment-side-tit').evaluate("e => e.textContent = '评论'")
        self.page.locator('.comment-side-box-shadow').evaluate("e => e.insertAdjacentHTML('beforeend', '<a class=go-side-comment><span class=count>1</span></a>')")
        self.assertIsNone(self.task.find_comment(self.page))

    def test_header_without_number_does_not_accept_incomplete_toolbar_count(self):
        self.show_comments(self.comment('other', '1'), total=2)
        self.page.locator('.comment-side-tit').evaluate("e => e.textContent = '评论'")
        self.page.locator('.comment-side-box-shadow').evaluate("e => e.insertAdjacentHTML('beforeend', '<a class=go-side-comment><span class=count>2</span></a>')")
        with patch.object(self.page, 'wait_for_timeout'):
            with self.assertRaises(Uncertain):
                self.task.find_comment(self.page)

    def test_own_profile_link_can_identify_comment_when_author_attribute_is_missing(self):
        node = self.comment('me', '1').replace(' data-replyname="me"', '')
        self.show_comments(node, total=1)
        self.assertEqual(self.task.find_comment(self.page)['id'], '1')

    def test_conflicting_author_identifiers_remain_uncertain(self):
        node = self.comment('other', '1').replace('blog.csdn.net/other', 'blog.csdn.net/me')
        self.show_comments(node, total=1)
        with self.assertRaises(Uncertain):
            self.task.find_comment(self.page)

    def test_duplicate_comment_id_with_conflicting_authors_is_uncertain(self):
        self.show_comments(self.comment('me', '1') + self.comment('other', '1'), total=1)
        with self.assertRaises(Uncertain):
            self.task.find_comment(self.page)

    def test_abbreviated_comment_count_does_not_prove_list_is_complete(self):
        self.show_comments(self.comment('other', '1'), total='1.2万')
        with self.assertRaises(Uncertain):
            self.task.find_comment(self.page)

    def test_normal_pagination_by_id_loads_own_comment(self):
        self.page.set_content(f"""
          <div class="comment-side-box-shadow"><div class="comment-side-tit">评论 2</div>
            <textarea id="comment_content"></textarea>
            <div id="lookGoodComment"><div class="comment-list-box"><ul id="normal">{self.comment('other', '1')}</ul></div>
              <button class="look-more-comment">更多</button></div>
            <button class="look-more-flodcomment" style="display:none">展开</button>
            <button id="lookUnFlodComment" style="display:none">返回</button>
          </div>
          <script>
            document.querySelector('#lookGoodComment .look-more-comment').onclick = e => {{
              document.querySelector('#normal').insertAdjacentHTML('beforeend', `{self.comment('me', '2')}`);
              e.target.style.display = 'none';
            }};
          </script>
        """)
        self.assertEqual(self.task.find_comment(self.page)['id'], '2')

    def test_folded_pagination_by_id_loads_own_comment(self):
        self.page.set_content(f"""
          <div class="comment-side-box-shadow"><div class="comment-side-tit">评论 3</div>
            <textarea id="comment_content"></textarea>
            <div class="comment-list-box"><ul>{self.comment('other', '1')}</ul></div>
            <button class="look-more-flodcomment">展开</button>
            <div id="lookBadComment" class="comment-fold-content" style="display:none">
              <ul id="folded">{self.comment('another', '2')}</ul><button class="look-more-comment">更多</button>
            </div><button id="lookUnFlodComment" style="display:none">返回</button>
          </div>
          <script>
            document.querySelector('.look-more-flodcomment').onclick = () => {{
              document.querySelector('#lookBadComment').style.display = 'block';
              document.querySelector('#lookUnFlodComment').style.display = 'inline';
            }};
            document.querySelector('#lookBadComment .look-more-comment').onclick = e => {{
              document.querySelector('#folded').insertAdjacentHTML('beforeend', `{self.comment('me', '3')}`);
              e.target.style.display = 'none';
            }};
          </script>
        """)
        self.assertEqual(self.task.find_comment(self.page)['id'], '3')

    def test_nonzero_original_count_can_have_no_visible_articles(self):
        task = DailyWorkflow(Path(self.temp.name), "edge", "model", 0, MagicMock())
        task.context, task.own = self.context, "me"
        task.bridge.stop = threading.Event()
        task.reload_checked = MagicMock(side_effect=AssertionError("已确认空列表不应刷新"))
        html = """<div class="user-profile-head-info-r-c"><a>
          <div class="user-profile-statistics-num">1</div><div>原创</div></a></div>
          <div id="navList-box"><li class="active">文章</li>
            <div class="no-data-writeguide-con"><div class="no-data">创作属于自己的第一篇文章</div></div>
          </div><script>
            setTimeout(() => fetch('/community/home-api/v1/get-business-list?page=1&businessType=blog&username=author'), 120);
          </script>"""
        self.context.route("https://blog.csdn.net/author?type=blog", lambda route: route.fulfill(
            content_type="text/html; charset=utf-8", body=html))
        self.context.route("**/community/home-api/v1/get-business-list?*", lambda route: route.fulfill(
            json={"code": 200, "data": {"list": [], "total": 0}}))
        with self.assertRaisesRegex(NoVisibleProfileArticles, "没有可见文章"):
            task.candidate_urls(set(), 1, account="author")
        task.reload_checked.assert_not_called()
        self.assertEqual(self.context.pages, [self.page])

    def test_other_profile_with_no_visible_articles_is_skipped_without_retry(self):
        task = ActivityWorkflow(Path(self.temp.name), "edge", "model", 0, MagicMock())
        task.context, task.store, task.own = self.context, self.store, "me"
        task.bridge.stop = threading.Event()
        task.chat_history = MagicMock(return_value=[])
        task.send_receipt = MagicMock()
        task.reload_checked = MagicMock(side_effect=AssertionError("空文章列表不应触发刷新"))
        profile_url = "https://blog.csdn.net/author?type=blog"
        html = """<div class="user-profile-head-info-r-c"><a>
          <div class="user-profile-statistics-num no-data">暂无</div>
          <div class="user-profile-statistics-name">原创</div></a></div>
          <div id="navList-box"><ul><li class="active">文章</li></ul>
            <div class="no-data-writeguide-con"><div class="no-data">
              <a>教你玩转CSDN博客<br>创作属于自己的第一篇文章</a>
            </div></div>
          </div>"""
        self.context.route(profile_url, lambda route: route.fulfill(
            content_type="text/html; charset=utf-8", body=html))
        event = {"session": "author", "contact": "作者", "date": "2026-11-25",
                 "source": "https://blog.csdn.net/me/article/details/10", "kinds": ["点赞"]}
        task.save_plan("empty", event, "queued")
        task.save_plan("next", dict(event, session="next", contact="下一位"), "queued")
        target = "https://blog.csdn.net/next/article/details/22"
        delayed = """<div class="user-profile-head-info-r-c"><a>
          <div class="user-profile-statistics-num no-data">暂无</div>
          <div class="user-profile-statistics-name">原创</div></a></div>
          <div id="navList-box"><ul><li class="active">文章</li></ul></div>
          <script>setTimeout(() => document.querySelector('#navList-box').insertAdjacentHTML(
            'beforeend', '<article class="blog-list-box"><a href="__TARGET__">文章</a></article>'
          ), 200)</script>""".replace("__TARGET__", target)
        self.context.route("https://blog.csdn.net/next?type=blog", lambda route: route.fulfill(
            content_type="text/html; charset=utf-8", body=delayed))
        task.checked_article = MagicMock(return_value=True)
        task.article_state = MagicMock(side_effect=[{"like": False}, {"like": True}])
        task.interact = MagicMock(side_effect=lambda _, article_id, *args, **kw: task.store.set_article(article_id, liked=1))
        task.managed_comment_rows = MagicMock(return_value=[])
        task.notification_rows = MagicMock(return_value=[])
        result = task.execute()
        self.assertIn("核验完成 1 位", result)
        self.assertIn("无可见文章跳过 1 位", result)
        self.assertIn("待核验 0 位", result)
        self.assertIn("无可见文章，已跳过", task.write_report().read_text(encoding="utf-8"))
        task.reload_checked.assert_not_called()
        task.send_receipt.assert_called_once()
        self.assertEqual(task.send_receipt.call_args.args[0], "next")
        self.assertEqual(task.send_receipt.call_args.args[1]["target"], target)
        self.assertEqual(self.context.pages, [self.page])

    def test_profile_load_more_waits_for_delayed_next_page(self):
        rows = ''.join(f'<article class="blog-list-box"><a href="https://blog.csdn.net/me/article/details/{i}">文章{i}</a></article>' for i in range(1, 5))
        self.page.set_content(f"""
          <div id="articles">{rows}</div>
          <div class="item-loading"><a href="https://blog.csdn.net/me/article/list/2">加载更多</a></div>
          <script>
            document.querySelector('.item-loading a').onclick = e => {{
              e.preventDefault(); e.target.style.display = 'none';
              setTimeout(() => {{
                for (let i=5; i<=6; i++) document.querySelector('#articles').insertAdjacentHTML('beforeend',
                  `<article class="blog-list-box"><a href="https://blog.csdn.net/me/article/details/${{i}}">文章${{i}}</a></article>`);
              }}, 3500);
            }};
          </script>
        """)
        task = DailyWorkflow(Path(self.temp.name), 'edge', 'model', 60, MagicMock())
        task.own, task.guard = 'me', MagicMock()
        task.context = MagicMock()
        task.context.new_page.return_value = self.page
        with patch.object(self.page, 'goto', return_value=MagicMock(status=200)), patch.object(self.page, 'close'):
            found, exhausted = task.candidate_urls(set(), 6)
        self.assertEqual(set(found), {'1', '2', '3', '4', '5', '6'})
        self.assertFalse(exhausted)

    def test_classic_profile_reads_own_articles_and_recognizes_pinned_rows(self):
        rows = ''.join(
            f'<div class="article-item-box" data-articleid="{i}">'
            f'{"<img class=\"settop\">" if i <= 2 else ""}'
            f'<h4><a href="https://blog.csdn.net/me/article/details/{i}">文章{i}</a></h4>'
            '<div class="opt-box"><button data-type="top">置顶</button></div></div>'
            for i in range(1, 9)
        )
        self.page.set_content(f'<a id="uid"><span username="me"></span></a>'
                              f'<div id="articleMeList-blog"><div class="article-list">{rows}</div></div>')
        task = DailyWorkflow(Path(self.temp.name), 'edge', 'model', 60, MagicMock())
        task.own, task.guard = 'me', MagicMock()
        task.context = MagicMock()
        task.context.new_page.return_value = self.page
        with patch.object(self.page, 'goto', return_value=MagicMock(status=200)), patch.object(self.page, 'close'):
            found, exhausted = task.candidate_urls(set(), 6)
        self.assertEqual(list(found), [str(i) for i in range(1, 9)])
        self.assertEqual([row['pinned'] for row in found.values()], [True, True] + [False] * 6)
        self.assertFalse(exhausted)

    def test_classic_profile_pagination_retains_previous_page(self):
        rows = ''.join(f'<div class="article-item-box"><h4><a href="https://blog.csdn.net/me/article/details/{i}">文章{i}</a></h4></div>' for i in range(1, 4))
        self.page.set_content(f'''
          <a id="uid"><span username="me"></span></a>
          <div id="articleMeList-blog"><div class="article-list">{rows}</div>
            <div class="pagination-box"><span class="focus" data-page="1">1</span>
              <button class="js-page-next">下一页</button></div></div>
          <script>
            document.querySelector('.js-page-next').onclick = () => {{
              document.querySelector('.focus').dataset.page = '2';
              document.querySelector('.article-list').innerHTML = '';
              for (let i=4; i<=6; i++) document.querySelector('.article-list').insertAdjacentHTML('beforeend',
                `<div class="article-item-box"><h4><a href="https://blog.csdn.net/me/article/details/${{i}}">文章${{i}}</a></h4></div>`);
            }};
          </script>
        ''')
        task = DailyWorkflow(Path(self.temp.name), 'edge', 'model', 60, MagicMock())
        task.own, task.guard = 'me', MagicMock()
        task.context = MagicMock()
        task.context.new_page.return_value = self.page
        with patch.object(self.page, 'goto', return_value=MagicMock(status=200)), patch.object(self.page, 'close'):
            found, exhausted = task.candidate_urls(set(), 6)
        self.assertEqual(set(found), {'1', '2', '3', '4', '5', '6'})
        self.assertFalse(exhausted)

    def test_classic_profile_rejects_changed_owner_after_pagination(self):
        self.page.set_content('''
          <a id="uid"><span username="me"></span></a>
          <div id="articleMeList-blog"><div class="article-list"><div class="article-item-box">
            <h4><a href="https://blog.csdn.net/me/article/details/1">文章1</a></h4></div></div>
            <div class="pagination-box"><span class="focus" data-page="1">1</span>
              <button class="js-page-next">下一页</button></div></div>
          <script>
            document.querySelector('.js-page-next').onclick = () => {
              document.querySelector('#uid span').setAttribute('username', 'other');
              document.querySelector('.focus').dataset.page = '2';
              document.querySelector('.article-list a').href = 'https://blog.csdn.net/other/article/details/2';
            };
          </script>
        ''')
        task = DailyWorkflow(Path(self.temp.name), 'edge', 'model', 60, MagicMock())
        task.own, task.guard = 'me', MagicMock()
        task.context = MagicMock()
        task.context.new_page.return_value = self.page
        with patch.object(self.page, 'goto', return_value=MagicMock(status=200)), patch.object(self.page, 'close') as close:
            with self.assertRaisesRegex(Uncertain, '账号无法确认'):
                task.candidate_urls(set(), 6)
        close.assert_not_called()

    def test_classic_profile_does_not_guess_that_a_missing_pager_is_exhausted(self):
        self.page.set_content('''<a id="uid"><span username="me"></span></a>
          <div id="articleMeList-blog"><div class="article-list"><div class="article-item-box">
            <h4><a href="https://blog.csdn.net/me/article/details/1">文章1</a></h4></div></div></div>''')
        task = DailyWorkflow(Path(self.temp.name), 'edge', 'model', 60, MagicMock())
        task.own, task.guard = 'me', MagicMock()
        task.context = MagicMock()
        task.context.new_page.return_value = self.page
        with patch.object(self.page, 'goto', return_value=MagicMock(status=200)), patch.object(self.page, 'close') as close:
            with self.assertRaisesRegex(Uncertain, '分页无法确认'):
                task.candidate_urls(set(), 6)
        close.assert_not_called()

    def test_profile_refuses_untrusted_pagination_link(self):
        self.page.set_content('''<article class="blog-list-box"><a href="https://blog.csdn.net/me/article/details/1">文章1</a></article>
          <div class="item-loading"><a href="https://example.invalid/other">加载更多</a></div>''')
        task = DailyWorkflow(Path(self.temp.name), 'edge', 'model', 60, MagicMock())
        task.own, task.guard = 'me', MagicMock()
        task.context = MagicMock()
        task.context.new_page.return_value = self.page
        with patch.object(self.page, 'goto', return_value=MagicMock(status=200)), patch.object(self.page, 'close'):
            with self.assertRaises(Uncertain):
                task.candidate_urls(set(), 6)

    def test_follower_return_candidates_use_published_visibility_filter(self):
        self.task.context = self.context
        self.task.bridge.stop = threading.Event()
        html = """<a class="hasAvatar" href="https://blog.csdn.net/me">我</a>
            <button role="tab" onclick="this.classList.add('active')">已发布(3)</button>
            <button id="scope" onclick="document.querySelector('[role=option]').hidden=false">可见范围：不限</button>
            <button role="option" hidden onclick="this.hidden=true;document.querySelector('#scope').textContent='可见范围: 粉丝可读'">粉丝可读</button>
            <div class="article-list-item-mp">
              <p>粉丝可见</p><p>2026-11-24 09:13:41</p>
              <div>66</div><div>0</div><div>0</div><div>1</div>
              <a href="https://blog.csdn.net/me/article/details/2">浏览</a>
            </div>
            <div class="article-list-item-mp">
              <p>公开</p><a href="https://blog.csdn.net/me/article/details/3">浏览</a>
            </div>
            <div class="article-list-item-mp">
              <p class="article-list-item-scheduledtime">预计于北京时间 2026-12-04 08:30 发布</p>
              <p>粉丝可见</p><p>2026-11-24 09:13:41</p>
              <div>0</div><div>0</div><div>0</div><div>0</div>
              <a href="https://blog.csdn.net/me/article/details/4">浏览</a>
            </div>"""
        requested = []

        def serve(route):
            requested.append(route.request.url)
            route.fulfill(content_type="text/html; charset=utf-8", body=html)

        self.context.route("https://mp.csdn.net/mp_blog/manage/article", serve)
        expected = {'2': {'href': 'https://blog.csdn.net/me/article/details/2', 'zeroComments': True}}
        self.assertEqual(self.task.follower_return_candidates(), expected)
        self.assertEqual(self.task.follower_return_candidates(), expected)
        self.assertEqual(self.task.confirmed_return_ids({'2', '4'}), {'2'})
        self.assertEqual(len(requested), 1)
        self.assertEqual(self.context.pages, [self.page])

    def test_return_articles_accept_zero_from_listing_and_empty_drawer_without_api(self):
        url = 'https://blog.csdn.net/me/article/details/42'
        html = """<span id="uid" username="me"></span><div class="article-info-box">粉丝可见</div>
          <meta property="article:published_time" content="2026-11-25T07:08:44+08:00">
          <h1 id="articleContentId">本人文章</h1>
          <a class="tool-item-href go-side-comment" onclick="document.querySelector('.comment-side-box-shadow').hidden=false">
            <span class="count">0</span>
          </a>
          <div class="comment-side-box-shadow" hidden>
            <div class="comment-side-tit">评论</div><textarea id="comment_content"></textarea>
            <div class="comment-list-box"></div>
          </div>"""
        visits = []

        def serve(route):
            visits.append(route.request.url)
            route.fulfill(content_type='text/html; charset=utf-8', body=html)

        self.context.route(url, serve)
        self.task.context = self.context
        self.task.bridge.stop = threading.Event()
        self.task.can_send_follower_articles = MagicMock(return_value=True)
        self.task.follower_return_candidates = MagicMock(return_value={'42': {'href': url, 'zeroComments': True}})
        self.task.return_publications.add('42')
        self.task.return_candidates_exhausted = True
        self.assertEqual(self.task.return_articles('recipient', 1, []), [url])
        self.assertEqual(self.store.return_article_checks('recipient')['42']['eligible'], 1)
        self.assertEqual(self.task.return_articles('other-recipient', 1, []), [url])
        self.task.verify_long_part_articles('another-recipient', url, [])
        with self.assertRaises(CandidateUnavailable):
            self.task.return_articles('recipient', 1, [{'own': True, 'text': url}])
        self.task.can_send_follower_articles.return_value = False
        with self.assertRaises(CandidateUnavailable):
            self.task.return_articles('stranger', 1, [])
        self.assertEqual(visits, [url])

        self.page.goto(url)
        with patch.object(self.page, 'wait_for_timeout'):
            with self.assertRaises(CommentListUnconfirmed):
                self.task.find_comment(self.page, 'recipient', verify_empty=True)
            self.page.locator('.comment-list-box').evaluate("box => box.textContent = '评论加载中'")
            with self.assertRaises(CommentListUnconfirmed):
                self.task.find_comment(self.page, 'recipient', verify_empty=True, listed_zero=True)

    def test_return_articles_reload_missing_profile_then_choose_unsent_uncommented_articles(self):
        cards = ''.join(f'<article class="blog-list-box"><a href="https://blog.csdn.net/me/article/details/{i}">文章{i}</a><div class="blog-list-footer-left"></div></article>' for i in range(1, 7))
        published_cards = ''.join(
            f'<div class="article-list-item-mp"><p>2026-11-09 10:00:00</p>'
            f'<a href="https://blog.csdn.net/me/article/details/{i}">浏览</a></div>'
            for i in (2, 3, 4))
        profile_requests = []

        def serve(route):
            url = route.request.url
            if url == 'https://blog.csdn.net/me?type=blog':
                profile_requests.append(route.request.url)
                body = ('<title>主页加载中</title>' if len(profile_requests) == 1 else
                        f'<title>主页</title>{cards}<div class="item-loading">没有更多</div>')
            elif url == 'https://mp.csdn.net/mp_blog/manage/article':
                body = ('<a class="hasAvatar" href="https://blog.csdn.net/me">我</a>'
                        '<button role="tab" class="active">已发布(3)</button>' + published_cards)
            elif url.startswith('https://blog.csdn.net/me/article/details/'):
                number = url.rsplit('/', 1)[-1]
                comment = self.comment('friend', 'c1') if number == '2' else ''
                total = '1' if comment else ('2' if number == '3' else '0')
                body = (f'<title>文章</title><span id="uid" username="me"></span>'
                        f'<div class="article-info-box">公开</div><meta property="article:published_time" content="2026-11-09T10:00:00+08:00">'
                        f'<h1 id="articleContentId">文章{number}</h1><div class="comment-side-box-shadow">'
                        f'<div class="comment-side-tit">评论 {total}</div><textarea id="comment_content"></textarea>'
                        f'<div class="comment-list-box"><ul>{comment}</ul>'
                        + ("暂无评论" if total == "0" else "") + "</div></div>")
            else:
                route.abort()
                return
            route.fulfill(status=200, content_type='text/html; charset=utf-8', body=body)
        self.context.route('**/*', serve)
        bridge = MagicMock()
        bridge.stop = threading.Event()
        task = Workflow(Path(self.temp.name), 'edge', 'model', 60, bridge)
        task.context, task.own, task.store = self.context, 'me', self.store
        messages = [{'own': True, 'text': 'https://blog.csdn.net/me/article/details/1', 'links': []}]
        self.assertEqual(task.return_articles('friend', 1, messages), ['https://blog.csdn.net/me/article/details/4'])

        self.assertEqual(len(profile_requests), 2)

    def test_reopens_inherited_panel_when_toolbar_zero_conflicts_with_loaded_comment(self):
        url = "https://blog.csdn.net/author/article/details/900001234"
        comment = self.comment("other", "90000001")
        html = f"""<a class="hasAvatar" href="https://blog.csdn.net/me">我</a>
            <button class="go-side-comment">0</button>
            <div class="comment-side-box-shadow">
              <div class="comment-side-tit">评论<button class="comment-side-tit-close"></button></div>
              <textarea id="comment_content"></textarea>
              <div class="comment-list-box"><ul>{comment}</ul></div>
            </div>
            <script>
            const drawer = document.querySelector('.comment-side-box-shadow');
            document.querySelector('.comment-side-tit-close').onclick = () => drawer.style.display = 'none';
            document.querySelector('.go-side-comment').onclick = () => {{
              drawer.style.display = 'block';
            }};
            if (drawer.style.display === 'none') {{
              fetch('/phoenix/web/v1/comment/list/900001234?page=1&fold=unfold&commentId=')
                  .then(() => document.documentElement.dataset.prefetched = 'yes');
            }}
            </script>"""
        row = {"info": {"articleId": 900001234, "commentId": 90000001, "userName": "other"}, "sub": []}
        calls, visits = [], []

        def serve(route):
            if route.request.url == url:
                visits.append(url)
                body = html if len(visits) == 1 else html.replace(
                    'class="comment-side-box-shadow"', 'class="comment-side-box-shadow" style="display:none"')
                route.fulfill(content_type="text/html; charset=utf-8", body=body)
            else:
                calls.append(route.request.url)
                route.fulfill(json={"code": 200, "data": {"list": [row], "pageCount": 1,
                                                         "count": 1, "floorCount": 1, "foldCount": 0}})

        self.context.route("https://blog.csdn.net/**", serve)
        self.task.bridge.stop = threading.Event()
        def reload_with_prefetch(page, label, **kwargs):
            response = Workflow.reload_checked(self.task, page, label, **kwargs)
            page.wait_for_function("document.documentElement.dataset.prefetched === 'yes'")
            return response

        self.task.reload_checked = reload_with_prefetch
        self.page.goto(url)
        self.assertIsNone(self.task.find_comment(self.page))
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(visits), 2)

    def test_return_scan_confirms_real_zero_then_shares_cache_across_workflows(self):
        profile = "https://blog.csdn.net/me?type=blog"
        first = "https://blog.csdn.net/me/article/details/90"
        zero = "https://blog.csdn.net/me/article/details/91"
        cards = (f'<article class="blog-list-box"><a href="{first}">文章</a><span class="comment-num">9 评论 ·</span></article>'
                 f'<article class="blog-list-box"><a href="{zero}">文章</a><span class="comment-num">0 评论 ·</span></article>'
                 '<div class="item-loading">没有更多</div>')
        panel = """<span id="uid" username="me"></span><div class="article-info-box">公开</div>
          <meta property="article:published_time" content="2026-11-09T10:00:00+08:00">
          <h1 id="articleContentId">文章</h1>
          <button class="go-side-comment">0</button>
          <div class="comment-side-box-shadow" style="display:none">
            <div class="comment-side-tit">评论</div>
            <textarea id="comment_content"></textarea><div class="comment-list-box"></div>
          </div>
          <script>
          document.querySelector('.go-side-comment').onclick = () => {
            document.querySelector('.comment-side-box-shadow').style.display = 'block';
            setTimeout(() => fetch('/phoenix/web/v1/comment/list/91?page=1&fold=unfold&commentId='), 2000);
          };
          </script>"""
        visits = []

        def serve(route):
            href = route.request.url
            if href == profile:
                visits.append(href)
                route.fulfill(content_type="text/html; charset=utf-8", body=cards)
            elif href == zero:
                visits.append(href)
                route.fulfill(content_type="text/html; charset=utf-8", body=panel)
            elif "/phoenix/web/v1/comment/list/91?" in href:
                route.fulfill(json={"code": 200, "data": {"pageCount": 0, "count": 0,
                                                         "foldCount": 0, "floorCount": 0, "list": []}})
            else:
                route.abort()

        self.context.route("**/*", serve)
        task = self.task
        task.context = self.context
        task.bridge.stop = threading.Event()
        task.return_publications.update(('90', '91'))
        self.assertEqual(task.return_articles("friend", 1, []), [zero])
        updated = Workflow(Path(self.temp.name), "edge", "model", 0, task.bridge)
        updated.store, updated.context, updated.own = Store(self.store.path), self.context, "me"
        updated.return_publications.add('91')
        self.assertEqual(updated.return_articles("another", 1, []), [zero])
        updated.verify_long_part_articles("another", zero, [])
        self.assertEqual(visits, [profile, zero])
        self.assertEqual(updated.store.return_article_checks("another", now=datetime.now().timestamp() + 3601), {})

    def test_profile_pagination_keeps_candidates_when_page_content_is_replaced(self):
        rows = ''.join(f'<article class="blog-list-box"><a href="https://blog.csdn.net/me/article/details/{i}">文章{i}</a></article>' for i in range(1, 4))
        self.page.set_content(f"""
          <div id="articles">{rows}</div>
          <div class="item-loading"><a href="https://blog.csdn.net/me/article/list/2">加载更多</a></div>
          <script>
            document.querySelector('.item-loading a').onclick = e => {{
              e.preventDefault(); document.querySelector('#articles').innerHTML = '';
              for (let i=4; i<=6; i++) document.querySelector('#articles').insertAdjacentHTML('beforeend',
                `<article class="blog-list-box"><a href="https://blog.csdn.net/me/article/details/${{i}}">文章${{i}}</a></article>`);
              e.target.remove();
            }};
          </script>
        """)
        task = DailyWorkflow(Path(self.temp.name), 'edge', 'model', 60, MagicMock())
        task.own, task.guard = 'me', MagicMock()
        task.context = MagicMock()
        task.context.new_page.return_value = self.page
        with patch.object(self.page, 'goto', return_value=MagicMock(status=200)), patch.object(self.page, 'close'):
            found, exhausted = task.candidate_urls(set(), 6)
        self.assertEqual(set(found), {'1', '2', '3', '4', '5', '6'})
        self.assertFalse(exhausted)

    def test_profile_scroll_waits_for_delayed_automatic_loading(self):
        rows = ''.join(f'<article class="blog-list-box"><a href="https://blog.csdn.net/me/article/details/{i}">文章{i}</a></article>' for i in range(1, 5))
        self.page.set_content(f"""
          <div id="articles">{rows}</div>
          <script>
            setTimeout(() => {{
              for (let i=5; i<=6; i++) document.querySelector('#articles').insertAdjacentHTML('beforeend',
                `<article class="blog-list-box"><a href="https://blog.csdn.net/me/article/details/${{i}}">文章${{i}}</a></article>`);
            }}, 3500);
          </script>
        """)
        task = DailyWorkflow(Path(self.temp.name), 'edge', 'model', 60, MagicMock())
        task.own, task.guard = 'me', MagicMock()
        task.context = MagicMock()
        task.context.new_page.return_value = self.page
        with patch.object(self.page, 'goto', return_value=MagicMock(status=200)), patch.object(self.page, 'close'):
            found, exhausted = task.candidate_urls(set(), 6)
        self.assertEqual(set(found), {'1', '2', '3', '4', '5', '6'})
        self.assertFalse(exhausted)

    def test_profile_scroll_loads_additional_articles(self):
        rows = ''.join(f'<article class="blog-list-box"><a href="https://blog.csdn.net/me/article/details/{i}">文章{i}</a></article>' for i in range(1, 4))
        self.page.set_content(f'''
          <style>article {{ min-height: 350px; }}</style><div id="articles">{rows}</div>
          <script>
            window.addEventListener('wheel', () => {{
              if (window.loaded || window.scrollY + window.innerHeight < document.documentElement.scrollHeight - 5) return;
              window.loaded = true;
              setTimeout(() => {{
                for (let i=4; i<=6; i++) document.querySelector('#articles').insertAdjacentHTML('beforeend',
                  `<article class="blog-list-box"><a href="https://blog.csdn.net/me/article/details/${{i}}">文章${{i}}</a></article>`);
              }}, 1200);
            }});
          </script>
        ''')
        task = DailyWorkflow(Path(self.temp.name), 'edge', 'model', 60, MagicMock())
        task.own, task.guard = 'me', MagicMock()
        task.context = MagicMock()
        task.context.new_page.return_value = self.page
        with patch.object(self.page, 'goto', return_value=MagicMock(status=200)), patch.object(self.page, 'close'):
            found, exhausted = task.candidate_urls(set(), 6)
        self.assertEqual(set(found), {'1', '2', '3', '4', '5', '6'})
        self.assertFalse(exhausted)

    def test_mutual_workflow_on_offline_chat_article_and_404(self):
        stamp = datetime.now().strftime('%Y-%m-%d %H:%M')
        chat = r"""<!doctype html><meta charset="utf-8"><title>模拟私信</title><style>.msg {white-space:pre-wrap}</style>
          <a class="hasAvatar" href="https://blog.csdn.net/me">me</a>
          <header><span class="user-name">作者</span></header>
          <div class="chatListMenu"><div class="__panel"><div class="msg-item_inner">
            <div class="headimg"></div><span class="who-msg">作者</span><span class="msg-relation">好友</span>
          </div></div></div>
          <div class="historyMenu"><div class="__panel"><div class="chatMsg">
            <div class="msg-item"><div class="system-prompt"><span class="pure-text">__STAMP__</span></div>
              <div class="text-box"><div class="msg"><a href="https://blog.csdn.net/author/article/details/101">https://blog.csdn.net/author/article/details/101</a></div></div></div>
            <div class="msg-item"><div class="text-box"><div class="msg">
              <a href="https://blog.csdn.net/author/article/details/404">https://blog.csdn.net/author/article/details/404</a>
            </div></div></div>
          </div></div></div><textarea id="messageText"></textarea>
          <script>
            document.querySelector('.who-msg').onclick = () => { document.querySelector('.unread-num')?.remove(); history.pushState({}, '', '/ichat/author'); };
            function appendReceipt(value) {
              const item = document.createElement('div'); item.className = 'msg-item msg-item-right';
              const box = document.createElement('div'); box.className = 'text-box';
              const msg = document.createElement('div'); msg.className = 'msg';
              for (const part of value.split(/(https:\/\/[^\s]+)/g)) {
                if (part.startsWith('https://')) { const a = document.createElement('a'); a.href = part; a.textContent = part; msg.append(a); }
                else msg.append(document.createTextNode(part));
              }
              box.append(msg); item.append(box); document.querySelector('.chatMsg').append(item);
            }
            if (localStorage.getItem('receipt')) appendReceipt(localStorage.getItem('receipt'));
            document.querySelector('#messageText').onkeydown = e => {
              if (e.key !== 'Enter') return;
              e.preventDefault();
              window.traceAction('receipt');
              localStorage.setItem('receipt', e.target.value); appendReceipt(e.target.value); e.target.value = '';
            };
          </script>""".replace('__STAMP__', stamp)
        article = """<!doctype html><meta charset="utf-8"><title>模拟文章</title>
          <a class="hasAvatar" href="https://blog.csdn.net/me">me</a><span id="uid" username="author"></span>
          <h1>模拟技术文章</h1><article>文章介绍了线程同步的实践、边界条件、资源保护和并发控制方案。
            示例展示了如何逐步定位数据竞争问题，并用清晰的日志记录和可复现的测试验证最终结果。</article>
          <button id="sidebar-like">点赞</button><button id="sidebar-collect">收藏</button>
          <div id="csdn-collection" style="display:none"><ul><li data-folder-id="1">默认收藏夹
            <button class="collect-btn">收藏</button></li></ul></div>
          <button class="go-side-comment">评论</button>
          <div class="comment-side-box-shadow"><div class="comment-side-tit">评论 0 <button class="comment-side-tit-close">关闭</button></div>
            <textarea id="comment_content"></textarea><button class="btn-comment-input">评论</button>
            <div class="comment-list-box"><ul id="comments"></ul></div>
            <button class="look-more-flodcomment" style="display:none">折叠</button>
            <button id="lookUnFlodComment" style="display:none">返回</button></div>
          <script>
            const like = document.querySelector('#sidebar-like'), collect = document.querySelector('#sidebar-collect');
            document.querySelector('.comment-side-tit-close').onclick = () => document.querySelector('.comment-side-box-shadow').style.display = 'none';
            document.querySelector('.go-side-comment').onclick = () => document.querySelector('.comment-side-box-shadow').style.display = 'block';
            like.classList.toggle('active', localStorage.getItem('liked') === 'yes');
            collect.classList.toggle('active', localStorage.getItem('collected') === 'yes');
            like.onclick = () => { window.traceAction('like'); localStorage.setItem('liked', 'yes'); like.classList.add('active'); };
            collect.onclick = () => {
              document.querySelector('#csdn-collection').style.display = 'block';
              document.querySelector('.collect-btn').textContent = localStorage.getItem('collected') === 'yes' ? '已收藏' : '收藏';
            };
            document.querySelector('.collect-btn').onclick = () => {
              window.traceAction('collect');
              localStorage.setItem('collected', 'yes'); collect.classList.add('active');
              document.querySelector('#csdn-collection').style.display = 'none';
            };
            const saved = localStorage.getItem('comment');
            if (saved) {
              const li = document.createElement('li'); li.className = 'comment-line-box';
              li.dataset.commentid = '10101'; li.dataset.replyname = 'me';
              const name = document.createElement('a'); name.className = 'name-href'; name.href = 'https://blog.csdn.net/me'; name.textContent = 'me';
              const body = document.createElement('div'); body.className = 'new-comment'; body.textContent = saved;
              li.append(name, body); document.querySelector('#comments').append(li);
              document.querySelector('.comment-side-tit').textContent = '评论 1';
            }
            document.querySelector('.btn-comment-input').onclick = () => {
              window.traceAction('comment');
              const input = document.querySelector('#comment_content');
              localStorage.setItem('comment', input.value); input.value = '';
            };
          </script>"""
        requests, events, article_loads = [], [], []
        self.context.expose_binding('traceAction', lambda source, action: events.append(action))
        cards = ''.join(f'<article class="blog-list-box"><a href="https://blog.csdn.net/me/article/details/{i}">文章{i}</a><div class="blog-list-footer-left"></div></article>' for i in range(99, 105))
        def serve(route):
            url = route.request.url
            requests.append(url)
            if url.startswith('https://im.csdn.net/ichat'):
                route.fulfill(status=200, content_type='text/html; charset=utf-8', body=chat)
            elif url == 'https://blog.csdn.net/author/article/details/101':
                article_loads.append(tuple(events))
                route.fulfill(status=200, content_type='text/html; charset=utf-8', body=article)
            elif url == 'https://blog.csdn.net/author/article/details/404':
                route.fulfill(status=404, content_type='text/html; charset=utf-8', body='<title>404</title>')
            elif url == 'https://blog.csdn.net/me?type=blog':
                route.fulfill(status=200, content_type='text/html; charset=utf-8', body=f'<title>本人主页</title>{cards}')
            elif url == 'https://mp.csdn.net/mp_blog/manage/article':
                body = ('<a class="hasAvatar" href="https://blog.csdn.net/me">me</a>'
                        '<button role="tab" class="active">已发布</button>'
                        '<div class="article-list-item-mp"><div>2026-11-09 10:00:00</div>'
                        '<a href="https://blog.csdn.net/me/article/details/99">浏览</a></div>')
                route.fulfill(status=200, content_type='text/html; charset=utf-8', body=body)
            elif url.startswith('https://blog.csdn.net/me/article/details/'):
                number = url.rsplit('/', 1)[-1]
                body = (f'<title>本人文章</title><span id="uid" username="me"></span><div class="article-info-box">公开</div>'
                        f'<meta property="article:published_time" content="2026-11-09T10:00:00+08:00"><h1 id="articleContentId">文章{number}</h1>'
                        '<div class="comment-side-box-shadow"><div class="comment-side-tit">评论 0</div>'
                        '<textarea id="comment_content"></textarea><div class="comment-list-box">暂无评论</div></div>')
                route.fulfill(status=200, content_type='text/html; charset=utf-8', body=body)
            else:
                route.abort()
        self.context.route('**/*', serve)
        self.page.goto('https://im.csdn.net/ichat?mode=frame')
        bridge = MagicMock()
        bridge.stop = threading.Event()
        task = Workflow(Path(self.temp.name), 'edge', 'gpt-6-luna', 60, bridge)
        task.context, task.page, task.own = self.context, self.page, 'me'
        task.store = Store(Path(self.temp.name) / 'e2e.sqlite3')
        link = 'https://blog.csdn.net/me/article/details/99'
        with patch.dict('os.environ', {'OPENAI_API_KEY': 'test-key'}), patch('workflow.OpenAI') as client:
            client.return_value.responses.create.return_value.output_text = '文章把线程同步和资源保护的实践步骤讲得很清楚，感谢分享。'
            task.execute()
            resumed = Workflow(Path(self.temp.name), 'edge', 'gpt-6-luna', 60, bridge)
            resumed.context, resumed.page, resumed.own, resumed.store = self.context, self.page, 'me', task.store
            resumed.execute()
            client.return_value.responses.create.assert_called_once()
        rows = {row['id']: row for row in task.store.articles()}
        self.assertEqual((rows['101']['liked'], rows['101']['collected'], rows['101']['comment_state'], rows['101']['comment_id']),
                         (1, 1, 'confirmed', '10101'))
        self.assertEqual(rows['404']['comment_state'], 'unavailable')
        self.assertEqual({row['receipt_state'] for row in task.store.batches()}, {'sent'})
        self.assertEqual(self.page.locator('.msg-item-right .msg').all_inner_texts(), [reciprocal_parts(1, [link], [('https://blog.csdn.net/author/article/details/101', stamp[:10])], 1)[0]])
        self.assertEqual(events, ['collect', 'like', 'comment', 'receipt'])
        self.assertEqual(article_loads, [(), ('collect', 'like', 'comment')])
        self.assertEqual(task.pages, {})
        self.assertEqual(resumed.pages, {})
        self.assertEqual(len(self.context.pages), 1)
        self.assertTrue(all(url.startswith(('https://im.csdn.net/ichat', 'https://blog.csdn.net/author/article/details/', 'https://blog.csdn.net/me', 'https://mp.csdn.net/mp_blog/manage/article')) for url in requests))

    def test_old_receipt_supplement_survives_reload_without_duplicate(self):
        stamp = datetime.now().strftime('%Y-%m-%d %H:%M')
        html = r"""<!doctype html><meta charset="utf-8"><style>.msg {white-space:pre-wrap}</style>
          <a class="hasAvatar" href="https://blog.csdn.net/me">me</a><header><span class="user-name">作者</span></header>
          <div class="historyMenu"><div class="__panel"><div class="chatMsg">
            <div class="msg-item"><div class="system-prompt"><span class="pure-text">__STAMP__</span></div>
              <div class="text-box"><div class="msg"><a href="https://blog.csdn.net/author/article/details/101">https://blog.csdn.net/author/article/details/101</a></div></div></div>
            <div class="msg-item msg-item-right"><div class="text-box"><div class="msg">13，期待您的回访！</div></div></div>
          </div></div></div><textarea id="messageText"></textarea>
          <script>
            function append(value) {
              const item = document.createElement('div'); item.className = 'msg-item msg-item-right';
              const box = document.createElement('div'); box.className = 'text-box';
              const msg = document.createElement('div'); msg.className = 'msg';
              for (const part of value.split(/(https:\/\/[^\s]+)/g)) {
                if (part.startsWith('https://')) { const a = document.createElement('a'); a.href = part; a.textContent = part; msg.append(a); }
                else msg.append(document.createTextNode(part));
              }
              box.append(msg); item.append(box); document.querySelector('.chatMsg').append(item);
            }
            if (localStorage.getItem('supplement')) append(localStorage.getItem('supplement'));
            document.querySelector('#messageText').onkeydown = e => {
              if (e.key !== 'Enter') return;
              e.preventDefault(); localStorage.setItem('supplement', e.target.value); append(e.target.value); e.target.value = '';
            };
          </script>""".replace('__STAMP__', stamp)
        self.context.route('**/*', lambda route: route.fulfill(status=200, content_type='text/html; charset=utf-8', body=html))
        self.page.goto('https://im.csdn.net/ichat/author')
        bridge = MagicMock()
        bridge.stop = threading.Event()
        task = Workflow(Path(self.temp.name), 'edge', 'model', 60, bridge)
        task.context, task.page, task.own, task.store = self.context, self.page, 'me', self.store
        task.open_chat = task.guard = MagicMock()
        messages = task.read_messages()
        batch = batches_from_messages('作者', 'author', messages, 'me', datetime.now())[0]
        self.store.save_batch(batch)
        self.store.set_source_ownership(batch.key, '101', 'own')
        self.store.set_article('101', liked=1, collected=1, comment_state='confirmed', comment_id='c101')
        task.batch_keys = [batch.key]
        link = 'https://blog.csdn.net/me/article/details/99'
        task.return_articles = MagicMock(return_value=[link])
        task.supplement_receipts()
        task.supplement_receipts()
        self.assertEqual(self.page.locator('.msg-item-right .msg').all_inner_texts(),
                         ['13，期待您的回访！', reciprocal_parts(1, [link], [('https://blog.csdn.net/author/article/details/101', stamp[:10])], supplement=True)[0]])
        self.assertEqual(self.store.supplements()[batch.key]['state'], 'sent')

    def test_long_receipt_is_split_and_survives_real_browser_reload(self):
        stamp = datetime.now().strftime('%Y-%m-%d %H:%M')
        incoming = [f'https://blog.csdn.net/author/article/details/{i}' for i in range(101, 111)]
        anchors = '\n'.join(f'<a href="{url}">{url}</a>' for url in incoming)
        html = r'''<!doctype html><meta charset="utf-8"><style>.msg {white-space:pre-wrap}</style>
          <a class="hasAvatar" href="https://blog.csdn.net/me">me</a><header><span class="user-name">作者</span></header>
          <div class="historyMenu"><div class="__panel"><div class="chatMsg">
            <div class="msg-item"><div class="system-prompt"><span class="pure-text">__STAMP__</span></div>
              <div class="text-box"><div class="msg">__ANCHORS__</div></div></div>
          </div></div></div><textarea id="messageText"></textarea>
          <script>
            function append(value) {
              const item = document.createElement('div'); item.className = 'msg-item msg-item-right';
              const box = document.createElement('div'); box.className = 'text-box';
              const msg = document.createElement('div'); msg.className = 'msg';
              for (const part of value.split(/(https:\/\/[^\s]+)/g)) {
                if (part.startsWith('https://')) { const a = document.createElement('a'); a.href = part; a.textContent = part; msg.append(a); }
                else msg.append(document.createTextNode(part));
              }
              box.append(msg); item.append(box); document.querySelector('.chatMsg').append(item);
            }
            for (const value of JSON.parse(localStorage.getItem('outgoing') || '[]')) append(value);
            document.querySelector('#messageText').onkeydown = e => {
              if (e.key !== 'Enter') return;
              e.preventDefault(); const saved = JSON.parse(localStorage.getItem('outgoing') || '[]');
              saved.push(e.target.value); localStorage.setItem('outgoing', JSON.stringify(saved));
              append(e.target.value); e.target.value = '';
            };
          </script>'''.replace('__STAMP__', stamp).replace('__ANCHORS__', anchors)
        self.context.route('**/*', lambda route: route.fulfill(status=200, content_type='text/html; charset=utf-8', body=html))
        self.page.goto('https://im.csdn.net/ichat/author')
        bridge = MagicMock()
        bridge.stop = threading.Event()
        task = Workflow(Path(self.temp.name), 'edge', 'model', 60, bridge)
        task.context, task.page, task.own, task.store = self.context, self.page, 'me', self.store
        task.open_chat = task.guard = MagicMock()
        messages = task.read_messages()
        batch = batches_from_messages('作者', 'author', messages, 'me', datetime.now())[0]
        self.store.save_batch(batch)
        for article_id, _ in batch.links:
            self.store.set_source_ownership(batch.key, article_id, 'own')
            self.store.set_article(article_id, liked=1, collected=1, comment_state='confirmed', comment_id='c' + article_id)
        task.batch_keys = [batch.key]
        links = [f'https://blog.csdn.net/demo_account_01/article/details/{170000000 + i}' for i in range(10)]
        task.return_articles = MagicMock(return_value=links)
        task.verify_long_part_articles = MagicMock()
        task.receipts()
        task.receipts()
        self.assertEqual(self.page.locator('.msg-item-right .msg').all_inner_texts(), reciprocal_parts(10, links, [(url, stamp[:10]) for url in incoming]))
        self.assertEqual(self.store.long_messages(), [])
        self.assertEqual(next(row for row in self.store.batches() if row['key'] == batch.key)['receipt_state'], 'sent')

    def test_daily_workflow_on_offline_profile_and_two_chats(self):
        now = datetime(2026, 11, 10, 12, tzinfo=SHANGHAI)
        chat = r"""<!doctype html><meta charset="utf-8"><title>模拟私信</title>
          <style>.msg { white-space: pre-wrap; }</style>
          <a class="hasAvatar" href="https://blog.csdn.net/me">me</a>
          <header><span class="user-name"></span></header>
          <div class="chatListMenu"><div class="__panel">
            <div class="msg-item_inner" data-session="a"><span class="who-msg">甲</span><span class="msg-relation">好友</span></div>
            <div class="msg-item_inner" data-session="b"><span class="who-msg">乙</span><span class="msg-relation">好友</span></div>
          </div></div>
          <div class="historyMenu"><div class="__panel"><div class="chatMsg"></div></div></div>
          <textarea id="messageText"></textarea>
          <script>
            const messages = JSON.parse(localStorage.getItem('messages') || '{"a":[],"b":[]}');
            let current = location.pathname.split('/').pop();
            function render() {
              const pane = document.querySelector('.chatMsg'); pane.replaceChildren();
              const incoming = document.createElement('div'); incoming.className = 'msg-item';
              incoming.innerHTML = '<div class="system-prompt"><span class="pure-text">2026-11-10 09:00</span></div><div class="text-box"><div class="msg">你好</div></div>';
              pane.append(incoming);
              for (const value of messages[current]) {
                const item = document.createElement('div'); item.className = 'msg-item msg-item-right';
                const box = document.createElement('div'); box.className = 'text-box';
                const msg = document.createElement('div'); msg.className = 'msg';
                for (const piece of value.split(/(https:\/\/[^\s]+)/g)) {
                  if (piece.startsWith('https://')) { const a = document.createElement('a'); a.href = piece; a.textContent = piece; msg.append(a); }
                  else msg.append(document.createTextNode(piece));
                }
                box.append(msg); item.append(box); pane.append(item);
              }
            }
            for (const row of document.querySelectorAll('.msg-item_inner')) row.onclick = () => {
              current = row.dataset.session; document.querySelector('header .user-name').textContent = row.querySelector('.who-msg').textContent;
              history.pushState({}, '', '/ichat/' + current); render();
            };
            if (current === 'a' || current === 'b') {
              document.querySelector('header .user-name').textContent = current === 'a' ? '甲' : '乙'; render();
            }
            document.querySelector('#messageText').onkeydown = e => {
              if (e.key !== 'Enter') return;
              e.preventDefault(); messages[current].push(e.target.value); localStorage.setItem('messages', JSON.stringify(messages));
              window.traceAction(current); e.target.value = ''; render();
            };
          </script>"""
        dates = {
            '1': '2026-11-10T11:00:00+08:00', '2': '2026-11-10T10:00:00+08:00',
            '3': '2026-11-09T11:00:00+08:00', '4': '2026-11-09T10:00:00+08:00',
            '5': '2026-11-09T09:00:00+08:00', '6': '2026-11-09T08:00:00+08:00',
            '7': '2026-11-10T11:30:00+08:00',
        }
        scheduled = '<p class="article-list-item-scheduledtime">预计于北京时间 2026-11-11 08:30 发布</p>'
        cards = ''.join(
            f'<section class="article-list-item-mp">{scheduled if i == "7" else ""}'
            f'<p>粉丝可见</p><p>{stamp[:19].replace("T", " ")}</p>'
            f'<a href="https://blog.csdn.net/me/article/details/{i}">浏览</a></section>'
            for i, stamp in dates.items()
        )
        manage = """<a class="hasAvatar" href="https://blog.csdn.net/me">我</a>
            <button role="tab" onclick="this.classList.add('active')">已发布(7)</button>
            <button id="scope" onclick="document.querySelector('[role=option]').hidden=false">可见范围：不限</button>
            <button role="option" hidden onclick="this.hidden=true;document.querySelector('#scope').textContent='可见范围: 粉丝可读'">粉丝可读</button>""" + cards
        manage_url = 'https://mp.csdn.net/mp_blog/manage/article'
        events, requests = [], []
        self.context.expose_binding('traceAction', lambda source, action: events.append(action))
        def serve(route):
            url = route.request.url
            requests.append(url)
            if url.startswith('https://im.csdn.net/ichat'):
                route.fulfill(status=200, content_type='text/html; charset=utf-8', body=chat)
            elif url == manage_url:
                route.fulfill(status=200, content_type='text/html; charset=utf-8', body=manage)
            elif url.startswith('https://blog.csdn.net/me/article/details/') and url.rsplit('/', 1)[-1] in dates:
                number = url.rsplit('/', 1)[-1]
                body = (f'<meta property="article:published_time" content="{dates[number]}">'
                        f'<span id="uid" username="me"></span><div class="article-info-box">粉丝可见</div>'
                        f'<h1 id="articleContentId">文章{number}</h1><a class="simple-author-profile" href="https://blog.csdn.net/me">me</a>')
                route.fulfill(status=200, content_type='text/html; charset=utf-8', body=body)
            else:
                route.abort()
        self.context.route('**/*', serve)
        self.page.goto('https://im.csdn.net/ichat?mode=frame')
        bridge = MagicMock()
        bridge.stop.is_set.return_value = False
        store = Store(Path(self.temp.name) / 'daily-e2e.sqlite3')
        task = DailyWorkflow(Path(self.temp.name), 'edge', 'gpt-6-luna', 60, bridge)
        task.context, task.page, task.own, task.store = self.context, self.page, 'me', store
        with patch('daily_workflow.now_shanghai', return_value=now):
            task.run_batch()
            resumed = DailyWorkflow(Path(self.temp.name), 'edge', 'gpt-6-luna', 60, bridge)
            resumed.context, resumed.page, resumed.own, resumed.store = self.context, self.page, 'me', store
            resumed.run_batch()
        batch = store.daily_batch('2026-11-10')
        self.assertEqual([row['id'] for row in batch['articles']], ['1', '2', '3', '4', '5', '6'])
        self.assertEqual({row['session'] for row in batch['recipients']}, {'a', 'b'})
        self.assertEqual([store.daily_send('2026-11-10', session)['state'] for session in ('a', 'b')], ['sent', 'sent'])
        self.assertEqual(events, ['a', 'b'])
        for session in ('a', 'b'):
            sent = store.daily_send('2026-11-10', session)['text']
            self.assertTrue(sent.startswith('11月10日文章6篇'))
            self.assertEqual(sent.count('https://'), 6)
        self.assertEqual(requests.count(manage_url), 2)
        self.assertNotIn('https://blog.csdn.net/me/article/details/7', requests)


if __name__ == '__main__':
    unittest.main()
