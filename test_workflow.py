import json
import shutil
import subprocess
import threading
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

from core import Batch, Store, batches_from_messages, receipt_with_links, reciprocal_parts
from workflow import InteractionPaused, ArticleUnconfirmed, BrowserError, BrowserTimeout, CandidateUnavailable, CommentListUnconfirmed, DeliveryUnconfirmed, HistoryUnavailable, LOCAL_COMMENT, Stopped, Uncertain, Workflow, normalize_cdp_endpoint, chat_preview_hash


class WorkflowTests(unittest.TestCase):
    def make_workflow(self):
        bridge = MagicMock()
        bridge.stop = threading.Event()
        bridge.start = threading.Event()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        workflow = Workflow(Path(directory.name), 'edge', 'gpt-6-luna', 120, bridge)
        workflow.store = MagicMock()
        workflow.store.wait_seconds.return_value = 0
        workflow.store.last_comment_attempt.return_value = 0
        workflow.store.long_messages.return_value = []
        workflow.store.return_article_checks.return_value = {}
        workflow.own = 'me'
        workflow.contact_matches = MagicMock(return_value=True)
        return workflow

    def test_comment_too_fast_is_treated_as_platform_limit(self):
        workflow = self.make_workflow()
        workflow.verification_visible = MagicMock(return_value=False)
        page = MagicMock()
        page.locator.return_value.all_text_contents.return_value = ['评论太快了，请稍等一下']
        with self.assertRaisesRegex(Uncertain, '平台提示操作受限'):
            workflow.guard(page)
        workflow.bridge.wait_user.assert_not_called()

    def test_platform_signals_are_logged_with_structured_details_and_deduplicated(self):
        workflow = self.make_workflow()
        page = MagicMock()
        page.url = "https://blog.csdn.net/author/article/details/123?private=omit"
        workflow.research_action(page, "提交评论")
        workflow.record_platform_signal(page, "评论提交被拒绝", status=429)
        workflow.record_platform_signal(page, "评论提交被拒绝", status=429)
        rows = [json.loads(line) for line in
                (workflow.root / "滑块研究记录.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual([row["event"] for row in rows], ["操作尝试", "平台限制"])
        signal = rows[-1]
        self.assertEqual(signal["http_status"], 429)
        self.assertEqual(signal["article_id"], "123")
        self.assertEqual(signal["last_action"], "提交评论")
        self.assertEqual(signal["page_host"], "blog.csdn.net")
        self.assertNotIn("private", str(signal))

    def test_ssl_protocol_error_is_logged_as_suspected_for_failed_navigation_and_reload(self):
        workflow = self.make_workflow()
        workflow.guard_navigation = MagicMock(return_value=False)
        url = "https://blog.csdn.net/author/article/details/123?private=omit"
        page = MagicMock()
        page.url = "about:blank"
        page.goto.side_effect = BrowserError("Page.goto: net::ERR_SSL_PROTOCOL_ERROR")
        with self.assertRaisesRegex(BrowserError, "ERR_SSL_PROTOCOL_ERROR"):
            workflow.goto_checked(page, url, "文章")
        workflow.guard_navigation.assert_not_called()
        page.url = url
        page.reload.side_effect = BrowserError("Page.reload: net::ERR_SSL_PROTOCOL_ERROR")
        with self.assertRaisesRegex(Uncertain, "页面重载失败"):
            workflow.reload_checked(page, "文章")
        rows = [json.loads(line) for line in
                (workflow.root / "滑块研究记录.jsonl").read_text(encoding="utf-8").splitlines()]
        signals = [row for row in rows if row["event"] == "疑似风控"]
        self.assertEqual([row["last_action"] for row in signals], ["打开页面", "刷新页面"])
        for signal in signals:
            self.assertEqual(signal["article_id"], "123")
            self.assertEqual(signal["page_host"], "blog.csdn.net")
            self.assertEqual(signal["browser_error"], "ERR_SSL_PROTOCOL_ERROR")
            self.assertIsNone(signal["http_status"])
            self.assertNotIn("private", str(signal))

    def test_navigation_guard_retries_destroyed_context_without_skipping_guard(self):
        workflow = self.make_workflow()
        workflow.guard = MagicMock(side_effect=[BrowserError('Execution context was destroyed'), False])
        page = MagicMock()
        self.assertFalse(workflow.guard_navigation(page, MagicMock(status=200)))
        self.assertEqual(workflow.guard.call_count, 2)
        page.wait_for_timeout.assert_called_once_with(500)

    def test_navigation_guard_does_not_retry_other_browser_errors(self):
        workflow = self.make_workflow()
        workflow.guard = MagicMock(side_effect=BrowserError('Target page has been closed'))
        page = MagicMock()
        with self.assertRaises(BrowserError):
            workflow.guard_navigation(page, MagicMock(status=200))
        page.wait_for_timeout.assert_not_called()

    def test_open_chat_brings_message_tab_forward_before_click(self):
        workflow = self.make_workflow()
        workflow.page = MagicMock()
        workflow.guard = MagicMock()
        workflow.research_action = MagicMock()
        order = []
        workflow.page.bring_to_front.side_effect = lambda: order.append('front')
        workflow.page.locator.return_value.filter.return_value.count.return_value = 1
        workflow.page.locator.return_value.filter.return_value.click.side_effect = lambda **kw: order.append('click')
        workflow.open_chat('作者')
        self.assertEqual(order, ['front', 'click'])

    def test_open_chat_loads_more_contacts_when_name_is_missing(self):
        workflow = self.make_workflow()
        workflow.page = MagicMock()
        workflow.guard = workflow.research_action = MagicMock()
        target, panel = MagicMock(), MagicMock()
        target.count.side_effect = [0, 1]
        panel.count.return_value = 1
        workflow.page.locator.side_effect = lambda selector: panel if selector == '.chatListMenu .__panel' else MagicMock(filter=lambda **kw: target)
        workflow.open_chat('作者')
        panel.first.evaluate.assert_called_once()
        target.click.assert_called_once_with(timeout=10000)

    def test_unopenable_contact_can_be_skipped_without_sending(self):
        workflow = self.make_workflow()
        workflow.page = MagicMock()
        workflow.page.is_closed.return_value = False
        workflow.open_chat = MagicMock(side_effect=BrowserError('locator failed'))
        workflow.guard = MagicMock()
        self.assertFalse(workflow.open_chat_or_skip('作者'))
        workflow.guard.assert_called_once_with(workflow.page)
        workflow.store.record_receipts.assert_not_called()

    def test_unloaded_chat_can_be_skipped_without_sending(self):
        from workflow import HistoryUnavailable
        workflow = self.make_workflow()
        workflow.open_chat = MagicMock(side_effect=HistoryUnavailable('聊天尚未加载完成'))
        workflow.guard = MagicMock()
        self.assertFalse(workflow.open_chat_or_skip('作者'))
        workflow.guard.assert_called_once_with(workflow.page)
        workflow.store.record_receipts.assert_not_called()

    def test_pending_receipt_skips_other_batches_for_same_session(self):
        workflow = self.make_workflow()
        workflow.current_batches = MagicMock(return_value=[
            {'key': 'pending', 'contact': '作者', 'session': 'uid', 'urls': '[]', 'receipt_state': 'pending'},
            {'key': 'other', 'contact': '作者', 'session': 'uid', 'urls': '[]', 'receipt_state': 'none'},
        ])
        workflow.page = MagicMock()
        workflow.page.url = 'https://im.csdn.net/ichat/uid'
        workflow.open_chat = workflow.load_history = MagicMock()
        workflow.read_messages = MagicMock(return_value=[])
        workflow.return_articles = MagicMock()
        workflow.receipts()
        workflow.store.record_receipts.assert_not_called()
        workflow.return_articles.assert_not_called()

    def test_history_loading_waits_for_delayed_panel(self):
        workflow = self.make_workflow()
        workflow.guard = MagicMock()
        workflow.read_messages = MagicMock(return_value=[])
        workflow.page = MagicMock()
        workflow.page.url = 'https://im.csdn.net/ichat/uid'
        panel, messages = MagicMock(), MagicMock()
        panel.count.return_value = 0
        panel.evaluate.return_value = 100
        messages.count.return_value = 0
        workflow.page.locator.side_effect = lambda selector: panel if selector == '.historyMenu .__panel' else messages
        workflow.load_history()
        panel.first.wait_for.assert_called_once_with(state='attached', timeout=10000)

    def test_unavailable_history_is_skipped_without_sending(self):
        workflow = self.make_workflow()
        workflow.page = MagicMock()
        workflow.guard = MagicMock()
        workflow.load_history = MagicMock(side_effect=HistoryUnavailable('历史暂不可用'))
        self.assertFalse(workflow.load_history_or_skip('作者'))
        workflow.store.record_receipts.assert_not_called()

    def test_message_limit_is_cleared_by_later_incoming_message(self):
        notice = {'own': False, 'time': '对方尚未回复你，你只能发送1条消息', 'text': ''}
        self.assertTrue(Workflow.message_limit_active([notice]))
        self.assertFalse(Workflow.message_limit_active([notice, {'own': False, 'time': '', 'text': '收到'}]))

    def test_limited_pending_receipt_is_skipped_without_resending(self):
        workflow = self.make_workflow()
        workflow.current_batches = MagicMock(return_value=[{
            'key': 'k', 'contact': '作者', 'session': 'uid',
            'urls': '[["1", "https://blog.csdn.net/a/article/details/1"]]', 'receipt_state': 'pending',
        }])
        workflow.page = MagicMock()
        workflow.page.url = 'https://im.csdn.net/ichat/uid'
        workflow.open_chat = workflow.load_history = MagicMock()
        workflow.read_messages = MagicMock(return_value=[{'own': False, 'time': '对方尚未回复你，你只能发送1条消息', 'text': ''}])
        workflow.receipts()
        workflow.store.record_receipts.assert_not_called()

    def test_limited_pending_long_message_is_preserved_without_resending(self):
        workflow = self.make_workflow()
        workflow.page = MagicMock()
        workflow.page.url = 'https://im.csdn.net/ichat/uid'
        workflow.open_chat = workflow.load_history = MagicMock()
        workflow.current_user = MagicMock(return_value='me')
        workflow.read_messages = MagicMock(return_value=[{'own': False, 'time': '对方尚未回复你，你只能发送1条消息', 'text': ''}])
        workflow.current_batches = MagicMock(return_value=[{
            'key': 'k', 'contact': '作者', 'session': 'uid',
            'urls': '[["1", "https://blog.csdn.net/a/article/details/1"]]', 'receipt_state': 'pending',
        }])
        workflow.store.articles.return_value = [{'id': '1', 'comment_state': 'confirmed', 'comment_id': 'c1', 'liked': 1, 'collected': 1}]
        workflow.store.source_ownership.return_value = {('k', '1'): 'own'}
        workflow.store.long_messages.return_value = [{
            'id': 'plan', 'kind': 'receipt', 'state': 'pending', 'part': 0,
            'contact': '作者', 'session': 'uid', 'parts': ['13'], 'keys': ['k'], 'before_count': 0,
        }]
        workflow.resume_long_messages()
        workflow.store.finish_long_part.assert_not_called()
        workflow.store.start_long_part.assert_not_called()
        workflow.page.locator.assert_not_called()

    def test_long_plan_defers_incomplete_pagination_and_reconciles_other_plan(self):
        workflow = self.make_workflow()
        workflow.context = MagicMock()
        workflow.page = MagicMock()
        workflow.guard = MagicMock()
        workflow.current_user = MagicMock(return_value='me')

        def open_chat(contact, session=None):
            workflow.page.url = 'https://im.csdn.net/ichat/' + (session or contact)

        workflow.open_chat = MagicMock(side_effect=open_chat)
        workflow.load_history = MagicMock()
        source = 'https://blog.csdn.net/first/article/details/1'
        own = 'https://blog.csdn.net/me/article/details/99'
        other_source = 'https://blog.csdn.net/second/article/details/2'
        workflow.return_publications.add('99')
        workflow.current_batches = MagicMock(return_value=[
            {'key': contact, 'contact': contact, 'session': contact,
             'urls': json.dumps([[str(i), url]])}
            for i, (contact, url) in enumerate([('first', source), ('second', other_source)], 1)
        ])
        workflow.store.articles.return_value = [
            {'id': article_id, 'comment_state': 'confirmed', 'comment_id': 'c', 'liked': 1, 'collected': 1}
            for article_id in ('1', '2')
        ]
        workflow.store.source_ownership.return_value = {('first', '1'): 'own', ('second', '2'): 'own'}
        workflow.read_messages = MagicMock(side_effect=lambda: [] if workflow.page.url.endswith('/first') else [
            {'own': True, 'text': other_source, 'links': [other_source], 'delivery': 'visible'},
            {'own': False, 'text': '收到，已回访', 'links': [], 'delivery': ''},
        ])
        history_hash = workflow.history_hash([])
        plans = [
            {'id': 1, 'kind': 'receipt', 'state': 'ready', 'part': 0, 'contact': 'first', 'session': 'first',
             'parts': [f'{source}\n{own}'], 'keys': ['first'], 'before_count': -1, 'history_hash': history_hash},
            {'id': 2, 'kind': 'receipt', 'state': 'pending', 'part': 0, 'contact': 'second', 'session': 'second',
             'parts': [other_source], 'keys': ['second'], 'before_count': 0, 'history_hash': history_hash},
        ]
        workflow.store.long_messages.side_effect = lambda: plans[:]
        workflow.store.finish_long_part.side_effect = lambda *_: plans.pop()
        workflow.context.new_page.return_value.is_closed.return_value = False
        workflow.find_comment = MagicMock(side_effect=CommentListUnconfirmed('pagination timed out'))

        with patch('daily_workflow.DailyWorkflow.verify_article', return_value={'id': '99'}) as verify:
            workflow.resume_long_messages()
            workflow.resume_long_messages()

        self.assertEqual(verify.call_count, 2)
        self.assertEqual(workflow.find_comment.call_count, 2)
        self.assertEqual([plan['state'] for plan in plans], ['ready'])
        workflow.store.start_long_part.assert_not_called()
        self.assertEqual(workflow.store.finish_long_part.call_args.args[:2], (2, 0))
        workflow.page.locator.assert_called_once_with(".active-msg-item .msg-relation")
        workflow.context.new_page.return_value.close.assert_called_once()

    def test_long_part_recovers_after_incomplete_pagination(self):
        workflow = self.make_workflow()
        workflow.context = MagicMock()
        page = workflow.context.new_page.return_value
        page.is_closed.return_value = False
        workflow.guard = MagicMock()
        workflow.find_comment = MagicMock(side_effect=[CommentListUnconfirmed('pagination timed out'), None])
        own = 'https://blog.csdn.net/me/article/details/99'
        workflow.return_publications.add('99')
        with patch('daily_workflow.DailyWorkflow.verify_article', return_value={'id': '99'}) as verify:
            workflow.verify_long_part_articles('uid', own, [])
        self.assertEqual(verify.call_count, 2)
        page.close.assert_called_once()

    def test_pending_long_plan_blocks_all_other_messages_to_same_session(self):
        workflow = self.make_workflow()
        workflow.resume_long_messages = MagicMock()
        workflow.store.long_messages.return_value = [{'session': 'uid'}]
        workflow.current_batches = MagicMock(return_value=[
            {'key': 'new', 'contact': '作者', 'session': 'uid', 'urls': '[]', 'receipt_state': 'none'},
            {'key': 'old', 'contact': '作者', 'session': 'uid', 'urls': '[]', 'receipt_state': 'sent'},
        ])
        workflow.open_chat = MagicMock()
        workflow.receipts()
        workflow.supplement_receipts()
        workflow.open_chat.assert_not_called()
        workflow.store.record_receipts.assert_not_called()
        workflow.store.record_supplements.assert_not_called()

    def test_unmatched_pending_supplement_blocks_same_session_without_blocking_scan(self):
        workflow = self.make_workflow()
        workflow.page = MagicMock()
        workflow.page.url = 'https://im.csdn.net/ichat/other'
        rows = MagicMock()
        rows.evaluate_all.return_value = [{'name': '其他人', 'relation': '好友', 'unread': True}]
        workflow.page.locator.side_effect = lambda selector: rows if selector == '.msg-item_inner' else MagicMock()
        workflow.open_chat = workflow.load_history = MagicMock()
        workflow.read_messages = MagicMock(return_value=[])
        workflow.resume_candidates = MagicMock(return_value=set())
        workflow.store.batches.return_value = [{'key': 'old', 'contact': '作者', 'session': 'UID',
            'source_time': '2026-11-09T10:00', 'receipt_state': 'sent', 'urls': '[]'}]
        workflow.store.supplements.return_value = {'old': {'state': 'pending'}}
        workflow.store.articles.return_value = []
        workflow.store.source_ownership.return_value = {}
        workflow.scan()
        self.assertEqual(workflow.unmatched_supplement_sessions, {'uid'})
        self.assertFalse(workflow.scan_finished)
        workflow.current_batches = MagicMock(return_value=[
            {'key': 'new', 'contact': '作者', 'session': 'uid', 'urls': '[]', 'receipt_state': 'none'},
            {'key': 'sent', 'contact': '作者', 'session': 'uid', 'urls': '[]', 'receipt_state': 'sent'},
        ])
        workflow.resume_long_messages = MagicMock()
        workflow.open_chat.reset_mock()
        workflow.receipts()
        workflow.supplement_receipts()
        workflow.open_chat.assert_not_called()
        workflow.store.record_receipts.assert_not_called()
        workflow.store.record_supplements.assert_not_called()

    def test_no_unread_does_not_process_unmatched_pending(self):
        workflow = self.make_workflow()
        workflow.page = MagicMock()
        workflow.page.locator.return_value.evaluate_all.return_value = []
        workflow.resume_candidates = MagicMock(return_value=set())
        workflow.store.batches.return_value = []
        workflow.store.supplements.return_value = {'orphan': {'state': 'pending'}}
        workflow.store.articles.return_value = []
        workflow.store.source_ownership.return_value = {}
        workflow.scan()
        self.assertTrue(workflow.no_unread)
        workflow.store.supplements.assert_not_called()

    def test_research_log_keeps_one_challenge_and_observed_outcomes(self):
        workflow = self.make_workflow()
        page = MagicMock()
        page.url = 'https://blog.csdn.net/author/article/details/123?secret=not-recorded'
        workflow.pages = {'123': page}
        workflow.checkpoint_report = MagicMock()
        workflow.verification_visible = MagicMock(side_effect=[True, True, True, False, False])
        page.locator.return_value.all_text_contents.return_value = []
        page.locator.return_value.filter.return_value.filter.return_value.count.return_value = 0

        workflow.research_action(page, '点赞')
        self.assertTrue(workflow.guard(page))

        records = [json.loads(line) for line in (workflow.root / '滑块研究记录.jsonl').read_text(encoding='utf-8').splitlines()]
        self.assertEqual([row['event'] for row in records], ['操作尝试', '检测到验证', '确认后仍显示', '验证提示消失'])
        workflow.bridge.wait_user.assert_called_once()
        self.assertTrue(all(row['article_id'] == '123' and row['last_action'] == '点赞' for row in records))
        self.assertTrue(all(row['browser_connection'] == '助手独立配置' for row in records))
        self.assertTrue(all(row['time'].endswith('+08:00') for row in records))
        self.assertEqual(len({row['challenge'] for row in records[1:]}), 1)
        self.assertNotIn('secret', json.dumps(records))

    def test_research_log_preserves_interrupted_challenge(self):
        workflow = self.make_workflow()
        page = MagicMock()
        page.url = 'about:blank'
        workflow.checkpoint_report = MagicMock()
        workflow.verification_visible = MagicMock(return_value=True)
        workflow.bridge.wait_user.side_effect = Stopped()

        with self.assertRaises(Stopped):
            workflow.guard(page)

        records = [json.loads(line) for line in (workflow.root / '滑块研究记录.jsonl').read_text(encoding='utf-8').splitlines()]
        self.assertEqual([row['event'] for row in records], ['检测到验证', '核验中断'])
        self.assertEqual(records[0]['challenge'], records[1]['challenge'])
        self.assertIsNone(records[0]['article_id'])

    def test_stop_while_waiting_for_verified_page_preserves_checkpoint(self):
        workflow = self.make_workflow()
        workflow.checkpoint_report = MagicMock()
        workflow.verification_visible = MagicMock(return_value=True)
        workflow.bridge.status.side_effect = lambda _: workflow.bridge.stop.set()
        with self.assertRaises(Stopped):
            workflow.guard(MagicMock())
        workflow.bridge.wait_user.assert_called_once()
        self.assertEqual(workflow.task_state, '等待手动验证')
        records = (workflow.root / '滑块研究记录.jsonl').read_text(encoding='utf-8').splitlines()
        self.assertEqual([json.loads(row)['event'] for row in records], ['检测到验证', '确认后仍显示', '核验中断'])

    def test_research_log_write_failure_is_reported(self):
        workflow = self.make_workflow()
        page = MagicMock()
        with patch.object(Path, 'open', side_effect=OSError('disk unavailable')):
            workflow.research_action(page, '点赞')
        workflow.bridge.log.assert_called_once_with('滑块研究记录写入失败；互动状态仍按页面核验。')

    def test_research_navigation_records_target_not_previous_article(self):
        workflow = self.make_workflow()
        page = MagicMock()
        page.url = 'https://blog.csdn.net/author/article/details/11'
        workflow.guard_navigation = MagicMock(return_value=False)
        workflow.goto_checked(page, 'https://blog.csdn.net/author/article/details/22', '文章')
        workflow.research_event(page, '检测到验证', challenge='one')
        records = [json.loads(line) for line in (workflow.root / '滑块研究记录.jsonl').read_text(encoding='utf-8').splitlines()]
        self.assertEqual([row['article_id'] for row in records], ['22', '22'])

    def test_read_only_audit_stops_after_scan(self):
        workflow = self.make_workflow()
        workflow.audit_only = True
        workflow.scan = MagicMock()
        workflow.apply_manual_handoff = MagicMock()
        workflow.open_articles = MagicMock()
        workflow.collect_article = MagicMock()
        workflow.comments = MagicMock()
        workflow.receipts = MagicMock()
        workflow.supplement_receipts = MagicMock()
        workflow.log_summary = MagicMock()
        workflow.log = MagicMock()
        workflow.execute()
        workflow.scan.assert_called_once()
        workflow.apply_manual_handoff.assert_not_called()
        workflow.open_articles.assert_not_called()
        workflow.collect_article.assert_not_called()
        workflow.comments.assert_not_called()
        workflow.receipts.assert_not_called()
        workflow.supplement_receipts.assert_not_called()
        workflow.log_summary.assert_called_once()

    def test_cdp_endpoint_accepts_loopback_and_rejects_remote_hosts(self):
        self.assertEqual(normalize_cdp_endpoint(' ChromeDriver '), 'chromedriver')
        self.assertEqual(normalize_cdp_endpoint('chrome'), 'chrome')
        self.assertEqual(normalize_cdp_endpoint(' Chrome '), 'chrome')
        self.assertEqual(normalize_cdp_endpoint(' http://localhost:9222/ '), 'http://localhost:9222')
        self.assertEqual(normalize_cdp_endpoint('http://[::1]:9222'), 'http://[::1]:9222')
        for endpoint in ('http://192.168.1.4:9222', 'http://user@127.0.0.1:9222', 'http://127.0.0.1:9222/json'):
            with self.subTest(endpoint=endpoint), self.assertRaises(ValueError):
                normalize_cdp_endpoint(endpoint)

    def test_chrome_run_attaches_without_navigating_existing_tabs_or_closing_browser(self):
        with tempfile.TemporaryDirectory() as directory:
            bridge = MagicMock()
            bridge.start = threading.Event()
            bridge.start.set()
            bridge.stop = threading.Event()
            workflow = Workflow(Path(directory), 'chrome', 'model', 120, bridge, audit_only=True,
                                cdp_url='http://127.0.0.1:9222')
            page = MagicMock()
            existing_page = MagicMock()
            context = MagicMock()
            context.pages = [existing_page]
            context.new_page.return_value = page
            connected = MagicMock(contexts=[context])
            playwright = MagicMock()
            playwright.chromium.connect_over_cdp.return_value = connected
            manager = MagicMock()
            manager.__enter__.return_value = playwright
            workflow.guard = MagicMock()
            workflow.current_user = MagicMock(return_value='me')
            workflow.execute = MagicMock(side_effect=bridge.stop.set)
            workflow.probe_comment_mode = MagicMock()
            workflow.checkpoint_report = MagicMock()
            with patch('workflow.sync_playwright', return_value=manager):
                workflow.run()
            playwright.chromium.connect_over_cdp.assert_called_once_with('http://127.0.0.1:9222', timeout=120000, no_defaults=True)
            playwright.chromium.launch_persistent_context.assert_not_called()
            context.new_page.assert_called_once()
            existing_page.goto.assert_not_called()
            context.close.assert_not_called()

    def test_chrome_connection_failure_does_not_fall_back_to_independent_browser(self):
        bridge = MagicMock()
        bridge.start = threading.Event()
        bridge.stop = threading.Event()
        workflow = Workflow(Path('.'), 'chrome', 'model', 120, bridge, audit_only=True)
        playwright = MagicMock()
        playwright.chromium.connect_over_cdp.side_effect = BrowserError('404')
        manager = MagicMock()
        manager.__enter__.return_value = playwright
        with patch('workflow.sync_playwright', return_value=manager), patch('workflow.os.startfile'), patch.object(Path, 'is_file', return_value=True):
            workflow.run()
        playwright.chromium.launch_persistent_context.assert_not_called()
        self.assertIn('不会另开独立浏览器', bridge.wait_user.call_args.args[1])

    def test_default_connection_opens_local_chrome_before_attaching(self):
        workflow = self.make_workflow()
        workflow.browser = 'chrome'
        workflow.bridge.start.set()
        workflow.guard = MagicMock()
        workflow.current_user = MagicMock(return_value='me')
        workflow.execute = MagicMock(side_effect=workflow.bridge.stop.set)
        workflow.probe_comment_mode = MagicMock()
        workflow.checkpoint_report = MagicMock()
        context = MagicMock()
        playwright = MagicMock()
        playwright.chromium.connect_over_cdp.return_value = MagicMock(contexts=[context])
        manager = MagicMock()
        manager.__enter__.return_value = playwright
        with patch('workflow.sync_playwright', return_value=manager), patch('workflow.os.startfile') as startfile, patch.object(Path, 'is_file', return_value=True):
            workflow.run()
        self.assertEqual(startfile.call_count, 1)
        self.assertEqual(startfile.call_args.args[0].name, 'chrome.exe')
        playwright.chromium.connect_over_cdp.assert_called_once_with('chrome', timeout=120000, no_defaults=True)
        context.close.assert_not_called()

    def test_browser_error_reports_safe_cause_without_claiming_network_failure(self):
        workflow = self.make_workflow()
        workflow.browser = 'chrome'
        workflow.bridge.start.set()
        workflow.guard = MagicMock()
        workflow.current_user = MagicMock(return_value='me')
        workflow.execute = MagicMock(side_effect=BrowserError(
            'Page.evaluate: Execution context was destroyed, most likely because of a navigation. token=SECRET'))
        workflow.checkpoint_report = MagicMock()
        context = MagicMock()
        playwright = MagicMock()
        playwright.chromium.connect_over_cdp.return_value = MagicMock(contexts=[context])
        manager = MagicMock()
        manager.__enter__.return_value = playwright
        with patch('workflow.sync_playwright', return_value=manager), patch('workflow.OpenAI'), patch('workflow.os.startfile'), patch.object(Path, 'is_file', return_value=True):
            workflow.run()
        detail = workflow.bridge.wait_user.call_args.args[1]
        self.assertIn('页面上下文变化', detail)
        self.assertNotIn('网络', detail)
        self.assertNotIn('SECRET', detail)
        logs = '\n'.join(str(call.args[0]) for call in workflow.bridge.log.call_args_list)
        self.assertIn('页面上下文变化', logs)
        self.assertNotIn('SECRET', logs)

    def test_long_part_checks_duplicate_and_recipient_comment_before_sending(self):
        workflow = self.make_workflow()
        workflow.context = MagicMock()
        link = 'https://blog.csdn.net/me/article/details/99'
        text = '续上，期待您的回访！\n【1】' + link
        workflow.return_publications.add('99')
        with self.assertRaises(Uncertain):
            workflow.verify_long_part_articles('uid', text, [{'own': True, 'text': link, 'links': [link]}])
        workflow.context.new_page.assert_not_called()
        workflow.find_comment = MagicMock(return_value={'id': 'already-commented'})
        with patch('daily_workflow.DailyWorkflow.verify_article', return_value={'id': '99'}):
            with self.assertRaises(Uncertain):
                workflow.verify_long_part_articles('uid', text, [])
            workflow.context.new_page.return_value.close.assert_not_called()
            workflow.find_comment.return_value = None
            workflow.verify_long_part_articles('uid', text, [])
            workflow.context.new_page.return_value.close.assert_called_once()

    def test_long_part_accepts_only_verified_source_links_without_rechecking_them(self):
        workflow = self.make_workflow()
        workflow.context = MagicMock()
        source = 'https://blog.csdn.net/author/article/details/1'
        workflow.verify_long_part_articles('uid', source, [{'own': True, 'text': source, 'links': [source]}], {source})
        workflow.context.new_page.assert_not_called()
        workflow.find_comment = MagicMock(return_value=None)
        workflow.return_publications.add('1')
        with patch('daily_workflow.DailyWorkflow.verify_article', return_value=None):
            with self.assertRaises(Uncertain):
                workflow.verify_long_part_articles('uid', source, [], set())

    def test_receipt_source_requires_known_share_date(self):
        workflow = self.make_workflow()
        batch = {'key': 'k', 'source_time': 'unknown', 'urls': '[["1", "https://blog.csdn.net/a/article/details/1"]]'}
        articles = {'1': {'comment_state': 'confirmed', 'comment_id': 'c1'}}
        from workflow import CandidateUnavailable
        with self.assertRaises(CandidateUnavailable):
            workflow.receipt_sources([batch], articles, {('k', '1'): 'own'})

    def test_pending_or_disappeared_bubble_is_a_local_delivery_issue(self):
        workflow = self.make_workflow()
        workflow.page = MagicMock()
        workflow.guard = MagicMock()
        locator = MagicMock()
        locator.last.evaluate.return_value = {'pending': True}
        with patch('workflow.time.monotonic', side_effect=[0, 1, 11]):
            with self.assertRaises(DeliveryUnconfirmed):
                workflow.read_sent_bubble(locator)
        locator.last.evaluate.side_effect = BrowserTimeout('detached')
        with self.assertRaises(DeliveryUnconfirmed):
            workflow.read_sent_bubble(locator)
        workflow.guard.side_effect = Uncertain('需要验证')
        with self.assertRaisesRegex(Uncertain, '需要验证') as caught:
            workflow.read_sent_bubble(locator)
        self.assertNotIsInstance(caught.exception, DeliveryUnconfirmed)

    def test_history_and_new_bubbles_use_the_same_delivery_checks(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('Node.js is unavailable for offline JavaScript check')
        workflow = self.make_workflow()
        workflow.page = MagicMock()
        workflow.guard = MagicMock()
        workflow.read_messages()
        history_script = workflow.page.locator.return_value.evaluate_all.call_args.args[0]
        locator = MagicMock()
        locator.last.evaluate.return_value = {'text': '13', 'links': [], 'failed': False, 'pending': False}
        workflow.read_sent_bubble(locator)
        bubble_script = locator.last.evaluate.call_args.args[0]
        runner = r"""
          let raw = '';
          process.stdin.setEncoding('utf8');
          process.stdin.on('data', s => raw += s);
          process.stdin.on('end', () => {
            const scripts = JSON.parse(raw);
            global.getComputedStyle = n => ({visibility: n.visibility});
            function message(state, own = true) {
              const marker = {visibility: state === 'hidden_failed' ? 'hidden' : 'visible', getClientRects: () => [{}]};
              const content = {innerText: '13', querySelectorAll: () => [], closest: () => item};
              const item = {
                classList: {contains: name => own && name === 'msg-item-right'},
                querySelector: name => name.includes('system-prompt') ? null : content,
                querySelectorAll: name => {
                  if (name === '.text-box .msg a') return [];
                  if (name.includes('[class*="fail"]')) return state.includes('failed') ? [marker] : [];
                  if (name.includes('[class*="sending"]')) return state === 'pending' ? [marker] : [];
                  return [];
                }
              };
              return {item, content};
            }
            const items = ['failed', 'pending', 'visible', 'hidden_failed'].map(s => message(s));
            const scan = eval('(' + scripts.history + ')');
            const bubble = eval('(' + scripts.bubble + ')');
            console.log(JSON.stringify({history: scan(items.map(x => x.item)).map(x => x.delivery),
              bubbles: items.map(x => { const b = bubble(x.content); return [b.failed, b.pending]; })}));
          });
        """
        result = subprocess.run([node, '-e', runner], input=json.dumps({'history': history_script, 'bubble': bubble_script}),
                                text=True, encoding='utf-8', capture_output=True, check=True)
        output = json.loads(result.stdout)
        self.assertEqual(output['history'], ['failed', 'pending', 'visible', 'visible'])
        self.assertEqual(output['bubbles'], [[True, False], [False, True], [False, False], [False, False]])

    def test_sent_message_is_rechecked_after_reload(self):
        workflow = self.make_workflow()
        workflow.page = MagicMock()
        workflow.page.url = 'https://im.csdn.net/ichat/uid'
        workflow.current_user = MagicMock(return_value='me')
        workflow.reload_checked = MagicMock()
        workflow.load_history = MagicMock()
        workflow.read_sent_bubble = MagicMock(side_effect=[{'failed': False}, {'failed': True}])
        locator = MagicMock()
        locator.count.return_value = 1
        self.assertTrue(workflow.confirm_sent_bubble(locator, 'uid', 0)['failed'])
        workflow.reload_checked.assert_called_once()
        self.assertEqual(workflow.read_sent_bubble.call_count, 2)
        locator.count.return_value = 0
        workflow.read_sent_bubble = MagicMock(return_value={'failed': False})
        with self.assertRaises(Uncertain):
            workflow.confirm_sent_bubble(locator, 'uid', 0)

    def test_sent_message_recovers_original_chat_after_refresh_restores_another_chat(self):
        workflow = self.make_workflow()
        workflow.page = MagicMock()
        workflow.page.url = 'https://im.csdn.net/ichat/other?mode=frame'
        workflow.current_user = MagicMock(return_value='me')
        workflow.reload_checked = MagicMock()
        workflow.load_history = MagicMock()
        workflow.read_sent_bubble = MagicMock(return_value={'failed': False})
        locator = MagicMock()
        locator.count.return_value = 1

        def reopen(_, session):
            workflow.page.url = f'https://im.csdn.net/ichat/{session}?mode=frame'
            return True

        workflow.open_chat_or_skip = MagicMock(side_effect=reopen)
        self.assertEqual(workflow.confirm_sent_bubble(locator, 'uid', 0, '作者'), {'failed': False})
        workflow.open_chat_or_skip.assert_called_once_with('作者', 'uid')
        workflow.load_history.assert_called_once()
        workflow.page.locator.assert_not_called()

    def test_sent_message_with_unrestored_chat_stays_pending_and_distinguishes_changed_account(self):
        workflow = self.make_workflow()
        workflow.page = MagicMock()
        workflow.page.url = 'https://im.csdn.net/ichat/other'
        workflow.current_user = MagicMock(return_value='me')
        workflow.reload_checked = MagicMock()
        workflow.load_history = MagicMock()
        workflow.read_sent_bubble = MagicMock(return_value={'failed': False})
        workflow.open_chat_or_skip = MagicMock(return_value=True)
        with self.assertRaisesRegex(DeliveryUnconfirmed, '会话地址未恢复'):
            workflow.confirm_sent_bubble(MagicMock(), 'uid', 0, '作者')
        workflow.load_history.assert_not_called()
        workflow.open_chat_or_skip.reset_mock()
        workflow.current_user.return_value = 'different_account'
        with self.assertRaisesRegex(Uncertain, '登录账号与任务账号不一致') as caught:
            workflow.confirm_sent_bubble(MagicMock(), 'uid', 0, '作者')
        self.assertNotIsInstance(caught.exception, DeliveryUnconfirmed)
        workflow.open_chat_or_skip.assert_not_called()

    def test_send_target_requires_same_account_session_and_unchanged_draft(self):
        workflow = self.make_workflow()
        workflow.page = MagicMock()
        workflow.page.url = 'https://im.csdn.net/ichat/uid'
        workflow.guard = MagicMock()
        workflow.current_user = MagicMock(return_value='me')
        workflow.read_messages = MagicMock(return_value=[])
        editor = MagicMock()
        editor.is_enabled.return_value = True
        editor.input_value.return_value = '正文'
        history = workflow.history_snapshot([])
        workflow.verify_send_target(editor, 'uid', '正文', history)
        workflow.current_user.return_value = 'another'
        with self.assertRaises(Uncertain):
            workflow.verify_send_target(editor, 'uid', '正文', history)
        workflow.current_user.return_value = 'me'
        editor.input_value.return_value = '已改动'
        with self.assertRaises(Uncertain):
            workflow.verify_send_target(editor, 'uid', '正文', history)
        editor.input_value.return_value = '正文'
        editor.is_enabled.return_value = False
        with self.assertRaises(Uncertain):
            workflow.verify_send_target(editor, 'uid', '正文', history)
        editor.is_enabled.return_value = True
        workflow.read_messages.return_value = [{'own': False, 'text': '新消息'}]
        with self.assertRaises(Uncertain):
            workflow.verify_send_target(editor, 'uid', '正文', history)
        workflow.read_messages.return_value = []
        workflow.contact_matches.return_value = False
        with self.assertRaises(Uncertain):
            workflow.verify_send_target(editor, 'uid', '正文', history, '作者')
        workflow.contact_matches.return_value = True
        workflow.read_messages.return_value = [{'own': False, 'text': '链接', 'participants': [['other', 'me']]}]
        with self.assertRaises(Uncertain):
            workflow.verify_send_target(editor, 'uid', '正文', workflow.history_snapshot(workflow.read_messages()), '作者')
        workflow.read_messages.return_value = []
        workflow.bridge.stop.set()
        with self.assertRaises(Stopped):
            workflow.verify_send_target(editor, 'uid', '正文', history)

    def test_history_participants_match_current_session_case_insensitively(self):
        matching = [{'own': False, 'participants': [['COLLINSXU', 'ME']]},
                    {'own': True, 'participants': [['me', 'collinsxu']]}]
        self.assertTrue(Workflow.history_matches_session(matching, 'me', 'collinsxu'))
        matching[0]['participants'] = [['other', 'me']]
        self.assertFalse(Workflow.history_matches_session(matching, 'me', 'collinsxu'))

    def test_return_article_waits_three_seconds_from_previous_check(self):
        workflow = self.make_workflow()
        workflow.last_return_check = 100
        workflow.find_comment = MagicMock(return_value=None)
        page = MagicMock()
        with (
            patch("workflow.time.monotonic", side_effect=[101, 104]),
            patch.object(workflow.bridge.stop, "wait", return_value=False) as wait,
            patch("daily_workflow.DailyWorkflow.verify_article", return_value={"id": "2"}),
        ):
            self.assertTrue(workflow.check_return_article(
                page, "2", "author", "https://blog.csdn.net/me/article/details/2"))
        wait.assert_called_once_with(2)
        self.assertEqual(workflow.last_return_check, 104)

    def test_return_articles_exclude_previously_sent_and_commented_items(self):
        workflow = self.make_workflow()
        workflow.context = MagicMock()
        workflow.find_comment = MagicMock(side_effect=[{'id': 'old'}, None])
        candidates = {str(i): {'href': f'https://blog.csdn.net/me/article/details/{i}', 'pinned': False}
                      for i in range(1, 4)}
        workflow.return_publications.update(candidates)
        messages = [{'own': True, 'text': 'https://blog.csdn.net/me/article/details/1', 'links': []}]
        with patch('daily_workflow.DailyWorkflow.candidate_urls', return_value=(candidates, True)), \
             patch('daily_workflow.DailyWorkflow.verify_article', side_effect=lambda task, page, item: {'id': item, 'url': candidates[item]['href']}):
            self.assertEqual(workflow.return_articles('friend', 1, messages), ['https://blog.csdn.net/me/article/details/3'])
        self.assertEqual(workflow.find_comment.call_count, 2)

    def test_return_articles_prefer_follower_visible_for_the_matched_friend(self):
        workflow = self.make_workflow()
        workflow.context = MagicMock()
        workflow.page = MagicMock()
        workflow.page.url = 'https://im.csdn.net/ichat/friend'
        badge = workflow.page.locator.return_value
        badge.count.return_value = 1
        badge.inner_text.return_value = '好友'
        public = 'https://blog.csdn.net/me/article/details/1'
        follower = 'https://blog.csdn.net/me/article/details/2'
        workflow.return_publications.update(('1', '2'))
        workflow.follower_return_candidates = MagicMock(return_value={'2': {'href': follower, 'zeroComments': True}})
        workflow.store.return_article_checks.return_value = {'1': {'url': public, 'eligible': True}}
        workflow.find_comment = MagicMock(return_value=None)
        with patch('daily_workflow.DailyWorkflow.verify_article', return_value={'id': '2', 'follower_only': True}) as verify:
            self.assertEqual(workflow.return_articles('friend', 1, []), [follower])
        verify.assert_called_once_with(workflow, workflow.context.new_page.return_value, '2', allow_followers=True)
        workflow.store.save_return_article_check.assert_called_once_with('2', 'friend', follower, True, follower_only=True)
        workflow.follower_return_candidates.reset_mock()
        badge.inner_text.return_value = '陌生人'
        workflow.store.return_article_checks.return_value['2'] = {'url': follower, 'eligible': True, 'follower_only': True}
        self.assertEqual(workflow.return_articles('friend', 1, []), [public])
        workflow.follower_return_candidates.assert_not_called()

    def test_return_articles_pause_if_not_enough_verified_candidates(self):
        workflow = self.make_workflow()
        workflow.context = MagicMock()
        workflow.find_comment = MagicMock(return_value={'id': 'old'})
        candidates = {'1': {'href': 'https://blog.csdn.net/me/article/details/1', 'pinned': False}}
        workflow.return_publications.update(candidates)
        with patch('daily_workflow.DailyWorkflow.candidate_urls', return_value=(candidates, True)), \
             patch('daily_workflow.DailyWorkflow.verify_article', return_value={'id': '1', 'url': candidates['1']['href']}):
            with self.assertRaises(Uncertain):
                workflow.return_articles('friend', 1, [])
        workflow.context.new_page.return_value.close.assert_called_once()

    def test_return_articles_skips_comment_panel_timeout(self):
        workflow = self.make_workflow()
        workflow.context = MagicMock()
        workflow.guard = MagicMock()
        workflow.find_comment = MagicMock(side_effect=[BrowserTimeout('未加载'), None])
        candidates = {str(i): {'href': f'https://blog.csdn.net/me/article/details/{i}', 'pinned': False}
                      for i in (1, 2)}
        workflow.return_publications.update(candidates)
        with patch('daily_workflow.DailyWorkflow.candidate_urls', return_value=(candidates, True)), \
             patch('daily_workflow.DailyWorkflow.verify_article', side_effect=lambda task, page, item: {'id': item}):
            self.assertEqual(workflow.return_articles('friend', 1, []), ['https://blog.csdn.net/me/article/details/2'])
        workflow.guard.assert_called_once()

    def test_unreadable_return_article_is_not_reopened_for_another_contact(self):
        workflow = self.make_workflow()
        workflow.context = MagicMock()
        workflow.guard = MagicMock()
        workflow.find_comment = MagicMock(side_effect=[BrowserTimeout('未加载'), None, None])
        candidates = {str(i): {'href': f'https://blog.csdn.net/me/article/details/{i}', 'pinned': False}
                      for i in (1, 2)}
        workflow.return_publications.update(candidates)
        with patch('daily_workflow.DailyWorkflow.candidate_urls', return_value=(candidates, True)), \
             patch('daily_workflow.DailyWorkflow.verify_article', side_effect=lambda task, page, item: {'id': item}) as verify:
            self.assertEqual(workflow.return_articles('first', 1, []), ['https://blog.csdn.net/me/article/details/2'])
            self.assertEqual(workflow.return_articles('second', 1, []), ['https://blog.csdn.net/me/article/details/2'])
        self.assertEqual([call.args[2] for call in verify.call_args_list], ['1', '2', '2'])

    def test_scheduled_article_is_replaced_in_new_receipt_and_blocked_in_saved_part(self):
        workflow = self.make_workflow()
        workflow.context = MagicMock()
        scheduled = 'https://blog.csdn.net/me/article/details/99'
        published = 'https://blog.csdn.net/me/article/details/100'
        workflow.store.return_article_checks.return_value = {
            '99': {'url': scheduled, 'eligible': True},
            '100': {'url': published, 'eligible': True},
        }
        workflow.published_article_pages = MagicMock(return_value=iter([({'100': {}}, {'99'}, False)]))
        self.assertEqual(workflow.return_articles('friend', 1, []), [published])
        with self.assertRaisesRegex(CandidateUnavailable, '文章 99 尚未确认发布'):
            workflow.verify_long_part_articles('friend', scheduled, [])
        workflow.context.new_page.assert_called_once()
        workflow.published_article_pages.assert_called_once()

    def test_return_scan_excludes_already_checked_unpublished_candidates(self):
        workflow = self.make_workflow()
        workflow.context = MagicMock()
        workflow.find_comment = MagicMock(return_value=None)
        workflow.return_publications.add('2')
        workflow.return_publication_pages = iter(())
        first = {'1': {'href': 'https://blog.csdn.net/me/article/details/1'}}
        second = {**first, '2': {'href': 'https://blog.csdn.net/me/article/details/2'}}
        with patch('daily_workflow.DailyWorkflow.candidate_urls', side_effect=[(first, False), (second, True)]) as profile, \
             patch('daily_workflow.DailyWorkflow.verify_article', return_value={'id': '2'}) as verify:
            self.assertEqual(workflow.return_articles('friend', 1, []), [second['2']['href']])
        self.assertEqual([call.args[1] for call in profile.call_args_list], [set(), {'1'}])
        self.assertEqual([call.args[2] for call in verify.call_args_list], ['2'])

    def test_return_scan_timeout_uses_verified_rows_and_defers_only_if_short(self):
        workflow = self.make_workflow()
        workflow.context = MagicMock()
        workflow.guard = MagicMock()
        workflow.find_comment = MagicMock(return_value=None)
        candidates = {str(aid): {'href': f'https://blog.csdn.net/me/article/details/{aid}'} for aid in range(1, 4)}

        def published_pages(*_):
            yield {'2': {}}, {'1'}, True
            raise BrowserTimeout('等待已发布列表下一页超时')

        workflow.published_article_pages = MagicMock(side_effect=published_pages)
        with patch('daily_workflow.DailyWorkflow.candidate_urls', return_value=(candidates, False)) as profile, \
             patch('daily_workflow.DailyWorkflow.verify_article', return_value={'id': '2'}) as verify:
            with self.assertRaisesRegex(CandidateUnavailable, '只核实了 1/2 篇'):
                workflow.return_articles('first', 2, [])
            self.assertEqual(workflow.return_articles('second', 1, []), [candidates['2']['href']])
        profile.assert_called_once()
        workflow.published_article_pages.assert_called_once()
        self.assertEqual([call.args[2] for call in verify.call_args_list], ['2', '2'])

    def test_return_profile_context_change_defers_current_receipt(self):
        workflow = self.make_workflow()
        workflow.context = MagicMock()
        error = Uncertain('本人文章列表加载失败')
        error.__cause__ = BrowserError('Execution context was destroyed')
        with patch('daily_workflow.DailyWorkflow.candidate_urls', side_effect=error):
            with self.assertRaisesRegex(CandidateUnavailable, '未稳定加载'):
                workflow.return_articles('friend', 1, [])

    def test_article_text_does_not_count_as_a_slider(self):
        workflow = self.make_workflow()
        page = MagicMock()
        page.locator.return_value.count.return_value = 0
        page.evaluate.return_value = False
        page.main_frame.get_by_text.return_value.first.is_visible.return_value = True
        page.frames = [page.main_frame]
        self.assertFalse(workflow.verification_visible(page))
        page.main_frame.get_by_text.assert_not_called()

    def test_comment_api_uses_only_public_article_content(self):
        workflow = self.make_workflow()
        workflow.model = 'gpt-6-luna'
        workflow.guard = MagicMock()
        page, article, title = MagicMock(), MagicMock(), MagicMock()
        article.count.return_value = 1
        article.first.inner_text.return_value = '公开文章正文内容' * 10
        title.first.inner_text.return_value = '公开文章标题'
        page.locator.side_effect = lambda selector: article if selector == 'article,.content_views' else title
        with patch.dict('os.environ', {'OPENAI_API_KEY': 'test-key'}), patch('workflow.OpenAI') as client:
            client.return_value.responses.create.return_value.output_text = '文章对这些技术细节讲解清楚，感谢分享实践经验。'
            workflow.generate_comment(page)
        request = client.return_value.responses.create.call_args.kwargs
        self.assertEqual(request['model'], 'gpt-6-luna')
        self.assertFalse(request['store'])
        self.assertIn('公开文章正文', request['input'])

    def test_api_mode_is_selected_only_after_successful_probe(self):
        workflow = self.make_workflow()
        with patch.dict('os.environ', {'OPENAI_API_KEY': 'test-key'}), patch('workflow.OpenAI') as client:
            client.return_value.responses.create.return_value.output_text = 'OK'
            workflow.probe_comment_mode()
        self.assertFalse(workflow.local_comment_mode)
        workflow.bridge.comment_mode.assert_called_with('API 模式')

    def test_unavailable_api_uses_fixed_local_mode(self):
        workflow = self.make_workflow()
        with patch.dict('os.environ', {'OPENAI_API_KEY': 'test-key'}), patch('workflow.OpenAI') as client:
            client.return_value.responses.create.side_effect = RuntimeError('secret details')
            workflow.probe_comment_mode()
        self.assertTrue(workflow.local_comment_mode)
        workflow.bridge.comment_mode.assert_called_with('本地模式')
        self.assertNotIn('secret details', str(workflow.bridge.log.call_args_list))

    def test_api_failure_does_not_include_credential_in_error(self):
        workflow = self.make_workflow()
        workflow.guard = MagicMock()
        page = MagicMock()
        page.locator.return_value.count.return_value = 1
        page.locator.return_value.first.inner_text.return_value = '公开内容' * 20
        workflow.checkpoint_report = workflow.check_comment_limit = MagicMock()
        with patch.dict('os.environ', {'OPENAI_API_KEY': 'test-key'}), patch('workflow.OpenAI') as client:
            client.return_value.responses.create.side_effect = RuntimeError('sensitive-secret')
            self.assertEqual(workflow.generate_comment(page), LOCAL_COMMENT)
        self.assertNotIn('sensitive-secret', str(workflow.bridge.log.call_args_list))
        workflow.bridge.comment_mode.assert_called_with('本地模式')
        workflow.bridge.wait_user.assert_not_called()

    def test_missing_api_key_uses_user_fixed_comment_without_api_call(self):
        workflow = self.make_workflow()
        workflow.guard = MagicMock()
        page = MagicMock()
        page.locator.return_value.count.return_value = 1
        page.locator.return_value.first.inner_text.return_value = '公开内容' * 20
        with patch.dict('os.environ', {'OPENAI_API_KEY': ''}), patch('workflow.OpenAI') as client:
            result = workflow.generate_comment(page)
        self.assertEqual(result, LOCAL_COMMENT)
        self.assertEqual(result, '这是一条用于核对评论提交流程的测试消息，仅用于学习交流。')
        client.assert_not_called()

    def test_api_failure_uses_local_for_remaining_run(self):
        workflow = self.make_workflow()
        workflow.guard = workflow.checkpoint_report = workflow.check_comment_limit = MagicMock()
        page = MagicMock()
        page.locator.return_value.count.return_value = 1
        page.locator.return_value.first.inner_text.return_value = '公开内容' * 20
        with patch.dict('os.environ', {'OPENAI_API_KEY': 'test-key'}), patch('workflow.OpenAI') as client:
            client.return_value.responses.create.side_effect = RuntimeError('connection failed')
            self.assertEqual(workflow.generate_comment(page), LOCAL_COMMENT)
            self.assertEqual(workflow.generate_comment(page), LOCAL_COMMENT)
        self.assertEqual(client.call_count, 1)
        workflow.bridge.wait_user.assert_not_called()

    def test_rechecking_api_can_restore_api_mode(self):
        workflow = self.make_workflow()
        workflow.guard = workflow.checkpoint_report = workflow.check_comment_limit = MagicMock()
        page = MagicMock()
        page.locator.return_value.count.return_value = 1
        page.locator.return_value.first.inner_text.return_value = '公开内容' * 20
        result = MagicMock(output_text='文章的技术细节讲解清楚，感谢分享实践经验。')
        with patch.dict('os.environ', {'OPENAI_API_KEY': 'test-key'}), patch('workflow.OpenAI') as client:
            client.return_value.responses.create.side_effect = [RuntimeError('network'), result, result]
            workflow.probe_comment_mode()
            self.assertTrue(workflow.local_comment_mode)
            workflow.probe_comment_mode()
            self.assertEqual(workflow.generate_comment(page), result.output_text)
        self.assertFalse(workflow.local_comment_mode)
        self.assertEqual(client.return_value.responses.create.call_count, 3)

    def test_api_failure_choice_does_not_continue_if_article_changed(self):
        workflow = self.make_workflow()
        workflow.guard = workflow.checkpoint_report = workflow.check_comment_limit = MagicMock()
        page = MagicMock()
        page.url = 'https://blog.csdn.net/author/article/details/1'
        page.locator.return_value.count.return_value = 1
        page.locator.return_value.first.inner_text.return_value = '公开内容' * 20
        def fail_after_page_change(*args, **kwargs):
            page.url = 'https://blog.csdn.net/author/article/details/2'
            raise RuntimeError('network')
        with patch.dict('os.environ', {'OPENAI_API_KEY': 'test-key'}), patch('workflow.OpenAI') as client:
            client.return_value.responses.create.side_effect = fail_after_page_change
            with self.assertRaisesRegex(Uncertain, '文章页面已切换'):
                workflow.generate_comment(page)
        self.assertFalse(workflow.local_comment_mode)

    def test_visible_slider_frame_is_detected(self):
        workflow = self.make_workflow()
        page = MagicMock()
        page.locator.return_value.count.return_value = 0
        page.evaluate.return_value = False
        frame = MagicMock()
        frame.frame_element.return_value.is_visible.return_value = True
        frame.get_by_text.return_value.first.is_visible.return_value = True
        page.frames = [page.main_frame, frame]
        self.assertTrue(workflow.verification_visible(page))

    def test_reload_timeout_waits_for_user_before_retry(self):
        workflow = self.make_workflow()
        workflow.guard = MagicMock(return_value=False)
        workflow.verification_visible = MagicMock(return_value=False)
        page = MagicMock()
        response = MagicMock()
        response.status = 200
        page.reload.side_effect = [BrowserTimeout('timeout'), response]
        with patch('workflow.time.monotonic', side_effect=[0, 11]):
            workflow.reload_checked(page, '文章')
        self.assertEqual(page.reload.call_count, 2)
        self.assertEqual(workflow.bridge.wait_user.call_args.args[0], 'network')
        self.assertEqual(workflow.guard.call_count, 2)

    def test_reload_timeout_checks_for_verification_before_network_prompt(self):
        workflow = self.make_workflow()
        page = MagicMock()
        page.reload.side_effect = [BrowserTimeout('timeout'), MagicMock(status=200)]
        workflow.guard_navigation = MagicMock(side_effect=[True, False])
        workflow.reload_checked(page, '文章')
        self.assertEqual(page.reload.call_count, 2)
        workflow.bridge.wait_user.assert_not_called()

    def test_reload_handles_visible_verification_before_access_status(self):
        workflow = self.make_workflow()
        blocked, success = MagicMock(status=403), MagicMock(status=200)
        page = MagicMock()
        page.reload.side_effect = [blocked, success]
        workflow.guard = MagicMock(side_effect=[True, False])
        workflow.reload_checked(page, '文章')
        self.assertEqual(page.reload.call_count, 2)

    def test_explicit_rate_limit_does_not_prompt_network_switch(self):
        workflow = self.make_workflow()
        page = MagicMock()
        page.reload.return_value.status = 429
        workflow.guard = MagicMock(return_value=False)
        workflow.verification_visible = MagicMock(return_value=False)
        with patch('workflow.time.monotonic', side_effect=[0, 11]), self.assertRaises(Uncertain):
            workflow.reload_checked(page, '文章')
        workflow.bridge.wait_user.assert_not_called()

    def test_like_confirmed_after_readback_never_clicks_twice(self):
        workflow = self.make_workflow()
        workflow.guard = MagicMock()
        workflow.bridge.stop.wait = MagicMock(return_value=False)
        workflow.reload_checked = MagicMock(return_value=MagicMock(status=200))
        workflow.current_user = MagicMock(return_value='me')
        workflow.wait_state = MagicMock(return_value=False)
        workflow.stop_unconfirmed_action = MagicMock(side_effect=AssertionError('已生效不应停止'))
        workflow.article_state = MagicMock(side_effect=[
            {'side': True, 'like': False}, {'side': True, 'like': False},
            {'side': True, 'like': True},
        ])
        page = MagicMock(url='https://blog.csdn.net/author/article/details/1')
        workflow.interact(page, '1', 'like')
        self.assertEqual(page.locator.return_value.click.call_count, 1)
        self.assertEqual(workflow.bridge.stop.wait.call_args_list, [unittest.mock.call(1)] * 3)
        workflow.stop_unconfirmed_action.assert_not_called()
        workflow.store.set_article.assert_called_once_with('1', liked=1)

    def test_like_activated_during_wait_is_not_clicked_again(self):
        workflow = self.make_workflow()
        workflow.guard = MagicMock()
        workflow.bridge.stop.wait = MagicMock(return_value=False)
        workflow.article_state = MagicMock(side_effect=[
            {'side': True, 'like': False}, {'side': True, 'like': True},
        ])
        page = MagicMock()
        workflow.interact(page, '1', 'like')
        self.assertEqual(workflow.bridge.stop.wait.call_args_list, [unittest.mock.call(1)] * 3)
        self.assertEqual(workflow.bridge.status.call_args_list[:3],
                         [unittest.mock.call(f'点赞前等待 {n} 秒') for n in range(3, 0, -1)])
        page.locator.return_value.click.assert_not_called()
        workflow.store.set_article.assert_called_once_with('1', liked=1)

    def test_stopping_during_like_wait_prevents_click(self):
        workflow = self.make_workflow()
        workflow.guard = MagicMock()
        workflow.article_state = MagicMock(return_value={'side': True, 'like': False})
        def stop_during_wait(_):
            workflow.bridge.stop.set()
            return True
        workflow.bridge.stop.wait = MagicMock(side_effect=stop_during_wait)
        page = MagicMock()
        with self.assertRaises(Stopped):
            workflow.interact(page, '1', 'like')
        page.locator.return_value.click.assert_not_called()

    def test_unanswered_like_requests_retry_once_then_prompt(self):
        workflow = self.make_workflow()
        workflow.guard = MagicMock()
        workflow.bridge.stop.wait = MagicMock(return_value=False)
        workflow.reload_checked = MagicMock(return_value=MagicMock(status=200))
        workflow.wait_state = MagicMock(return_value=False)
        workflow.article_state = MagicMock(return_value={'side': True, 'like': False})
        workflow.bridge.wait_user = MagicMock()
        workflow.bridge.wait_user.side_effect = Stopped()
        page = MagicMock(url='https://blog.csdn.net/author/article/details/1')
        workflow.current_user = MagicMock(return_value='me')
        listeners = {}
        page.on.side_effect = listeners.__setitem__
        def no_response(**kwargs):
            request = MagicMock(url='https://blog.csdn.net/test/like', method='POST', resource_type='fetch')
            listeners['request'](request)
        page.locator.return_value.click.side_effect = no_response
        clock = iter(range(0, 1000, 10))
        with patch('workflow.monotonic', side_effect=clock), self.assertRaises(Stopped):
            workflow.interact(page, '1', 'like')
        self.assertEqual(page.locator.return_value.click.call_count, 2)
        workflow.bridge.wait_user.assert_called_once()
        self.assertEqual(workflow.bridge.wait_user.call_args.args[0], 'interaction_network')
        workflow.wait_state.assert_not_called()
        self.assertEqual(workflow.reload_checked.call_count, 1)
        workflow.store.set_article.assert_not_called()

    def test_late_like_rejection_during_readback_prevents_second_click(self):
        workflow = self.make_workflow()
        workflow.guard = MagicMock()
        workflow.current_user = MagicMock(return_value='me')
        workflow.bridge.stop.wait = MagicMock(return_value=False)
        workflow.article_state = MagicMock(return_value={'side': True, 'like': False})
        page = MagicMock(url='https://blog.csdn.net/author/article/details/1')
        listeners = {}
        page.on.side_effect = listeners.__setitem__
        request = MagicMock(url='https://blog.csdn.net/test/like', method='POST', resource_type='fetch')
        page.locator.return_value.click.side_effect = lambda **_: listeners['request'](request)

        def reload(*_):
            listeners['response'](MagicMock(request=request, status=403))
            return MagicMock(status=200)

        workflow.reload_checked = reload
        workflow.bridge.wait_user.side_effect = Stopped()
        with patch('workflow.monotonic', side_effect=iter(range(0, 1000, 10))), self.assertRaises(Stopped):
            workflow.interact(page, '1', 'like')
        page.locator.return_value.click.assert_called_once()
        workflow.bridge.wait_user.assert_called_once()
        self.assertEqual(workflow.bridge.wait_user.call_args.args[0], 'interaction_403')
        workflow.store.set_article.assert_not_called()

    def test_retry_stops_if_article_has_changed(self):
        workflow = self.make_workflow()
        workflow.guard = MagicMock()
        workflow.current_user = MagicMock(return_value='me')
        workflow.bridge.stop.wait = MagicMock(return_value=False)
        workflow.article_state = MagicMock(return_value={'side': True, 'like': False})
        workflow.wait_state = MagicMock(return_value=False)
        page = MagicMock(url='https://blog.csdn.net/author/article/details/1')
        page.locator.return_value.click.side_effect = lambda **_: setattr(page, 'url', 'https://blog.csdn.net/author/article/details/2')
        with self.assertRaisesRegex(InteractionPaused, '页面或登录账号已变化'):
            workflow.interact(page, '1', 'like')
        page.locator.return_value.click.assert_called_once()
        page.reload.assert_not_called()
        workflow.store.set_article.assert_not_called()

    def test_gray_icon_and_selected_folder_conflict_does_not_cancel_collection(self):
        workflow = self.make_workflow()
        workflow.guard = MagicMock()
        workflow.reload_checked = MagicMock()
        workflow.article_state = MagicMock(return_value={'side': False, 'like': True, 'collect': False})
        workflow.stop_unconfirmed_action = MagicMock(side_effect=AssertionError('已收藏不应停止'))
        page, opener, rows, folder, button, close, modal = (MagicMock() for _ in range(7))
        page.locator.side_effect = lambda selector: {
            '.is-collection .tool-item-href, #is-collection .tool-item-href': opener,
            '.comment-side-box-shadow': MagicMock(**{'is_visible.return_value': False}),
            '#csdn-collection li[data-folder-id]:visible': rows,
            '#csdn-collection .csdn-collection-close': close,
            '#csdn-collection': modal,
        }[selector]
        modal.is_visible.return_value = False
        rows.filter.return_value = folder
        folder.is_visible.return_value = False
        folder.locator.return_value = button
        button.count.return_value = 1
        button.inner_text.return_value = '已收藏'
        with self.assertRaises(Uncertain):
            workflow.interact(page, '1', 'collect')
        button.click.assert_not_called()
        workflow.stop_unconfirmed_action.assert_not_called()
        workflow.store.set_article.assert_not_called()

    def test_collection_uses_one_folder_open_and_reads_colored_icon(self):
        workflow = self.make_workflow()
        workflow.guard = MagicMock()
        workflow.reload_checked = MagicMock()
        workflow.article_state = MagicMock(side_effect=[
            {'side': False, 'like': True, 'collect': False},
            {'side': False, 'like': True, 'collect': True},
        ])
        page, opener, rows, folder, button, modal = (MagicMock() for _ in range(6))
        page.locator.side_effect = lambda selector: {
            '.is-collection .tool-item-href, #is-collection .tool-item-href': opener,
            '.comment-side-box-shadow': MagicMock(**{'is_visible.return_value': False}),
            '#csdn-collection li[data-folder-id]:visible': rows,
            '#csdn-collection': modal,
        }[selector]
        modal.is_visible.return_value = False
        rows.filter.return_value = folder
        folder.is_visible.return_value = False
        folder.locator.return_value = button
        button.count.return_value = 1
        button.inner_text.return_value = '收藏'
        workflow.interact(page, '1', 'collect')
        button.click.assert_called_once()
        opener.first.click.assert_called_once()
        workflow.store.set_article.assert_called_once_with('1', collected=1)

    def test_collection_not_confirmed_by_inconsistent_sidebar_readback(self):
        workflow = self.make_workflow()
        workflow.guard = MagicMock()
        workflow.reload_checked = MagicMock()
        workflow.article_state = MagicMock(return_value={'side': True, 'like': True, 'collect': False})
        workflow.stop_unconfirmed_action = MagicMock(side_effect=Uncertain('等待人工核验'))
        page, opener, rows, folder, button, close, modal, panel = (MagicMock() for _ in range(8))
        page.locator.side_effect = lambda selector: {
            '#sidebar-collect': opener,
            '#csdn-collection li[data-folder-id]:visible': rows,
            '#csdn-collection .csdn-collection-close': close,
            '#csdn-collection': modal,
            '.comment-side-box-shadow': panel,
        }[selector]
        modal.is_visible.return_value = False
        panel.is_visible.return_value = False
        rows.filter.return_value = folder
        rows.locator.return_value.all_text_contents.return_value = ['收藏']
        folder.is_visible.return_value = False
        folder.locator.return_value = button
        button.count.return_value = 1
        rows.locator.return_value.filter.return_value.count.return_value = 0
        button.inner_text.return_value = '收藏'
        with self.assertRaises(Uncertain):
            workflow.interact(page, '1', 'collect')
        button.click.assert_called_once()
        workflow.store.set_article.assert_not_called()

    def test_sidebar_folder_readback_overrides_gray_icon(self):
        workflow = self.make_workflow()
        workflow.guard = MagicMock()
        workflow.reload_checked = MagicMock()
        workflow.article_state = MagicMock(side_effect=[
            {'side': True, 'like': True, 'collect': False},
            {'side': True, 'like': True, 'collect': False},
        ])
        workflow.collection_folder = MagicMock(return_value=True)
        workflow.interact(MagicMock(), '1', 'collect')
        workflow.store.set_article.assert_called_once_with('1', collected=1)

    def test_existing_comment_with_gray_icon_does_not_open_folder_or_close(self):
        workflow = self.make_workflow()
        page = MagicMock()
        workflow.pages = {'1': page}
        workflow.guard = MagicMock()
        workflow.find_comment = MagicMock(return_value={'id': 'c1', 'text': '评论'})
        workflow.article_state = MagicMock(return_value={'side': False, 'like': True, 'collect': False})
        workflow.collection_folder = MagicMock()
        workflow.comments()
        self.assertEqual(workflow.unconfirmed_articles, {'1'})
        workflow.collection_folder.assert_not_called()
        workflow.store.set_article.assert_called_with('1', liked=1, collected=0)
        page.close.assert_not_called()

    def test_colored_legacy_collection_needs_no_folder_check(self):
        workflow = self.make_workflow()
        workflow.guard = MagicMock()
        workflow.article_state = MagicMock(return_value={'side': False, 'like': True, 'collect': True})
        workflow.collection_folder = MagicMock()
        workflow.interact(MagicMock(), '1', 'collect')
        workflow.collection_folder.assert_not_called()
        workflow.store.set_article.assert_called_once_with('1', collected=1)

    def test_first_article_reaches_comment_before_second_collection(self):
        workflow = self.make_workflow()
        workflow.pages = {'1': MagicMock(), '2': MagicMock()}
        order = []
        workflow.interact = MagicMock(side_effect=lambda _, aid, action, **kwargs: order.append((aid, action)))
        workflow.comment_article = MagicMock(side_effect=lambda aid, _: order.append((aid, 'comment')))
        workflow.comments(like_first=True)
        self.assertEqual(order, [('1', 'collect'), ('1', 'like'), ('1', 'comment'),
                                 ('2', 'collect'), ('2', 'like'), ('2', 'comment')])

    def test_batch_reviews_both_articles_after_interactions_before_receipts(self):
        task = self.make_workflow()
        pages = {aid: MagicMock(url=f'https://blog.csdn.net/author/article/details/{aid}') for aid in '12'}
        task.pages = pages.copy()
        task.open_articles = task.visit_progress = task.guard = MagicMock()
        task.current_user = MagicMock(return_value='me')
        task.store.comment_limit_active.return_value = False
        task.store.articles.return_value = [
            {'id': aid, 'collected': 1, 'comment_state': 'pending'} for aid in pages]
        events = []
        for aid, page in pages.items():
            page.is_closed.return_value = False
            page.locator.return_value.count.return_value = 1
            page.locator.return_value.input_value.return_value = ''
            page.close.side_effect = lambda aid=aid: events.append(('close', aid))
        task.interact = lambda page, aid, action, **kw: events.append((action, aid))
        task.ensure_comment = lambda aid, page: events.append(('comment', aid))
        def read(page, **kwargs):
            aid = page.url.rsplit('/', 1)[-1]
            events.append(('review', aid))
            return {'id': 'c' + aid, 'text': '评论'}
        task.find_comment = read
        task.article_state = lambda page: {'side': True, 'like': True, 'collect': False}
        task.collection_folder = task.reload_checked = MagicMock(side_effect=AssertionError('重复访问'))
        task.receipts = lambda: events.append(('receipts', ''))
        task.supplement_receipts = MagicMock()
        task.process_batches()
        self.assertEqual(events, [('collect', '1'), ('like', '1'), ('comment', '1'),
                                  ('collect', '2'), ('like', '2'), ('comment', '2'),
                                  ('review', '1'), ('close', '1'), ('review', '2'),
                                  ('close', '2'), ('receipts', '')])

    def test_cooldown_processes_queued_likes_and_returns_to_oldest_comment(self):
        task = self.make_workflow()
        task.pages = {x: MagicMock() for x in "12345"}
        task.unconfirmed_articles.add("4")
        task.guard = task.check_comment_limit = MagicMock()
        task.store.wait_seconds.side_effect = [0, 60, 0, 0, 0, 0]
        order = []
        task.interact = MagicMock(side_effect=lambda _, aid, action, **kwargs: order.append((action, aid)))
        task.comment_article = MagicMock(side_effect=lambda aid, _: order.append(("comment", aid)))
        task.comments(like_first=True)
        self.assertEqual(order, [('collect', '1'), ('like', '1'), ('comment', '1'),
                                 ('collect', '2'), ('like', '2'), ('collect', '3'), ('like', '3'),
                                 ('comment', '2'), ('comment', '3'),
                                 ('collect', '5'), ('like', '5'), ('comment', '5')])

    def test_restriction_during_cooldown_stops_both_queues(self):
        task = self.make_workflow()
        task.pages = {x: MagicMock() for x in "123"}
        task.store.wait_seconds.return_value = 60
        task.guard = MagicMock(side_effect=InteractionPaused("平台限制"))
        task.interact = MagicMock()
        task.comment_article = MagicMock()
        with self.assertRaises(InteractionPaused):
            task.comments(like_first=True)
        self.assertEqual([c.args[1:] for c in task.interact.call_args_list], [("1", "collect"), ("1", "like")])
        task.comment_article.assert_not_called()

    def test_collection_interruption_prevents_likes(self):
        workflow = self.make_workflow()
        workflow.pages = {'1': MagicMock(), '2': MagicMock()}
        workflow.interact = MagicMock(side_effect=InteractionPaused('平台限制'))
        with self.assertRaises(Uncertain):
            workflow.comments(like_first=True)
        workflow.interact.assert_called_once_with(workflow.pages['1'], '1', 'collect', offer_recheck=True)

    def test_unconfirmed_collection_is_deferred_while_other_articles_continue(self):
        workflow = self.make_workflow()
        first, second = MagicMock(), MagicMock()
        workflow.pages = {'1': first, '2': second}
        workflow.interact = MagicMock(side_effect=[ArticleUnconfirmed('收藏待核验'), None, None, None])
        workflow.comment_article = MagicMock()
        workflow.comments(like_first=True)
        self.assertEqual(workflow.unconfirmed_articles, set())
        workflow.store.set_article.assert_called_with('1', collected=None)
        self.assertEqual([call.args[0] for call in workflow.comment_article.call_args_list], ['1', '2'])
        first.close.assert_not_called()

    def test_interaction_recheck_reads_live_state_without_another_click(self):
        for key in ('like', 'collect'):
            with self.subTest(key=key):
                workflow = self.make_workflow()
                page = MagicMock(url='https://blog.csdn.net/author/article/details/1')
                page.locator.return_value.evaluate_all.return_value = []
                workflow.current_user = MagicMock(return_value='me')
                workflow.guard = MagicMock()
                workflow.reload_checked = MagicMock(return_value=MagicMock(status=200))
                workflow.research_action = MagicMock()
                workflow.bridge.stop.wait = MagicMock(return_value=False)
                restored = []
                def switch(*args):
                    restored.append(True)
                workflow.bridge.wait_user.side_effect = switch
                workflow.article_state = MagicMock(side_effect=lambda _: {'side': False, key: bool(restored)})
                workflow.wait_state = MagicMock(return_value=False)
                workflow.collection_folder = MagicMock(return_value=False)
                result = workflow.interact(page, '1', key, offer_recheck=True)
                if key == 'collect':
                    self.assertIs(result, False)
                    workflow.bridge.wait_user.assert_not_called()
                    workflow.reload_checked.assert_not_called()
                    workflow.collection_folder.assert_called_once()
                    workflow.store.set_article.assert_called_once_with('1', collected=None)
                    continue
                workflow.bridge.wait_user.assert_called_once()
                self.assertEqual(workflow.bridge.wait_user.call_args.args[0], 'interaction_network')
                self.assertEqual(page.locator.return_value.click.call_count, 2)
                workflow.store.set_article.assert_called_once_with('1', liked=1)

    def test_unconfirmed_comment_is_deferred_while_other_articles_continue(self):
        workflow = self.make_workflow()
        first, second = MagicMock(), MagicMock()
        workflow.pages = {'1': first, '2': second}
        workflow.comment_article = MagicMock(side_effect=[ArticleUnconfirmed('评论待核验'), None])
        workflow.comments()
        self.assertEqual(workflow.unconfirmed_articles, {'1'})
        self.assertEqual(workflow.comment_article.call_args_list, [
            unittest.mock.call('1', first), unittest.mock.call('2', second),
        ])
        first.close.assert_not_called()

    def test_pending_comment_confirmed_later_closes_page_and_keeps_unresolved(self):
        workflow = self.make_workflow()
        workflow.guard = MagicMock()
        first, second = MagicMock(), MagicMock()
        first.is_closed.return_value = second.is_closed.return_value = False
        workflow.pages = {'1': first, '2': second}
        workflow.unconfirmed_articles = {'1', '2'}
        workflow.store.articles.return_value = [
            {'id': '1', 'comment_state': 'pending'}, {'id': '2', 'comment_state': 'pending'}]
        workflow.find_comment = MagicMock(side_effect=lambda page, **kwargs: {'id': 'c1', 'text': '本人评论'} if page is first else None)
        workflow.article_state = MagicMock(return_value={'like': True, 'collect': True})
        first.locator.return_value.count.return_value = 1
        first.locator.return_value.input_value.return_value = ''
        workflow.reconcile_unconfirmed_comments()
        workflow.store.set_article.assert_any_call('1', comment_state='confirmed', comment_id='c1', comment_text='本人评论')
        first.close.assert_called_once()
        second.close.assert_not_called()
        self.assertEqual(workflow.unconfirmed_articles, {'2'})

    def test_late_confirmed_comment_keeps_page_with_draft(self):
        workflow = self.make_workflow()
        workflow.guard = MagicMock()
        page = MagicMock()
        page.is_closed.return_value = False
        page.locator.return_value.count.return_value = 1
        page.locator.return_value.input_value.return_value = '保留的草稿'
        workflow.pages = {'1': page}
        workflow.unconfirmed_articles = {'1'}
        workflow.store.articles.return_value = [{'id': '1', 'comment_state': 'pending'}]
        workflow.find_comment = MagicMock(return_value={'id': 'c1', 'text': '本人评论'})
        workflow.article_state = MagicMock(return_value={'like': True, 'collect': True})
        workflow.reconcile_unconfirmed_comments()
        page.close.assert_not_called()
        self.assertEqual(workflow.unconfirmed_articles, {'1'})

    def test_unsubmitted_deferred_comment_is_rechecked_after_other_tasks(self):
        workflow = self.make_workflow()
        workflow.guard = MagicMock()
        first, second = MagicMock(), MagicMock()
        first.is_closed.return_value = second.is_closed.return_value = False
        first.locator.return_value.count.return_value = 1
        first.locator.return_value.input_value.return_value = ''
        workflow.pages = {'1': first, '2': second}
        workflow.unconfirmed_articles = {'1', '2'}
        workflow.store.articles.return_value = [
            {'id': '1', 'liked': 1, 'collected': 1, 'comment_state': 'unknown'},
            {'id': '2', 'liked': 1, 'collected': 1, 'comment_state': 'pending'}]
        workflow.article_state = MagicMock(return_value={'like': True, 'collect': True})
        workflow.find_comment = MagicMock(return_value=None)
        workflow.comment_article = MagicMock()
        workflow.reconcile_unconfirmed_comments()
        workflow.comment_article.assert_not_called()
        self.assertEqual(workflow.unconfirmed_articles, {'1', '2'})

    def test_deferred_comment_with_draft_or_missing_like_is_not_retried(self):
        workflow = self.make_workflow()
        workflow.guard = MagicMock()
        draft, unliked = MagicMock(), MagicMock()
        draft.is_closed.return_value = unliked.is_closed.return_value = False
        draft.locator.return_value.count.return_value = 1
        draft.locator.return_value.input_value.return_value = '保留的草稿'
        workflow.pages = {'1': draft, '2': unliked}
        workflow.unconfirmed_articles = {'1', '2'}
        workflow.store.articles.return_value = [
            {'id': '1', 'liked': 1, 'collected': 1, 'comment_state': 'unknown'},
            {'id': '2', 'liked': 0, 'collected': 1, 'comment_state': 'unknown'}]
        workflow.article_state = MagicMock(return_value={'like': True, 'collect': True})
        workflow.comment_article = MagicMock()
        workflow.reconcile_unconfirmed_comments()
        workflow.comment_article.assert_not_called()
        self.assertEqual(workflow.unconfirmed_articles, {'1', '2'})

    def test_unknown_collection_folder_status_is_not_clicked(self):
        workflow = self.make_workflow()
        workflow.guard = MagicMock()
        workflow.article_state = MagicMock(return_value={'side': False, 'like': True, 'collect': False})
        page, opener, rows, folder, button, modal = (MagicMock() for _ in range(6))
        page.locator.side_effect = lambda selector: {
            '.is-collection .tool-item-href, #is-collection .tool-item-href': opener,
            '.comment-side-box-shadow': MagicMock(**{'is_visible.return_value': False}),
            '#csdn-collection li[data-folder-id]:visible': rows,
            '#csdn-collection': modal,
        }[selector]
        modal.is_visible.return_value = False
        rows.filter.return_value = folder
        folder.locator.return_value = button
        button.count.return_value = 1
        button.inner_text.return_value = '加载中'
        with self.assertRaises(Uncertain):
            workflow.interact(page, '1', 'collect')
        button.click.assert_not_called()
        workflow.store.set_article.assert_not_called()

    def test_article_changed_during_comment_cooldown_prevents_writing(self):
        workflow = self.make_workflow()
        workflow.guard = MagicMock()
        workflow.current_user = MagicMock(return_value='me')
        workflow.find_comment = MagicMock(return_value=None)
        workflow.comment_limit_visible = MagicMock(return_value=False)
        page = MagicMock(url='https://author.blog.csdn.net/article/details/1')
        workflow.wait_comment_limit = MagicMock(side_effect=lambda: setattr(page, 'url', 'https://author.blog.csdn.net/article/details/2'))
        with self.assertRaisesRegex(InteractionPaused, '页面或登录账号'):
            workflow.submit_comment(page, '1', '原评论')
        workflow.store.record_attempt.assert_not_called()
        page.locator.return_value.fill.assert_not_called()
        page.locator.return_value.click.assert_not_called()

    def test_context_loss_then_restart_with_unknown_status_cannot_resend(self):
        workflow = self.make_workflow()
        workflow.store = Store(workflow.root / 'state.sqlite3', cooldown=0)
        workflow.store.save_batch(Batch('src', '作者', 'author', 'time', [('1', 'https://author.blog.csdn.net/article/details/1')]))
        workflow.guard = MagicMock()
        workflow.current_user = MagicMock(return_value='me')
        workflow.find_comment = MagicMock(return_value=None)
        workflow.check_comment_limit = MagicMock()
        page = MagicMock(url='https://author.blog.csdn.net/article/details/1')
        editor, button = MagicMock(), MagicMock()
        editor.input_value.side_effect = ['', '原评论']
        page.locator.side_effect = lambda selector: editor if selector == '#comment_content' else button
        button.click.side_effect = BrowserError('Execution context was destroyed')
        with self.assertRaises(ArticleUnconfirmed):
            workflow.submit_comment(page, '1', '原评论')
        record = workflow.store.articles()[0]
        self.assertEqual((record['comment_state'], record['comment_text'], record['comment_id']), ('pending', '原评论', None))
        with self.assertRaises(ArticleUnconfirmed):
            workflow.ensure_comment('1', page)
        workflow.bridge.wait_user.assert_not_called()
        workflow.store.set_article('1', comment_state='unknown')
        restarted = self.make_workflow()
        restarted.store = Store(workflow.store.path, cooldown=0)
        restarted.guard = MagicMock()
        restarted.checkpoint_report = MagicMock()
        restarted.find_comment = MagicMock(return_value=None)
        restarted.bridge.wait_user.return_value = 'skip'
        restarted.submit_comment = MagicMock()
        with self.assertRaises(ArticleUnconfirmed):
            restarted.ensure_comment('1', page)
        self.assertEqual(restarted.bridge.wait_user.call_args.args[0], 'review')
        restarted.submit_comment.assert_not_called()
        button.click.assert_called_once()

    def test_cleared_comment_without_readback_is_not_sent_twice(self):
        workflow = self.make_workflow()
        workflow.check_review_page = MagicMock()
        workflow.guard = MagicMock(return_value=False)
        workflow.find_comment = MagicMock(return_value=None)
        workflow.wait_comment_limit = MagicMock()
        page = MagicMock()
        box, button = MagicMock(), MagicMock()
        box.input_value.side_effect = ['', '一条足够长的文章评论', '']
        page.locator.side_effect = lambda selector: box if selector == '#comment_content' else button if selector == '.btn-comment-input' else MagicMock(all_text_contents=lambda: [])
        with self.assertRaises(Uncertain):
            workflow.submit_comment(page, '1', '一条足够长的文章评论')
        button.click.assert_called_once()
        workflow.store.record_attempt.assert_called_once_with('1', text='一条足够长的文章评论', retry_of=None)

    def test_success_signal_waits_for_delayed_comment_without_resubmitting(self):
        workflow = self.make_workflow()
        workflow.check_review_page = MagicMock()
        workflow.guard = MagicMock(return_value=False)
        workflow.find_comment = MagicMock(side_effect=[None, None, {'id': 'c1', 'text': '评论'}])
        workflow.wait_comment_limit = MagicMock()
        workflow.reload_checked = MagicMock()
        workflow.bridge.stop.wait = MagicMock(return_value=False)
        page, box, button, alerts = MagicMock(), MagicMock(), MagicMock(), MagicMock()
        box.input_value.side_effect = ['', '一条足够长的文章评论', '']
        alerts.all_text_contents.return_value = []
        page.locator.side_effect = lambda selector: box if selector == '#comment_content' else button if selector == '.btn-comment-input' else alerts
        result = workflow.submit_comment(page, '1', '一条足够长的文章评论')
        workflow.reload_checked.assert_called_once()
        self.assertEqual(result['id'], 'c1')
        button.click.assert_called_once()
        workflow.bridge.wait_user.assert_not_called()

    def test_verification_alone_does_not_acknowledge_a_comment(self):
        workflow = self.make_workflow()
        workflow.bridge.stop.wait = MagicMock(return_value=False)
        workflow.guard = MagicMock(return_value=True)
        workflow.find_comment = MagicMock(return_value=None)
        workflow.comment_limit_visible = MagicMock(return_value=False)
        workflow.wait_comment_limit = MagicMock()
        workflow.reload_checked = MagicMock(return_value=MagicMock(status=200))
        workflow.bridge.wait_user = MagicMock()
        workflow.bridge.wait_user.side_effect = Uncertain('等待核对互动结果')
        page, box, button, alerts = MagicMock(), MagicMock(), MagicMock(), MagicMock()
        page.url = 'https://blog.csdn.net/author/article/details/1'
        workflow.current_user = MagicMock(return_value='me')
        box.count.return_value = 1
        box.input_value.return_value = '一条足够长的文章评论'
        alerts.all_text_contents.return_value = []
        page.locator.side_effect = lambda selector: box if selector == '#comment_content' else button if selector == '.btn-comment-input' else alerts
        with patch('workflow.time.monotonic', side_effect=[0, 16] * 2), self.assertRaises(Uncertain):
            workflow.submit_comment(page, '1', '一条足够长的文章评论')
        button.click.assert_called_once()
        workflow.store.record_attempt.assert_called_once()
        self.assertEqual(workflow.reload_checked.call_count, 1)
        self.assertNotIn(unittest.mock.call(300), workflow.bridge.stop.wait.call_args_list)
        self.assertEqual(workflow.bridge.wait_user.call_args.args[0], 'interaction_network')

    def test_comment_appearing_after_manual_recheck_is_not_resent(self):
        workflow = self.make_workflow()
        workflow.bridge.stop.wait = MagicMock(return_value=False)
        workflow.guard = MagicMock(return_value=False)
        workflow.find_comment = MagicMock(side_effect=[None, {'id': 'c1', 'text': '评论'}])
        workflow.comment_limit_visible = MagicMock(return_value=False)
        workflow.wait_comment_limit = MagicMock()
        workflow.reload_checked = MagicMock(return_value=MagicMock(status=200))
        page, box, button, alerts = MagicMock(), MagicMock(), MagicMock(), MagicMock()
        page.url = 'https://blog.csdn.net/author/article/details/1'
        workflow.current_user = MagicMock(return_value='me')
        box.count.return_value = 1
        box.input_value.return_value = '一条足够长的文章评论'
        alerts.all_text_contents.return_value = []
        page.locator.side_effect = lambda selector: box if selector == '#comment_content' else button if selector == '.btn-comment-input' else alerts
        with patch('workflow.time.monotonic', side_effect=[0, 16] * 2):
            result = workflow.submit_comment(page, '1', '一条足够长的文章评论')
        self.assertEqual(result['id'], 'c1')
        button.click.assert_called_once()
        workflow.bridge.wait_user.assert_not_called()
        workflow.find_comment.assert_called_with(page, verify_empty=True, allow_refresh=False)

    def test_changed_draft_is_not_overwritten_before_network_prompt(self):
        workflow = self.make_workflow()
        workflow.check_review_page = MagicMock()
        workflow.bridge.stop.wait = MagicMock(return_value=False)
        workflow.guard = MagicMock(return_value=False)
        workflow.find_comment = MagicMock(return_value=None)
        workflow.comment_limit_visible = MagicMock(return_value=False)
        workflow.wait_comment_limit = MagicMock()
        workflow.reload_checked = MagicMock()
        page, box, button, alerts = MagicMock(), MagicMock(), MagicMock(), MagicMock()
        box.count.return_value = 1
        box.input_value.side_effect = ['原评论', '原评论', '用户修改后的草稿']
        alerts.all_text_contents.return_value = []
        page.locator.side_effect = lambda selector: box if selector == '#comment_content' else button if selector == '.btn-comment-input' else alerts
        with patch('workflow.time.monotonic', side_effect=[0, 16] * 2), self.assertRaisesRegex(Uncertain, '草稿已变化'):
            workflow.submit_comment(page, '1', '原评论')
        self.assertEqual(box.fill.call_count, 1)
        workflow.bridge.wait_user.assert_not_called()

    def test_changed_draft_is_not_lost_after_network_prompt(self):
        workflow = self.make_workflow()
        workflow.bridge.stop.wait = MagicMock(return_value=False)
        workflow.guard = MagicMock(return_value=False)
        workflow.find_comment = MagicMock(return_value=None)
        workflow.comment_limit_visible = MagicMock(return_value=False)
        workflow.wait_comment_limit = MagicMock()
        workflow.reload_checked = MagicMock(return_value=MagicMock(status=200))
        page, box, button, alerts = MagicMock(), MagicMock(), MagicMock(), MagicMock()
        page.url = 'https://blog.csdn.net/author/article/details/1'
        workflow.current_user = MagicMock(return_value='me')
        box.count.return_value = 1
        box.input_value.return_value = '原评论'
        box.evaluate_all.return_value = ['原评论']
        workflow.bridge.wait_user.side_effect = lambda *_: setattr(box.evaluate_all, 'return_value', ['用户修改后的草稿'])
        alerts.all_text_contents.return_value = []
        page.locator.side_effect = lambda selector: box if selector == '#comment_content' else button if selector == '.btn-comment-input' else alerts
        with patch('workflow.time.monotonic', side_effect=[0, 16] * 2), self.assertRaisesRegex(Uncertain, '草稿已变化'):
            workflow.submit_comment(page, '1', '原评论')
        self.assertEqual(workflow.reload_checked.call_count, 1)
        self.assertEqual(box.fill.call_count, 1)

    def test_comment_daily_limit_stops_without_retry_or_network_prompt(self):
        workflow = self.make_workflow()
        workflow.check_review_page = MagicMock()
        workflow.guard = MagicMock(return_value=False)
        workflow.find_comment = MagicMock(return_value=None)
        workflow.wait_comment_limit = MagicMock()
        workflow.comment_limit_visible = MagicMock(side_effect=[False, True])
        page, box, button = MagicMock(), MagicMock(), MagicMock()
        box.input_value.side_effect = ['', '一条足够长的文章评论']
        page.locator.side_effect = lambda selector: box if selector == '#comment_content' else button
        with self.assertRaises(Uncertain):
            workflow.submit_comment(page, '1', '一条足够长的文章评论')
        workflow.store.mark_comment_limit.assert_called_once()
        workflow.store.record_attempt.assert_called_once_with('1', text='一条足够长的文章评论', retry_of=None)
        button.click.assert_called_once()
        workflow.bridge.wait_user.assert_not_called()

    def test_saved_comment_daily_limit_blocks_before_click(self):
        workflow = self.make_workflow()
        workflow.store.comment_limit_active.return_value = True
        with self.assertRaises(Uncertain):
            workflow.wait_comment_limit()
        workflow.store.wait_seconds.assert_not_called()

    def test_daily_comment_limit_does_not_request_network_for_manual_handoff(self):
        with tempfile.TemporaryDirectory() as directory:
            workflow = self.make_workflow()
            workflow.root = Path(directory)
            workflow.store = Store(workflow.root / 'state.sqlite3')
            workflow.store.mark_comment_limit()
            (workflow.root / 'manual-handoff.json').write_text(json.dumps({
                'state': 'pending', 'account': 'me', 'article_id': '1', 'network_confirmed': False,
            }), encoding='utf-8')
            workflow.load_manual_handoff()
            self.assertEqual(workflow.manual_pending, '1')
            workflow.bridge.wait_user.assert_not_called()

    def test_comment_click_timeout_does_not_submit_again(self):
        workflow = self.make_workflow()
        workflow.check_review_page = MagicMock()
        workflow.guard = MagicMock(return_value=False)
        workflow.find_comment = MagicMock(return_value=None)
        workflow.wait_comment_limit = workflow.reload_checked = MagicMock()
        page, box, button = MagicMock(), MagicMock(), MagicMock()
        box.input_value.side_effect = ['', '一条足够长的文章评论', '']
        button.click.side_effect = BrowserTimeout('outcome unknown')
        page.locator.side_effect = lambda selector: box if selector == '#comment_content' else button
        with self.assertRaises(Uncertain):
            workflow.submit_comment(page, '1', '一条足够长的文章评论')
        button.click.assert_called_once()

    def test_partially_loaded_comment_list_is_not_treated_as_absent(self):
        workflow = self.make_workflow()
        workflow.guard = MagicMock()
        workflow.load_more = MagicMock()
        workflow.comment_inventory = MagicMock(return_value={'own': [], 'ids': ['1'], 'unknown': 0})
        page = MagicMock()
        panel, title, loaded, fold, back, box = (MagicMock() for _ in range(6))
        panel.is_visible.return_value = True
        title.count.return_value = 1
        title.inner_text.return_value = '评论 5'
        loaded.count.return_value = 1
        fold.is_visible.return_value = False
        back.is_visible.return_value = False
        selectors = {'.comment-side-box-shadow': panel, '.comment-side-tit': title,
                     '.comment-list-box .comment-line-box': loaded, '.look-more-flodcomment': fold,
                     '#lookUnFlodComment': back, '#comment_content': box}
        page.locator.side_effect = lambda selector: selectors[selector]
        with self.assertRaises(Uncertain):
            workflow.find_comment(page)
        workflow.comment_inventory.return_value['ids'] = ['1', '2', '3', '4', '5']
        self.assertIsNone(workflow.find_comment(page))
        title.inner_text.return_value = '评论 0'
        workflow.comment_inventory.return_value['ids'] = []
        self.assertIsNone(workflow.find_comment(page))

    def test_pending_comment_is_rechecked_but_not_automatically_retried(self):
        workflow = self.make_workflow()
        page = MagicMock()
        page.locator.return_value.count.return_value = 1
        page.locator.return_value.input_value.return_value = ''
        workflow.pages = {'1': page}
        workflow.guard = MagicMock()
        workflow.find_comment = MagicMock(side_effect=[None, None])
        workflow.reload_checked = MagicMock()
        workflow.store.articles.return_value = [{'id': '1', 'comment_state': 'pending', 'comment_text': '原评论'}]
        workflow.article_state = MagicMock(return_value={'side': True, 'like': True, 'collect': True})

        workflow.submit_comment = MagicMock()
        with self.assertRaises(Uncertain):
            workflow.comments()
        self.assertEqual(workflow.bridge.wait_user.call_args.args[0], 'review')
        workflow.reload_checked.assert_called_once()
        workflow.submit_comment.assert_not_called()
        workflow.store.confirm_comment.assert_not_called()

    def test_pending_comment_retries_only_after_user_confirms_absence(self):
        workflow = self.make_workflow()
        page = MagicMock()
        page.locator.return_value.count.return_value = 1
        page.locator.return_value.input_value.return_value = ''
        workflow.pages = {'1': page}
        workflow.guard = MagicMock()
        workflow.find_comment = MagicMock(side_effect=[None, None])
        workflow.reload_checked = MagicMock()
        workflow.bridge.wait_user.return_value = 'retry'
        workflow.store.articles.return_value = [{'id': '1', 'comment_state': 'pending', 'comment_text': '原评论'}]
        workflow.article_state = MagicMock(return_value={'side': True, 'like': True, 'collect': True})
        workflow.submit_comment = MagicMock(return_value={'id': 'c1', 'text': '原评论'})
        workflow.comments()
        workflow.submit_comment.assert_called_once_with(page, '1', '原评论', retry_of=0)
        self.assertNotIn(unittest.mock.call('1', comment_state='unknown'), workflow.store.set_article.call_args_list)
        page.close.assert_called_once()

    def test_pending_comment_found_after_user_review_is_not_retried(self):
        workflow = self.make_workflow()
        page = MagicMock()
        page.locator.return_value.count.return_value = 1
        page.locator.return_value.input_value.return_value = ''
        workflow.pages = {'1': page}
        workflow.guard = MagicMock()
        workflow.find_comment = MagicMock(side_effect=[None, {'id': 'c1', 'text': '原评论'}])
        workflow.reload_checked = MagicMock()
        workflow.bridge.wait_user.return_value = 'retry'
        workflow.store.articles.return_value = [{'id': '1', 'comment_state': 'pending', 'comment_text': '原评论'}]
        workflow.article_state = MagicMock(return_value={'side': True, 'like': True, 'collect': True})
        workflow.submit_comment = MagicMock()
        workflow.comments()
        workflow.submit_comment.assert_not_called()
        page.close.assert_called_once()

    def test_manual_handoff_waits_for_network_and_marks_pending(self):
        workflow = self.make_workflow()
        workflow.current_batches = MagicMock(return_value=[{'urls': '[["1", "https://blog.csdn.net/a/article/details/1"]]'}])
        with tempfile.TemporaryDirectory() as directory:
            workflow.root = Path(directory)
            path = workflow.root / 'manual-handoff.json'
            path.write_text(json.dumps({'account': 'me', 'article_id': '1', 'state': 'pending'}), encoding='utf-8')
            workflow.load_manual_handoff()
            self.assertEqual(workflow.bridge.wait_user.call_args.args[0], 'network')
            self.assertTrue(json.loads(path.read_text(encoding='utf-8'))['network_confirmed'])
            workflow.store.articles.return_value = [{'id': '1', 'comment_state': 'unknown'}]
            workflow.apply_manual_handoff()
            workflow.store.set_article.assert_called_once_with('1', comment_state='pending')
            workflow.resolve_manual_handoff('1', 'confirmed')
            self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['state'], 'resolved')

    def test_manual_handoff_does_not_retry_an_unconfirmed_comment(self):
        workflow = self.make_workflow()
        with tempfile.TemporaryDirectory() as directory:
            workflow.root = Path(directory)
            path = workflow.root / 'manual-handoff.json'
            path.write_text(json.dumps({'account': 'me', 'article_id': '1', 'state': 'pending',
                                        'network_confirmed': True, 'comment_text': '保留的评论草稿'}), encoding='utf-8')
            workflow.load_manual_handoff()
            page = MagicMock()
            page.locator.return_value.count.return_value = 1
            page.locator.return_value.input_value.return_value = ''
            workflow.pages = {'1': page}
            workflow.guard = MagicMock()
            workflow.find_comment = MagicMock(return_value=None)
            workflow.store.articles.return_value = [{'id': '1', 'comment_state': 'pending', 'comment_text': '保留的评论草稿'}]
            workflow.article_state = MagicMock(return_value={'side': True, 'like': True, 'collect': True})

            workflow.reload_checked = MagicMock()
            workflow.submit_comment = MagicMock()
            with self.assertRaises(Uncertain):
                workflow.comments()
            self.assertEqual(workflow.bridge.wait_user.call_args.args[0], 'review')
            workflow.submit_comment.assert_not_called()
            self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['state'], 'pending')

    def test_manual_handoff_does_not_retry_a_comment_seen_earlier_in_this_run(self):
        workflow = self.make_workflow()
        workflow.manual_pending = '1'
        workflow.pages = {'1': MagicMock()}
        workflow.guard = MagicMock()
        workflow.find_comment = MagicMock(return_value=None)
        workflow.store.articles.return_value = [{'id': '1', 'comment_state': 'confirmed', 'comment_text': '评论'}]
        workflow.submit_comment = MagicMock()
        with self.assertRaises(Uncertain):
            workflow.comments()
        workflow.submit_comment.assert_not_called()

    def test_manual_handoff_does_not_retry_if_record_changes(self):
        workflow = self.make_workflow()
        with tempfile.TemporaryDirectory() as directory:
            workflow.root = Path(directory)
            path = workflow.root / 'manual-handoff.json'
            data = {'account': 'me', 'article_id': '1', 'state': 'pending', 'network_confirmed': True}
            path.write_text(json.dumps(data), encoding='utf-8')
            workflow.load_manual_handoff()
            data['network_confirmed'] = False
            path.write_text(json.dumps(data), encoding='utf-8')
            workflow.pages = {'1': MagicMock()}
            workflow.guard = MagicMock()
            workflow.find_comment = MagicMock(return_value=None)
            workflow.store.articles.return_value = [{'id': '1', 'comment_state': 'pending', 'comment_text': '草稿'}]
            workflow.submit_comment = MagicMock()
            with self.assertRaises(Uncertain):
                workflow.comments()
            workflow.submit_comment.assert_not_called()

    def test_manual_handoff_restores_draft_and_rechecks_cached_confirmation(self):
        workflow = self.make_workflow()
        workflow.current_batches = MagicMock(return_value=[{'urls': '[["1", "https://blog.csdn.net/a/article/details/1"]]'}])
        with tempfile.TemporaryDirectory() as directory:
            workflow.root = Path(directory)
            path = workflow.root / 'manual-handoff.json'
            path.write_text(json.dumps({'account': 'me', 'article_id': '1', 'state': 'pending',
                                        'network_confirmed': True, 'comment_text': '保留的评论草稿'}), encoding='utf-8')
            workflow.load_manual_handoff()
            workflow.store.articles.return_value = [{'id': '1', 'comment_state': 'confirmed', 'comment_text': '旧记录'}]
            workflow.apply_manual_handoff()
            workflow.store.set_article.assert_called_once_with('1', comment_state='pending', comment_text='保留的评论草稿')

    def test_manual_handoff_does_not_overwrite_newer_pending_draft(self):
        workflow = self.make_workflow()
        workflow.current_batches = MagicMock(return_value=[{'urls': '[["1", "https://blog.csdn.net/a/article/details/1"]]'}])
        with tempfile.TemporaryDirectory() as directory:
            workflow.root = Path(directory)
            (workflow.root / 'manual-handoff.json').write_text(json.dumps({
                'account': 'me', 'article_id': '1', 'state': 'pending', 'network_confirmed': True,
                'comment_text': '较早的草稿'}), encoding='utf-8')
            workflow.load_manual_handoff()
            workflow.store.articles.return_value = [{'id': '1', 'comment_state': 'pending', 'comment_text': '新的草稿'}]
            workflow.apply_manual_handoff()
            workflow.store.set_article.assert_not_called()

    def test_manual_handoff_fills_missing_pending_draft(self):
        workflow = self.make_workflow()
        workflow.current_batches = MagicMock(return_value=[{'urls': '[["1", "https://blog.csdn.net/a/article/details/1"]]'}])
        with tempfile.TemporaryDirectory() as directory:
            workflow.root = Path(directory)
            (workflow.root / 'manual-handoff.json').write_text(json.dumps({
                'account': 'me', 'article_id': '1', 'state': 'pending', 'network_confirmed': True,
                'comment_text': '保留的评论草稿'}), encoding='utf-8')
            workflow.load_manual_handoff()
            workflow.store.articles.return_value = [{'id': '1', 'comment_state': 'pending', 'comment_text': None}]
            workflow.apply_manual_handoff()
            workflow.store.set_article.assert_called_once_with('1', comment_text='保留的评论草稿')

    def test_manual_handoff_rejects_invalid_draft(self):
        workflow = self.make_workflow()
        with tempfile.TemporaryDirectory() as directory:
            workflow.root = Path(directory)
            (workflow.root / 'manual-handoff.json').write_text(json.dumps({
                'account': 'me', 'article_id': '1', 'state': 'pending', 'comment_text': ['错误类型']}), encoding='utf-8')
            with self.assertRaises(Uncertain):
                workflow.load_manual_handoff()
        workflow.bridge.wait_user.assert_not_called()

    def test_manual_handoff_must_be_in_current_scan_not_just_old_database(self):
        workflow = self.make_workflow()
        workflow.manual_pending = '1'
        workflow.current_batches = MagicMock(return_value=[])
        workflow.store.articles.return_value = [{'id': '1', 'comment_state': 'confirmed', 'comment_text': '旧记录'}]
        with self.assertRaises(Uncertain):
            workflow.apply_manual_handoff()
        workflow.store.set_article.assert_not_called()

    def test_manual_pending_is_rechecked_before_other_interactions(self):
        workflow = self.make_workflow()
        workflow.manual_pending = '1'
        workflow.pages = {'1': MagicMock()}
        workflow.scan = workflow.apply_manual_handoff = workflow.open_articles = MagicMock()
        workflow.batch_keys = ["planned"]
        order = []
        workflow.find_comment = MagicMock(side_effect=lambda page: order.append('check'))
        def complete_comments(**kwargs):
            order.append('comments')
            workflow.manual_pending = ''
            workflow.pages.clear()
        workflow.comments = MagicMock(side_effect=complete_comments)
        workflow.receipts = MagicMock(side_effect=lambda: order.append('receipt'))
        workflow.supplement_receipts = MagicMock(side_effect=lambda: order.append('supplement'))
        workflow.log_summary = MagicMock()
        workflow.execute()
        self.assertEqual(order, ['check', 'comments', 'receipt', 'supplement'])

    def test_manual_pending_already_deferred_is_not_scanned_again(self):
        workflow = self.make_workflow()
        workflow.batch_keys = ["planned"]
        workflow.manual_pending = '1'
        workflow.unconfirmed_articles.add('1')
        workflow.pages = {'1': MagicMock()}
        workflow.pages['1'].is_closed.return_value = True
        workflow.page = MagicMock()
        workflow.page.is_closed.return_value = False
        workflow.guard = MagicMock()
        workflow.current_user = MagicMock(return_value=workflow.own)
        workflow.article_queue = []
        workflow.scan = workflow.apply_manual_handoff = workflow.open_articles = MagicMock()
        workflow.find_comment = MagicMock()
        workflow.comments = MagicMock()
        workflow.receipts, workflow.supplement_receipts, workflow.log_summary = MagicMock(), MagicMock(), MagicMock()
        workflow.execute()
        self.assertTrue(any('1 篇文章' in call.args[0] and '待核验' in call.args[0]
                            for call in workflow.bridge.log.call_args_list))
        workflow.find_comment.assert_not_called()
        workflow.receipts.assert_called_once()

    def test_unreadable_manual_pending_stops_before_other_interactions(self):
        workflow = self.make_workflow()
        workflow.batch_keys = ["planned"]
        workflow.manual_pending = '1'
        workflow.pages = {'1': MagicMock()}
        workflow.scan = workflow.apply_manual_handoff = workflow.open_articles = MagicMock()
        workflow.find_comment = MagicMock(side_effect=Uncertain('评论未加载完整'))
        workflow.collect_article = MagicMock()
        workflow.comments = workflow.receipts = workflow.log_summary = MagicMock()
        with self.assertRaises(Uncertain):
            workflow.execute()
        workflow.collect_article.assert_not_called()

    def test_unresolved_manual_handoff_blocks_receipts(self):
        workflow = self.make_workflow()
        workflow.batch_keys = ["planned"]
        workflow.manual_pending = '1'
        workflow.pages = {'1': MagicMock()}
        workflow.scan = workflow.apply_manual_handoff = workflow.open_articles = MagicMock()
        workflow.find_comment = MagicMock(return_value=None)
        workflow.comments = MagicMock()
        workflow.receipts = MagicMock()
        with self.assertRaises(Uncertain):
            workflow.execute()
        workflow.receipts.assert_not_called()

    def test_corrupt_manual_handoff_stops_before_interaction(self):
        workflow = self.make_workflow()
        with tempfile.TemporaryDirectory() as directory:
            workflow.root = Path(directory)
            (workflow.root / 'manual-handoff.json').write_text('[]', encoding='utf-8')
            with self.assertRaises(Uncertain):
                workflow.load_manual_handoff()
        workflow.bridge.wait_user.assert_not_called()

    def test_existing_identical_receipt_does_not_prove_new_send(self):
        workflow = self.make_workflow()
        link = 'https://blog.csdn.net/me/article/details/99'
        text = reciprocal_parts(1, [link], [('https://blog.csdn.net/a/article/details/1', '2026-11-12')])[0]
        workflow.return_articles = MagicMock(return_value=[link])
        workflow.current_batches = MagicMock(return_value=[{
            'key': 'k', 'contact': '作者', 'session': 'uid', 'source_time': '2026-11-12T10:00',
            'urls': '[["1", "https://blog.csdn.net/a/article/details/1"]]',
            'receipt_state': 'none',
        }])
        workflow.store.articles.return_value = [{'id': '1', 'comment_state': 'confirmed', 'comment_id': 'c1', 'liked': 1, 'collected': 1}]
        workflow.store.source_ownership.return_value = {('k', '1'): 'own'}
        workflow.open_chat = MagicMock()
        workflow.load_history = MagicMock()
        workflow.read_messages = MagicMock(return_value=[])
        workflow.guard = MagicMock()
        workflow.current_user = MagicMock(return_value='me')
        page, editor, sent = MagicMock(), MagicMock(), MagicMock()
        page.url = 'https://im.csdn.net/ichat/uid'
        editor.is_enabled.return_value = True
        editor.input_value.side_effect = ['', text, text, text, text, text]
        sent.count.return_value = 1
        page.locator.side_effect = lambda selector: editor if selector == '#messageText' else MagicMock(get_by_text=lambda *a, **kw: sent)
        page.wait_for_function.side_effect = BrowserTimeout('no new message')
        workflow.page = page
        fresh = Batch('k', '作者', 'uid', 'time', [('1', 'https://blog.csdn.net/a/article/details/1')])
        with patch('workflow.batches_from_messages', return_value=[fresh]):
            workflow.receipts()
        workflow.store.record_receipts.assert_called_once_with(['k'], text, 'pending')

    def test_receipt_waits_until_sending_indicator_disappears(self):
        workflow = self.make_workflow()
        link = 'https://blog.csdn.net/me/article/details/99'
        text = reciprocal_parts(1, [link], [('https://blog.csdn.net/a/article/details/1', '2026-11-12')])[0]
        workflow.return_articles = MagicMock(return_value=[link])
        workflow.current_batches = MagicMock(return_value=[{
            'key': 'k', 'contact': '作者', 'session': 'uid', 'source_time': '2026-11-12T10:00',
            'urls': '[["1", "https://blog.csdn.net/a/article/details/1"]]', 'receipt_state': 'none',
        }])
        workflow.store.articles.return_value = [{'id': '1', 'comment_state': 'confirmed', 'comment_id': 'c1', 'liked': 1, 'collected': 1}]
        workflow.store.source_ownership.return_value = {('k', '1'): 'own'}
        workflow.open_chat = MagicMock()
        workflow.load_history = MagicMock()
        workflow.reload_checked = MagicMock()
        workflow.read_messages = MagicMock(return_value=[])
        workflow.guard = MagicMock()
        workflow.current_user = MagicMock(return_value='me')
        page, editor, sent = MagicMock(), MagicMock(), MagicMock()
        page.url = 'https://im.csdn.net/ichat/uid'
        editor.is_enabled.return_value = True
        editor.input_value.side_effect = ['', text, text, text, text, text]
        sent.count.side_effect = [0, 1]
        sent.last.evaluate.side_effect = [
            {'text': text, 'links': ['https://blog.csdn.net/a/article/details/1', link], 'failed': False, 'pending': True},
            {'text': text, 'links': ['https://blog.csdn.net/a/article/details/1', link], 'failed': False, 'pending': False},
            {'text': text, 'links': ['https://blog.csdn.net/a/article/details/1', link], 'failed': False, 'pending': False},
        ]
        page.locator.side_effect = lambda selector: editor if selector == '#messageText' else MagicMock(get_by_text=lambda *a, **kw: sent)
        workflow.page = page
        fresh = Batch('k', '作者', 'uid', 'time', [('1', 'https://blog.csdn.net/a/article/details/1')])
        with patch('workflow.batches_from_messages', return_value=[fresh]):
            workflow.receipts()
        self.assertEqual(sent.last.evaluate.call_count, 3)
        self.assertEqual([call.args[2] for call in workflow.store.record_receipts.call_args_list], ['pending', 'sent'])

    def test_missing_like_prevents_any_receipt(self):
        workflow = self.make_workflow()
        workflow.current_batches = MagicMock(return_value=[{
            'key': 'k', 'contact': '作者', 'session': 'uid',
            'urls': '[["1", "https://blog.csdn.net/a/article/details/1"]]', 'receipt_state': 'none',
        }])
        workflow.store.articles.return_value = [{'id': '1', 'comment_state': 'confirmed', 'comment_id': 'c1', 'liked': 0, 'collected': 1}]
        workflow.store.source_ownership.return_value = {('k', '1'): 'own'}
        workflow.open_chat = MagicMock(side_effect=AssertionError('不应打开私信'))
        with self.assertRaises(Uncertain):
            workflow.receipts()
        workflow.store.record_receipts.assert_not_called()

    def test_deferred_article_does_not_receive_receipt(self):
        workflow = self.make_workflow()
        workflow.unconfirmed_articles.add('1')
        workflow.current_batches = MagicMock(return_value=[{
            'key': 'k', 'contact': '作者', 'session': 'uid',
            'urls': '[["1", "https://blog.csdn.net/a/article/details/1"]]', 'receipt_state': 'none',
        }])
        workflow.store.articles.return_value = [{'id': '1', 'comment_state': 'unknown', 'comment_id': None, 'liked': 0, 'collected': 1}]
        workflow.store.source_ownership.return_value = {('k', '1'): 'own'}
        workflow.open_chat = MagicMock(side_effect=AssertionError('不应打开未完成的会话'))
        workflow.receipts()
        workflow.open_chat.assert_not_called()
        workflow.store.record_receipts.assert_not_called()

    def test_deferred_article_with_old_confirmed_state_does_not_receive_receipt(self):
        workflow = self.make_workflow()
        workflow.unconfirmed_articles.add('1')
        workflow.current_batches = MagicMock(return_value=[{
            'key': 'k', 'contact': '作者', 'session': 'uid',
            'urls': '[["1", "https://blog.csdn.net/a/article/details/1"]]', 'receipt_state': 'none',
        }])
        workflow.store.articles.return_value = [{'id': '1', 'comment_state': 'confirmed', 'comment_id': 'c1', 'liked': 1, 'collected': 1}]
        workflow.store.source_ownership.return_value = {('k', '1'): 'own'}
        workflow.open_chat = MagicMock(side_effect=AssertionError('待核验文章不应发送回执'))
        workflow.receipts()
        workflow.open_chat.assert_not_called()
        workflow.store.record_receipts.assert_not_called()

    def test_missing_comment_id_prevents_any_receipt(self):
        workflow = self.make_workflow()
        workflow.current_batches = MagicMock(return_value=[{
            'key': 'k', 'contact': '作者', 'session': 'uid',
            'urls': '[["1", "https://blog.csdn.net/a/article/details/1"]]', 'receipt_state': 'none',
        }])
        workflow.store.articles.return_value = [{'id': '1', 'comment_state': 'confirmed', 'comment_id': None,
                                                  'liked': 1, 'collected': 1}]
        workflow.store.source_ownership.return_value = {('k', '1'): 'own'}
        workflow.open_chat = MagicMock(side_effect=AssertionError('不应打开私信'))
        with self.assertRaises(Uncertain):
            workflow.receipts()
        workflow.store.record_receipts.assert_not_called()

    def test_failed_receipt_bubble_must_remain_pending(self):
        workflow = self.make_workflow()
        link = 'https://blog.csdn.net/me/article/details/99'
        text = reciprocal_parts(1, [link], [('https://blog.csdn.net/a/article/details/1', '2026-11-12')])[0]
        workflow.return_articles = MagicMock(return_value=[link])
        workflow.current_batches = MagicMock(return_value=[{
            'key': 'k', 'contact': '作者', 'session': 'uid', 'source_time': '2026-11-12T10:00',
            'urls': '[["1", "https://blog.csdn.net/a/article/details/1"]]', 'receipt_state': 'none',
        }])
        workflow.store.articles.return_value = [{'id': '1', 'comment_state': 'confirmed', 'comment_id': 'c1', 'liked': 1, 'collected': 1}]
        workflow.store.source_ownership.return_value = {('k', '1'): 'own'}
        workflow.open_chat = MagicMock()
        workflow.load_history = MagicMock()
        workflow.read_messages = MagicMock(return_value=[])
        workflow.guard = MagicMock()
        workflow.current_user = MagicMock(return_value='me')
        page, editor, sent = MagicMock(), MagicMock(), MagicMock()
        page.url = 'https://im.csdn.net/ichat/uid'
        editor.is_enabled.return_value = True
        editor.input_value.side_effect = ['', text, text, text, text, text]
        sent.count.return_value = 0
        sent.last.evaluate.return_value = {'text': text, 'links': ['https://blog.csdn.net/a/article/details/1', link], 'failed': True}
        page.locator.side_effect = lambda selector: editor if selector == '#messageText' else MagicMock(get_by_text=lambda *a, **kw: sent)
        workflow.page = page
        fresh = Batch('k', '作者', 'uid', 'time', [('1', 'https://blog.csdn.net/a/article/details/1')])
        with patch('workflow.batches_from_messages', return_value=[fresh]):
            workflow.receipts()
        workflow.store.record_receipts.assert_called_once_with(['k'], text, 'pending')

    def test_receipt_does_not_send_when_return_articles_are_unconfirmed(self):
        workflow = self.make_workflow()
        workflow.current_batches = MagicMock(return_value=[{
            'key': 'k', 'contact': '作者', 'session': 'uid', 'source_time': '2026-11-12T10:00',
            'urls': '[["1", "https://blog.csdn.net/a/article/details/1"]]', 'receipt_state': 'none',
        }])
        workflow.store.articles.return_value = [{'id': '1', 'comment_state': 'confirmed', 'comment_id': 'c1', 'liked': 1, 'collected': 1}]
        workflow.store.source_ownership.return_value = {('k', '1'): 'own'}
        workflow.open_chat = workflow.load_history = MagicMock()
        workflow.read_messages = MagicMock(return_value=[])
        workflow.return_articles = MagicMock(side_effect=Uncertain('候选文章未确认'))
        workflow.page = MagicMock()
        workflow.page.url = 'https://im.csdn.net/ichat/uid'
        fresh = Batch('k', '作者', 'uid', 'time', [('1', 'https://blog.csdn.net/a/article/details/1')])
        with patch('workflow.batches_from_messages', return_value=[fresh]), self.assertRaises(Uncertain):
            workflow.receipts()
        workflow.page.locator.assert_not_called()
        workflow.store.record_receipts.assert_not_called()

    def test_other_authors_article_never_gets_a_receipt(self):
        workflow = self.make_workflow()
        workflow.current_batches = MagicMock(return_value=[{
            'key': 'k', 'contact': '转发者', 'session': 'forwarder',
            'urls': '[["1", "https://blog.csdn.net/author/article/details/1"]]',
            'receipt_state': 'none',
        }])
        workflow.store.articles.return_value = [{'id': '1', 'comment_state': 'confirmed'}]
        workflow.store.source_ownership.return_value = {('k', '1'): 'other'}
        workflow.open_chat = MagicMock()
        workflow.receipts()
        workflow.open_chat.assert_not_called()
        workflow.store.record_receipts.assert_not_called()

    def test_summary_counts_only_verified_three_actions(self):
        workflow = self.make_workflow()
        workflow.current_batches = MagicMock(return_value=[
            {'contact': '甲', 'receipt_state': 'sent', 'urls': '[["1", "u"], ["2", "v"]]'},
            {'contact': '乙', 'receipt_state': 'none', 'urls': '[["3", "w"]]'},
        ])
        workflow.store.articles.return_value = [
            {'id': '1', 'liked': 1, 'collected': 1, 'comment_state': 'confirmed', 'comment_id': 'c1'},
            {'id': '2', 'liked': 0, 'collected': 1, 'comment_state': 'confirmed', 'comment_id': 'c2'},
            {'id': '3', 'liked': None, 'collected': None, 'comment_state': 'unavailable'},
        ]
        workflow.log_summary()
        self.assertIn('三项已确认 1 篇，404 1 篇，其他待核验 1 篇', workflow.bridge.log.call_args.args[0])

    def test_scan_freezes_loaded_contacts_and_records_unanswered_messages(self):
        workflow = self.make_workflow()
        page, rows = MagicMock(), MagicMock()
        rows.evaluate_all.return_value = [
            {'name': '联系人', 'relation': '好友', 'unread': True},
            {'name': '另一人', 'relation': '好友', 'unread': True},
            {'name': 'CSDN系统', 'relation': '官方'},
        ]
        page.locator.side_effect = lambda selector: rows if selector == '.msg-item_inner' else MagicMock()
        page.url = 'https://im.csdn.net/ichat/user1'
        workflow.page = page
        workflow.load_chat_list = MagicMock(side_effect=AssertionError('不应加载启动范围之外的联系人'))
        workflow.open_chat = MagicMock()
        workflow.load_history = MagicMock()
        workflow.read_messages = MagicMock(return_value=[{'own': False, 'time': '', 'text': '你好', 'links': []}])
        workflow.scan()
        self.assertEqual(workflow.incoming_last, {'联系人', '另一人'})
        self.assertEqual([call.args[0] for call in workflow.open_chat.call_args_list], ['联系人', '另一人'])
        self.assertEqual(workflow.load_history.call_count, 2)
        workflow.load_chat_list.assert_not_called()

    def test_scan_prioritizes_unread_then_possible_unanswered_and_excludes_official(self):
        workflow = self.make_workflow()
        page, rows = MagicMock(), MagicMock()
        rows.evaluate_all.return_value = [
            {'name': '已读', 'relation': '好友', 'unread': False, 'readed': True},
            {'name': '可能未回复', 'relation': '好友', 'unread': False, 'readed': False},
            {'name': '未读好友', 'relation': '好友', 'unread': True, 'readed': False},
            {'name': 'CSDN商城', 'relation': '官方', 'unread': True, 'readed': False},
        ]
        page.locator.side_effect = lambda selector: rows if selector == '.msg-item_inner' else MagicMock()
        page.url = 'https://im.csdn.net/ichat/user1'
        workflow.page = page
        workflow.open_chat, workflow.load_history = MagicMock(), MagicMock()
        workflow.read_messages = MagicMock(return_value=[{'own': False, 'time': '', 'text': '你好', 'links': []}])
        workflow.scan()
        self.assertEqual([call.args[0] for call in workflow.open_chat.call_args_list], ['未读好友'])
        self.assertEqual(workflow.incoming_last, {'未读好友'})

    def test_zero_unread_scans_only_first_twenty_ordinary_sessions(self):
        workflow = self.make_workflow()
        workflow.store = Store(workflow.root / 'state.sqlite3')
        page, rows = MagicMock(), MagicMock()
        rows.evaluate_all.return_value = ([{'name': 'CSDN商城', 'relation': '官方', 'unread': False}] +
            [{'name': f'联系人{i}', 'relation': '好友', 'avatar': f'avatar{i}', 'unread': False,
              'last_time': '08:00', 'preview': '已回访'} for i in range(25)])
        for i in range(5):
            workflow.store.save_daily_scan('2026-11-14', f'联系人{i}', f'avatar{i}', f'session{i}', [], [], False, [],
                                           preview_hash=chat_preview_hash('08:00', '已回访'))
        page.locator.side_effect = lambda selector: rows if selector == '.msg-item_inner' else MagicMock()
        page.url = 'https://im.csdn.net/ichat/user1'
        workflow.page = page
        workflow.open_chat, workflow.load_history = MagicMock(), MagicMock()
        workflow.read_messages = MagicMock(return_value=[])
        with patch('workflow.now_shanghai', return_value=datetime(2026, 11, 14, 12)):
            workflow.scan()
        self.assertEqual([call.args[0] for call in workflow.open_chat.call_args_list], [f'联系人{i}' for i in range(5, 20)])
        self.assertEqual(workflow.scan_checked, 15)
        self.assertFalse(workflow.no_unread)

    def test_final_recheck_includes_read_and_previously_scanned_contacts(self):
        workflow = self.make_workflow()
        workflow.store = Store(workflow.root / 'state.sqlite3')
        page, rows = MagicMock(), MagicMock()
        rows.evaluate_all.return_value = [
            {'name': f'联系人{i}', 'relation': '好友', 'avatar': f'avatar{i}', 'unread': i == 0}
            for i in range(25)]
        workflow.store.save_daily_scan('2026-11-14', '联系人1', 'avatar1', 'session1', [], [], False, [])
        page.locator.side_effect = lambda selector: rows if selector == '.msg-item_inner' else MagicMock()
        page.url = 'https://im.csdn.net/ichat/user1'
        workflow.page = page
        workflow.open_chat, workflow.load_history = MagicMock(), MagicMock()
        workflow.read_messages = MagicMock(return_value=[])
        with patch('workflow.now_shanghai', return_value=datetime(2026, 11, 14, 12)):
            workflow.scan(recheck_recent=True)
        self.assertEqual([call.args[0] for call in workflow.open_chat.call_args_list],
                         [f'联系人{i}' for i in range(20)])

    def test_execute_scans_both_groups_before_processing_all_batches(self):
        workflow = self.make_workflow()
        events = []
        def scan(recheck_recent=False):
            events.append('补查' if recheck_recent else '扫描')
            workflow.batch_keys.append('后续' if recheck_recent else '初始')
        workflow.scan = MagicMock(side_effect=scan)
        workflow.apply_manual_handoff = MagicMock()
        workflow.process_batches = MagicMock(side_effect=lambda: events.extend(workflow.batch_keys))
        workflow.log_summary = MagicMock()
        workflow.execute()
        self.assertEqual(events, ['扫描', '补查', '初始', '后续'])

    def test_zero_unread_finds_accidentally_read_article(self):
        workflow = self.make_workflow()
        workflow.store = Store(workflow.root / 'state.sqlite3')
        page, rows = MagicMock(), MagicMock()
        rows.evaluate_all.return_value = [{'name': '作者', 'relation': '好友', 'unread': False}]
        page.locator.side_effect = lambda selector: rows if selector == '.msg-item_inner' else MagicMock()
        page.url = 'https://im.csdn.net/ichat/author'
        workflow.page = page
        workflow.open_chat, workflow.load_history = MagicMock(), MagicMock()
        link = 'https://blog.csdn.net/author/article/details/123'
        done = 'https://blog.csdn.net/author/article/details/122'
        workflow.store.save_batch(Batch('prior', '作者', 'author', '2026-11-13T08:00', [('122', done)]))
        workflow.store.set_source_ownership('prior', '122', 'own')
        workflow.store.set_article('122', liked=1, collected=1, comment_state='confirmed', comment_id='c122')
        workflow.read_messages = MagicMock(return_value=[{'own': False, 'time': '2026-11-14 08:00', 'text': f'{done} {link}', 'links': [done, link]}])
        with patch('workflow.now_shanghai', return_value=datetime(2026, 11, 14, 12)), patch('workflow.datetime') as clock:
            clock.now.return_value = datetime(2026, 11, 14, 12)
            clock.fromisoformat.side_effect = datetime.fromisoformat
            workflow.scan()
            workflow.prepare_articles()
        workflow.open_chat.assert_called_once_with('作者')
        self.assertEqual([item[0] for item in workflow.article_queue], ['123'])

    def test_no_ordinary_sessions_ends_without_interaction_or_receipts(self):
        workflow = self.make_workflow()
        page, rows = MagicMock(), MagicMock()
        rows.evaluate_all.return_value = []
        page.locator.side_effect = lambda selector: rows if selector == '.msg-item_inner' else MagicMock()
        workflow.page = page
        workflow.open_chat = MagicMock()
        workflow.open_articles = MagicMock()
        workflow.receipts = MagicMock()
        workflow.supplement_receipts = MagicMock()
        workflow.execute()
        workflow.open_chat.assert_not_called()
        workflow.open_articles.assert_not_called()
        workflow.receipts.assert_not_called()
        workflow.supplement_receipts.assert_not_called()
        self.assertTrue(any('未发现需要回访的人' in call.args[0] for call in workflow.bridge.log.call_args_list))

    def test_empty_scan_restores_only_matching_unfinished_cached_batches(self):
        workflow = self.make_workflow()
        workflow.store = Store(workflow.root / 'state.sqlite3')
        for key, contact, receipt in (
            ('resume', '作者', 'none'), ('pending', '作者', 'pending'),
            ('sent', '作者', 'sent'), ('ambiguous', '作者', 'ambiguous'),
            ('deferred', '作者', 'none'), ('wrong_contact', '其他人', 'none'),
            ('changed_avatar', '作者', 'none'),
        ):
            session = 'old_uid' if key == 'changed_avatar' else 'uid'
            workflow.store.save_batch(Batch(key, contact, session, '2026-11-14T08:00',
                [(key, f'https://blog.csdn.net/{contact}/article/details/{key}')], receipt))
        workflow.store.save_daily_scan('2026-11-14', '作者', 'avatar', 'uid',
            ['resume', 'pending', 'sent', 'ambiguous', 'deferred', 'wrong_contact', 'missing'],
            ['deferred'], False, [], preview_hash=chat_preview_hash('08:00', '已回访'))
        workflow.store.save_daily_scan('2026-11-14', '作者', 'old-avatar', 'old_uid',
            ['changed_avatar'], [], False, [])
        page, rows = MagicMock(), MagicMock()
        rows.evaluate_all.return_value = [{'name': '作者', 'relation': '好友', 'avatar': 'avatar', 'unread': False,
                                           'last_time': '08:00', 'preview': '已回访'}]
        page.locator.side_effect = lambda selector: rows if selector == '.msg-item_inner' else MagicMock()
        workflow.page = page
        workflow.open_chat = MagicMock()

        with patch('workflow.now_shanghai', return_value=datetime(2026, 11, 14, 12)):
            workflow.scan()

        self.assertTrue(workflow.no_unread)
        self.assertEqual(workflow.batch_keys, ['resume', 'pending'])
        self.assertEqual([row['key'] for row in workflow.current_batches()], ['resume', 'pending'])
        workflow.open_chat.assert_not_called()

    def test_cached_audit_includes_completed_pending_and_undated_without_visiting(self):
        workflow = self.make_workflow()
        workflow.audit_only = True
        workflow.store = Store(workflow.root / 'state.sqlite3')
        for aid, state in [('21', 'sent'), ('22', 'pending'), ('23', 'ambiguous'), ('24', 'none')]:
            workflow.store.save_batch(Batch(aid, '作者', 'other' if aid == '24' else 'uid',
                'unknown' if aid == '23' else '2026-11-14T08:00',
                [(aid, f'https://blog.csdn.net/uid/article/details/{aid}')], state))
        workflow.store.save_daily_scan('2026-11-14', '作者', 'avatar', 'uid',
            ['21', '22', '24'], ['23'], True, [], preview_hash=chat_preview_hash('08:00', '文章'))
        workflow.chat_sidebar_rows = MagicMock(return_value=[dict(name='作者', relation='好友',
            avatar='avatar', unread=False, last_time='08:00', preview='文章')])
        workflow.read_sidebar_chat = MagicMock()
        workflow.process_batches = MagicMock()
        with patch('workflow.now_shanghai', return_value=datetime(2026, 11, 14, 12)):
            workflow.execute()
        self.assertEqual(workflow.batch_keys, ['21', '22'])
        self.assertEqual(workflow.deferred_keys, ['23'])
        self.assertEqual(workflow.incoming_last, {'作者'})
        self.assertIn('来源批次：3', workflow.write_report().read_text(encoding='utf-8'))
        workflow.read_sidebar_chat.assert_not_called()
        workflow.process_batches.assert_not_called()

    def test_same_cached_chat_is_restored_once_but_changed_preview_is_read(self):
        workflow = self.make_workflow()
        workflow.store = Store(workflow.root / 'state.sqlite3')
        workflow.scanned_contacts = {}
        workflow.store.save_daily_scan('2026-11-14', '作者', 'avatar', 'uid',
            [], [], False, [], preview_hash=chat_preview_hash('08:00', '已回访'))
        row = dict(name='作者', relation='好友', avatar='avatar', unread=False, last_time='08:00', preview='已回访')
        workflow.chat_sidebar_rows = MagicMock(return_value=[row])
        workflow.read_sidebar_chat = MagicMock(return_value=('uid', []))
        with patch('workflow.now_shanghai', return_value=datetime(2026, 11, 14, 12)):
            workflow.scan()
            workflow.scan(recheck_recent=True)
            self.assertEqual(sum('沿用 1 个摘要' in c.args[0] for c in workflow.bridge.log.call_args_list), 1)
            row['preview'] = '更新的消息'
            workflow.scan(recheck_recent=True)
        workflow.read_sidebar_chat.assert_called_once_with(row)

    def test_empty_scan_does_not_restore_ambiguous_contact_names(self):
        workflow = self.make_workflow()
        workflow.store = Store(workflow.root / 'state.sqlite3')
        for avatar, session, key in (('avatar-a', 'uid-a', 'a'), ('avatar-b', 'uid-b', 'b')):
            workflow.store.save_batch(Batch(key, '同名联系人', session, '2026-11-14T08:00',
                [(key, f'https://blog.csdn.net/author/article/details/{key}')]))
            workflow.store.save_daily_scan('2026-11-14', '同名联系人', avatar, session,
                [key], [], False, [])
        page, rows = MagicMock(), MagicMock()
        rows.evaluate_all.return_value = [
            {'name': '同名联系人', 'relation': '好友', 'avatar': 'avatar-a', 'unread': False},
            {'name': '同名联系人', 'relation': '好友', 'avatar': 'avatar-b', 'unread': False},
        ]
        page.locator.side_effect = lambda selector: rows if selector == '.msg-item_inner' else MagicMock()
        workflow.page = page
        workflow.open_chat = MagicMock()

        with patch('workflow.now_shanghai', return_value=datetime(2026, 11, 14, 12)):
            workflow.scan()

        self.assertEqual(workflow.batch_keys, [])
        workflow.open_chat.assert_not_called()

    def test_no_unread_with_recovered_batches_reaches_receipt_guards(self):
        workflow = self.make_workflow()
        workflow.no_unread = True
        workflow.batch_keys = ['resume']
        workflow.article_queue = []
        workflow.pages = {}
        workflow.scan = MagicMock()
        workflow.apply_manual_handoff = workflow.open_articles = MagicMock()
        workflow.comments = MagicMock()
        workflow.reconcile_unconfirmed_comments = MagicMock()
        workflow.receipts = MagicMock()
        workflow.supplement_receipts = MagicMock()
        workflow.log_summary = MagicMock()
        workflow.store.comment_limit_active.return_value = False

        workflow.execute()

        workflow.receipts.assert_called_once_with()
        workflow.supplement_receipts.assert_called_once_with()

    def test_daily_scan_skips_read_session_but_unread_is_always_scanned(self):
        workflow = self.make_workflow()
        workflow.store = Store(workflow.root / 'state.sqlite3')
        page, rows = MagicMock(), MagicMock()
        entry = {'name': '作者', 'relation': '好友', 'avatar': 'https://img.example/avatar', 'unread': True,
                 'unread_badge': '1', 'last_time': '08:00', 'preview': '分享文章'}
        rows.evaluate_all.side_effect = lambda script, *args: [entry.copy()]
        page.locator.side_effect = lambda selector: rows if selector == '.msg-item_inner' else MagicMock()
        page.url = 'https://im.csdn.net/ichat/author'
        workflow.page = page
        workflow.open_chat, workflow.load_history = MagicMock(), MagicMock()
        link = 'https://blog.csdn.net/author/article/details/123'
        workflow.read_messages = MagicMock(return_value=[{'own': False, 'time': '2026-11-14 08:00', 'text': link, 'links': [link]}])
        with patch('workflow.now_shanghai', return_value=datetime(2026, 11, 14, 12)), patch('workflow.datetime') as clock:
            clock.now.return_value = datetime(2026, 11, 14, 12)
            clock.fromisoformat.side_effect = datetime.fromisoformat
            workflow.scan()
            original_keys = workflow.batch_keys[:]
            self.assertEqual(len(original_keys), 1)
            resumed = self.make_workflow()
            resumed.root = workflow.root
            resumed.store = Store(workflow.root / 'state.sqlite3')
            resumed.page = page
            resumed.open_chat, resumed.load_history = MagicMock(), MagicMock()
            resumed.read_messages = workflow.read_messages
            workflow = resumed
            entry['unread'] = False
            entry['unread_badge'] = ''
            workflow.scan()
            workflow.open_chat.assert_not_called()
            self.assertEqual(workflow.batch_keys, original_keys)
            self.assertEqual([row['key'] for row in workflow.store.batches()], original_keys)
            self.assertTrue(workflow.no_unread)
            self.assertTrue(workflow.scan_finished)
            entry['unread'] = True
            entry['unread_badge'] = '1'
            workflow.batch_keys = []
            workflow.scan_checked = 0
            workflow.scan()
            workflow.open_chat.assert_called_once_with('作者')
            self.assertEqual(workflow.batch_keys, original_keys)

    def test_rechecks_updated_preview_and_never_caches_a_missing_incoming_link(self):
        workflow = self.make_workflow()
        workflow.store = Store(workflow.root / "state.sqlite3")
        page, rows = MagicMock(), MagicMock()
        link1, link2 = (f"https://blog.csdn.net/author/article/details/{number}" for number in (123, 124))
        entry = {"name": "作者", "relation": "好友", "avatar": "avatar", "unread": False,
                 "last_time": "08:00", "preview": link1}
        rows.evaluate_all.side_effect = lambda *args: [dict(entry)]
        page.locator.side_effect = lambda selector: rows if selector == ".msg-item_inner" else MagicMock()
        page.url = "https://im.csdn.net/ichat/author"
        workflow.page, workflow.open_chat, workflow.load_history = page, MagicMock(), MagicMock()
        messages = [{"own": False, "time": "2026-11-14 08:00", "text": link1}]
        workflow.read_messages = MagicMock(return_value=messages)
        with patch("workflow.now_shanghai", return_value=datetime(2026, 11, 14, 12)), patch("workflow.datetime") as clock:
            clock.now.return_value = datetime(2026, 11, 14, 12)
            clock.fromisoformat.side_effect = datetime.fromisoformat
            workflow.scan()
            workflow.scan(recheck_recent=True)
            self.assertEqual(workflow.open_chat.call_count, 1)
            entry.update(last_time="08:52", preview=link2)
            workflow.scan(recheck_recent=True)
            self.assertEqual(workflow.scan_checked, 0)
            self.assertEqual(workflow.store.daily_scans("2026-11-14")[0]["seen"], '["123"]')
            messages.append({"own": False, "time": "2026-11-14 08:52", "links": [link2]})
            workflow.scan(recheck_recent=True)
            self.assertEqual(workflow.store.daily_scans("2026-11-14")[0]["seen"], '["123", "124"]')
        self.assertEqual(workflow.open_chat.call_count, 3)

    def test_failed_scan_is_not_cached_and_tomorrow_scans_again(self):
        workflow = self.make_workflow()
        workflow.store = Store(workflow.root / 'state.sqlite3')
        page, rows = MagicMock(), MagicMock()
        rows.evaluate_all.return_value = [{'name': '作者', 'relation': '好友', 'avatar': 'avatar', 'unread': True}]
        page.locator.side_effect = lambda selector: rows if selector == '.msg-item_inner' else MagicMock()
        page.url = 'https://im.csdn.net/ichat/author'
        workflow.page = page
        workflow.open_chat = MagicMock()
        workflow.guard = MagicMock()
        workflow.load_history = MagicMock(side_effect=HistoryUnavailable('未加载'))
        workflow.read_messages = MagicMock(return_value=[])
        with patch('workflow.now_shanghai', return_value=datetime(2026, 11, 14, 12)):
            workflow.scan()
            self.assertEqual(workflow.store.daily_scans('2026-11-14'), [])
            workflow.load_history.side_effect = None
            workflow.scan()
            self.assertEqual(len(workflow.store.daily_scans('2026-11-14')), 1)
        workflow.open_chat.reset_mock()
        with patch('workflow.now_shanghai', return_value=datetime(2026, 11, 15, 9)):
            workflow.scan()
        workflow.open_chat.assert_called_once_with('作者')

    def test_scan_reports_deduplicated_pending_articles_from_local_evidence(self):
        workflow = self.make_workflow()
        page, rows = MagicMock(), MagicMock()
        rows.evaluate_all.return_value = [
            {'name': '甲', 'relation': '好友', 'unread': True}, {'name': '乙', 'relation': '好友', 'unread': True},
        ]
        page.locator.side_effect = lambda selector: rows if selector == '.msg-item_inner' else MagicMock()
        page.url = 'https://im.csdn.net/ichat/author'
        workflow.page = page
        workflow.open_chat = workflow.load_history = MagicMock()
        workflow.read_messages = MagicMock(return_value=[])
        workflow.resume_candidates = MagicMock(return_value=set())
        workflow.store.batches.return_value = []
        workflow.store.supplements.return_value = {}
        workflow.store.articles.return_value = [
            {'id': '1', 'liked': 1, 'collected': 1, 'comment_state': 'confirmed', 'comment_id': 'c1'},
            {'id': '3', 'comment_state': 'unavailable'},
        ]
        workflow.store.source_ownership.return_value = {('a1', '1'): 'own', ('a2', '3'): 'unavailable', ('b', '5'): 'other'}
        def batch(key, name, ids):
            return Batch(key, name, 'author', '2026-11-10T08:00',
                         [(item, f'https://blog.csdn.net/author/article/details/{item}') for item in ids])
        batches = [[batch('a1', '甲', ['1', '2']), batch('a2', '甲', ['2', '3'])],
                   [batch('b', '乙', ['2', '4', '5'])]]
        with patch('workflow.batches_from_messages', side_effect=batches), \
             patch('workflow.unsupplemented_receipts', return_value=[]), patch('workflow.datetime') as clock:
            clock.now.return_value = datetime(2026, 11, 10, 12)
            clock.fromisoformat.side_effect = datetime.fromisoformat
            workflow.scan()
        lines = [call.args[0] for call in workflow.bridge.log.call_args_list]
        self.assertTrue(any('甲：' in line and '3 篇文章' in line and '1 篇待核验或回访' in line for line in lines))
        self.assertTrue(any('乙：' in line and '3 篇文章' in line and '2 篇待核验或回访' in line and '累计 2 篇' in line for line in lines))

    def test_scan_finishes_chat_list_before_any_article_interaction(self):
        workflow = self.make_workflow()
        page, rows = MagicMock(), MagicMock()
        rows.evaluate_all.return_value = [{'name': '甲', 'relation': '好友', 'unread': True}, {'name': '乙', 'relation': '好友', 'unread': True}]
        page.locator.side_effect = lambda selector: rows if selector == '.msg-item_inner' else MagicMock()
        page.url = 'https://im.csdn.net/ichat/author'
        workflow.page = page
        order = []
        workflow.open_chat = MagicMock(side_effect=lambda name: order.append('聊天' + name))
        workflow.load_history = MagicMock()
        workflow.read_messages = MagicMock(return_value=[])
        workflow.resume_candidates = MagicMock(return_value=set())
        workflow.store.batches.return_value = []
        workflow.store.supplements.return_value = {}
        workflow.store.articles.return_value = []
        workflow.store.source_ownership.return_value = {}
        workflow.store.comment_limit_active.return_value = False
        workflow.open_articles = MagicMock(side_effect=lambda: order.append('打开文章'))
        workflow.comments = MagicMock(side_effect=lambda: order.append('评论'))
        batches = [[Batch('a', '甲', 'author', '2026-11-10T08:00', [('1', 'https://blog.csdn.net/author/article/details/1')])], []]
        with patch('workflow.batches_from_messages', side_effect=batches), \
             patch('workflow.unsupplemented_receipts', return_value=[]), patch('workflow.datetime') as clock:
            clock.now.return_value = datetime(2026, 11, 10, 12)
            clock.fromisoformat.side_effect = datetime.fromisoformat
            workflow.scan()
        self.assertEqual(order, ['聊天甲', '聊天乙'])

    def test_scan_reports_remaining_count_from_current_records(self):
        workflow = self.make_workflow()
        page, rows = MagicMock(), MagicMock()
        rows.evaluate_all.return_value = [{'name': '甲', 'relation': '好友', 'unread': True}]
        page.locator.side_effect = lambda selector: rows if selector == '.msg-item_inner' else MagicMock()
        page.url = 'https://im.csdn.net/ichat/author'
        workflow.page = page
        workflow.open_chat = workflow.load_history = MagicMock()
        workflow.read_messages = MagicMock(return_value=[])
        workflow.resume_candidates = MagicMock(return_value=set())
        links = [(str(i), f'https://blog.csdn.net/author/article/details/{i}') for i in (1, 2, 3)]
        stored = {'key': 'a', 'contact': '甲', 'session': 'author', 'urls': json.dumps(links), 'receipt_state': 'none'}
        workflow.store.batches.side_effect = [[], [stored]]
        workflow.store.supplements.return_value = {}
        workflow.store.articles.return_value = [
            {'id': '1', 'liked': 1, 'collected': 1, 'comment_state': 'confirmed', 'comment_id': 'c1'},
            {'id': '2', 'liked': 1, 'collected': 0, 'comment_state': 'unknown'},
            {'id': '3', 'comment_state': 'unknown'},
        ]
        workflow.store.source_ownership.return_value = {('a', '1'): 'own', ('a', '2'): 'own', ('a', '3'): 'other'}
        batch = Batch('a', '甲', 'author', '2026-11-10T08:00', links)
        with patch('workflow.batches_from_messages', return_value=[batch]), \
             patch('workflow.unsupplemented_receipts', return_value=[]), patch('workflow.datetime') as clock:
            clock.now.return_value = datetime(2026, 11, 10, 12)
            clock.fromisoformat.side_effect = datetime.fromisoformat
            workflow.scan()
        lines = [call.args[0] for call in workflow.bridge.log.call_args_list]
        self.assertTrue(any('已检查未读会话 1/1：当前仍有 1 篇文章待核验或回访' in line for line in lines))

    def test_ten_articles_finish_and_close_before_the_next_group_opens(self):
        workflow = self.make_workflow()
        urls = [(str(n), f'https://blog.csdn.net/author/article/details/{n}') for n in range(1, 24)]
        batch = {'key': 'batch', 'session': 'author', 'contact': '作者', 'urls': json.dumps(urls), 'receipt_state': 'none'}
        workflow.current_batches = MagicMock(return_value=[batch])
        workflow.store.batches.return_value = [batch]
        workflow.store.articles.return_value = []
        workflow.store.source_ownership.return_value = {}
        workflow.store.comment_limit_active.return_value = False
        workflow.scan = workflow.apply_manual_handoff = MagicMock()
        workflow.context = MagicMock()
        active, events = set(), []
        workflow.bridge.stop.wait = MagicMock(side_effect=lambda seconds: events.append(('wait', seconds)))
        def new_page():
            page = MagicMock()
            page.title.return_value = '文章'
            active.add(page)
            events.append(('open', len(active)))
            page.close.side_effect = lambda: active.remove(page)
            return page
        workflow.context.new_page.side_effect = new_page
        workflow.goto_checked = MagicMock(return_value=MagicMock(status=200))
        workflow.current_user = MagicMock(return_value='me')
        workflow.article_author = MagicMock(return_value='author')
        workflow.article_state = MagicMock(return_value={'side': False, 'like': False, 'collect': False})
        def review(*, whole_batch):
            self.assertTrue(whole_batch)
            events.append(('review', len(workflow.pages)))
            for article_id, page in list(workflow.pages.items()):
                page.close()
                workflow.pages.pop(article_id)
        workflow.batch_keys = ['batch']
        workflow.comments = MagicMock(side_effect=lambda **kwargs: events.append(('comments', len(active))))
        workflow.reconcile_unconfirmed_comments = review
        workflow.receipts = MagicMock(side_effect=lambda: events.append(('receipts', len(active))))
        workflow.supplement_receipts = workflow.log_summary = MagicMock()
        workflow.execute()
        expected = []
        for size in (10, 10, 3):
            expected.extend(('open', count) for count in range(1, size + 1))
            expected.extend([('comments', size), ('review', size)])
        self.assertEqual(events, expected + [('receipts', 0)])
        self.assertEqual([call.args[1] for call in workflow.goto_checked.call_args_list],
                         [url for _, url in urls])

    def test_pending_article_reuses_unique_open_tab_without_reloading(self):
        workflow = self.make_workflow()
        workflow.attached_to_browser = True
        url = 'https://blog.csdn.net/author/article/details/123'
        page = MagicMock()
        page.url = url
        page.is_closed.return_value = False
        workflow.page = MagicMock()
        workflow.context = MagicMock()
        workflow.context.pages = [workflow.page, page]
        workflow.article_queue = [('123', {'urls': {url}, 'seen_urls': set(),
                                           'sources': [('batch', 'author', '作者')]})]
        workflow.current_user = MagicMock(return_value='me')
        workflow.article_author = MagicMock(return_value='author')
        workflow.article_state = MagicMock(return_value={'side': False, 'like': False, 'collect': False})
        workflow.guard = MagicMock()
        workflow.goto_checked = MagicMock(return_value=MagicMock(status=200))
        workflow.store.articles.return_value = []

        workflow.open_articles()

        self.assertIs(workflow.pages['123'], page)
        page.bring_to_front.assert_called_once_with()
        workflow.context.new_page.assert_not_called()
        workflow.goto_checked.assert_not_called()
        page.goto.assert_not_called()
        page.reload.assert_not_called()
        page.close.assert_not_called()

    def test_full_browser_keeps_unopened_article_queued(self):
        workflow = self.make_workflow()
        workflow.context = MagicMock()
        old_tabs = [MagicMock(url=f'https://blog.csdn.net/author/article/details/{aid}')
                    for aid in range(1, 10)]
        old_tabs.append(MagicMock(url='chrome-error://chromewebdata/'))
        for tab in old_tabs:
            tab.is_closed.return_value = False
        workflow.context.pages = old_tabs
        workflow.article_queue = [('123', {'urls': ['https://blog.csdn.net/author/article/details/123']})]
        with self.assertRaisesRegex(InteractionPaused, '浏览器已有 10 个文章页或加载失败页'):
            workflow.open_articles()
        self.assertEqual([aid for aid, _ in workflow.article_queue], ['123'])
        workflow.context.new_page.assert_not_called()
        workflow.store.set_article.assert_not_called()
        for tab in old_tabs:
            tab.close.assert_not_called()

    def test_reopened_article_preserves_previously_confirmed_comment(self):
        workflow = self.make_workflow()
        workflow.attached_to_browser = True
        url = 'https://blog.csdn.net/author/article/details/123'
        page = MagicMock(url=url)
        page.is_closed.return_value = False
        workflow.page = MagicMock()
        workflow.context = MagicMock(pages=[workflow.page, page])
        workflow.article_queue = [('123', {'urls': {url}, 'seen_urls': set(),
                                           'sources': [('batch', 'author', '作者')]})]
        workflow.current_user = MagicMock(return_value='me')
        workflow.article_author = MagicMock(return_value='author')
        workflow.article_state = MagicMock(return_value={'side': True, 'like': True, 'collect': False})
        workflow.guard = MagicMock()
        workflow.store.articles.return_value = [{'id': '123', 'comment_state': 'confirmed', 'comment_id': 'c1'}]

        workflow.open_articles()

        self.assertEqual([call.kwargs for call in workflow.store.set_article.call_args_list],
                         [{'comment_state': 'unknown'}, {'liked': 1, 'collected': 0}])

    def test_previously_confirmed_comment_is_not_reposted_when_not_found(self):
        workflow = self.make_workflow()
        page = MagicMock()
        workflow.pages = {'123': page}
        workflow.guard = MagicMock()
        workflow.find_comment = MagicMock(return_value=None)
        workflow.store.articles.return_value = [{'id': '123', 'comment_state': 'unknown',
                                                  'comment_id': 'c1', 'comment_text': '此前评论'}]
        workflow.submit_comment = MagicMock(side_effect=AssertionError('已有评论不能重复发布'))

        workflow.comments()

        workflow.submit_comment.assert_not_called()
        self.assertEqual(workflow.unconfirmed_articles, {'123'})
        page.close.assert_not_called()

    def test_open_articles_defers_unreadable_comment_list(self):
        workflow = self.make_workflow()
        workflow.attached_to_browser = True
        url = 'https://blog.csdn.net/author/article/details/123'
        page = MagicMock(url=url)
        page.is_closed.return_value = False
        workflow.page = MagicMock()
        workflow.context = MagicMock(pages=[workflow.page, page])
        workflow.article_queue = [('123', {'urls': {url}, 'seen_urls': set(),
                                           'sources': [('batch', 'author', '作者')]})]
        workflow.current_user = MagicMock(return_value='me')
        workflow.article_author = MagicMock(return_value='author')
        workflow.article_state = MagicMock(return_value={'side': False, 'like': True, 'collect': True})
        workflow.guard = MagicMock()
        workflow.find_comment = MagicMock(side_effect=CommentListUnconfirmed('评论未加载完整'))
        workflow.store.articles.return_value = []

        workflow.open_articles()

        self.assertEqual(workflow.comment_check_pending, {'123'})
        workflow.interact = MagicMock()
        workflow.comments(like_first=True)
        self.assertEqual(workflow.interact.call_count, 2)
        self.assertIs(workflow.pages['123'], page)
        page.close.assert_not_called()

    def test_comment_entry_uses_an_unobstructed_point(self):
        workflow = self.make_workflow()
        workflow.guard = workflow.research_action = workflow.load_more = MagicMock()
        workflow.comment_inventory = MagicMock(return_value={'own': [], 'ids': [], 'unknown': 0})
        page, panel, target = MagicMock(), MagicMock(), MagicMock()
        panel.is_visible.return_value = False
        target.evaluate.return_value = {'x': 15, 'y': 48}
        title, fold = MagicMock(), MagicMock()
        title.count.return_value = 1
        title.inner_text.return_value = '评论 0'
        fold.is_visible.return_value = False
        def locate(selector):
            if selector == '.comment-side-box-shadow':
                return panel
            if selector == '.go-side-comment':
                result = MagicMock()
                result.first = target
                return result
            if selector == '.comment-side-tit':
                return title
            if selector in ('.look-more-flodcomment', '#lookUnFlodComment'):
                return fold
            return MagicMock()
        page.locator.side_effect = locate

        self.assertIsNone(workflow.find_comment(page))
        target.click.assert_called_once_with(position={'x': 15, 'y': 48}, timeout=8000)

    def test_obstructed_comment_entry_is_deferred(self):
        workflow = self.make_workflow()
        workflow.guard = workflow.research_action = MagicMock()
        page, panel, target = MagicMock(), MagicMock(), MagicMock()
        panel.is_visible.return_value = False
        target.evaluate.return_value = None
        locator = MagicMock()
        locator.first = target
        page.locator.side_effect = lambda selector: panel if selector == '.comment-side-box-shadow' else locator

        with self.assertRaises(CommentListUnconfirmed):
            workflow.find_comment(page)
        target.click.assert_not_called()

    def test_comment_editor_timeout_is_deferred(self):
        workflow = self.make_workflow()
        workflow.guard = MagicMock()
        page, panel, editor = MagicMock(), MagicMock(), MagicMock()
        panel.is_visible.return_value = True
        editor.wait_for.side_effect = BrowserTimeout('not ready')
        page.locator.side_effect = lambda selector: panel if selector == '.comment-side-box-shadow' else editor

        with self.assertRaises(CommentListUnconfirmed):
            workflow.find_comment(page)

    def test_comment_step_timeout_defers_only_affected_article(self):
        workflow = self.make_workflow()
        first, second = MagicMock(), MagicMock()
        workflow.pages = {'1': first, '2': second}
        workflow.guard = MagicMock()
        workflow.comment_article = MagicMock(side_effect=[BrowserTimeout('waiting for collection'), None])

        workflow.comments()

        self.assertEqual(workflow.unconfirmed_articles, {'1'})
        workflow.store.set_article.assert_called_once_with('1', liked=None, collected=None)
        self.assertEqual(workflow.comment_article.call_count, 2)
        first.close.assert_not_called()

    def test_open_pending_article_is_prioritized_before_new_tabs(self):
        workflow = self.make_workflow()
        workflow.attached_to_browser = True
        urls = [(str(n), f'https://blog.csdn.net/author/article/details/{n}') for n in (1, 2)]
        batch = {'key': 'batch', 'session': 'author', 'contact': '作者', 'urls': json.dumps(urls), 'receipt_state': 'none'}
        workflow.current_batches = MagicMock(return_value=[batch])
        workflow.store.batches.return_value = [batch]
        workflow.store.articles.return_value = []
        workflow.store.source_ownership.return_value = {}
        workflow.store.comment_limit_active.return_value = False
        existing = MagicMock()
        existing.url = urls[1][1]
        existing.is_closed.return_value = False
        workflow.page = MagicMock()
        workflow.context = MagicMock()
        workflow.context.pages = [workflow.page, existing]

        workflow.prepare_articles()

        self.assertEqual([entry[0] for entry in workflow.article_queue], ['2', '1'])

    def test_reused_tab_with_different_login_is_preserved(self):
        workflow = self.make_workflow()
        workflow.attached_to_browser = True
        url = 'https://blog.csdn.net/author/article/details/123'
        page = MagicMock()
        page.url = url
        page.is_closed.return_value = False
        workflow.page = MagicMock()
        workflow.context = MagicMock()
        workflow.context.pages = [workflow.page, page]
        workflow.article_queue = [('123', {'urls': {url}, 'seen_urls': set(),
                                           'sources': [('batch', 'author', '作者')]})]
        workflow.current_user = MagicMock(return_value='someone_else')
        workflow.guard = MagicMock()

        with self.assertRaisesRegex(Uncertain, '登录状态无法确认'):
            workflow.open_articles()

        workflow.context.new_page.assert_not_called()
        workflow.store.set_article.assert_not_called()
        page.close.assert_not_called()

    def test_duplicate_open_tabs_pause_without_modifying_either(self):
        workflow = self.make_workflow()
        workflow.attached_to_browser = True
        url = 'https://blog.csdn.net/author/article/details/123'
        pages = [MagicMock(), MagicMock()]
        for page in pages:
            page.url = url
            page.is_closed.return_value = False
        workflow.page = MagicMock()
        workflow.context = MagicMock()
        workflow.context.pages = [workflow.page, *pages]
        workflow.article_queue = [('123', {'urls': {url}, 'seen_urls': set(),
                                           'sources': [('batch', 'author', '作者')]})]
        workflow.current_user = MagicMock(return_value='me')
        workflow.article_author = MagicMock(return_value='author')
        workflow.article_state = MagicMock(return_value={'side': False, 'like': False, 'collect': False})
        workflow.guard = MagicMock()
        workflow.goto_checked = MagicMock(return_value=MagicMock(status=200))
        workflow.store.articles.return_value = []

        with self.assertRaisesRegex(Uncertain, '多个已打开页面'):
            workflow.open_articles()

        workflow.context.new_page.assert_not_called()
        for page in pages:
            page.close.assert_not_called()

    def test_opens_all_candidates_prioritizing_pending_manual_review(self):
        workflow = self.make_workflow()
        workflow.bridge.stop.wait = MagicMock(return_value=False)
        urls = [(str(n), f'https://blog.csdn.net/author/article/details/{n}') for n in range(1, 9)]
        batch = {'key': 'batch', 'session': 'author', 'contact': '作者', 'urls': json.dumps(urls), 'receipt_state': 'none'}
        workflow.current_batches = MagicMock(return_value=[batch])
        workflow.store.batches.return_value = [batch]
        workflow.store.articles.return_value = []
        workflow.store.source_ownership.return_value = {}
        workflow.store.comment_limit_active.return_value = False
        workflow.manual_pending = '8'
        workflow.batch_keys = ['batch']
        workflow.scan = workflow.apply_manual_handoff = MagicMock()
        workflow.context = MagicMock()
        workflow.context.new_page.side_effect = lambda: MagicMock(title=MagicMock(return_value='文章'))
        workflow.goto_checked = MagicMock(return_value=MagicMock(status=200))
        workflow.current_user = MagicMock(return_value='me')
        workflow.article_author = MagicMock(return_value='author')
        workflow.article_state = MagicMock(return_value={'side': False, 'like': False, 'collect': False})
        workflow.find_comment = MagicMock(return_value=None)
        workflow.comments = MagicMock(side_effect=Uncertain('评论待确认'))
        workflow.receipts = MagicMock()
        with self.assertRaisesRegex(Uncertain, '评论待确认'):
            workflow.execute()
        self.assertTrue(workflow.goto_checked.call_args_list[0].args[1].endswith('/8'))
        self.assertEqual(workflow.context.new_page.call_count, 8)
        self.assertEqual(len(workflow.pages), 8)
        self.assertEqual(len(workflow.article_queue), 0)
        workflow.receipts.assert_not_called()

    def test_scan_limits_history_but_retains_matching_previous_candidates(self):
        workflow = self.make_workflow()
        with tempfile.TemporaryDirectory() as directory:
            workflow.root = Path(directory)
            (workflow.root / 'resume-candidates.json').write_text(json.dumps({
                'account': 'me', 'pairs': [['联系人', '4'], ['另一人', '5'], ['联系人', '7']]
            }), encoding='utf-8')
            page, rows = MagicMock(), MagicMock()
            rows.evaluate_all.return_value = [{'name': '联系人', 'relation': '好友', 'unread': True}]
            page.locator.side_effect = lambda selector: rows if selector == '.msg-item_inner' else MagicMock()
            page.url = 'https://im.csdn.net/ichat/user1'
            workflow.page = page
            workflow.open_chat = workflow.load_history = MagicMock()
            workflow.read_messages = MagicMock(return_value=[])
            workflow.store.batches.return_value = [
                {'key': 'prior', 'receipt_state': 'pending', 'source_time': '2026-09-01T08:00', 'urls': '[]'},
                {'key': 'prior_ambiguous', 'receipt_state': 'ambiguous', 'source_time': '2026-09-01T08:00', 'urls': '[]'},
                {'key': 'unknown', 'receipt_state': 'ambiguous', 'source_time': 'unknown', 'urls': '[]'},
            ]
            def batch(key, when, article_id, receipt='none'):
                return Batch(key, '联系人', 'user1', when,
                             [(article_id, f'https://blog.csdn.net/user1/article/details/{article_id}')], receipt)
            candidates = [
                batch('recent', '2026-11-09T08:00', '1'),
                batch('old_untracked', '2026-09-01T08:00', '2'),
                batch('prior', '2026-09-01T08:00', '3'),
                batch('old_carryover', '2026-09-01T08:00', '4'),
                batch('old_other_contact', '2026-09-01T08:00', '5'),
                batch('unknown', 'unknown', '6', 'ambiguous'),
                batch('unknown_carryover', 'unknown', '7', 'ambiguous'),
                batch('prior_ambiguous', '2026-09-01T08:00', '8', 'ambiguous'),
                batch('boundary', '2026-11-03T12:00', '9'),
                batch('before_boundary', '2026-11-03T11:59', '10'),
            ]
            with patch('workflow.batches_from_messages', return_value=candidates), patch('workflow.datetime') as clock:
                clock.now.return_value = datetime(2026, 11, 10, 12, 0)
                clock.fromisoformat.side_effect = datetime.fromisoformat
                workflow.scan()
            self.assertEqual(workflow.batch_keys, ['recent', 'prior', 'old_carryover', 'unknown_carryover', 'prior_ambiguous', 'boundary'])
            self.assertEqual([call.args[0].key for call in workflow.store.save_batch.call_args_list],
                             ['recent', 'prior', 'old_carryover', 'unknown', 'unknown_carryover', 'prior_ambiguous', 'boundary'])
            self.assertTrue(any('另一人 / 5' in call.args[0] for call in workflow.bridge.log.call_args_list))

    def test_resume_candidates_rejects_corruption_and_ignores_other_account(self):
        workflow = self.make_workflow()
        with tempfile.TemporaryDirectory() as directory:
            workflow.root = Path(directory)
            path = workflow.root / 'resume-candidates.json'
            path.write_text(json.dumps({'account': 'me', 'pairs': [['联系人', 1]]}), encoding='utf-8')
            with self.assertRaises(Uncertain):
                workflow.resume_candidates()
            path.write_text(json.dumps({'account': 'another', 'pairs': [['联系人', '1']]}), encoding='utf-8')
            self.assertEqual(workflow.resume_candidates(), set())

    def test_scan_includes_old_unambiguously_unsupplemented_receipt(self):
        workflow = self.make_workflow()
        with tempfile.TemporaryDirectory() as directory:
            workflow.root = Path(directory)
            workflow.store = Store(Path(directory) / 'state.sqlite3')
            page, rows = MagicMock(), MagicMock()
            rows.evaluate_all.return_value = [{'name': '联系人', 'relation': '好友', 'unread': True}]
            page.locator.side_effect = lambda selector: rows if selector == '.msg-item_inner' else MagicMock()
            page.url = 'https://im.csdn.net/ichat/user1'
            workflow.page = page
            workflow.open_chat = workflow.load_history = MagicMock()
            url = 'https://blog.csdn.net/user1/article/details/8'
            workflow.read_messages = MagicMock(return_value=[
                {'own': False, 'time': '2026-09-01 08:00', 'text': url, 'links': [url]},
                {'own': True, 'time': '', 'text': '13，期待您的回访！', 'links': [], 'delivery': 'visible'},
            ])
            with patch('workflow.datetime') as clock:
                clock.now.return_value = datetime(2026, 11, 10, 12)
                clock.fromisoformat.side_effect = datetime.fromisoformat
                workflow.scan()
            self.assertEqual(len(workflow.batch_keys), 1)
            self.assertEqual(workflow.store.batches()[0]['receipt_state'], 'sent')

    def test_scan_includes_old_recorded_receipt_missing_own_links(self):
        workflow = self.make_workflow()
        with tempfile.TemporaryDirectory() as directory:
            workflow.root = Path(directory)
            workflow.store = Store(Path(directory) / 'state.sqlite3')
            page, rows = MagicMock(), MagicMock()
            rows.evaluate_all.return_value = [{'name': '联系人', 'relation': '好友', 'unread': True}]
            page.locator.side_effect = lambda selector: rows if selector == '.msg-item_inner' else MagicMock()
            page.url = 'https://im.csdn.net/ichat/user1'
            workflow.page = page
            workflow.open_chat = workflow.load_history = MagicMock()
            url = 'https://blog.csdn.net/user1/article/details/8'
            reply = '您分享的文章已回访，感谢支持！'
            messages = [
                {'own': False, 'time': '2026-09-01 08:00', 'text': url, 'links': [url]},
                {'own': True, 'time': '', 'text': reply, 'links': [], 'delivery': 'visible'},
            ]
            batch = batches_from_messages('联系人', 'user1', messages[:1], 'me', datetime(2026, 11, 10, 12))[0]
            workflow.store.save_batch(batch)
            workflow.store.record_receipt(batch.key, reply, 'sent')
            workflow.read_messages = MagicMock(return_value=messages)
            with patch('workflow.datetime') as clock:
                clock.now.return_value = datetime(2026, 11, 10, 12)
                clock.fromisoformat.side_effect = datetime.fromisoformat
                workflow.scan()
            self.assertEqual(workflow.batch_keys, [batch.key])

    def test_old_carryover_is_skipped_only_after_article_and_receipt_are_verified(self):
        workflow = self.make_workflow()
        with tempfile.TemporaryDirectory() as directory:
            workflow.root = Path(directory)
            (workflow.root / 'resume-candidates.json').write_text(json.dumps({
                'account': 'me', 'pairs': [['联系人', str(i)] for i in range(1, 5)]
            }), encoding='utf-8')
            page, rows = MagicMock(), MagicMock()
            rows.evaluate_all.return_value = [{'name': '联系人', 'relation': '好友', 'unread': True}]
            page.locator.side_effect = lambda selector: rows if selector == '.msg-item_inner' else MagicMock()
            page.url = 'https://im.csdn.net/ichat/user1'
            workflow.page = page
            workflow.open_chat = workflow.load_history = MagicMock()
            workflow.read_messages = MagicMock(return_value=[])
            workflow.manual_pending = '2'
            keys = ['completed', 'manual', 'missing_like', 'unavailable']
            workflow.store.batches.return_value = [
                {'key': key, 'receipt_state': 'sent', 'urls': json.dumps([(str(i), f'https://blog.csdn.net/user1/article/details/{i}')])}
                for i, key in enumerate(keys, 1)
            ]
            workflow.store.articles.return_value = [
                {'id': '1', 'liked': 1, 'collected': 1, 'comment_state': 'confirmed', 'comment_id': 'c1'},
                {'id': '2', 'liked': 1, 'collected': 1, 'comment_state': 'confirmed', 'comment_id': 'c2'},
                {'id': '3', 'liked': None, 'collected': 1, 'comment_state': 'confirmed', 'comment_id': 'c3'},
                {'id': '4', 'comment_state': 'unavailable'},
            ]
            workflow.store.source_ownership.return_value = {
                ('completed', '1'): 'own', ('manual', '2'): 'own',
                ('missing_like', '3'): 'own', ('unavailable', '4'): 'unavailable',
            }
            candidates = [Batch(key, '联系人', 'user1', '2026-09-01T08:00',
                                [(str(i), f'https://blog.csdn.net/user1/article/details/{i}')], 'sent')
                          for i, key in enumerate(keys, 1)]
            with patch('workflow.batches_from_messages', return_value=candidates), patch('workflow.datetime') as clock:
                clock.now.return_value = datetime(2026, 11, 10, 12, 0)
                clock.fromisoformat.side_effect = datetime.fromisoformat
                workflow.scan()
            self.assertEqual(workflow.batch_keys, ['manual', 'missing_like'])

    def test_shared_article_ownership_is_recorded_per_sender(self):
        workflow = self.make_workflow()
        batches = [
            {'key': 'a', 'contact': '作者', 'session': 'author', 'urls': '[["1", "https://blog.csdn.net/author/article/details/1"]]'},
            {'key': 'b', 'contact': '转发者', 'session': 'forwarder', 'urls': '[["1", "https://blog.csdn.net/author/article/details/1"]]'},
        ]
        workflow.current_batches = MagicMock(return_value=batches)
        workflow.store.articles.return_value = [{'id': '1', 'comment_state': 'unknown'}]
        workflow.context = MagicMock()
        page = workflow.context.new_page.return_value
        page.goto.return_value.status = 200
        page.title.return_value = '文章'
        author = MagicMock()
        author.count.return_value = 1
        author.first.get_attribute.return_value = 'author'
        profile = MagicMock()
        profile.count.return_value = 0
        page.locator.side_effect = lambda selector: profile if selector == '.toolbox-left .profile-box a.profile-href:visible' else author
        workflow.guard = MagicMock()
        workflow.current_user = MagicMock(return_value='me')
        workflow.article_state = MagicMock(return_value={'side': True, 'like': False, 'collect': False})
        workflow.open_articles()
        self.assertEqual(workflow.store.set_source_ownership.call_args_list[0].args, ('a', '1', 'own'))
        self.assertEqual(workflow.store.set_source_ownership.call_args_list[1].args, ('b', '1', 'other'))
        self.assertIn('1', workflow.pages)

    def test_unconfirmed_comment_prevents_all_receipts(self):
        workflow = self.make_workflow()
        workflow.batch_keys = ["planned"]
        workflow.bridge.start.set()
        workflow.guard = MagicMock()
        workflow.current_user = MagicMock(return_value='me')
        workflow.scan = MagicMock()
        workflow.open_articles = MagicMock()
        workflow.comments = MagicMock(side_effect=Uncertain('评论待确认'))
        workflow.receipts = MagicMock()
        context = MagicMock()
        context.pages = [MagicMock()]
        playwright = MagicMock()
        playwright.chromium.launch_persistent_context.return_value = context
        manager = MagicMock()
        manager.__enter__.return_value = playwright
        with tempfile.TemporaryDirectory() as directory:
            workflow.root = Path(directory)
            with patch('workflow.sync_playwright', return_value=manager), patch('workflow.OpenAI'):
                workflow.run()
        workflow.receipts.assert_not_called()
        workflow.bridge.wait_user.assert_called_once()
        self.assertEqual(workflow.bridge.wait_user.call_args.args[0], 'halt')
        context.close.assert_called_once()

    def test_http_403_prompt_uses_server_status_and_preserves_page_until_acknowledged(self):
        for status, kind in ((403, 'http_403'), (429, 'halt'), (None, 'halt')):
            with self.subTest(status=status):
                task = self.make_workflow()
                task.bridge.start.set()
                task.probe_comment_mode = task.guard = MagicMock()
                task.current_user = MagicMock(return_value='me')
                # A number in an error message is not necessarily the server status.
                task.execute = MagicMock(side_effect=InteractionPaused('核对文章 403', http_status=status))
                manager = MagicMock()
                context = manager.__enter__.return_value.chromium.launch_persistent_context.return_value
                context.pages = [MagicMock()]
                def acknowledge(actual, detail):
                    context.close.assert_not_called()
                    self.assertEqual(actual, kind)
                    self.assertEqual('切换到可用网络' in detail, status == 403)
                task.bridge.wait_user.side_effect = acknowledge
                with patch('workflow.sync_playwright', return_value=manager):
                    task.run()
                task.execute.assert_called_once()
                task.bridge.wait_user.assert_called_once()

    def test_browser_timeout_keeps_pages_until_user_acknowledges(self):
        workflow = self.make_workflow()
        workflow.bridge.start.set()
        workflow.guard = MagicMock()
        workflow.current_user = MagicMock(return_value='me')
        workflow.scan = MagicMock(side_effect=BrowserTimeout('navigation timeout'))
        context = MagicMock()
        context.pages = [MagicMock()]
        playwright = MagicMock()
        playwright.chromium.launch_persistent_context.return_value = context
        manager = MagicMock()
        manager.__enter__.return_value = playwright

        def acknowledge(kind, detail):
            self.assertEqual(kind, 'halt')
            context.close.assert_not_called()

        workflow.bridge.wait_user.side_effect = acknowledge
        with tempfile.TemporaryDirectory() as directory:
            workflow.root = Path(directory)
            with patch('workflow.sync_playwright', return_value=manager), patch('workflow.OpenAI'):
                workflow.run()
        workflow.bridge.wait_user.assert_called_once()
        context.close.assert_called_once()


if __name__ == '__main__':
    unittest.main()
