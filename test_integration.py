"""Offline workflow checks with a simulated chat and a real SQLite checkpoint."""

import json
import re
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

from core import Batch, Store, batches_from_messages, receipt_parts, supplement_parts
from daily import SHANGHAI, daily_text
from daily_workflow import DailyWorkflow
from workflow import BrowserError, BrowserTimeout, CollectionFolderUnavailable, CommentListUnconfirmed, DeliveryUnconfirmed, HistoryUnavailable, ReturnArticleShortage, Stopped, Uncertain, Workflow


class FakeEditor:
    def __init__(self, page):
        self.page = page
        self.value = ''

    def is_enabled(self):
        return True

    def input_value(self):
        return self.value

    def fill(self, value):
        self.value = value

    def press(self, key):
        if key != 'Enter':
            raise AssertionError('unexpected key')
        self.page.send_count += 1
        self.page.bubbles.append({
            'text': self.value,
            'links': re.findall(r'https://[^\s]+', self.value),
            'failed': self.page.fail_send,
            'pending': False,
        })
        self.value = ''


class FakeMatches:
    def __init__(self, page, text):
        self.page, self.text = page, text

    def count(self):
        return sum(bubble['text'] == self.text for bubble in self.page.bubbles)

    @property
    def last(self):
        return self

    def evaluate(self, script, *, timeout=None):
        return next(bubble.copy() for bubble in reversed(self.page.bubbles) if bubble['text'] == self.text)


class FakeMessages:
    def __init__(self, page):
        self.page = page

    def get_by_text(self, text, exact=False):
        if not exact:
            raise AssertionError('message matching must be exact')
        return FakeMatches(self.page, text)


class FakeChatPage:
    def __init__(self, session='author', fail_send=False):
        self.url = f'https://im.csdn.net/ichat/{session}'
        self.fail_send = fail_send
        self.send_count = 0
        self.bubbles = []
        self.editor = FakeEditor(self)
        self.contact = '作者'

    def locator(self, selector):
        if selector == '#messageText':
            return self.editor
        if selector == '.chatMsg .msg-item-right .text-box .msg':
            return FakeMessages(self)
        if selector == 'header .user-name':
            return MagicMock(inner_text=lambda **kwargs: self.contact)
        raise AssertionError(f'unexpected selector {selector}')

    def wait_for_function(self, script, *, arg, timeout):
        text, before = arg
        if FakeMatches(self, text).count() <= before:
            raise BrowserTimeout('no new message')

    def wait_for_timeout(self, timeout):
        pass


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'state.sqlite3'
        self.store = Store(self.path)
        self.bridge = MagicMock()
        self.bridge.stop.is_set.return_value = False
        self.messages = []
        self.keys = []
        stamp = datetime.now().strftime('%Y-%m-%d %H:%M')
        for number in (1, 2):
            url = f'https://blog.csdn.net/author/article/details/{number}'
            self.messages.append({'own': False, 'time': stamp, 'text': url, 'links': [url]})
        for batch in batches_from_messages('作者', 'author', self.messages, 'me', datetime.now()):
            self.store.save_batch(batch)
            self.keys.append(batch.key)
            for article_id, _ in batch.links:
                self.store.set_source_ownership(batch.key, article_id, 'own')
                self.store.set_article(article_id, liked=1, collected=1, comment_state='confirmed', comment_id='c' + article_id)

    def article_task(self, state):
        task = Workflow(Path(self.temp.name), 'edge', 'model', 60, self.bridge)
        task.store, task.own = self.store, 'me'
        task.current_batches = MagicMock(return_value=[{
            'key': self.keys[0], 'contact': '作者', 'session': 'author',
            'urls': '[["1", "https://blog.csdn.net/author/article/details/1"]]',
        }])
        task.context = MagicMock()
        page = task.context.new_page.return_value
        page.goto.return_value.status = 200
        page.title.return_value = '文章'
        author = page.locator.return_value
        author.count.return_value = 1
        author.first.get_attribute.return_value = 'author'
        profile = MagicMock()
        profile.count.return_value = 0
        page.locator.side_effect = lambda selector: profile if selector == '.toolbox-left .profile-box a.profile-href:visible' else author
        task.guard = MagicMock()
        task.current_user = MagicMock(return_value='me')
        task.article_state = MagicMock(return_value=state)
        return task

    def test_interrupted_recheck_replaces_stale_interaction_evidence(self):
        self.store.set_article('1', liked=0, comment_id='old-id')
        task = self.article_task({'side': True, 'like': False, 'collect': True})
        task.open_articles()
        row = next(row for row in Store(self.path).articles() if row['id'] == '1')
        self.assertEqual((row['liked'], row['collected'], row['comment_state'], row['comment_id']),
                         (0, 1, 'unknown', 'old-id'))

    def test_failed_final_review_is_not_cached_as_success_after_restart(self):
        task = self.article_task({'side': False, 'like': True, 'collect': True})
        page = MagicMock()
        page.is_closed.return_value = False
        page.locator.return_value.count.return_value = 1
        page.locator.return_value.input_value.return_value = '仍有草稿'
        task.pages = {'1': page}
        task.check_review_page = MagicMock()
        task.reconcile_unconfirmed_comments(whole_batch=True)
        self.assertIn('1', task.unconfirmed_articles)
        resumed = self.article_task({'side': False, 'like': True, 'collect': True})
        resumed.store = Store(self.path)
        resumed.prepare_articles()
        self.assertEqual([item[0] for item in resumed.article_queue], ['1'])
        row = next(row for row in resumed.store.articles() if row['id'] == '1')
        self.assertEqual(row['comment_id'], 'c1')
        self.assertFalse(resumed.comment_verified(row))

    def test_gray_legacy_collection_is_recorded_without_opening_folder(self):
        self.store.set_article('1', liked=0)
        task = self.article_task({'side': False, 'like': True, 'collect': False})
        task.collection_folder = MagicMock(side_effect=AssertionError('不应打开收藏夹检查灰色状态'))
        task.open_articles()
        row = next(row for row in Store(self.path).articles() if row['id'] == '1')
        self.assertEqual((row['liked'], row['collected']), (1, 0))
        task.collection_folder.assert_not_called()
        self.assertIn('1', task.pages)

    def test_gray_after_comment_is_not_cached_as_completed(self):
        task = self.article_task({'side': False, 'like': True, 'collect': False})
        task.pages = {'1': MagicMock()}
        task.find_comment = MagicMock(return_value={'id': 'c1', 'text': '评论'})
        task.collection_folder = MagicMock()
        task.comments()
        self.assertEqual(task.unconfirmed_articles, {'1'})
        row = next(row for row in Store(self.path).articles() if row['id'] == '1')
        self.assertEqual((row['collected'], row['comment_state']), (0, 'confirmed'))
        task.collection_folder.assert_not_called()
        resumed = self.article_task({'side': False, 'like': True, 'collect': False})
        resumed.open_articles()
        resumed.context.new_page.assert_called_once()

    def test_chat_session_and_article_author_can_differ_only_in_case(self):
        task = self.article_task({'side': True, 'like': False, 'collect': True})
        task.current_batches.return_value[0]['session'] = 'sample'
        task.article_author = MagicMock(return_value='SAMPLE')
        task.open_articles()
        self.assertEqual(self.store.source_ownership()[(self.keys[0], '1')], 'own')

    def test_delayed_security_verification_is_handled_before_article_status(self):
        self.store.set_article('1', liked=0)
        task = self.article_task({'side': True, 'like': False, 'collect': True})
        page = task.context.new_page.return_value
        page.goto.return_value.status = 403
        task.guard.side_effect = [False, True]
        task.verification_visible = MagicMock(return_value=True)
        task.reload_checked = MagicMock(return_value=MagicMock(status=200))
        task.open_articles()
        task.reload_checked.assert_called_once()
        self.assertEqual(self.store.source_ownership()[(self.keys[0], '1')], 'own')

    def test_transient_article_response_retries_same_page_then_continues(self):
        self.store.set_article('1', liked=0)
        task = self.article_task({'side': True, 'like': False, 'collect': False})
        task.goto_checked = MagicMock(side_effect=[MagicMock(status=503), MagicMock(status=200)])
        task.context.new_page.return_value.locator.side_effect = None
        task.context.new_page.return_value.locator.return_value.count.return_value = 0
        task.article_author = MagicMock(return_value='author')
        task.open_articles()
        self.assertEqual(task.goto_checked.call_count, 2)
        task.context.new_page.assert_called_once()
        self.assertIn('1', task.pages)

    def test_521_retries_and_recovers_the_article(self):
        self.store.set_article('1', liked=0)
        task = self.article_task({'side': True, 'like': False, 'collect': False})
        task.goto_checked = MagicMock(side_effect=[MagicMock(status=521), MagicMock(status=200)])
        task.context.new_page.return_value.locator('#comment_content').count.return_value = 0
        task.article_author = MagicMock(return_value='author')

        task.open_articles()

        self.assertEqual(task.goto_checked.call_count, 2)
        self.assertIn('1', task.observed_articles)
        self.assertFalse(task.unconfirmed_articles)

    def test_persistent_521_defers_only_affected_article_and_receipt(self):
        self.store.set_article('1', liked=0, comment_state='pending', comment_id=None)
        self.store.set_article('2', liked=0)
        with self.store.connect() as db:
            db.execute('DELETE FROM source_article WHERE article_id=?', ('1',))
        task = self.article_task({'side': True, 'like': False, 'collect': False})
        task.current_batches = MagicMock(return_value=self.store.batches())
        first, second = MagicMock(), MagicMock()
        first.locator.return_value.count.return_value = 0
        first.is_closed.return_value = False
        task.context.new_page.side_effect = [first, second]
        task.goto_checked = MagicMock(side_effect=[MagicMock(status=521)] * 3 + [MagicMock(status=200)])
        task.article_author = MagicMock(return_value='author')
        task.find_comment = MagicMock()

        task.open_articles()
        task.reconcile_unconfirmed_comments()

        self.assertEqual(task.goto_checked.call_count, 4)
        self.assertIn('2', task.observed_articles)
        self.assertEqual(task.unconfirmed_articles, {'1'})
        self.assertEqual(self.store.articles()[0]['comment_state'], 'pending')
        first.close.assert_not_called()
        task.find_comment.assert_not_called()

        self.store.set_article('2', liked=1, collected=1, comment_state='confirmed', comment_id='c2')
        task.open_chat_or_skip = MagicMock(return_value=False)
        task.receipts()
        task.open_chat_or_skip.assert_called_once_with('作者', 'author')

    def test_reused_521_tab_rechecks_navigation_before_interacting(self):
        self.store.set_article('1', liked=0)
        task = self.article_task({'side': True, 'like': False, 'collect': False})
        page = task.context.new_page.return_value
        page.url = 'https://blog.csdn.net/author/article/details/1'
        page.is_closed.return_value = False
        page.evaluate.return_value = 521
        page.locator('#comment_content').count.return_value = 0
        task.attached_to_browser = True
        task.context.pages = [page]
        task.article_author = MagicMock(return_value='author')
        task.goto_checked = MagicMock(return_value=MagicMock(status=200))

        task.open_articles()

        task.goto_checked.assert_called_once_with(page, page.url, '文章 1')
        task.context.new_page.assert_not_called()

    def test_three_transient_article_failures_pause_with_status(self):
        self.store.set_article('1', liked=0)
        task = self.article_task({'side': True, 'like': False, 'collect': False})
        task.goto_checked = MagicMock(return_value=MagicMock(status=503))
        task.context.new_page.return_value.locator.side_effect = None
        task.context.new_page.return_value.locator.return_value.count.return_value = 0
        with self.assertRaisesRegex(Uncertain, '503'):
            task.open_articles()
        self.assertEqual(task.goto_checked.call_count, 3)
        task.bridge.wait_user.assert_not_called()

    def test_article_access_restrictions_are_not_automatically_retried(self):
        for status in (403, 429):
            with self.subTest(status=status):
                self.store.set_article('1', liked=0)
                task = self.article_task({'side': True, 'like': False, 'collect': False})
                task.goto_checked = MagicMock(return_value=MagicMock(status=status))
                with self.assertRaisesRegex(Uncertain, str(status)):
                    task.open_articles()
                task.goto_checked.assert_called_once()

    def test_article_navigation_timeout_is_retried_without_new_tab(self):
        self.store.set_article('1', liked=0)
        task = self.article_task({'side': True, 'like': False, 'collect': False})
        task.goto_checked = MagicMock(side_effect=[BrowserTimeout('timeout'), MagicMock(status=200)])
        task.context.new_page.return_value.locator.side_effect = None
        task.context.new_page.return_value.locator.return_value.count.return_value = 0
        task.article_author = MagicMock(return_value='author')
        task.open_articles()
        self.assertEqual(task.goto_checked.call_count, 2)
        task.bridge.stop.wait.assert_called_once_with(15)
        task.context.new_page.assert_called_once()

    def test_alternate_article_url_waits_after_404(self):
        task = self.article_task({'side': False, 'like': False, 'collect': False})
        urls = ['https://blog.csdn.net/author/article/details/1', 'https://author.blog.csdn.net/article/details/1']
        task.article_queue = [('1', {'urls': urls, 'seen_urls': set(), 'sources': [(self.keys[0], 'author', '作者')]})]
        events = []
        task.bridge.stop.wait.side_effect = lambda delay: events.append(delay)
        def navigate(_, url, detail):
            events.append(url)
            return MagicMock(status=404 if url == urls[0] else 200)
        task.goto_checked = navigate
        task.open_articles()
        self.assertEqual(events, [urls[0], 15, urls[1]])

    def review_task(self):
        task = self.article_task({'side': False, 'like': True, 'collect': True})
        task.current_batches.return_value = self.store.batches()[:1]
        task.page = MagicMock()
        task.page.is_closed.return_value = False
        task.context.browser.is_connected.return_value = True
        for aid in ('1', '2'):
            page = MagicMock()
            page.is_closed.return_value = False
            page.url = f'https://blog.csdn.net/author/article/details/{aid}'
            page.locator.return_value.count.return_value = 1
            page.locator.return_value.input_value.return_value = ''
            task.pages[aid] = page
        return task

    def pending_scan(self):
        task = self.review_task()
        task.pages.pop('2')
        page = task.pages['1']
        page.locator.return_value.is_visible.return_value = False
        self.store.set_article('1', comment_state='unknown', comment_id=None)
        task.comment_check_pending.add('1')
        task.generate_comment = MagicMock(return_value='离线测试')
        task.submit_comment = MagicMock(return_value={'id': 'read-back', 'text': '离线测试'})
        task.reload_checked = MagicMock(side_effect=AssertionError('不应刷新页面'))
        return task, page

    def test_unsubmitted_comment_recovers_when_scan_becomes_complete(self):
        task, page = self.pending_scan()
        task.find_comment = MagicMock(return_value=None)
        task.process_open_articles()
        task.submit_comment.assert_called_once_with(page, '1', '离线测试', retry_of=None)
        self.assertEqual(self.store.articles()[0]['comment_id'], 'read-back')
        self.assertFalse(task.unconfirmed_articles)
        page.close.assert_called_once()

    def test_still_incomplete_is_deferred_once_without_a_receipt(self):
        task, page = self.pending_scan()
        task.find_comment = MagicMock(side_effect=CommentListUnconfirmed('评论列表不完整'))
        task.process_open_articles()
        self.assertFalse(task.pages)
        self.assertIn('1', task.unconfirmed_articles)
        task.find_comment.assert_called_once()
        task.submit_comment.assert_not_called()
        task.open_chat_or_skip = MagicMock()
        task.receipts()
        task.open_chat_or_skip.assert_not_called()
        page.close.assert_not_called()

    def test_precheck_never_resends_uncertain_attempt_or_overwrites_draft(self):
        for mode in ('draft', 'pending', 'comment_id', 'attempt'):
            with self.subTest(mode=mode):
                task, page = self.pending_scan()
                if mode == 'draft':
                    page.locator.return_value.input_value.return_value = '本人的草稿'
                if mode == 'pending':
                    self.store.set_article('1', comment_state='pending')
                if mode == 'comment_id':
                    self.store.set_article('1', comment_id='old')
                if mode == 'attempt':
                    self.store.record_attempt('1')
                    self.store.set_article('1', comment_state='unknown')
                task.find_comment = MagicMock(return_value=None)
                task.process_open_articles()
                task.submit_comment.assert_not_called()
                self.assertIn('1', task.unconfirmed_articles)
                page.locator.return_value.fill.assert_not_called()
                page.close.assert_not_called()

    def test_recovered_scan_reuses_visible_comment_without_posting(self):
        task, page = self.pending_scan()
        task.find_comment = MagicMock(return_value={'id': 'old', 'text': '已存在'})
        task.process_open_articles()
        task.submit_comment.assert_not_called()
        self.assertEqual(self.store.articles()[0]['comment_id'], 'old')
        page.close.assert_called_once()

    def test_full_tabs_reclaim_only_our_deferred_page_without_draft(self):
        task = self.review_task()
        draft, free = task.pages.values()
        draft.locator.return_value.input_value.return_value = '需要保留的草稿'
        other = [MagicMock(url=f'https://blog.csdn.net/other/article/details/{n}') for n in range(50,58)]
        for tab in other:
            tab.is_closed.return_value = False
        task.context.pages = [draft, free, *other]
        free.close.side_effect = lambda: task.context.pages.remove(free)
        task.created_article_pages = {'1': draft, '2': free}
        for aid in ('1','2'):
            task.defer_article_review(aid, '复核待查')
        task.article_queue = [('3', {'urls':['https://blog.csdn.net/author/article/details/3'], 'seen_urls': set(),
                                     'sources':[(self.keys[0], 'author', '作者')]})]
        task.article_state.return_value = {'side': False, 'like': False, 'collect': False}
        task.open_articles()
        self.assertEqual(list(task.pages), ['3'])
        free.close.assert_called_once()
        draft.close.assert_not_called()
        for tab in other:
            tab.close.assert_not_called()
        self.assertEqual(task.unconfirmed_articles, {'1','2'})

    def test_capacity_prompt_keeps_queue_and_resumes_without_restart(self):
        task = self.review_task()
        task.pages.clear()
        task.context.pages = [MagicMock(url=f'https://blog.csdn.net/other/article/details/{n}') for n in range(50,60)]
        for tab in task.context.pages:
            tab.is_closed.return_value = False
        task.article_queue = [('1', {'urls':['https://blog.csdn.net/author/article/details/1'], 'seen_urls': set(),
                                     'sources':[(self.keys[0], 'author', '作者')]})]
        task.article_state.return_value = {'side': False, 'like': False, 'collect': False}
        def release(kind, detail):
            self.assertEqual(kind, 'tab_capacity')
            self.assertEqual(task.article_queue[0][0], '1')
            task.context.pages.pop()
        task.bridge.wait_user.side_effect = release
        task.process_open_articles = MagicMock()
        task.receipts = task.supplement_receipts = MagicMock()
        task.process_batches()
        task.bridge.wait_user.assert_called_once()
        task.context.new_page.assert_called_once()
        self.assertEqual(task.article_queue, [])

    def test_tab_closed_during_guard_does_not_abort_other_reviews_or_send_receipt(self):
        task = self.review_task()
        first, second = task.pages.values()
        def check(page):
            if page is first:
                first.is_closed.return_value = True
                raise BrowserError('Target page, context or browser has been closed')
        task.guard.side_effect = check
        task.reconcile_unconfirmed_comments(whole_batch=True)
        self.assertEqual(task.unconfirmed_articles, {'1'})
        self.assertFalse(task.pages)
        second.close.assert_called_once()
        task.open_chat_or_skip = MagicMock(return_value=False)
        task.receipts()
        task.open_chat_or_skip.assert_not_called()
        self.assertEqual(self.store.articles()[0]['comment_id'], 'c1')

    def test_closed_before_recheck_preserves_draft_and_lets_next_group_run(self):
        task = self.review_task()
        task.pages.pop('2')
        first = task.pages['1']
        first.locator.return_value.input_value.return_value = '我的草稿'
        task.article_queue = ['2']
        task.open_articles = MagicMock(side_effect=lambda: task.article_queue.clear() if not task.pages else None)
        task.comments = MagicMock()
        task.receipts = task.supplement_receipts = MagicMock()
        def close_and_resume(*args):
            self.assertEqual(task.bridge.wait_user.call_count, 1)
            first.is_closed.return_value = True
        task.bridge.wait_user.side_effect = close_and_resume
        task.process_batches()
        self.assertEqual(task.open_articles.call_count, 2)
        self.assertEqual(task.unconfirmed_articles, {'1'})
        self.assertFalse(task.pages)
        first.close.assert_not_called()

    def test_review_skip_keeps_draft_and_does_not_repeat_prompt(self):
        task = self.review_task()
        task.pages.pop('2')
        page = task.pages['1']
        page.locator.return_value.input_value.return_value = '我的草稿'
        task.article_queue = ['2']
        task.open_articles = MagicMock(side_effect=lambda: task.article_queue.clear() if not task.pages else None)
        task.comments = MagicMock()
        task.receipts = task.supplement_receipts = MagicMock()
        task.bridge.wait_user.side_effect = ['skip', AssertionError('跳过后又弹窗')]
        task.process_batches()
        self.assertEqual(task.unconfirmed_articles, {'1'})
        self.assertFalse(task.pages)
        self.assertEqual(task.open_articles.call_count, 2)
        page.close.assert_not_called()
        page.locator.return_value.fill.assert_not_called()

    def test_lost_browser_or_chat_is_not_treated_as_one_closed_article(self):
        for mode in ('browser', 'chat', 'account'):
            with self.subTest(mode=mode):
                task = self.review_task()
                task.pages['1'].is_closed.return_value = True
                task.context.browser.is_connected.return_value = mode != 'browser'
                task.page.is_closed.return_value = mode == 'chat'
                task.current_user.return_value = 'other' if mode == 'account' else 'me'
                with self.assertRaises(Uncertain):
                    task.reconcile_unconfirmed_comments(whole_batch=True)
                task.pages['2'].close.assert_not_called()

    def test_two_missing_folders_allow_the_next_51_articles_within_tab_cap(self):
        links = [(str(n), f'https://blog.csdn.net/author/article/details/{n}') for n in range(101, 161)]
        self.store.save_batch(Batch('group', '作者', 'author', '2026-12-06T18:52', links))
        task = self.article_task({'side': True, 'like': True, 'collect': False})
        task.current_batches.return_value = [row for row in self.store.batches() if row['key'] == 'group']
        task.context.pages = []
        opened, groups = [], []
        def new_tab():
            tab = MagicMock()
            tab.is_closed.return_value = False
            tab.locator.return_value.count.return_value = 1
            tab.locator.return_value.input_value.return_value = ''
            tab.close.side_effect = lambda: task.context.pages.remove(tab)
            task.context.pages.append(tab)
            self.assertLessEqual(len(task.context.pages), 10)
            return tab
        new_tab().url = 'https://blog.csdn.net/other/article/details/999'
        task.context.new_page.side_effect = new_tab
        def open_page(page, url, detail):
            page.url = url
            opened.append(url.rsplit('/', 1)[1])
            return MagicMock(status=200)
        task.goto_checked = open_page
        task.article_author = MagicMock(return_value='author')
        def interact(*, like_first):
            groups.append(len(task.pages))
            for aid in task.pages:
                self.store.set_article(aid, liked=1, collected=None if aid in ('101','102') else 1,
                                       comment_state='confirmed', comment_id='c' + aid)
        task.comments = interact
        task.collection_folder = MagicMock(side_effect=CollectionFolderUnavailable('默认收藏夹未加载。'))
        task.bridge.wait_user.side_effect = AssertionError('单篇收藏未确认不应阻塞后续队列')
        task.open_chat_or_skip = MagicMock(return_value=False)
        task.process_batches()
        self.assertEqual(groups[0], 9)
        self.assertEqual(sum(groups[1:]), 51)
        self.assertEqual(opened, [aid for aid, _ in links])
        self.assertEqual(task.unconfirmed_articles, {'101', '102'})
        self.assertEqual(len(task.context.pages), 3)
        task.open_chat_or_skip.assert_not_called()
        self.assertEqual(task.collection_folder.call_count, 2)

    def test_unfinished_group_keeps_next_articles_queued_and_resumes_from_checkpoint(self):
        links = [(str(n), f'https://blog.csdn.net/author/article/details/{n}') for n in range(101, 113)]
        self.store.save_batch(Batch('group', '作者', 'author', 'time', links))
        batch = next(row for row in self.store.batches() if row['key'] == 'group')

        def run_group(pending=None, *, resume=False):
            task = self.article_task({})
            task.current_batches.return_value = [batch]
            task.context.new_page.side_effect = lambda: MagicMock()
            opened = []
            def open_page(page, url, detail):
                page.url = url
                page.is_closed.return_value = False
                page.locator.return_value.count.return_value = 1
                page.locator.return_value.input_value.return_value = ''
                page.finished = False
                opened.append(url.rsplit('/', 1)[1])
                return MagicMock(status=200)
            task.goto_checked = open_page
            task.article_author = MagicMock(return_value='author')
            task.article_state = lambda page: {'like': page.finished, 'collect': page.finished, 'side': False}
            def interact(*, like_first):
                for aid, page in task.pages.items():
                    if aid == pending:
                        page.locator.return_value.input_value.return_value = '待核对草稿'
                    else:
                        page.finished = True
                        self.store.set_article(aid, comment_state='confirmed', comment_id='c' + aid)
            task.comments = interact
            task.find_comment = lambda page, **kwargs: (
                {'id': 'c' + pending, 'text': '评论'} if pending and page.finished else None)
            task.receipts = MagicMock()
            task.supplement_receipts = MagicMock()
            prompts = []

            def recheck(kind, detail):
                self.assertEqual(kind, 'batch_recheck')
                self.assertIn(pending, detail)
                self.assertIn('后续 2 篇尚未打开', detail)
                self.assertEqual(opened, [aid for aid, _ in links[:10]])
                self.assertEqual(set(task.pages), {pending})
                task.receipts.assert_not_called()
                prompts.append(detail)
                if not resume:
                    raise Stopped()
                if len(prompts) == 2:
                    page = task.pages[pending]
                    page.locator.return_value.input_value.return_value = ''
                    page.finished = True

            task.bridge.wait_user = MagicMock(side_effect=recheck)
            task.reload_checked = MagicMock(side_effect=AssertionError('复查不应自动刷新'))
            if pending and not resume:
                with self.assertRaises(Stopped):
                    task.process_batches()
                self.assertEqual(set(task.pages), {pending})
                self.assertEqual(task.pages[pending].locator('#comment_content').input_value(), '待核对草稿')
                self.assertEqual([aid for aid, _ in task.article_queue], ['111', '112'])
                task.receipts.assert_not_called()
                task.supplement_receipts.assert_not_called()
            else:
                task.process_batches()
                task.receipts.assert_called_once()
                self.assertFalse(task.pages)
            self.assertEqual(len(prompts), 2 if resume else int(bool(pending)))
            return opened

        self.assertEqual(run_group('110', resume=True), [aid for aid, _ in links])
        for aid, _ in links:
            self.store.set_article(aid, liked=None, collected=None, comment_state='unknown', comment_id=None)
        self.assertEqual(run_group('110'), [aid for aid, _ in links[:10]])
        self.assertEqual(run_group(), ['110', '111', '112'])

    def test_closed_404_tabs_still_count_towards_the_ten_article_group(self):
        links = [(str(n), f'https://blog.csdn.net/author/article/details/{n}') for n in range(101, 112)]
        self.store.save_batch(Batch('group', '作者', 'author', 'time', links))
        task = self.article_task({})
        task.current_batches.return_value = [row for row in self.store.batches() if row['key'] == 'group']
        task.goto_checked = MagicMock(return_value=MagicMock(status=404))
        task.open_articles()
        self.assertEqual(task.context.new_page.call_count, 10)
        self.assertEqual(task.context.new_page.return_value.close.call_count, 10)
        self.assertEqual([aid for aid, _ in task.article_queue], ['111'])
        self.assertFalse(task.pages)

    def test_stop_before_next_article_keeps_its_checkpoint_and_queue(self):
        task = self.article_task({'side': False, 'like': False, 'collect': False})
        task.article_queue = [
            (aid, {'urls': [f'https://blog.csdn.net/author/article/details/{aid}'],
                   'seen_urls': set(), 'sources': [(key, 'author', '作者')]})
            for aid, key in zip(('1', '2'), self.keys)
        ]
        def stop_after_navigation(*args):
            task.bridge.stop.is_set.return_value = True
            return MagicMock(status=404)
        task.goto_checked = MagicMock(side_effect=stop_after_navigation)
        with self.assertRaises(Stopped):
            task.open_articles()
        task.context.new_page.assert_called_once()
        self.assertEqual([aid for aid, _ in task.article_queue], ['2'])
        self.assertEqual(next(row for row in self.store.articles() if row['id'] == '2')['comment_state'], 'confirmed')

    def test_article_navigation_preserves_existing_comment_draft(self):
        self.store.set_article('1', liked=0)
        task = self.article_task({'side': True, 'like': False, 'collect': False})
        task.goto_checked = MagicMock(return_value=MagicMock(status=503))
        draft = MagicMock()
        draft.count.return_value = 1
        draft.first.input_value.return_value = '保留的草稿'
        task.context.new_page.return_value.locator = MagicMock(return_value=draft)
        with self.assertRaisesRegex(Uncertain, '草稿'):
            task.open_articles()
        task.goto_checked.assert_called_once()
        draft.first.fill.assert_not_called()

    def test_article_404_is_recorded_without_retry(self):
        self.store.set_article('1', liked=0)
        task = self.article_task({'side': True, 'like': False, 'collect': False})
        task.goto_checked = MagicMock(return_value=MagicMock(status=404))
        task.open_articles()
        task.goto_checked.assert_called_once()
        row = next(row for row in self.store.articles() if row['id'] == '1')
        self.assertEqual(row['comment_state'], 'unavailable')

    def test_incomplete_comment_recheck_does_not_preserve_old_confirmation(self):
        self.store.set_article('1', comment_id='old-id')
        with self.store.connect() as db:
            db.execute('DELETE FROM source_article WHERE batch_key=? AND article_id=?', (self.keys[0], '1'))
        task = self.article_task({'side': True, 'like': True, 'collect': True})
        task.find_comment = MagicMock(side_effect=Uncertain('评论未加载完整'))
        with self.assertRaises(Uncertain):
            task.open_articles()
        row = next(row for row in Store(self.path).articles() if row['id'] == '1')
        self.assertEqual((row['liked'], row['collected'], row['comment_state'], row['comment_id']),
                         (1, 1, 'unknown', 'old-id'))
        resumed = self.article_task({'side': True, 'like': True, 'collect': True})
        resumed.store = Store(self.path)
        resumed.prepare_articles()
        self.assertEqual([article_id for article_id, _ in resumed.article_queue], ['1'])

    def test_sidebar_colored_icon_alone_does_not_complete_article(self):
        self.store.set_article('1', liked=0, comment_state='unknown', comment_id=None)
        task = self.article_task({'side': True, 'like': True, 'collect': True})
        task.find_comment = MagicMock(return_value={'id': 'c1', 'text': '评论'})
        task.open_articles()
        page = task.context.new_page.return_value
        page.close.assert_not_called()
        self.assertIn('1', task.pages)
        row = next(row for row in Store(self.path).articles() if row['id'] == '1')
        self.assertEqual((row['comment_state'], row['comment_id']), ('unknown', None))

    def test_completed_article_is_reused_without_opening_after_restart(self):
        task = self.article_task({'side': True, 'like': True, 'collect': True})
        task.open_articles()
        task.context.new_page.assert_not_called()
        self.assertEqual(task.cached_articles, {'1'})
        self.assertEqual(task.observed_articles, set())

    def test_cached_article_classifies_new_sources_without_opening_again(self):
        url = 'https://blog.csdn.net/author/article/details/1'
        self.store.save_batch(Batch('repeat', '作者', 'AUTHOR', 'time', [('1', url)]))
        self.store.save_batch(Batch('forward', '转发者', 'other', 'time', [('1', url)]))
        task = self.article_task({'side': True, 'like': True, 'collect': True})
        task.current_batches.return_value.extend([
            {'key': 'repeat', 'contact': '作者', 'session': 'AUTHOR', 'urls': f'[["1", "{url}"]]'},
            {'key': 'forward', 'contact': '转发者', 'session': 'other', 'urls': f'[["1", "{url}"]]'},
        ])
        task.open_articles()
        task.context.new_page.assert_not_called()
        self.assertEqual(self.store.source_ownership()[('repeat', '1')], 'own')
        self.assertEqual(self.store.source_ownership()[('forward', '1')], 'other')

    def test_completed_article_with_alternate_link_is_not_opened_again(self):
        url = 'https://author.blog.csdn.net/article/details/1'
        self.store.save_batch(Batch('alternate', '作者', 'author', 'time', [('1', url)]))
        task = self.article_task({'side': True, 'like': False, 'collect': True})
        task.current_batches.return_value.append({'key': 'alternate', 'contact': '作者', 'session': 'author',
                                                  'urls': f'[["1", "{url}"]]'})
        task.open_articles()
        task.context.new_page.assert_not_called()
        self.assertEqual(self.store.source_ownership()[('alternate', '1')], 'own')

    def test_old_other_author_record_with_matching_casefold_is_rechecked(self):
        self.store.set_article('1', comment_state='excluded')
        self.store.set_source_ownership(self.keys[0], '1', 'other')
        task = self.article_task({'side': True, 'like': False, 'collect': True})
        task.current_batches.return_value[0]['session'] = 'AUTHOR'
        task.open_articles()
        task.context.new_page.assert_called_once()
        self.assertEqual(self.store.source_ownership()[(self.keys[0], '1')], 'own')

    def test_checked_other_author_is_reused_when_identity_is_unambiguous(self):
        self.store.set_article('1', comment_state='excluded')
        self.store.set_source_ownership(self.keys[0], '1', 'other')
        task = self.article_task({'side': True, 'like': False, 'collect': True})
        task.current_batches.return_value[0]['session'] = 'forwarder'
        task.open_articles()
        task.context.new_page.assert_not_called()
        self.assertEqual(task.cached_articles, {'1'})

    def test_excluded_short_link_reuses_only_the_verified_source(self):
        url = 'https://owner.blog.csdn.net/article/details/123'
        self.store.save_batch(Batch('forward', '转发者', 'forwarder', 'time', [('123', url)]))
        self.store.set_article('123', comment_state='excluded')
        self.store.set_source_ownership('forward', '123', 'other')
        saved = next(row for row in self.store.batches() if row['key'] == 'forward')
        for session, current_url, skip in (
            ('FORWARDER', url, True),
            ('author', url, False),
            ('forwarder', 'https://alternate.blog.csdn.net/article/details/123', False),
        ):
            with self.subTest(session=session, url=current_url):
                task = self.article_task({'side': True, 'like': False, 'collect': True})
                task.current_batches.return_value = [
                    dict(saved, session=session, urls=json.dumps([('123', current_url)])),
                ]
                task.prepare_articles()
                self.assertEqual(task.cached_articles, {'123'} if skip else set())
                self.assertEqual(not task.article_queue, skip)

    def test_ssl_error_preserves_page_and_reports_the_failure(self):
        self.store.set_article('1', liked=0, collected=0, comment_state='unknown')
        task = self.article_task({'side': False, 'like': False, 'collect': False})
        task.batch_keys = [self.keys[0]]
        task.scan_started_at = datetime.now()
        page = task.context.new_page.return_value
        page.goto.side_effect = BrowserError('Page.goto: net::ERR_SSL_PROTOCOL_ERROR')
        with self.assertRaisesRegex(Uncertain, '文章 1 的安全连接失败'):
            task.open_articles()
        page.goto.assert_called_once()
        page.reload.assert_not_called()
        page.close.assert_not_called()
        self.assertIn('1', task.unconfirmed_articles)
        self.assertIn('安全连接失败（ERR_SSL_PROTOCOL_ERROR），访问待核验',
                      task.write_report().read_text(encoding='utf-8'))

    def test_pending_comment_is_not_skipped_from_cache(self):
        self.store.set_article('1', comment_state='pending')
        task = self.article_task({'side': True, 'like': True, 'collect': True})
        task.find_comment = MagicMock(return_value=None)
        task.open_articles()
        task.context.new_page.assert_called_once()
        self.assertEqual(next(row for row in self.store.articles() if row['id'] == '1')['comment_state'], 'pending')

    def test_opening_incomplete_article_does_not_break_later_cached_article(self):
        self.store.set_article('1', liked=0)
        task = self.article_task({'side': True, 'like': False, 'collect': True})
        task.current_batches.return_value.append({
            'key': self.keys[1], 'contact': '作者', 'session': 'author',
            'urls': '[["2", "https://blog.csdn.net/author/article/details/2"]]',
        })
        task.open_articles()
        task.context.new_page.assert_called_once()
        self.assertEqual(task.cached_articles, {'2'})

    def test_chat_cache_is_summarized_before_opening_pending_articles(self):
        self.store.set_article('1', liked=0)
        task = self.article_task({'side': True, 'like': False, 'collect': True})
        task.current_batches.return_value.append({
            'key': self.keys[1], 'contact': '作者', 'session': 'author',
            'urls': '[["2", "https://blog.csdn.net/author/article/details/2"]]',
        })
        events = []
        page = task.context.new_page.return_value
        task.context.new_page.side_effect = lambda: (events.append('opened'), page)[1]
        task.log = MagicMock(side_effect=lambda message: events.append(message))
        task.open_articles()
        summary = next(i for i, event in enumerate(events) if '私信筛选' in event)
        self.assertLess(summary, events.index('opened'))
        self.assertIn('1 篇沿用记录', events[summary])
        self.assertIn('1 篇待处理', events[summary])

    def test_daily_comment_limit_defers_liked_and_collected_article_without_opening(self):
        self.store.set_article('1', liked=1, collected=1, comment_state='pending')
        self.store.mark_comment_limit()
        task = self.article_task({'side': True, 'like': True, 'collect': True})
        task.open_articles()
        task.context.new_page.assert_not_called()
        self.assertEqual(task.deferred_articles, {'1'})

    def test_daily_comment_limit_still_opens_article_missing_collection(self):
        self.store.set_article('1', liked=1, collected=0, comment_state='unknown')
        self.store.mark_comment_limit()
        task = self.article_task({'side': True, 'like': True, 'collect': False})
        task.open_articles()
        task.context.new_page.assert_called_once()

    def test_daily_comment_limit_stops_before_comments_and_receipts(self):
        self.store.set_article('1', liked=1, collected=1, comment_state='pending')
        self.store.mark_comment_limit()
        task = self.article_task({'side': True, 'like': True, 'collect': True})
        task.batch_keys = self.keys[:1]
        task.current_batches.return_value = self.store.batches()[:1]
        task.scan, task.apply_manual_handoff, task.open_articles = MagicMock(), MagicMock(), MagicMock()
        task.interact, task.comments, task.receipts = MagicMock(), MagicMock(), MagicMock()
        with self.assertRaises(Uncertain):
            task.execute()
        task.interact.assert_not_called()
        task.comments.assert_not_called()
        task.receipts.assert_not_called()

    def test_unavailable_article_with_same_link_is_reused_without_opening(self):
        url = 'https://blog.csdn.net/author/article/details/1'
        self.store.set_article('1', comment_state='unavailable')
        self.store.set_source_ownership(self.keys[0], '1', 'unavailable')
        self.store.save_batch(Batch('repeat', '作者', 'author', 'time', [('1', url)]))
        task = self.article_task({'side': True, 'like': False, 'collect': False})
        task.current_batches.return_value.append({'key': 'repeat', 'contact': '作者', 'session': 'author',
                                                  'urls': f'[["1", "{url}"]]'})
        task.open_articles()
        task.context.new_page.assert_not_called()
        self.assertEqual(self.store.source_ownership()[('repeat', '1')], 'unavailable')

    def test_unavailable_article_with_new_link_must_be_opened(self):
        self.store.set_article('1', comment_state='unavailable')
        self.store.set_source_ownership(self.keys[0], '1', 'unavailable')
        url = 'https://author.blog.csdn.net/article/details/1'
        self.store.save_batch(Batch('alternate', '作者', 'author', 'time', [('1', url)]))
        task = self.article_task({'side': True, 'like': False, 'collect': False})
        task.current_batches.return_value.append({'key': 'alternate', 'contact': '作者', 'session': 'author',
                                                  'urls': f'[["1", "{url}"]]'})
        task.open_articles()
        task.context.new_page.assert_called_once()

    def test_manual_pending_article_is_never_skipped_from_cache(self):
        task = self.article_task({'side': True, 'like': False, 'collect': True})
        task.manual_pending = '1'
        task.open_articles()
        task.context.new_page.assert_called_once()

    def mutual(self, page, store=None):
        task = Workflow(Path(self.temp.name), 'edge', 'gpt-6-luna', 60, self.bridge)
        task.store = store or self.store
        task.own = 'me'
        task.page = page
        task.batch_keys = self.keys
        task.guard = MagicMock()
        task.current_user = MagicMock(return_value='me')
        task.open_chat = MagicMock()
        task.load_history = MagicMock()
        task.reload_checked = MagicMock()
        task.read_messages = MagicMock(return_value=self.messages)
        task.return_articles = MagicMock(side_effect=lambda session, count, messages: [
            f'https://blog.csdn.net/me/article/details/{900 + i}' for i in range(count)])
        return task

    def test_progress_only_closes_contact_after_all_receipts_are_confirmed(self):
        task = self.mutual(FakeChatPage())
        task.scan_finished = True
        self.store.set_article('1', liked=0)
        task.visit_progress('扫描完成', setup=True)
        self.assertIn('扫描需互三 1 位', task.bridge.progress.call_args.args[3])
        self.store.set_article('1', liked=1)
        task.visit_progress('发送私信', session='author')
        stage, done, total, detail = task.bridge.progress.call_args.args
        self.assertEqual((stage, done, total), ('发送私信', 0, 1))
        self.assertIn('第 1/1 位', detail)
        with self.store.connect() as db:
            db.execute("UPDATE batch SET receipt_state='sent' WHERE key=?", (self.keys[0],))
        task.visit_progress('本轮结束', final=True)
        self.assertIn('未闭环', task.bridge.progress.call_args.args[0])
        with self.store.connect() as db:
            db.execute("UPDATE batch SET receipt_state='sent' WHERE key=?", (self.keys[1],))
        task.visit_progress('本轮结束', final=True)
        self.assertEqual(task.bridge.progress.call_args.args[:3], ('互访与回执已闭环', 1, 1))

    def test_comment_limit_sends_only_complete_batches_without_opening_articles(self):
        self.store.mark_comment_limit()
        self.store.save_batch(Batch('incomplete', '其他人', 'other', 'time', [
            ('3', 'https://blog.csdn.net/other/article/details/3')]))
        self.store.set_source_ownership('incomplete', '3', 'own')
        self.store.set_article('3', liked=1, collected=1, comment_state='pending')
        task = self.mutual(FakeChatPage())
        task.batch_keys = [*self.keys, 'incomplete']
        task.scan = task.load_manual_handoff = task.apply_manual_handoff = MagicMock()
        task.open_articles, task.comments, task.supplement_receipts = MagicMock(), MagicMock(), MagicMock()
        task.execute()
        self.assertEqual(task.page.send_count, 1)
        self.assertTrue(task.page.bubbles[0]['text'].startswith('26，'))
        self.assertEqual(task.batch_keys, [*self.keys, 'incomplete'])
        self.assertIn('3', task.unconfirmed_articles)
        task.open_articles.assert_not_called()
        task.comments.assert_not_called()
        task.supplement_receipts.assert_not_called()
        self.assertEqual({b['key']: b['receipt_state'] for b in self.store.batches()},
                         {**dict.fromkeys(self.keys, 'sent'), 'incomplete': 'none'})

    def test_mid_batch_daily_limit_dispatches_finished_only_and_403_never_dispatches(self):
        task = self.mutual(FakeChatPage())
        task.scan = task.apply_manual_handoff = MagicMock()
        task.process_batches = MagicMock(side_effect=Uncertain("HTTP 403", http_status=403))
        with self.assertRaisesRegex(Uncertain, "403"):
            task.execute()
        self.assertFalse(task.limit_receipts)
        self.assertEqual(task.page.send_count, 0)
        task.cached_articles.update(('1', '2'))
        task.comment_limit_visible = MagicMock(return_value=True)
        task.record_platform_signal = MagicMock()
        task.process_batches.side_effect = lambda: task.check_comment_limit(task.page)
        task.execute()
        self.assertTrue(task.limit_receipts)
        self.assertEqual(task.page.send_count, 1)
        self.assertTrue(self.store.comment_limit_active())

    def test_limit_receipt_only_uses_new_published_follower_links_even_for_split_messages(self):
        task = self.mutual(FakeChatPage())
        del task.return_articles
        task.limit_receipts = True
        task.context = MagicMock()
        task.can_send_follower_articles = MagicMock(return_value=True)
        links = [f'https://blog.csdn.net/me/article/details/{i}' for i in range(5)]
        task.published_article_pages = MagicMock(return_value=iter([(
            {str(i): {'url': url, 'zeroComments': i != 1} for i, url in enumerate(links)}, {'2'}, False)]))
        task.new_article_page = MagicMock(side_effect=AssertionError("no new tabs"))
        messages = [{'own': True, 'text': links[0], 'links': [links[0]]}]
        self.store.save_return_article_check('3', 'author', links[3], False)
        self.assertEqual(task.return_articles('author', 1, messages), links[4:])
        task.verify_long_part_articles('author', links[4], messages)
        with self.assertRaises(Uncertain):
            task.verify_long_part_articles('author', links[2], messages)
        task.can_send_follower_articles.return_value = False
        with self.assertRaises(Uncertain):
            task.return_articles('author', 1, messages)

    def test_two_completed_articles_produce_one_receipt_and_never_repeat(self):
        page = FakeChatPage()
        task = self.mutual(page)
        task.receipts()
        self.assertEqual(page.send_count, 1)
        self.assertTrue(page.bubbles[0]['text'].startswith('26，期待您的回访！'))
        self.assertEqual(len(page.bubbles[0]['links']), 4)
        self.assertIn('分享，文章 1', page.bubbles[0]['text'])
        self.assertEqual({row['receipt_state'] for row in Store(self.path).batches()}, {'sent'})
        self.mutual(page, Store(self.path)).receipts()
        self.assertEqual(page.send_count, 1)

    def test_shortage_sends_newest_whole_receipt_batch_and_retains_older_batches(self):
        now = datetime.now()
        links = [f'https://blog.csdn.net/author/article/details/{aid}' for aid in (51, 52, 53)]
        incoming = [{'own': False, 'time': (now - timedelta(days=days)).strftime('%Y-%m-%d %H:%M'),
                     'text': link, 'links': [link]} for days, link in zip((3, 2, 0), links)]
        batches = batches_from_messages('作者', 'author', incoming, 'me', now)
        for batch in batches:
            self.store.save_batch(batch)
            for aid, _ in batch.links:
                self.store.set_source_ownership(batch.key, aid, 'own')
                self.store.set_article(aid, liked=1, collected=1, comment_state='confirmed', comment_id='c' + aid)

        page = FakeChatPage()
        task = self.mutual(page)
        task.batch_keys = [batch.key for batch in batches]
        task.read_messages.side_effect = lambda: incoming + [
            {'own': True, 'text': item['text'], 'links': item['links'], 'delivery': 'visible'}
            for item in page.bubbles]
        first_link = 'https://blog.csdn.net/me/article/details/901'
        task.return_articles.side_effect = [
            ReturnArticleShortage('只有一篇已核验', [first_link]),
            ['https://blog.csdn.net/me/article/details/902', 'https://blog.csdn.net/me/article/details/903'],
        ]

        task.receipts()
        self.assertEqual(page.send_count, 1)
        self.assertEqual(page.bubbles[0]['links'], [links[2], first_link])
        states = {row['key']: row['receipt_state'] for row in Store(self.path).batches()}
        self.assertEqual([states[batch.key] for batch in batches], ['none', 'none', 'sent'])
        fresh = batches_from_messages('作者', 'author', task.read_messages(), 'me', now)
        self.assertEqual([batch.receipt for batch in fresh], ['none', 'none', 'sent'])

        task.receipts()
        task.receipts()
        self.assertEqual(page.send_count, 2)
        self.assertEqual(page.bubbles[1]['links'][:2], links[:2])
        self.assertEqual([call.args[1] for call in task.return_articles.call_args_list], [3, 2])

    def test_mixed_links_receipt_uses_only_the_contacts_articles(self):
        url = 'https://blog.csdn.net/other/article/details/3'
        unrelated = batches_from_messages('作者', 'author', self.messages, 'me', datetime.now())[0]
        self.messages[0]['links'].append(url)
        mixed = batches_from_messages('作者', 'author', self.messages, 'me', datetime.now())[0]
        self.store.save_batch(mixed)
        self.store.set_source_ownership(mixed.key, '1', 'own')
        self.store.set_source_ownership(mixed.key, '3', 'other')
        self.store.set_article('3', comment_state='excluded')
        page = FakeChatPage()
        task = self.mutual(page)
        task.batch_keys = [mixed.key, self.keys[1]]
        task.receipts()
        self.assertEqual(page.send_count, 1)
        self.assertTrue(page.bubbles[0]['text'].startswith('26，'))
        self.assertNotIn(url, page.bubbles[0]['links'])
        history = self.messages + [{'own': True, 'text': page.bubbles[0]['text']}]
        parsed = {batch.key: batch.receipt for batch in batches_from_messages(
            '作者', 'author', history, 'me', datetime.now())}
        self.assertEqual(parsed[mixed.key], 'ambiguous')
        self.assertNotIn(unrelated.key, parsed)

    def test_old_pending_receipt_allows_only_newer_disjoint_articles(self):
        past = '2020-01-01T10:00'
        pending = Batch('older', '作者', 'author', past,
                        [('1', 'https://blog.csdn.net/author/article/details/1')])
        self.store.save_batch(pending)
        self.store.record_receipts([pending.key], '旧回执', 'pending')
        with self.store.connect() as db:
            db.execute('UPDATE receipt_attempt SET at=1600000000 WHERE batch_key=?', (pending.key,))
        page = FakeChatPage()
        self.mutual(page).receipts()
        self.assertEqual(page.send_count, 1)
        self.assertTrue(page.bubbles[0]['text'].startswith('13，'))
        self.assertIn('分享，文章 2', page.bubbles[0]['text'])
        states = {batch['key']: batch['receipt_state'] for batch in self.store.batches()}
        self.assertEqual(states, {self.keys[0]: 'none', self.keys[1]: 'sent', pending.key: 'pending'})

    def long_receipt_task(self, page, store=None):
        task = self.mutual(page, store)
        task.read_messages = MagicMock(side_effect=lambda: self.messages + [
            {'own': True, 'time': '', 'text': bubble['text'], 'links': bubble['links'], 'participants': [],
             'delivery': 'failed' if bubble['failed'] else 'visible'} for bubble in page.bubbles])
        task.verify_long_part_articles = MagicMock()
        return task

    def create_long_receipt(self, page, kind='receipt'):
        stamp = datetime.now().strftime('%Y-%m-%d %H:%M')
        for number in range(3, 11):
            url = f'https://blog.csdn.net/author/article/details/{number}'
            message = {'own': False, 'time': stamp, 'text': url, 'links': [url]}
            self.messages.append(message)
            batch = batches_from_messages('作者', 'author', [message], 'me', datetime.now())[0]
            self.store.save_batch(batch)
            self.keys.append(batch.key)
            self.store.set_source_ownership(batch.key, str(number), 'own')
            self.store.set_article(str(number), liked=1, collected=1, comment_state='confirmed', comment_id='c' + str(number))
        task = self.long_receipt_task(page)
        links = [f'https://blog.csdn.net/demo_account_01/article/details/{170000000 + i}' for i in range(10)]
        if kind == 'supplement':
            self.messages.append({'own': True, 'time': '', 'text': '10篇13，期待您的回访！', 'links': [], 'delivery': 'visible'})
            for batch in batches_from_messages('作者', 'author', self.messages, 'me', datetime.now()):
                self.store.save_batch(batch)
        parts = receipt_parts(10, links) if kind == 'receipt' else supplement_parts(10, links)
        self.store.create_long_message(kind, '作者', 'author', self.keys, parts, task.history_hash(self.messages))
        return task

    def test_long_receipt_resumes_after_one_part_without_sending_it_twice(self):
        page = FakeChatPage()
        task = self.create_long_receipt(page)
        task.verify_long_part_articles.side_effect = [None, Uncertain('暂停')]
        with self.assertRaises(Uncertain):
            task.resume_long_messages()
        self.assertEqual(page.send_count, 1)
        self.assertEqual(Store(self.path).long_messages()[0]['part'], 1)
        self.assertEqual({row['receipt_state'] for row in Store(self.path).batches()}, {'pending'})
        self.long_receipt_task(page, Store(self.path)).resume_long_messages()
        self.assertEqual(page.send_count, 2)
        self.assertEqual({row['receipt_state'] for row in Store(self.path).batches()}, {'sent'})
        self.long_receipt_task(page, Store(self.path)).resume_long_messages()
        self.assertEqual(page.send_count, 2)

    def test_uncertain_long_part_is_reconciled_only_when_visible(self):
        page = FakeChatPage(fail_send=True)
        task = self.create_long_receipt(page)
        task.resume_long_messages()
        task.resume_long_messages()
        self.assertEqual(page.send_count, 1)
        self.assertEqual(task.open_chat.call_count, 1)
        self.assertEqual(Store(self.path).long_messages()[0]['state'], 'pending')
        self.long_receipt_task(page, Store(self.path)).resume_long_messages()
        self.assertEqual(page.send_count, 1)
        page.fail_send = False
        page.bubbles[0]['failed'] = False
        self.long_receipt_task(page, Store(self.path)).resume_long_messages()
        self.assertEqual(page.send_count, 2)
        self.assertEqual({row['receipt_state'] for row in Store(self.path).batches()}, {'sent'})

    def test_unconfirmed_source_blocks_long_receipt_despite_positive_history(self):
        page = FakeChatPage()
        task = self.create_long_receipt(page)
        task.unconfirmed_articles.add('1')
        task.resume_long_messages()
        self.assertEqual(page.send_count, 0)
        self.assertEqual(self.store.long_messages()[0]['state'], 'ready')

    def test_no_new_long_bubble_preserves_part_without_stopping(self):
        page = FakeChatPage()
        task = self.create_long_receipt(page, kind='supplement')
        def missing(*args, **kwargs):
            page.bubbles.clear()
            raise BrowserTimeout('no new bubble')
        page.wait_for_function = missing
        task.resume_long_messages()
        task.resume_long_messages()
        self.assertEqual(page.send_count, 1)
        self.assertEqual(task.open_chat.call_count, 1)
        plan, = self.store.long_messages()
        self.assertEqual((plan['part'], plan['state']), (0, 'pending'))

    def test_missing_long_part_after_reload_defers_without_sending_next_part(self):
        page = FakeChatPage()
        task = self.create_long_receipt(page)
        task.confirm_sent_bubble = MagicMock(side_effect=DeliveryUnconfirmed('气泡待确认'))
        task.resume_long_messages()
        page.bubbles.clear()
        self.long_receipt_task(page, Store(self.path)).resume_long_messages()
        self.assertEqual(page.send_count, 1)
        plan = Store(self.path).long_messages()[0]
        self.assertEqual((plan['part'], plan['state']), (0, 'pending'))

    def test_missing_long_plan_keeps_pending_and_allows_other_contact_receipt(self):
        self.store.save_batch(Batch('missing', '未加载', 'missing', '2026-11-09T10:00',
                                    [('50', 'https://blog.csdn.net/missing/article/details/50')], 'sent'))
        links = [f'https://blog.csdn.net/me/article/details/{9000 + i}' for i in range(10)]
        plan_id = self.store.create_long_message('supplement', '未加载', 'missing', ['missing'],
                                                 supplement_parts(10, links), 'a' * 64)
        self.store.start_long_part(plan_id, 0, 0, 'a' * 64)
        page = FakeChatPage()
        task = self.mutual(page)
        task.receipts()
        self.assertEqual(page.send_count, 1)
        plan = Store(self.path).long_messages()[0]
        self.assertEqual((plan['contact'], plan['part'], plan['state']), ('未加载', 0, 'pending'))
        self.assertEqual(Store(self.path).supplements()['missing']['state'], 'pending')

    def test_missing_long_plan_with_inconsistent_stored_identity_stops(self):
        self.store.save_batch(Batch('missing', '未加载', 'missing', '2026-11-09T10:00',
                                    [('50', 'https://blog.csdn.net/missing/article/details/50')], 'sent'))
        links = [f'https://blog.csdn.net/me/article/details/{9000 + i}' for i in range(10)]
        self.store.create_long_message('supplement', '未加载', 'missing', ['missing'],
                                       supplement_parts(10, links), 'a' * 64)
        with self.store.connect() as db:
            db.execute("UPDATE batch SET session='other' WHERE key='missing'")
        page = FakeChatPage()
        with self.assertRaisesRegex(Uncertain, '来源批次无法确认'):
            self.mutual(page).receipts()
        self.assertEqual(page.send_count, 0)

    def test_changed_long_receipt_history_defers_one_contact_and_sends_the_next(self):
        page = FakeChatPage()
        task = self.create_long_receipt(page)
        task.verify_long_part_articles.side_effect = [None, Uncertain('暂停')]
        with self.assertRaises(Uncertain):
            task.resume_long_messages()
        saved_plan = Store(self.path).long_messages()[0]
        self.assertEqual((saved_plan['part'], saved_plan['state']), (1, 'ready'))
        history_with_new_message = task.read_messages() + [
            {'own': False, 'time': '', 'text': '新的消息', 'links': []}]

        other_page = FakeChatPage(session='other')
        other_page.contact = '另一位'
        link = 'https://blog.csdn.net/other/article/details/50'
        message = {'own': False, 'time': datetime.now().strftime('%Y-%m-%d %H:%M'), 'text': link, 'links': [link]}
        other_batch = batches_from_messages('另一位', 'other', [message], 'me', datetime.now())[0]
        self.store.save_batch(other_batch)
        self.store.set_source_ownership(other_batch.key, '50', 'own')
        self.store.set_article('50', liked=1, collected=1, comment_state='confirmed', comment_id='c50')

        resumed = self.long_receipt_task(page, Store(self.path))
        resumed.batch_keys = [*self.keys, other_batch.key]
        pages = {'author': page, 'other': other_page}
        resumed.open_chat.side_effect = lambda _, session: setattr(resumed, 'page', pages[session])
        resumed.read_messages.side_effect = lambda: history_with_new_message if resumed.page is page else [message]
        resumed.receipts()
        resumed.resume_long_messages()

        self.assertEqual(resumed.open_chat.call_args_list, [unittest.mock.call('作者', 'author'),
                                                          unittest.mock.call('另一位', 'other')])
        self.assertEqual(page.send_count, 1)
        self.assertEqual(other_page.send_count, 1)
        self.assertEqual(Store(self.path).long_messages(), [saved_plan])
        states = {row['key']: row['receipt_state'] for row in Store(self.path).batches()}
        self.assertTrue(all(states[key] == 'pending' for key in self.keys))
        self.assertEqual(states[other_batch.key], 'sent')

    def test_long_supplement_resumes_without_repeating_the_first_part(self):
        page = FakeChatPage()
        task = self.create_long_receipt(page, kind='supplement')
        task.verify_long_part_articles.side_effect = [None, Uncertain('暂停')]
        with self.assertRaises(Uncertain):
            task.resume_long_messages()
        self.assertEqual(page.send_count, 1)
        self.assertEqual({row['state'] for row in Store(self.path).supplements().values()}, {'pending'})
        self.long_receipt_task(page, Store(self.path)).resume_long_messages()
        self.assertEqual(page.send_count, 2)
        self.assertEqual({row['state'] for row in Store(self.path).supplements().values()}, {'sent'})

    def test_receipt_does_not_send_if_chat_changes_during_verification(self):
        page = FakeChatPage()
        task = self.mutual(page)
        def guard(current):
            if task.guard.call_count == 2:
                current.url = 'https://im.csdn.net/ichat/another'
        task.guard = MagicMock(side_effect=guard)
        with self.assertRaises(Uncertain):
            task.receipts()
        self.assertEqual(page.send_count, 0)
        self.assertEqual({row['receipt_state'] for row in Store(self.path).batches()}, {'none'})

    def test_receipt_does_not_duplicate_reply_arriving_during_verification(self):
        page = FakeChatPage()
        task = self.mutual(page)
        def guard(current):
            if task.guard.call_count == 2:
                self.messages.append({'own': True, 'time': '', 'text': '26，期待您的回访！',
                                      'links': [], 'delivery': 'visible'})
        task.guard = MagicMock(side_effect=guard)
        with self.assertRaises(Uncertain):
            task.receipts()
        self.assertEqual(page.send_count, 0)
        self.assertEqual({row['receipt_state'] for row in Store(self.path).batches()}, {'none'})

    def test_failed_receipt_survives_restart_and_is_not_resent(self):
        page = FakeChatPage(fail_send=True)
        self.mutual(page).receipts()
        reopened = Store(self.path)
        self.assertEqual({row['receipt_state'] for row in reopened.batches()}, {'pending'})
        self.mutual(page, reopened).receipts()
        self.assertEqual(page.send_count, 1)

    def test_missing_reloaded_bubble_preserves_pending_and_blocks_other_messages(self):
        page = FakeChatPage()
        task = self.mutual(page)
        task.confirm_sent_bubble = MagicMock(side_effect=DeliveryUnconfirmed('气泡待确认'))
        task.receipts()
        self.assertEqual(page.send_count, 1)
        self.assertEqual({row['receipt_state'] for row in Store(self.path).batches()}, {'pending'})
        self.mutual(page, Store(self.path)).receipts()
        self.assertEqual(page.send_count, 1)
        self.store.save_batch(Batch('previous', '作者', 'author', '2026-11-09T10:00',
                                    [('50', 'https://blog.csdn.net/author/article/details/50')], 'sent'))
        resumed = self.mutual(page, Store(self.path))
        resumed.batch_keys = self.keys + ['previous']
        resumed.supplement_receipts()
        resumed.open_chat.assert_not_called()
        self.assertEqual(page.send_count, 1)

    def test_missing_reloaded_bubble_does_not_block_other_contact(self):
        self.check_unconfirmed_bubble_does_not_block_other_contact(fail_before_reload=False)

    def test_anomalous_receipt_bubble_does_not_block_other_contact(self):
        self.check_unconfirmed_bubble_does_not_block_other_contact(fail_before_reload=False, anomaly=True)

    def test_missing_new_bubble_does_not_block_other_contact(self):
        self.check_unconfirmed_bubble_does_not_block_other_contact(fail_before_reload=True)

    def check_unconfirmed_bubble_does_not_block_other_contact(self, fail_before_reload, anomaly=False):
        stamp = datetime.now().strftime('%Y-%m-%d %H:%M')
        url = 'https://blog.csdn.net/other/article/details/3'
        message = {'own': False, 'time': stamp, 'text': url, 'links': [url]}
        other = batches_from_messages('另一位', 'other', [message], 'me', datetime.now())[0]
        self.store.save_batch(other)
        self.store.set_source_ownership(other.key, '3', 'own')
        self.store.set_article('3', liked=1, collected=1, comment_state='confirmed', comment_id='c3')
        page = FakeChatPage()
        task = self.mutual(page)
        task.batch_keys = self.keys + [other.key]
        def open_chat(name, session):
            self.assertEqual(session, 'author' if name == '作者' else 'other')
            page.contact = name
            page.url = f'https://im.csdn.net/ichat/{session}'
        task.open_chat = MagicMock(side_effect=open_chat)
        task.read_messages = MagicMock(side_effect=lambda: self.messages if page.contact == '作者' else [message])
        wait_for_function = page.wait_for_function

        def wait_for_new_bubble(*args, **kwargs):
            if fail_before_reload and page.contact == '作者':
                page.bubbles.pop()
            return wait_for_function(*args, **kwargs)

        page.wait_for_function = wait_for_new_bubble

        def confirm(*args):
            if page.contact == '作者':
                if anomaly:
                    return {'text': '回执不匹配', 'links': [], 'failed': True}
                raise DeliveryUnconfirmed('刷新未找到气泡')
            return page.bubbles[-1]
        task.confirm_sent_bubble = MagicMock(side_effect=confirm)
        task.receipts()
        states = {row['session']: row['receipt_state'] for row in Store(self.path).batches()}
        self.assertEqual(states, {'author': 'pending', 'other': 'sent'})
        self.assertEqual(page.send_count, 2)
        self.assertEqual(task.confirm_sent_bubble.call_count, 1 if fail_before_reload else 2)

    def test_pending_receipt_reconciles_only_after_visible_history(self):
        page = FakeChatPage(fail_send=True)
        self.mutual(page).receipts()
        outgoing = {'own': True, 'time': '', 'text': '26，期待您的回访！', 'delivery': 'failed'}
        reopened = Store(self.path)
        for batch in batches_from_messages('作者', 'author', self.messages + [outgoing], 'me', datetime.now()):
            reopened.save_batch(batch)
        self.assertEqual({row['receipt_state'] for row in reopened.batches()}, {'pending'})
        outgoing['delivery'] = 'visible'
        for batch in batches_from_messages('作者', 'author', self.messages + [outgoing], 'me', datetime.now()):
            reopened.save_batch(batch)
        self.assertEqual({row['receipt_state'] for row in reopened.batches()}, {'sent'})
        with reopened.connect() as db:
            self.assertEqual({row['state'] for row in db.execute('SELECT state FROM receipt_attempt')}, {'sent'})
        self.mutual(page, reopened).receipts()
        self.assertEqual(page.send_count, 1)

    def test_one_missing_favorite_blocks_every_receipt(self):
        self.store.set_article('2', collected=0)
        page = FakeChatPage()
        with self.assertRaises(Uncertain):
            self.mutual(page).receipts()
        self.assertEqual(page.send_count, 0)
        self.assertEqual({row['receipt_state'] for row in self.store.batches()}, {'none'})

    def old_receipt(self):
        self.messages.append({'own': True, 'time': '', 'text': '26，期待您的回访！', 'links': [], 'delivery': 'visible'})
        for batch in batches_from_messages('作者', 'author', self.messages, 'me', datetime.now()):
            self.store.save_batch(batch)

    def test_supplement_waits_for_review_even_with_positive_history(self):
        self.old_receipt()
        page = FakeChatPage()
        task = self.mutual(page)
        task.unconfirmed_articles.add('1')
        task.supplement_receipts()
        self.assertEqual(page.send_count, 0)
        self.assertEqual(self.store.supplements(), {})
        task.return_articles.assert_not_called()

    def test_old_receipt_is_supplemented_once_after_articles_are_verified(self):
        self.old_receipt()
        page = FakeChatPage()
        self.mutual(page).supplement_receipts()
        self.assertEqual(page.send_count, 1)
        self.assertTrue(page.bubbles[0]['text'].startswith('补充之前互访的 2 篇文章'))
        self.assertEqual(len(page.bubbles[0]['links']), 4)
        self.assertIn('分享，文章 1', page.bubbles[0]['text'])
        self.assertEqual({row['state'] for row in Store(self.path).supplements().values()}, {'sent'})
        self.mutual(page, Store(self.path)).supplement_receipts()
        self.assertEqual(page.send_count, 1)

    def test_uncertain_supplement_is_not_resent_after_restart(self):
        self.old_receipt()
        page = FakeChatPage(fail_send=True)
        self.mutual(page).supplement_receipts()
        self.assertEqual({row['state'] for row in Store(self.path).supplements().values()}, {'pending'})
        self.mutual(page, Store(self.path)).supplement_receipts()
        self.assertEqual(page.send_count, 1)

    def test_pending_supplement_reconciles_only_after_a_new_visible_matching_bubble(self):
        self.old_receipt()
        page = FakeChatPage(fail_send=True)
        self.mutual(page).supplement_receipts()
        outgoing = {'own': True, 'text': page.bubbles[0]['text'], 'links': page.bubbles[0]['links'], 'delivery': 'unknown'}
        self.messages.append(outgoing)
        self.mutual(page, Store(self.path)).supplement_receipts()
        outgoing['delivery'] = 'visible'
        self.mutual(page, Store(self.path)).supplement_receipts()
        self.assertEqual(page.send_count, 1)
        self.assertEqual({row['state'] for row in Store(self.path).supplements().values()}, {'sent'})

    def test_old_identical_bubble_does_not_resolve_pending_supplement(self):
        self.old_receipt()
        text = '补充之前互访的 1 篇文章，期待您的回访！\n【1】https://blog.csdn.net/me/article/details/900'
        self.store.record_supplements(self.keys, text, 'pending', before_count=1)
        self.messages.append({'own': True, 'text': text, 'links': ['https://blog.csdn.net/me/article/details/900'], 'delivery': 'visible'})
        self.mutual(FakeChatPage(), Store(self.path)).supplement_receipts()
        self.assertEqual({row['state'] for row in Store(self.path).supplements().values()}, {'pending'})

    def test_old_receipt_with_missing_interaction_or_followup_link_is_not_supplemented(self):
        self.old_receipt()
        page = FakeChatPage()
        self.store.set_article('2', collected=0)
        self.mutual(page).supplement_receipts()
        self.assertEqual(page.send_count, 0)
        self.store.set_article('2', collected=1)
        self.messages.append({'own': True, 'text': '补充 https://blog.csdn.net/me/article/details/9', 'links': []})
        self.mutual(page).supplement_receipts()
        self.assertEqual(page.send_count, 0)

    def test_supplement_stops_if_chat_title_changes_before_sending(self):
        self.old_receipt()
        page = FakeChatPage()
        task = self.mutual(page)
        def guard(current):
            if task.guard.call_count == 2:
                current.contact = '其他联系人'
        task.guard = MagicMock(side_effect=guard)
        with self.assertRaises(Uncertain):
            task.supplement_receipts()
        self.assertEqual(page.send_count, 0)
        self.assertEqual(Store(self.path).supplements(), {})

    def test_daily_push_is_saved_and_same_day_restart_does_not_resend(self):
        now = datetime(2026, 11, 10, 12, 0, tzinfo=SHANGHAI)
        articles = [{'id': str(i), 'url': f'https://blog.csdn.net/me/article/details/{i}',
                     'title': f'文章{i}', 'published': '2026-11-10T09:00:00+08:00', 'alias': ''}
                    for i in range(1, 7)]
        recipient = {'contact': '作者', 'session': 'author'}
        self.store.save_daily_batch('2026-11-10', articles, [recipient])
        page = FakeChatPage()
        task = DailyWorkflow(Path(self.temp.name), 'edge', 'gpt-6-luna', 60, self.bridge)
        task.store, task.own, task.page = self.store, 'me', page
        task.open_chat = task.load_history = MagicMock()
        task.reload_checked = MagicMock()
        task.guard = MagicMock()
        task.current_user = MagicMock(return_value='me')
        task.read_messages = MagicMock(return_value=[])
        text = daily_text(articles, now)
        with patch('daily_workflow.now_shanghai', return_value=now):
            task.send_one('2026-11-10', recipient, articles, text)
            task.store = Store(self.path)
            task.send_one('2026-11-10', recipient, articles, text)
        self.assertEqual(page.send_count, 1)
        self.assertEqual(Store(self.path).daily_send('2026-11-10', 'author')['state'], 'sent')

    def test_daily_push_continues_after_sent_message_history_timeout(self):
        now = datetime(2026, 11, 10, 12, 0, tzinfo=SHANGHAI)
        articles = [{'id': str(i), 'url': f'https://blog.csdn.net/me/article/details/{i}',
                     'title': f'文章{i}', 'published': '2026-11-10T09:00:00+08:00', 'alias': '', 'follower_only': True}
                    for i in range(1, 7)]
        recipients = [{'contact': '甲', 'session': 'a'}, {'contact': '乙', 'session': 'b'}]
        self.store.save_daily_batch('2026-11-10', articles, recipients)
        page = FakeChatPage()
        task = DailyWorkflow(Path(self.temp.name), 'edge', 'model', 60, self.bridge)
        task.store, task.own, task.page = self.store, 'me', page
        def open_chat(name, session):
            recipient = next(item for item in recipients if item['contact'] == name)
            self.assertEqual(session, recipient['session'])
            page.url = f"https://im.csdn.net/ichat/{session}"
            page.contact = name
        task.open_chat = MagicMock(side_effect=open_chat)
        task.load_history = task.guard = task.recheck_articles = MagicMock()
        task.current_user = MagicMock(return_value='me')
        task.read_messages = MagicMock(return_value=[])
        def confirm(*args):
            if page.send_count == 1:
                raise HistoryUnavailable('历史未加载')
            return page.bubbles[-1]
        task.confirm_sent_bubble = MagicMock(side_effect=confirm)
        with patch('daily_workflow.now_shanghai', return_value=now):
            task.run_batch()
            task.run_batch()
        self.assertEqual(page.send_count, 2)
        self.assertEqual(Store(self.path).daily_send('2026-11-10', 'a')['state'], 'pending')
        self.assertEqual(Store(self.path).daily_send('2026-11-10', 'b')['state'], 'sent')

    def test_daily_push_does_not_send_if_chat_changes_during_verification(self):
        now = datetime(2026, 11, 10, 12, 0, tzinfo=SHANGHAI)
        articles = [{'id': str(i), 'url': f'https://blog.csdn.net/me/article/details/{i}',
                     'title': f'文章{i}', 'published': '2026-11-10T09:00:00+08:00', 'alias': ''}
                    for i in range(1, 7)]
        recipient = {'contact': '作者', 'session': 'author'}
        self.store.save_daily_batch('2026-11-10', articles, [recipient])
        page = FakeChatPage()
        task = DailyWorkflow(Path(self.temp.name), 'edge', 'model', 60, self.bridge)
        task.store, task.own, task.page = self.store, 'me', page
        task.open_chat = task.load_history = MagicMock()
        task.current_user = MagicMock(return_value='me')
        task.read_messages = MagicMock(return_value=[])
        def guard(current):
            if task.guard.call_count == 2:
                current.url = 'https://im.csdn.net/ichat/another'
        task.guard = MagicMock(side_effect=guard)
        with patch('daily_workflow.now_shanghai', return_value=now):
            with self.assertRaises(Uncertain):
                task.send_one('2026-11-10', recipient, articles, daily_text(articles, now))
        self.assertEqual(page.send_count, 0)
        self.assertIsNone(Store(self.path).daily_send('2026-11-10', 'author'))

    def test_daily_push_does_not_duplicate_message_arriving_during_verification(self):
        now = datetime(2026, 11, 10, 12, 0, tzinfo=SHANGHAI)
        articles = [{'id': str(i), 'url': f'https://blog.csdn.net/me/article/details/{i}',
                     'title': f'文章{i}', 'published': '2026-11-10T09:00:00+08:00', 'alias': ''}
                    for i in range(1, 7)]
        recipient = {'contact': '作者', 'session': 'author'}
        self.store.save_daily_batch('2026-11-10', articles, [recipient])
        page = FakeChatPage()
        task = DailyWorkflow(Path(self.temp.name), 'edge', 'model', 60, self.bridge)
        task.store, task.own, task.page = self.store, 'me', page
        task.open_chat = task.load_history = MagicMock()
        task.current_user = MagicMock(return_value='me')
        messages = []
        task.read_messages = MagicMock(return_value=messages)
        def guard(current):
            if task.guard.call_count == 2:
                messages.append({'own': True, 'time': '11-10 12:00', 'text': '',
                                 'links': [article['url'] for article in articles], 'delivery': 'visible'})
        task.guard = MagicMock(side_effect=guard)
        text = daily_text(articles, now)
        with patch('daily_workflow.now_shanghai', return_value=now):
            with self.assertRaises(Uncertain):
                task.send_one('2026-11-10', recipient, articles, text)
        self.assertEqual(page.send_count, 0)
        self.assertIsNone(Store(self.path).daily_send('2026-11-10', 'author'))

    def test_daily_push_does_not_send_yesterday_batch_after_verification(self):
        now = datetime(2026, 11, 10, 23, 59, tzinfo=SHANGHAI)
        articles = [{'id': str(i), 'url': f'https://blog.csdn.net/me/article/details/{i}',
                     'title': f'文章{i}', 'published': '2026-11-10T09:00:00+08:00', 'alias': ''}
                    for i in range(1, 7)]
        recipient = {'contact': '作者', 'session': 'author'}
        self.store.save_daily_batch('2026-11-10', articles, [recipient])
        page = FakeChatPage()
        task = DailyWorkflow(Path(self.temp.name), 'edge', 'model', 60, self.bridge)
        task.store, task.own, task.page = self.store, 'me', page
        task.open_chat = task.load_history = task.guard = MagicMock()
        task.current_user = MagicMock(return_value='me')
        task.read_messages = MagicMock(return_value=[])
        with patch('daily_workflow.now_shanghai', side_effect=[now, now, now + timedelta(minutes=2)]):
            with self.assertRaises(Uncertain):
                task.send_one('2026-11-10', recipient, articles, daily_text(articles, now))
        self.assertEqual(page.send_count, 0)
        self.assertIsNone(Store(self.path).daily_send('2026-11-10', 'author'))


if __name__ == '__main__':
    unittest.main()
