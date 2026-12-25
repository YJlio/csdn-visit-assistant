import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

from core import Batch, Store
from workflow import Uncertain, Workflow


class ReportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.bridge = MagicMock()
        self.bridge.stop = threading.Event()
        self.bridge.start = threading.Event()
        self.bridge.start.set()
        self.task = Workflow(self.root, 'edge', 'model', 120, self.bridge)
        self.task.own = 'me'
        self.task.store = Store(self.root / 'state.sqlite3')

    def test_report_distinguishes_shared_articles_receipts_and_unknowns(self):
        store = self.task.store
        url1 = 'https://blog.csdn.net/author/article/details/1'
        url2 = 'https://blog.csdn.net/author/article/details/2'
        for batch in [Batch('a', '甲', 'author', '2026-11-09T10:00', [('1', url1)]),
                      Batch('b', '乙|<测试>', 'other', '2026-11-09T11:00', [('1', url1)]),
                      Batch('c', '乙|<测试>', 'other', 'unknown', [('2', url2)], 'ambiguous')]:
            store.save_batch(batch)
        store.set_source_ownership('a', '1', 'own')
        store.set_source_ownership('b', '1', 'other')
        store.set_source_ownership('c', '2', 'unavailable')
        store.set_article('1', liked=1, collected=1, comment_state='confirmed', comment_id='c123', comment_text='不应输出的评论草稿')
        store.set_article('2', comment_state='unavailable')
        store.record_receipt('a', '13', 'sent')
        store.record_supplements(['a'], '补发待确认', 'pending')
        store.record_receipt('b', '13', 'pending')
        self.task.batch_keys = ['a', 'b']
        self.task.deferred_keys = ['c']
        self.task.observed_articles = {'1', '2'}
        self.task.scan_started_at = datetime(2026, 11, 10, 12)
        self.task.scan_total = 3
        self.task.scan_checked = 2
        self.task.scan_finished = False
        self.task.incoming_last = {'甲'}

        path = self.task.write_report()
        body = path.read_text(encoding='utf-8')
        self.assertIn('扫描未完成', body)
        self.assertIn('来源批次：3', body)
        self.assertIn('去重文章：2', body)
        self.assertIn('本轮已确认三项：1', body)
        self.assertIn('404：1', body)
        self.assertIn('回执未确认联系人：1', body)
        self.assertIn('补发待确认联系人：1', body)
        self.assertIn('补发待确认', body)
        self.assertIn('无本地补发记录', body)
        self.assertIn('乙&#124;&lt;测试&gt;', body)
        self.assertIn('c123', body)
        self.assertIn('发送结果待确认', body)
        self.assertIn('日期不明', body)
        self.assertIn(url1, body)
        self.assertNotIn('不应输出的评论草稿', body)

    def test_interrupted_scan_saves_report_before_pause_prompt(self):
        task = self.task
        task.guard = MagicMock()
        task.current_user = MagicMock(return_value='me')

        def scan():
            task.scan_started_at = datetime(2026, 11, 10, 12)
            task.scan_total, task.scan_checked = 3, 1
            task.store.save_batch(Batch('a', '甲', 'author', '2026-11-09T10:00',
                                        [('1', 'https://blog.csdn.net/author/article/details/1')]))
            task.batch_keys.append('a')
            raise Uncertain('模拟中断')

        task.scan = scan
        context = MagicMock()
        context.pages = [MagicMock()]
        playwright = MagicMock()
        playwright.chromium.launch_persistent_context.return_value = context
        manager = MagicMock()
        manager.__enter__.return_value = playwright

        def acknowledge(kind, detail):
            self.assertEqual(kind, 'halt')
            reports = list(self.root.glob('互访明细-*.md'))
            self.assertEqual(len(reports), 1)
            body = reports[0].read_text(encoding='utf-8')
            self.assertIn('扫描未完成', body)
            self.assertIn('任务状态：中断或暂停', body)
            context.close.assert_not_called()

        self.bridge.wait_user.side_effect = acknowledge
        with patch('workflow.sync_playwright', return_value=manager), patch('workflow.OpenAI'):
            task.run()
        context.close.assert_called_once()

    def test_report_does_not_count_comment_without_identifier(self):
        task = self.task
        task.store.save_batch(Batch('a', '甲', 'author', '2026-11-09T10:00',
                                    [('1', 'https://blog.csdn.net/author/article/details/1')]))
        task.store.set_source_ownership('a', '1', 'own')
        task.store.set_article('1', liked=1, collected=1, comment_state='confirmed', comment_id=None)
        task.batch_keys = ['a']
        task.observed_articles = {'1'}
        task.scan_started_at = datetime(2026, 11, 10, 12)
        task.scan_total = task.scan_checked = 1
        task.scan_finished = True
        body = task.write_report().read_text(encoding='utf-8')
        self.assertIn('本轮已确认三项：0', body)
        self.assertIn('待确认（缺少评论 ID）', body)

    def test_outstanding_review_overrides_old_positive_flags(self):
        task = self.task
        task.store.save_batch(Batch('a', '甲', 'author', '2026-11-09T10:00',
                                    [('1', 'https://blog.csdn.net/author/article/details/1')]))
        task.store.set_article('1', liked=1, collected=1, comment_state='confirmed', comment_id='c1')
        task.batch_keys = ['a']
        task.observed_articles = {'1'}
        task.unconfirmed_articles.add('1')
        task.scan_started_at = datetime(2026, 11, 10, 12)
        body = task.write_report().read_text(encoding='utf-8')
        self.assertIn('本轮已确认三项：0', body)
        self.assertIn('本轮复核未通过', body)
        task.log_summary()
        self.assertIn('三项已确认 0 篇', self.bridge.log.call_args.args[0])

    def test_report_distinguishes_reused_results_from_pages_read_this_run(self):
        task = self.task
        task.store.save_batch(Batch('a', '甲', 'author', '2026-11-09T10:00',
                                    [('1', 'https://blog.csdn.net/author/article/details/1')]))
        task.store.set_source_ownership('a', '1', 'own')
        task.store.set_article('1', liked=1, collected=1, comment_state='confirmed', comment_id='c1')
        task.batch_keys = ['a']
        task.cached_articles = {'1'}
        task.scan_started_at = datetime(2026, 11, 10, 12)
        body = task.write_report().read_text(encoding='utf-8')
        self.assertIn('本轮已确认三项：0', body)
        self.assertIn('沿用历史已确认三项：1', body)
        self.assertIn('沿用历史核验，未重新打开', body)

    def test_report_shows_daily_limit_and_deferred_article(self):
        task = self.task
        task.store.save_batch(Batch('a', '甲', 'author', '2026-11-10T10:00',
                                    [('1', 'https://blog.csdn.net/author/article/details/1')]))
        task.store.set_article('1', liked=1, collected=1, comment_state='pending')
        task.store.mark_comment_limit()
        task.batch_keys = ['a']
        task.deferred_articles = {'1'}
        task.scan_started_at = datetime(2026, 11, 10, 12)
        body = task.write_report().read_text(encoding='utf-8')
        self.assertIn('当日评论上限：已记录，暂停评论', body)
        self.assertIn('今日评论受限，保留待处理', body)
        self.assertIn('提交待确认', body)

    def test_unconfirmed_action_saves_report_and_stops_without_network_prompt(self):
        task = self.task
        task.scan_started_at = datetime(2026, 11, 10, 12)
        task.scan_total = task.scan_checked = 1
        task.scan_finished = True
        task.store.save_batch(Batch('a', '甲', 'author', '2026-11-09T10:00',
                                    [('1', 'https://blog.csdn.net/author/article/details/1')]))
        task.store.set_article('1', comment_state='pending')
        task.batch_keys.append('a')
        task.guard = MagicMock()

        with self.assertRaises(Uncertain):
            task.stop_unconfirmed_action(MagicMock(), '模拟无响应')
        report = next(self.root.glob('互访明细-*.md')).read_text(encoding='utf-8')
        self.assertIn('提交待确认', report)
        self.assertIn('任务状态：等待人工核验', report)
        self.bridge.wait_user.assert_not_called()

    def test_verification_prompt_saves_waiting_status(self):
        task = self.task
        task.scan_started_at = datetime(2026, 11, 10, 12)
        task.scan_total = task.scan_checked = 1
        task.scan_finished = True
        task.verification_visible = MagicMock(side_effect=[True, False, False])
        page = MagicMock()
        page.locator.return_value.all_text_contents.return_value = []
        page.locator.return_value.filter.return_value.filter.return_value.count.return_value = 0

        def confirm(kind, detail):
            self.assertEqual(kind, 'verification')
            report = next(self.root.glob('互访明细-*.md')).read_text(encoding='utf-8')
            self.assertIn('任务状态：等待手动验证', report)

        self.bridge.wait_user.side_effect = confirm
        self.assertTrue(task.guard(page))
        self.assertEqual(task.task_state, '执行中')
        self.assertIn('任务状态：执行中', next(self.root.glob('互访明细-*.md')).read_text(encoding='utf-8'))


if __name__ == '__main__':
    unittest.main()
