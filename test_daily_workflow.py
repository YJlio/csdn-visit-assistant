import threading
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

from daily import SHANGHAI, daily_text
from daily_workflow import DailyWorkflow
from workflow import BrowserTimeout, CandidateUnavailable, HistoryUnavailable, Stopped, Uncertain


def articles():
    return [{"id": str(i), "url": f"https://blog.csdn.net/me/article/details/{i}",
             "title": f"文章{i}", "published": "2026-11-09T10:00:00+08:00", "alias": ""}
            for i in range(1, 7)]


class DailyWorkflowTests(unittest.TestCase):
    def setUp(self):
        bridge = MagicMock()
        bridge.stop = MagicMock()
        bridge.stop.is_set.return_value = False
        bridge.start = threading.Event()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.workflow = DailyWorkflow(Path(directory.name), 'edge', 'model', 60, bridge)
        self.workflow.own = 'me'
        self.workflow.store = MagicMock()
        self.workflow.open_chat = MagicMock()
        self.workflow.load_history = MagicMock()
        self.workflow.read_messages = MagicMock(return_value=[])
        self.workflow.guard = MagicMock()
        self.workflow.current_user = MagicMock(return_value='me')
        self.workflow.contact_matches = MagicMock(return_value=True)
        self.workflow.store.daily_send.return_value = None
        self.workflow.page = MagicMock()
        self.workflow.page.url = 'https://im.csdn.net/ichat/user1'
        self.now = datetime(2026, 11, 9, 12, 0, tzinfo=SHANGHAI)
        self.recipient = {'contact': '作者', 'session': 'user1'}
        self.articles = articles()
        self.text = daily_text(self.articles, self.now)

    def test_missing_article_list_after_refresh_defers_selection_and_keeps_profile(self):
        self.workflow.context = MagicMock()
        profile = self.workflow.context.new_page.return_value
        profile.locator.return_value.first.wait_for.side_effect = BrowserTimeout("列表加载超时")
        self.workflow.goto_checked = MagicMock(return_value=MagicMock(status=200))
        self.workflow.reload_checked = MagicMock(return_value=MagicMock(status=200))

        with self.assertRaises(CandidateUnavailable):
            self.workflow.candidate_urls(set(), 1)

        self.workflow.reload_checked.assert_called_once()
        self.assertEqual(profile.locator.return_value.first.wait_for.call_count, 2)
        profile.close.assert_not_called()
        self.workflow.bridge.wait_user.assert_not_called()

    def test_pending_send_is_never_retried_without_evidence(self):
        self.workflow.store.daily_send.return_value = {'state': 'pending'}
        with patch('daily_workflow.now_shanghai', return_value=self.now):
            self.workflow.send_one('2026-11-09', self.recipient, self.articles, self.text)
        self.workflow.page.locator.assert_not_called()
        self.workflow.store.begin_daily_send.assert_not_called()

    def test_missing_history_after_send_preserves_pending_without_repeating(self):
        editor = self.configure_sent_bubble([a['url'] for a in self.articles])
        self.workflow.confirm_sent_bubble = MagicMock(side_effect=HistoryUnavailable('历史未加载'))
        with patch('daily_workflow.now_shanghai', return_value=self.now):
            self.workflow.send_one('2026-11-09', self.recipient, self.articles, self.text)
            self.workflow.store.daily_send.return_value = {'state': 'pending'}
            self.workflow.send_one('2026-11-09', self.recipient, self.articles, self.text)
        editor.press.assert_called_once_with('Enter')
        self.workflow.store.begin_daily_send.assert_called_once()
        self.workflow.store.finish_daily_send.assert_not_called()

    def test_history_unavailable_before_send_skips_without_writing(self):
        self.workflow.load_history.side_effect = HistoryUnavailable('历史未加载')
        with patch('daily_workflow.now_shanghai', return_value=self.now):
            self.workflow.send_one('2026-11-09', self.recipient, self.articles, self.text)
        self.workflow.store.begin_daily_send.assert_not_called()
        self.workflow.page.locator.assert_not_called()

    def test_existing_message_in_history_is_skipped(self):
        links = [article['url'] for article in self.articles]
        self.workflow.read_messages.return_value = [{'own': True, 'time': '11-09 11:00', 'text': '', 'links': links}]
        with patch('daily_workflow.now_shanghai', return_value=self.now):
            self.workflow.send_one('2026-11-09', self.recipient, self.articles, self.text)
        self.workflow.page.locator.assert_not_called()
        self.workflow.store.finish_daily_send.assert_called_once_with('2026-11-09', 'user1', 'already')

    def configure_sent_bubble(self, links):
        self.workflow.reload_checked = MagicMock()
        editor, sent, messages = MagicMock(), MagicMock(), MagicMock()
        editor.is_enabled.return_value = True
        editor.input_value.side_effect = ['', self.text, self.text, self.text, self.text, self.text]
        sent.count.side_effect = [0, 1]
        sent.last.evaluate.return_value = {'text': self.text, 'links': links, 'failed': False}
        messages.get_by_text.return_value = sent
        self.workflow.page.locator.side_effect = lambda selector: editor if selector == '#messageText' else messages
        return editor

    def test_only_complete_new_bubble_is_confirmed(self):
        editor = self.configure_sent_bubble([a['url'] for a in self.articles])
        with patch('daily_workflow.now_shanghai', return_value=self.now):
            self.workflow.send_one('2026-11-09', self.recipient, self.articles, self.text)
        editor.press.assert_called_once_with('Enter')
        self.workflow.store.begin_daily_send.assert_called_once()
        self.workflow.store.finish_daily_send.assert_called_once_with('2026-11-09', 'user1', 'sent')

    def test_changed_chat_after_verification_is_not_filled_with_a_draft(self):
        editor = self.configure_sent_bubble([a['url'] for a in self.articles])
        self.workflow.guard.side_effect = lambda page: setattr(page, 'url', 'https://im.csdn.net/ichat/other')
        with patch('daily_workflow.now_shanghai', return_value=self.now):
            with self.assertRaises(Uncertain):
                self.workflow.send_one('2026-11-09', self.recipient, self.articles, self.text)
        editor.fill.assert_not_called()
        self.workflow.store.begin_daily_send.assert_not_called()

    def test_changed_account_during_history_is_not_read_or_recorded(self):
        self.workflow.load_history.side_effect = lambda: setattr(self.workflow.current_user, 'return_value', 'other')
        with patch('daily_workflow.now_shanghai', return_value=self.now):
            with self.assertRaises(Uncertain):
                self.workflow.send_one('2026-11-09', self.recipient, self.articles, self.text)
        self.workflow.read_messages.assert_not_called()
        self.workflow.store.begin_daily_send.assert_not_called()

    def test_partial_readback_stays_pending(self):
        self.configure_sent_bubble([a['url'] for a in self.articles[:5]])
        with patch('daily_workflow.now_shanghai', return_value=self.now):
            self.workflow.send_one('2026-11-09', self.recipient, self.articles, self.text)
        self.workflow.store.begin_daily_send.assert_called_once()
        self.workflow.store.finish_daily_send.assert_not_called()

    def test_more_candidates_are_loaded_when_some_are_unavailable(self):
        self.workflow.store.recent_daily_article_ids.return_value = set()
        self.workflow.context = MagicMock()
        first = {str(i): {'pinned': False} for i in range(1, 7)}
        second = {str(i): {'pinned': False} for i in range(1, 13)}
        self.workflow.candidate_urls = MagicMock(side_effect=[(first, False), (second, False)])
        self.workflow.verify_article = MagicMock(side_effect=lambda page, number: None if int(number) <= 3 else {
            'id': number, 'url': f'https://blog.csdn.net/me/article/details/{number}',
            'title': number, 'published': '2026-11-09T10:00:00+08:00', 'alias': ''})
        with patch('daily_workflow.now_shanghai', return_value=self.now):
            selected = self.workflow.select_articles('2026-11-09')
        self.assertEqual(len(selected), 6)
        self.assertEqual(self.workflow.candidate_urls.call_count, 2)

    def test_candidate_scan_does_not_count_old_pins_as_latest_unpinned(self):
        self.workflow.context = MagicMock()
        page = self.workflow.context.new_page.return_value
        page.goto.return_value.status = 200
        listing, next_link = MagicMock(), MagicMock()
        next_link.filter.return_value.first.is_visible.return_value = False
        page.locator.side_effect = lambda selector: listing if selector.startswith('article.blog-list-box,') else next_link
        def row(number, pinned):
            return {'href': f'https://blog.csdn.net/me/article/details/{number}', 'pinned': pinned}
        first = [row(1, True), row(2, True)] + [row(i, False) for i in range(3, 7)]
        second = first + [row(7, False), row(8, False)]
        listing.evaluate_all.side_effect = [first, second]
        found, exhausted = self.workflow.candidate_urls(set(), 6)
        self.assertEqual(len(found), 8)
        self.assertFalse(exhausted)
        self.assertEqual(listing.evaluate_all.call_count, 2)

    def test_unfinished_profile_pagination_does_not_claim_exhausted(self):
        self.workflow.context = MagicMock()
        page = self.workflow.context.new_page.return_value
        page.goto.return_value.status = 200
        page.url = 'https://blog.csdn.net/me?type=blog'
        listing, links = MagicMock(), MagicMock()
        page.locator.side_effect = lambda selector: listing if selector.startswith('article.blog-list-box,') else links
        listing.evaluate_all.return_value = [{'href': 'https://blog.csdn.net/me/article/details/1', 'pinned': False}]
        more = links.filter.return_value.first
        more.is_visible.return_value = True
        more.get_attribute.return_value = '/me/article/list/2'
        page.wait_for_function.side_effect = BrowserTimeout('still loading')
        with self.assertRaises(Uncertain):
            self.workflow.candidate_urls(set(), 6)
        page.close.assert_not_called()
        self.assertEqual(page.wait_for_function.call_count, 15)

    def test_unconfirmed_list_end_closes_only_its_profile_page(self):
        self.workflow.context = MagicMock()
        page = self.workflow.context.new_page.return_value
        page.goto.return_value.status = 200
        listing, links, loading = MagicMock(), MagicMock(), MagicMock()
        page.locator.side_effect = lambda selector: {
            'article.blog-list-box, #articleMeList-blog .article-list .article-item-box': listing,
            '.item-loading a': links, '.item-loading': loading,
        }[selector]
        listing.evaluate_all.return_value = [{'href': 'https://blog.csdn.net/me/article/details/1', 'pinned': False}]
        links.filter.return_value.first.is_visible.return_value = False
        loading.filter.return_value.first.is_visible.return_value = False
        loading.all_text_contents.return_value = []
        with self.assertRaises(CandidateUnavailable):
            self.workflow.candidate_urls(set(), 6)
        page.close.assert_called_once()

    def test_visible_loading_indicator_prevents_premature_exhaustion(self):
        self.workflow.context = MagicMock()
        page = self.workflow.context.new_page.return_value
        page.goto.return_value.status = 200
        listing, next_link, loading = MagicMock(), MagicMock(), MagicMock()
        page.locator.side_effect = lambda selector: {
            'article.blog-list-box, #articleMeList-blog .article-list .article-item-box': listing,
            '.item-loading a': next_link, '.item-loading': loading,
        }[selector]
        next_link.filter.return_value.first.is_visible.return_value = False
        loading.filter.return_value.first.is_visible.return_value = True
        def row(number):
            return {'href': f'https://blog.csdn.net/me/article/details/{number}', 'pinned': False}
        first = [row(i) for i in range(1, 5)]
        second = first + [row(5), row(6)]
        listing.evaluate_all.side_effect = [first] * 7 + [second]
        found, exhausted = self.workflow.candidate_urls(set(), 6)
        self.assertEqual(len(found), 6)
        self.assertFalse(exhausted)

    def test_old_pins_and_unavailable_articles_do_not_displace_todays_articles(self):
        self.workflow.store.recent_daily_article_ids.return_value = set()
        self.workflow.context = MagicMock()
        first = {str(i): {'pinned': i <= 2} for i in range(1, 9)}
        second = {str(i): {'pinned': i <= 2} for i in range(1, 11)}
        self.workflow.candidate_urls = MagicMock(side_effect=[(first, False), (second, True)])
        def verified(page, number):
            if number in {'7', '8'}:
                return None
            return {'id': number, 'url': f'https://blog.csdn.net/me/article/details/{number}',
                    'title': number, 'published': f"2026-11-{'08' if int(number) <= 2 else '09'}T10:00:00+08:00", 'alias': ''}
        self.workflow.verify_article = MagicMock(side_effect=verified)
        with patch('daily_workflow.now_shanghai', return_value=self.now):
            selected = self.workflow.select_articles('2026-11-09')
        self.assertEqual({a['id'] for a in selected}, {'3', '4', '5', '6', '9', '10'})
        self.assertEqual(self.workflow.candidate_urls.call_count, 2)

    def test_todays_article_is_not_excluded_because_it_was_used_recently(self):
        self.workflow.store.recent_daily_article_ids.return_value = {'1'}
        self.workflow.context = MagicMock()
        candidates = {str(i): {'pinned': False} for i in range(1, 8)}
        self.workflow.candidate_urls = MagicMock(return_value=(candidates, True))
        self.workflow.verify_article = MagicMock(side_effect=lambda page, number: {
            'id': number, 'url': f'https://blog.csdn.net/me/article/details/{number}', 'title': number,
            'published': f"2026-11-{'09' if number == '1' else '08'}T10:00:00+08:00", 'alias': ''})
        with patch('daily_workflow.now_shanghai', return_value=self.now):
            selected = self.workflow.select_articles('2026-11-09')
        self.assertEqual(selected[0]['id'], '1')

    def test_future_article_does_not_count_toward_six_available(self):
        self.workflow.store.recent_daily_article_ids.return_value = set()
        self.workflow.context = MagicMock()
        first = {str(i): {'pinned': False} for i in range(1, 7)}
        second = {str(i): {'pinned': False} for i in range(1, 8)}
        self.workflow.candidate_urls = MagicMock(side_effect=[(first, False), (second, True)])
        self.workflow.verify_article = MagicMock(side_effect=lambda page, number: {
            'id': number, 'url': f'https://blog.csdn.net/me/article/details/{number}', 'title': number,
            'published': f"2026-11-09T{'13' if number == '1' else '10'}:00:00+08:00", 'alias': ''})
        with patch('daily_workflow.now_shanghai', return_value=self.now):
            selected = self.workflow.select_articles('2026-11-09')
        self.assertEqual({a['id'] for a in selected}, {'2', '3', '4', '5', '6', '7'})

    def test_exhausted_list_can_reuse_recent_articles_as_old_fallback(self):
        self.workflow.store.recent_daily_article_ids.return_value = {'1', '2'}
        self.workflow.context = MagicMock()
        candidates = {str(i): {'pinned': i == 1} for i in range(1, 7)}
        self.workflow.candidate_urls = MagicMock(return_value=(candidates, True))
        self.workflow.verify_article = MagicMock(side_effect=lambda page, number: {
            'id': number, 'url': f'https://blog.csdn.net/me/article/details/{number}', 'title': number,
            'published': '2026-11-08T10:00:00+08:00', 'alias': ''})
        with patch('daily_workflow.now_shanghai', return_value=self.now):
            selected = self.workflow.select_articles('2026-11-09')
        self.assertEqual({a['id'] for a in selected}, {'1', '2', '3', '4', '5', '6'})
        self.assertEqual({a['id'] for a in selected[:4]}, {'3', '4', '5', '6'})

    def test_unpinned_out_of_order_articles_pause_selection(self):
        self.workflow.store.recent_daily_article_ids.return_value = set()
        self.workflow.context = MagicMock()
        candidates = {str(i): {'pinned': False} for i in range(1, 7)}
        self.workflow.candidate_urls = MagicMock(return_value=(candidates, True))
        self.workflow.verify_article = MagicMock(side_effect=lambda page, number: {
            'id': number, 'url': f'https://blog.csdn.net/me/article/details/{number}', 'title': number,
            'published': f"2026-11-{'08' if number == '1' else '09'}T10:00:00+08:00", 'alias': ''})
        with patch('daily_workflow.now_shanghai', return_value=self.now):
            with self.assertRaises(Uncertain):
                self.workflow.select_articles('2026-11-09')

    def test_saved_daily_batch_keeps_original_recipients_on_resume(self):
        saved = [dict(article, follower_only=True) for article in self.articles]
        self.workflow.store.daily_batch.return_value = {'articles': saved, 'recipients': [self.recipient]}
        self.workflow.recipients = MagicMock()
        self.workflow.recheck_articles = MagicMock()
        self.workflow.send_one = MagicMock()
        with patch('daily_workflow.now_shanghai', return_value=self.now):
            self.workflow.execute()
        self.workflow.recipients.assert_not_called()
        self.workflow.send_one.assert_called_once_with('2026-11-09', self.recipient, saved, self.text)

    def test_article_must_match_owner_and_be_public(self):
        page = MagicMock()
        page.goto.return_value.status = 200
        page.title.return_value = '文章'
        uid, info, meta, title, author = (MagicMock() for _ in range(5))
        uid.count.return_value = info.count.return_value = meta.count.return_value = author.count.return_value = 1
        uid.first.get_attribute.return_value = 'me'
        info.first.inner_text.return_value = '公开'
        meta.first.get_attribute.return_value = '2026-11-09T10:00:00+08:00'
        title.first.inner_text.return_value = '文章'
        author.first.get_attribute.return_value = 'https://alias.blog.csdn.net/'
        profile = MagicMock()
        profile.count.return_value = 0
        selectors = {'#uid[username]': uid, '.article-info-box': info,
                     'meta[property="article:published_time"]': meta, '#articleContentId': title,
                     '.simple-author-profile': author, '.toolbox-left .profile-box a.profile-href:visible': profile}
        page.locator.side_effect = lambda selector: selectors[selector]
        result = self.workflow.verify_article(page, '1')
        self.assertEqual(result['alias'], 'alias.blog.csdn.net')
        info.first.inner_text.return_value = '私密'
        self.assertIsNone(self.workflow.verify_article(page, '1'))
        info.first.inner_text.return_value = '粉丝可见'
        self.assertIsNone(self.workflow.verify_article(page, '1'))
        self.assertTrue(self.workflow.verify_article(page, '1', allow_followers=True)['follower_only'])
        info.first.inner_text.return_value = '仅我可见'
        self.assertIsNone(self.workflow.verify_article(page, '1', allow_followers=True))
        info.first.inner_text.return_value = '公开'
        uid.first.get_attribute.return_value = 'other'
        with self.assertRaises(Uncertain):
            self.workflow.verify_article(page, '1')

    def test_article_verification_error_keeps_page_open(self):
        self.workflow.context = MagicMock()
        page = self.workflow.context.new_page.return_value
        self.workflow.store.recent_daily_article_ids.return_value = set()
        self.workflow.candidate_urls = MagicMock(return_value=({'1': {'pinned': False}}, True))
        self.workflow.verify_article = MagicMock(side_effect=Uncertain('无法核验'))
        with self.assertRaises(Uncertain):
            self.workflow.select_articles('2026-11-09')
        page.close.assert_not_called()

    def test_profile_verification_error_keeps_page_open(self):
        self.workflow.context = MagicMock()
        page = self.workflow.context.new_page.return_value
        self.workflow.guard = MagicMock(side_effect=Uncertain('平台提示'))
        with self.assertRaises(Uncertain):
            self.workflow.candidate_urls(set(), 6)
        page.close.assert_not_called()

    def test_recheck_error_keeps_page_open(self):
        self.workflow.context = MagicMock()
        page = self.workflow.context.new_page.return_value
        self.workflow.published_article_pages = MagicMock(return_value=[
            ({article['id']: article for article in self.articles}, set(), False)
        ])
        self.workflow.verify_article = MagicMock(side_effect=Uncertain('无法核验'))
        with self.assertRaises(Uncertain):
            self.workflow.recheck_articles(self.articles)
        page.close.assert_not_called()

    def test_daily_follower_selection_replaces_ineligible_article_and_uses_latest(self):
        self.workflow.context = MagicMock()
        self.workflow.store.recent_daily_article_ids.return_value = {'8'}
        published = self.workflow.open_follower_article_list = MagicMock()
        rows = published.return_value.filter.return_value
        rows.evaluate_all.return_value = [
            {'href': f'https://blog.csdn.net/me/article/details/{i}',
             'stamp': f'2026-11-{min(i, 9):02d} 10:00:00', 'scheduled': i == 10}
            for i in [10, 1, 9, 8, 7, 6, 5, 4, 3, 2]
        ]
        def verify_article(page, article_id, *, allow_followers):
            self.assertTrue(allow_followers)
            return {'id': article_id, 'url': f'https://blog.csdn.net/me/article/details/{article_id}',
                    'published': f'2026-11-{int(article_id):02d}T10:00:00+08:00', 'follower_only': article_id != '7'}

        self.workflow.verify_article = MagicMock(side_effect=verify_article)
        with patch('daily_workflow.now_shanghai', return_value=self.now):
            selected = self.workflow.select_follower_articles('2026-11-09')
        self.assertEqual([row['id'] for row in selected], ['9', '6', '5', '4', '3', '2'])
        self.assertEqual(self.workflow.verify_article.call_count, 7)

    def test_daily_resume_never_sends_an_article_still_scheduled(self):
        self.workflow.context = MagicMock()
        saved = [dict(article, follower_only=True) for article in self.articles]
        self.workflow.store.daily_batch.return_value = {'articles': saved, 'recipients': [self.recipient]}
        self.workflow.open_follower_article_list = MagicMock()
        rows = self.workflow.open_follower_article_list.return_value.filter.return_value
        rows.evaluate_all.return_value = [
            {'href': article['url'], 'stamp': '2026-11-09 10:00:00', 'scheduled': article['id'] == '1'}
            for article in saved
        ]
        self.workflow.verify_article = MagicMock(side_effect=lambda page, article_id, **kwargs: saved[int(article_id) - 1])
        self.workflow.send_one = MagicMock()
        with patch('daily_workflow.now_shanghai', return_value=self.now):
            with self.assertRaisesRegex(Uncertain, '文章 1.*定时'):
                self.workflow.run_batch()
        self.workflow.send_one.assert_not_called()
        self.workflow.store.save_daily_batch.assert_not_called()

    def test_daily_resume_rechecks_follower_visibility(self):
        self.workflow.context = MagicMock()
        saved = dict(self.articles[0], follower_only=True)
        self.workflow.published_article_pages = MagicMock(return_value=[({'1': saved}, set(), False)])
        self.workflow.verify_article = MagicMock(return_value=saved)
        self.workflow.recheck_articles([saved])
        self.workflow.verify_article.assert_called_once_with(self.workflow.context.new_page.return_value,
                                                              saved['id'], allow_followers=True)
        self.workflow.verify_article.return_value = dict(saved, follower_only=False)
        with self.assertRaises(Uncertain):
            self.workflow.recheck_articles([saved])

    def test_daily_resume_keeps_old_public_batch_without_sending(self):
        self.workflow.store.daily_batch.return_value = {'articles': self.articles, 'recipients': [self.recipient]}
        self.workflow.send_one = MagicMock()
        with patch('daily_workflow.now_shanghai', return_value=self.now):
            with self.assertRaisesRegex(Uncertain, '非粉丝可见'):
                self.workflow.run_batch()
        self.workflow.send_one.assert_not_called()
        self.workflow.store.save_daily_batch.assert_not_called()

if __name__ == '__main__':
    unittest.main()
