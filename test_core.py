import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from core import Batch, Store, article_links, batches_from_messages, normalize_article, ordinary_contact, private_message_length, receipt_count, receipt_parts, receipt_text, receipt_with_links, reciprocal_parts, supplement_parts, supplement_text, text_urls, unsupplemented_receipts


class CoreTests(unittest.TestCase):
    def test_shared_zero_comment_check_lasts_one_hour_from_the_original_check(self):
        url = 'https://blog.csdn.net/me/article/details/42'
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / 'progress.sqlite3')
            with patch('core.time.time', return_value=10000):
                store.save_return_article_check('42', '', url, True, follower_only=True)
                store.save_return_article_check('43', 'friend', url.replace('/42', '/43'), True)
            with patch('core.time.time', return_value=10301):
                store.save_return_article_check('44', 'friend', url.replace('/42', '/44'), True)
            self.assertEqual(set(store.return_article_checks('friend', now=10301)), {'42', '44'})
            self.assertEqual(set(store.return_article_checks('another', now=13599)), {'42'})
            self.assertEqual(store.return_article_checks('another', now=13600), {})

            with patch('core.time.time', return_value=13700):
                store.save_return_article_check('42', '', url, True, follower_only=True)
            with patch('core.time.time', return_value=13760):
                store.save_return_article_check('42', 'friend', url, False, follower_only=True)
            self.assertEqual(store.return_article_checks('another', now=13761), {})
            self.assertEqual(store.return_article_checks('friend', now=13761)['42']['eligible'], 0)

    def test_detailed_receipt_preserves_share_date_and_splits_complete_links(self):
        own = [f'https://blog.csdn.net/me/article/details/{100 + i}' for i in range(10)]
        theirs = [(f'https://blog.csdn.net/author/article/details/{i}', '2026-11-12T10:00') for i in range(10)]
        parts = reciprocal_parts(10, own, theirs)
        self.assertEqual(receipt_count(parts[0]), 10)
        self.assertEqual([url for part in parts for url in text_urls(part)], [url for url, _ in theirs] + own)
        self.assertTrue(all(text_urls(part) and len(part.encode('utf-16-le')) // 2 <= 500 for part in parts))
        self.assertIn('【您的文章1】2026年11月12日分享，文章 0', parts[0])
        supplement = reciprocal_parts(1, own[:1], theirs[:1], supplement=True)[0]
        self.assertIn('补充之前互访', supplement)
        self.assertIn('【您的文章1】2026年11月12日分享，文章 0', supplement)
        with self.assertRaises(ValueError):
            reciprocal_parts(1, own[:1], [(theirs[0][0], 'unknown')])
        with self.assertRaises(ValueError):
            reciprocal_parts(1, own[:1], [(own[0], '2026-11-12')])

    def test_detailed_receipt_splits_when_form_submission_adds_newline_characters(self):
        own = [f'https://self.blog.csdn.net/article/details/{i}' for i in (900000001, 900000002, 900000003)]
        theirs = [(f'https://peername.blog.csdn.net/article/details/{i}', '2026-11-21')
                  for i in (900000004, 900000005, 900000006)]
        parts = reciprocal_parts(3, own, theirs)
        self.assertEqual(len(parts), 2)
        self.assertTrue(all(len(part.replace('\n', '\r\n').encode('utf-16-le')) // 2 <= 500
                            for part in parts))
        self.assertEqual([url for part in parts for url in text_urls(part)], [url for url, _ in theirs] + own)

    def test_private_message_length_counts_form_newlines_and_escaped_brackets(self):
        self.assertEqual(private_message_length('a' * 498 + '\n'), 500)
        self.assertEqual(private_message_length('a' * 498 + '\r\n'), 500)
        self.assertEqual(private_message_length('<😀>'), 10)

    def test_length_rejected_receipt_can_be_replaced_by_a_new_split_plan(self):
        with tempfile.TemporaryDirectory() as d:
            store = Store(Path(d) / 'state.sqlite3')
            pending = Batch('source', '作者', 'uid', '2026-11-21T10:42',
                            [('1', 'https://blog.csdn.net/author/article/details/1')])
            store.save_batch(pending)
            with store.connect() as db:
                db.execute('INSERT INTO receipt_attempt VALUES (?, ?, ?, ?)',
                           (pending.key, '旧超长回执', 'rejected_length', 123))
            links = [f'https://blog.csdn.net/my_long_account/article/details/{170200000 + i}' for i in range(10)]
            parts = receipt_parts(10, links)
            plan_id = store.create_long_message('receipt', '作者', 'uid', [pending.key], parts, 'a' * 64)
            self.assertEqual(store.receipt_attempts()[pending.key]['state'], 'pending')
            self.assertEqual(store.long_messages()[0]['id'], plan_id)
            self.assertEqual(store.long_messages()[0]['parts'], parts)

    def test_system_notifications_are_not_contacts(self):
        self.assertFalse(ordinary_contact('CSDN系统消息', ''))
        self.assertFalse(ordinary_contact('通知', '官方'))
        self.assertTrue(ordinary_contact('CSDN技术爱好者', '好友'))

    def test_article_urls_are_canonical_and_restricted(self):
        self.assertEqual(normalize_article('https://blog.csdn.net/user_1/article/details/123?x=1'), ('123', 'https://blog.csdn.net/user_1/article/details/123'))
        self.assertEqual(normalize_article('https://abc.blog.csdn.net/article/details/456?x=1'), ('456', 'https://abc.blog.csdn.net/article/details/456'))
        for value in ('http://blog.csdn.net/u/article/details/1', 'https://blog.csdn.net/article/details/1', 'https://blog.csdn.net.evil.test/u/article/details/1', 'https://u.blog.csdn.net:444/article/details/1'):
            self.assertIsNone(normalize_article(value))

    def test_links_exclude_self_and_recommendations(self):
        own = 'https://blog.csdn.net/me/article/details/9'
        first = 'https://blog.csdn.net/u/article/details/1'
        friend = 'https://blog.csdn.net/v/article/details/2'
        self.assertEqual(article_links(f'{first} 推荐好友：{friend}', [own, first, friend], 'me'), [('1', first)])
        self.assertEqual(article_links(f'{first} 推荐好友：{friend}', [first + '?source=chat'], 'me'), [('1', first)])
        self.assertEqual(article_links(f'新文一篇：{first}', [], 'me'), [('1', first)])
        self.assertEqual(article_links(f'互推：{first}', [first], 'me'), [('1', first)])
        self.assertEqual(article_links(f'新文({first}),期待回访', [], 'me'), [('1', first)])

    def test_plain_links_follow_chinese_punctuation_and_preserve_recommendation_boundary(self):
        text = ("【1】http://blog.csdn.net/author/article/details/31：第一篇\n"
                "【2】https://author.blog.csdn.net/article/details/32。\n"
                "推荐好友：https://blog.csdn.net/other/article/details/33")
        self.assertEqual(article_links(text, [], "me"), [
            ("31", "https://blog.csdn.net/author/article/details/31"),
            ("32", "https://author.blog.csdn.net/article/details/32"),
        ])

    def test_links_exclude_own_username_with_different_case(self):
        own = 'https://blog.csdn.net/ME/article/details/9'
        self.assertEqual(article_links(own, [own], 'me'), [])

    def test_receipts_do_not_match_pushes(self):
        self.assertEqual(receipt_count('26，期待您的回访！'), 2)
        self.assertEqual(receipt_count('4篇均已完成，期待回访'), 4)
        self.assertIsNone(receipt_count('新文4篇 https://blog.csdn.net/me/article/details/1'))
        self.assertIsNone(receipt_count('感谢请发我需要回访的链接'))
        self.assertEqual(receipt_text(3), '39，期待您的回访！')
        self.assertEqual(receipt_text(4), '4篇13，期待您的回访！')

    def test_receipt_can_include_own_article_links(self):
        self.assertEqual(receipt_count('26，期待您的回访！\n【1】https://blog.csdn.net/me/article/details/123'), 2)
        self.assertEqual(receipt_count('4篇13，期待您的回访！\n【1】https://blog.csdn.net/me/article/details/123'), 4)
        self.assertIsNone(receipt_count('新文4篇 https://blog.csdn.net/me/article/details/123'))
        self.assertIsNone(receipt_count('https://blog.csdn.net/me/article/details/13'))

    def test_receipt_contains_exactly_the_same_number_of_unique_article_links(self):
        links = ['https://blog.csdn.net/me/article/details/1', 'https://me.blog.csdn.net/article/details/2']
        text = receipt_with_links(2, links)
        self.assertEqual(receipt_count(text), 2)
        self.assertTrue(all(link in text for link in links))
        with self.assertRaises(ValueError):
            receipt_with_links(2, links[:1])
        with self.assertRaises(ValueError):
            receipt_with_links(2, [links[0], links[0]])
        long_links = [f'https://blog.csdn.net/demo_account_01/article/details/{170000000 + i}' for i in range(10)]
        with self.assertRaises(ValueError):
            receipt_with_links(10, long_links)

    def test_long_messages_split_on_whole_links_and_continuations_are_not_receipts(self):
        links = [f'https://blog.csdn.net/demo_account_01/article/details/{170000000 + i}' for i in range(12)]
        for parts in (receipt_parts(12, links), supplement_parts(12, links)):
            self.assertGreater(len(parts), 1)
            self.assertEqual([url for part in parts for url in text_urls(part)], links)
            self.assertTrue(all(len(part.encode('utf-16-le')) // 2 <= 500 for part in parts))
            self.assertTrue(all(receipt_count(part) is None for part in parts[1:]))
        self.assertEqual(receipt_count(receipt_parts(12, links)[0]), 12)
        with self.assertRaises(ValueError):
            receipt_parts(12, links[:-1] + links[:1])

    def test_long_receipt_remains_pending_until_every_part_is_confirmed(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'state.sqlite3'
            store = Store(path)
            batch = Batch('k', '作者', 'uid', 'time', [('1', 'https://blog.csdn.net/a/article/details/1')])
            store.save_batch(batch)
            links = [f'https://blog.csdn.net/demo_account_01/article/details/{170000000 + i}' for i in range(10)]
            parts = receipt_parts(10, links)
            with self.assertRaises(ValueError):
                store.create_long_message('receipt', '作者', 'uid', ['k', 'missing'], parts, 'a' * 64)
            self.assertEqual(store.long_messages(), [])
            self.assertEqual(store.batches()[0]['receipt_state'], 'none')
            plan_id = store.create_long_message('receipt', '作者', 'uid', ['k'], parts, 'a' * 64)
            store.start_long_part(plan_id, 0, 0, 'a' * 64)
            batch.receipt = 'sent'
            Store(path).save_batch(batch)
            self.assertEqual(Store(path).batches()[0]['receipt_state'], 'pending')
            store.finish_long_part(plan_id, 0, 'b' * 64)
            self.assertEqual(Store(path).long_messages()[0]['state'], 'ready')
            self.assertEqual(Store(path).batches()[0]['receipt_state'], 'pending')
            store.start_long_part(plan_id, 1, 0, 'b' * 64)
            store.finish_long_part(plan_id, 1, 'c' * 64)
            self.assertEqual(Store(path).long_messages(), [])
            self.assertEqual(Store(path).batches()[0]['receipt_state'], 'sent')

    def test_long_supplement_is_recorded_only_after_all_parts(self):
        with tempfile.TemporaryDirectory() as d:
            store = Store(Path(d) / 'state.sqlite3')
            store.save_batch(Batch('k', '作者', 'uid', 'time', [('1', 'https://blog.csdn.net/a/article/details/1')], 'sent'))
            links = [f'https://blog.csdn.net/demo_account_01/article/details/{170000000 + i}' for i in range(10)]
            plan = store.create_long_message('supplement', '作者', 'uid', ['k'], supplement_parts(10, links), 'a' * 64)
            store.start_long_part(plan, 0, 0, 'a' * 64)
            store.finish_long_part(plan, 0, 'b' * 64)
            self.assertEqual(store.supplements()['k']['state'], 'pending')
            store.start_long_part(plan, 1, 0, 'b' * 64)
            store.finish_long_part(plan, 1, 'c' * 64)
            self.assertEqual(store.supplements()['k']['state'], 'sent')

    def test_times_and_dates_do_not_count_as_receipts(self):
        for text in ('13:00 再联系', '13：30 再看', '13.5 小时', '13号再回复', '26日更新', '39篇文章'):
            self.assertIsNone(receipt_count(text), text)
        self.assertEqual(receipt_count('13期待您的回访'), 1)
        self.assertEqual(receipt_count('26，期待您的回访！'), 2)
        self.assertEqual(receipt_count('13篇13，期待您的回访！'), 13)

    def test_time_message_does_not_mark_a_batch_replied(self):
        now = datetime(2026, 11, 10, 12)
        url = 'https://blog.csdn.net/a/article/details/1'
        messages = [{'own': False, 'time': '11-10 10:00', 'text': url, 'links': [url]},
                    {'own': True, 'time': '', 'text': '13:00 再联系'}]
        self.assertEqual(batches_from_messages('a', 'session', messages, 'me', now)[0].receipt, 'none')

    def test_batch_identity_and_ambiguous_receipts(self):
        now = datetime(2026, 11, 9, 12, 0)
        one = {'own': False, 'time': '11-09 10:00', 'text': 'https://blog.csdn.net/a/article/details/1', 'links': ['https://blog.csdn.net/a/article/details/1']}
        two = {'own': False, 'time': '11-09 11:00', 'text': 'https://blog.csdn.net/a/article/details/2', 'links': ['https://blog.csdn.net/a/article/details/2']}
        a = batches_from_messages('a', 'session', [one, two, {'own': True, 'time': '', 'text': '13，期待您的回访！'}], 'me', now)
        self.assertEqual([x.receipt for x in a], ['ambiguous', 'ambiguous'])
        b = batches_from_messages('a', 'session', [{'own': True, 'time': '11-09 09:59', 'text': '你好'}, one, two], 'me', now)
        self.assertEqual(a[0].key, b[0].key)

    def test_old_history_and_system_notice_do_not_drop_links(self):
        url = 'https://blog.csdn.net/a/article/details/1'
        messages = [
            {'own': False, 'time': '10-01 10:00', 'text': '', 'links': []},
            {'own': False, 'time': '若不想接收对方消息可以加入黑名单', 'text': '', 'links': []},
            {'own': False, 'time': '', 'text': url, 'links': [url]},
        ]
        found = batches_from_messages('a', 'session', messages, 'me', datetime(2026, 11, 9))
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].when, '2026-10-01T10:00')
        self.assertEqual(found[0].receipt, 'none')
        unknown = batches_from_messages('a', 'session', [messages[-1]], 'me', datetime(2026, 11, 9))
        self.assertEqual(unknown[0].receipt, 'ambiguous')

    def test_receipt_can_cover_multiple_link_messages(self):
        urls = [f'https://blog.csdn.net/a/article/details/{i}' for i in (1, 2)]
        messages = [{'own': False, 'time': '11-09 10:00', 'text': url, 'links': [url]} for url in urls]
        messages.append({'own': True, 'time': '', 'text': '26，期待您的回访！'})
        found = batches_from_messages('a', 'session', messages, 'me', datetime(2026, 11, 9, 12))
        self.assertEqual([batch.receipt for batch in found], ['sent', 'sent'])

    def test_only_unambiguous_receipts_after_last_sent_link_are_supplemented(self):
        now = datetime(2026, 11, 10, 12)
        urls = [f'https://blog.csdn.net/a/article/details/{i}' for i in (1, 2, 3)]
        source = lambda url: {'own': False, 'time': '11-10 10:00', 'text': url, 'links': [url]}
        reply = {'own': True, 'text': '13，期待您的回访！', 'delivery': 'visible'}
        link = {'own': True, 'text': '补充 https://blog.csdn.net/me/article/details/9', 'delivery': 'visible'}
        messages = [source(urls[0]), reply, link, source(urls[1]), reply, source(urls[2]), reply]
        groups = unsupplemented_receipts('a', 'a', messages, 'me', now)
        self.assertEqual([[batch.links[0][0] for batch in group] for group in groups], [['2'], ['3']])
        self.assertEqual(unsupplemented_receipts('a', 'a', messages + [link], 'me', now), [])
        ambiguous = [source(urls[0]), source(urls[1]), reply]
        self.assertEqual(unsupplemented_receipts('a', 'a', ambiguous, 'me', now), [])
        failed = [source(urls[0]), {**reply, 'delivery': 'failed'}]
        self.assertEqual(unsupplemented_receipts('a', 'a', failed, 'me', now), [])
        inline = [source(urls[0]), {**reply, 'text': reply['text'] + ' https://blog.csdn.net/me/article/details/9'}]
        self.assertEqual(unsupplemented_receipts('a', 'a', inline, 'me', now), [])

    def test_supplement_text_does_not_look_like_another_receipt(self):
        text = supplement_text(2, ['https://blog.csdn.net/me/article/details/1', 'https://blog.csdn.net/me/article/details/2'])
        self.assertIsNone(receipt_count(text))
        with self.assertRaises(ValueError):
            supplement_text(2, ['https://blog.csdn.net/me/article/details/1'])

    def test_verified_local_receipt_without_links_can_be_supplemented(self):
        now = datetime(2026, 11, 16, 18, 30)
        urls = [f'https://blog.csdn.net/a/article/details/{i}' for i in (1, 2, 3, 4)]
        source = {'own': False, 'time': '11-16 17:28', 'text': ' '.join(urls), 'links': urls}
        reply = {'own': True, 'text': '四篇文章已回访，感谢支持', 'delivery': 'visible'}
        key = batches_from_messages('a', 'a', [source], 'me', now)[0].key
        attempts = {key: {'state': 'sent', 'text': reply['text']}}
        groups = unsupplemented_receipts('a', 'a', [source, reply], 'me', now, attempts)
        self.assertEqual([[item.key for item in group] for group in groups], [[key]])
        self.assertEqual(unsupplemented_receipts('a', 'a', [source, reply, reply], 'me', now, attempts), [])
        self.assertEqual(unsupplemented_receipts('a', 'a', [source, {**reply, 'delivery': 'failed'}], 'me', now, attempts), [])
        link = {'own': True, 'text': 'https://blog.csdn.net/me/article/details/9', 'delivery': 'visible'}
        self.assertEqual(unsupplemented_receipts('a', 'a', [source, reply, link], 'me', now, attempts), [])

    def test_supplement_attempt_is_atomic_and_never_overwrites_pending(self):
        with tempfile.TemporaryDirectory() as d:
            store = Store(Path(d) / 'state.sqlite3')
            store.save_batch(Batch('k', '作者', 'uid', 'time', [('1', 'https://blog.csdn.net/a/article/details/1')], 'sent'))
            with self.assertRaises(ValueError):
                store.record_supplements(['k', 'missing'], '补充', 'pending')
            self.assertEqual(store.supplements(), {})
            store.record_supplements(['k'], '补充', 'pending')
            with self.assertRaises(ValueError):
                store.record_supplements(['k'], '重复', 'pending')
            with self.assertRaises(ValueError):
                store.record_supplements(['k'], '错误', 'sent')
            self.assertEqual(store.supplements()['k']['state'], 'pending')
            store.record_supplements(['k'], '补充', 'sent')
            self.assertEqual(store.supplements()['k']['state'], 'sent')

    def test_attempts_survive_restart_and_enforce_comment_spacing(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'state.sqlite3'
            store = Store(path, cooldown=120)
            batch = Batch('a', '作者', 'uid', '2026-11-09T10:00', [('1', 'https://blog.csdn.net/u/article/details/1')])
            store.save_batch(batch)
            store.record_attempt('1', 100)
            self.assertEqual(Store(path, cooldown=120).wait_seconds(101), 119)
            with self.assertRaises(RuntimeError):
                store.record_attempt('2', 219)
            store.record_attempt('2', 220)
            self.assertEqual(store.wait_seconds(221), 119)
            self.assertEqual(store.articles()[0]['comment_state'], 'pending')

    def test_attempt_claim_survives_restart_status_reset_and_stale_manual_retry(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'state.sqlite3'
            store = Store(path, cooldown=0)
            store.save_batch(Batch('a', '作者', 'uid', 'time', [('1', 'https://blog.csdn.net/u/article/details/1')]))
            self.assertTrue(store.record_attempt('1', 100, text='原评论'))
            prior = store.last_comment_attempt('1')
            store.set_article('1', comment_state='unknown')
            restarted = Store(path, cooldown=0)
            self.assertFalse(restarted.record_attempt('1', 200, text='重复'))
            self.assertEqual(restarted.articles()[0]['comment_text'], '原评论')
            self.assertTrue(restarted.record_attempt('1', 201, text='原评论', retry_of=prior))
            self.assertFalse(store.record_attempt('1', 202, text='原评论', retry_of=prior))
            restarted.confirm_comment('1', 'c1', '原评论', 203)
            self.assertFalse(store.record_attempt('1', 204, text='原评论', retry_of=store.last_comment_attempt('1')))
            with store.connect() as db:
                self.assertEqual(db.execute('SELECT COUNT(*) FROM attempts').fetchone()[0], 2)

    def test_pending_receipt_is_not_overwritten_by_scan(self):
        with tempfile.TemporaryDirectory() as d:
            store = Store(Path(d) / 'state.sqlite3', cooldown=120)
            batch = Batch('k', '作者', 'uid', 'time', [('1', 'https://blog.csdn.net/u/article/details/1')])
            store.save_batch(batch)
            store.record_receipt('k', '13，期待您的回访！', 'pending')
            store.save_batch(batch)
            self.assertEqual(store.batches()[0]['receipt_state'], 'pending')

    def test_pending_receipt_is_reconciled_after_history_confirms_it(self):
        with tempfile.TemporaryDirectory() as d:
            store = Store(Path(d) / 'state.sqlite3')
            batch = Batch('k', '作者', 'uid', 'time', [('1', 'https://blog.csdn.net/u/article/details/1')])
            store.save_batch(batch)
            store.record_receipt('k', '13，期待您的回访！', 'pending')
            batch.receipt = 'sent'
            store.save_batch(batch)
            self.assertEqual(store.batches()[0]['receipt_state'], 'sent')
            with store.connect() as db:
                self.assertEqual(db.execute('SELECT state FROM receipt_attempt WHERE batch_key=?', ('k',)).fetchone()[0], 'sent')

    def test_failed_or_sending_receipt_is_not_counted_as_sent(self):
        now = datetime(2026, 11, 10, 12, 0)
        url = 'https://blog.csdn.net/a/article/details/1'
        source = {'own': False, 'time': '11-10 10:00', 'text': url, 'links': [url]}
        for delivery in ('pending', 'failed', 'unknown'):
            outgoing = {'own': True, 'time': '', 'text': '13，期待您的回访！', 'links': [], 'delivery': delivery}
            result = batches_from_messages('a', 'session', [source, outgoing], 'me', now)
            self.assertEqual(result[0].receipt, 'ambiguous')

    def test_visible_receipt_after_failed_attempt_can_resolve_a_unique_batch(self):
        now = datetime(2026, 11, 10, 12, 0)
        url = 'https://blog.csdn.net/a/article/details/1'
        source = {'own': False, 'time': '11-10 10:00', 'text': url, 'links': [url]}
        failed = {'own': True, 'text': '13，期待您的回访！', 'delivery': 'failed'}
        success = {'own': True, 'text': '13，期待您的回访！', 'delivery': 'visible'}
        result = batches_from_messages('a', 'session', [source, failed, success], 'me', now)
        self.assertEqual(result[0].receipt, 'sent')
        second_url = 'https://blog.csdn.net/a/article/details/2'
        second = {'own': False, 'time': '', 'text': second_url, 'links': [second_url]}
        result = batches_from_messages('a', 'session', [source, second, failed, success], 'me', now)
        self.assertEqual([batch.receipt for batch in result], ['ambiguous', 'ambiguous'])

    def test_grouped_receipt_record_is_atomic(self):
        with tempfile.TemporaryDirectory() as d:
            store = Store(Path(d) / 'state.sqlite3')
            batch = Batch('k', '作者', 'uid', 'time', [('1', 'https://blog.csdn.net/u/article/details/1')])
            store.save_batch(batch)
            with self.assertRaises(ValueError):
                store.record_receipts(['k', 'missing'], '26', 'pending')
            self.assertEqual(store.batches()[0]['receipt_state'], 'none')

    def test_source_ownership_is_per_batch_and_persistent(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'state.sqlite3'
            store = Store(path)
            store.set_source_ownership('sender', '1', 'own')
            store.set_source_ownership('forwarder', '1', 'other')
            self.assertEqual(Store(path).source_ownership(), {('sender', '1'): 'own', ('forwarder', '1'): 'other'})
            with self.assertRaises(ValueError):
                store.set_source_ownership('sender', '1', 'unknown')

    def test_confirmation_also_starts_a_cooldown(self):
        with tempfile.TemporaryDirectory() as d:
            store = Store(Path(d) / 'state.sqlite3', cooldown=120)
            store.record_attempt('1', 100)
            store.confirm_comment('1', '1', '评论', 300)
            self.assertEqual(store.wait_seconds(301), 119)
            with self.assertRaises(RuntimeError):
                store.record_attempt('4', 419)
            store.record_attempt('4', 420)

    def test_default_cooldown_is_10_seconds_per_comment(self):
        with tempfile.TemporaryDirectory() as d:
            store = Store(Path(d) / 'state.sqlite3')
            store.record_attempt('1', 100)
            self.assertEqual(store.wait_seconds(101), 9)

    def test_three_attempts_require_one_minute_and_survive_restart(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'state.sqlite3'
            store = Store(path)
            store.record_attempt('1', 100)
            store.record_attempt('2', 110)
            store.record_attempt('3', 120)
            self.assertEqual(Store(path).wait_seconds(130), 50)
            with self.assertRaises(RuntimeError):
                store.record_attempt('4', 179)
            store.record_attempt('4', 180)

    def test_zero_per_comment_interval_preserves_batch_spacing(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / 'state.sqlite3', cooldown=0)
            for aid in ('1', '2', '3'):
                store.record_attempt(aid, now=100)
            self.assertEqual(store.wait_seconds(now=110), 50)

    def test_cooldown_cannot_be_lower_than_10_seconds(self):
        with tempfile.TemporaryDirectory() as d, self.assertRaises(ValueError):
            Store(Path(d) / 'state.sqlite3', cooldown=9)

    def test_comment_daily_limit_survives_restart_and_expires_next_beijing_day(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'state.sqlite3'
            before_midnight = datetime(2026, 11, 10, 15, 59, tzinfo=timezone.utc).timestamp()
            Store(path).mark_comment_limit(before_midnight)
            resumed = Store(path)
            self.assertTrue(resumed.comment_limit_active(before_midnight + 30))
            with self.assertRaises(RuntimeError):
                resumed.record_attempt('1', before_midnight + 30)
            self.assertFalse(resumed.comment_limit_active(before_midnight + 120))
            resumed.record_attempt('1', before_midnight + 120)


if __name__ == '__main__':
    unittest.main()
