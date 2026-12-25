import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from core import Store
from daily import SHANGHAI, choose_articles, daily_sent_in_history, daily_text


def article(number, day):
    return {"id": str(number), "url": f"https://blog.csdn.net/me/article/details/{number}",
            "title": f"文章 {number}", "published": f"2026-11-{day:02d}T10:00:00+08:00"}


class DailyTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 11, 9, 12, 0, tzinfo=SHANGHAI)

    def test_today_first_then_recently_unused_older(self):
        source = [article(1, 9), article(2, 9), article(3, 8), article(4, 8),
                  article(5, 7), article(6, 7), article(7, 6), article(8, 6)]
        selected = choose_articles(source, self.now, {'3', '4'})
        self.assertEqual([a['id'] for a in selected], ['1', '2', '5', '6', '7', '8'])
        text = daily_text(selected, self.now)
        self.assertTrue(text.startswith('11月9日文章6篇'))
        self.assertEqual(text.count('https://'), 6)
        self.assertLessEqual(len(text.encode('utf-16-le')) // 2, 500)

    def test_six_today_use_new_label_and_duplicate_ids_are_rejected(self):
        source = [article(i, 9) for i in range(1, 7)]
        selected = choose_articles(source, self.now, set())
        self.assertTrue(daily_text(selected, self.now).startswith('11月9日新文6篇'))
        with self.assertRaises(ValueError):
            choose_articles(source[:5] + [source[0]], self.now, set())

    def test_other_authors_do_not_mark_daily_message_sent(self):
        links = [article(i, 8)['url'] for i in range(1, 7)]
        foreign = [link.replace('/me/', '/other/') for link in links]
        messages = [{'time': '11-09 09:00', 'own': True, 'text': '文章', 'links': foreign}]
        self.assertEqual(daily_sent_in_history(messages, self.now, 'me', {'alias.blog.csdn.net'}), 'ambiguous')
        messages[0]['links'] = foreign[:5]
        self.assertEqual(daily_sent_in_history(messages, self.now, 'me', {'alias.blog.csdn.net'}), 'none')
        messages[0]['links'] = links[:3] + [f'https://alias.blog.csdn.net/article/details/{i}' for i in range(4, 7)]
        self.assertEqual(daily_sent_in_history(messages, self.now, 'me', {'alias.blog.csdn.net'}), 'sent')
        messages[0]['time'] = ''
        self.assertEqual(daily_sent_in_history(messages, self.now, 'me', {'alias.blog.csdn.net'}), 'ambiguous')
        messages[0]['time'] = '11-09 09:00'
        messages[0]['text'] = '\n'.join(links)
        messages[0]['links'] = []
        self.assertEqual(daily_sent_in_history(messages, self.now, 'me', set()), 'sent')

    def test_batch_and_pending_send_survive_restart_without_duplicate(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'progress.sqlite3'
            store = Store(path)
            articles = [article(i, 9) for i in range(1, 7)]
            recipients = [{'contact': '作者', 'session': 'uid'}]
            store.save_daily_batch('2026-11-09', articles, recipients)
            store.begin_daily_send('2026-11-09', 'uid', '作者', daily_text(articles, self.now))
            resumed = Store(path)
            with self.assertRaises(ValueError):
                resumed.begin_daily_send('2026-11-09', 'other', '陌生人', '消息')
            self.assertEqual(resumed.daily_batch('2026-11-09')['recipients'], recipients)
            self.assertEqual(resumed.daily_send('2026-11-09', 'uid')['state'], 'pending')
            with self.assertRaises(sqlite3.IntegrityError):
                resumed.begin_daily_send('2026-11-09', 'uid', '作者', '再次发送')
            resumed.finish_daily_send('2026-11-09', 'uid', 'sent')
            self.assertEqual(Store(path).daily_send('2026-11-09', 'uid')['state'], 'sent')
            with self.assertRaises(ValueError):
                resumed.finish_daily_send('2026-11-09', 'uid', 'sent')

    def test_six_links_split_across_messages_also_count_as_sent(self):
        messages = [{'time': '11-09 09:00' if i == 1 else '', 'own': True,
                     'text': '', 'links': [article(i, 8)['url']]} for i in range(1, 7)]
        self.assertEqual(daily_sent_in_history(messages, self.now, 'me', set()), 'sent')

    def test_failed_daily_bubble_is_not_counted_as_sent(self):
        links = [article(i, 8)['url'] for i in range(1, 7)]
        messages = [{'time': '11-09 09:00', 'own': True, 'text': '', 'links': links, 'delivery': 'failed'}]
        self.assertEqual(daily_sent_in_history(messages, self.now, 'me', set()), 'ambiguous')
        messages.append({'time': '', 'own': True, 'text': '', 'links': links, 'delivery': 'visible'})
        self.assertEqual(daily_sent_in_history(messages, self.now, 'me', set()), 'sent')

    def test_partial_failed_daily_messages_do_not_count_as_six(self):
        messages = [{'time': '11-09 09:00' if i == 1 else '', 'own': True, 'text': '',
                     'links': [article(i, 8)['url']], 'delivery': 'failed' if i == 6 else 'visible'}
                    for i in range(1, 7)]
        self.assertEqual(daily_sent_in_history(messages, self.now, 'me', set()), 'ambiguous')


if __name__ == '__main__':
    unittest.main()
