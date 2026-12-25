"""Regression tests for notification-triggered return visits."""

import json
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, call, patch

from activity_workflow import ActivityWorkflow, MutualVisitWorkflow, activity_receipt, recent_notices
from core import Batch, Store, batches_from_messages
from daily import SHANGHAI, now_shanghai
from workflow import DeliveryUnconfirmed, InteractionPaused, BrowserTimeout, Stopped, Uncertain, Workflow


SOURCE = "https://blog.csdn.net/me/article/details/10"
TARGET = "https://blog.csdn.net/Author/article/details/22"
KEY = "author:2026-11-22"


class ActivityWorkflowTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.task = ActivityWorkflow(root, "edge", "model", 0, MagicMock())
        self.task.bridge.stop = threading.Event()
        self.task.store = Store(root / "test.sqlite3")
        self.task.own = "me"
        self.task.context = MagicMock()
        self.task.context.pages = []
        self.task.context.new_page.return_value.is_closed.return_value = False
        self.task.chat_history = MagicMock(return_value=[])
        self.task.managed_comment_rows = MagicMock(return_value=[])
        self.task.pick_article = MagicMock(return_value=TARGET)
        self.task.interact = MagicMock()
        self.task.ensure_comment = MagicMock()
        self.task.article_state = MagicMock(return_value={"like": True, "collect": True, "side": False})
        self.event = {"session": "Author", "contact": "作者", "date": "2026-11-22",
                      "source": SOURCE, "kinds": ["点赞"]}

    def read_plan(self):
        with self.task.store.connect() as db:
            return dict(db.execute("SELECT * FROM activity_revisit WHERE key=?", (KEY,)).fetchone())

    def test_notifications_require_attributable_owner_article_and_merge_actions(self):
        now = datetime(2026, 11, 22, 18, tzinfo=SHANGHAI)
        row = {"name": "作者", "actor": "https://blog.csdn.net/Author", "action": "点赞了你的文章",
               "article": SOURCE + "#comments", "stamp": "3小时前", "single": True}
        result = recent_notices([
            row, dict(row, action="收藏了你的博客", stamp="2026-11-22"),
            dict(row, action="回复了你的评论", single=False),
            dict(row, actor="https://blog.csdn.net/other", article=TARGET),
            dict(row, actor="https://blog.csdn.net/old", stamp="2026-11-15"),
        ], "me", now)
        self.assertEqual(set(result), {"author"})
        self.assertEqual(result["author"]["session"], "Author")
        self.assertEqual(result["author"]["kinds"], ["点赞", "收藏"])
        self.assertEqual(result["author"]["source"], SOURCE)

    def test_recent_private_article_delegates_without_opening_article(self):
        stamp = now_shanghai().strftime("%Y-%m-%d %H:%M")
        self.task.chat_history.return_value = [{"own": False, "time": stamp, "text": TARGET}]
        self.assertIs(self.task.revisit(KEY, self.event, None), False)
        self.assertEqual(self.read_plan()["state"], "shared")
        self.task.pick_article.assert_not_called()

    def test_unconfirmed_visit_retains_plan_and_does_not_send(self):
        self.task.send_receipt = MagicMock()
        with self.assertRaisesRegex(Uncertain, "待核验"):
            self.task.revisit(KEY, self.event, None)
        self.assertEqual(self.read_plan()["state"], "ready")
        self.task.send_receipt.assert_not_called()

    def test_interacted_plan_restarts_at_receipt(self):
        self.task.interact.side_effect = lambda _page, article_id, _control, **_: self.task.store.set_article(
            article_id, liked=1)
        self.task.send_receipt = MagicMock(side_effect=Uncertain("回执未回读"))
        with self.assertRaisesRegex(Uncertain, "回执未回读"):
            self.task.revisit(KEY, self.event, None)
        plan = self.read_plan()
        self.assertEqual(plan["state"], "interacted")
        self.task.send_receipt.side_effect = None
        self.task.revisit(KEY, json.loads(plan["details"]), plan)
        self.task.pick_article.assert_called_once()
        self.task.interact.assert_called_once()
        self.task.ensure_comment.assert_not_called()

    def test_revisit_performs_and_reports_only_the_received_actions(self):
        cases = [
            (["收藏"], ["collect"], ["收藏"]),
            (["点赞"], ["like"], ["点赞"]),
            (["评论"], [], ["评论"]),
            (["回复评论"], [], ["评论"]),
            (["点赞", "评论"], ["like"], ["点赞", "评论"]),
            (["收藏", "点赞", "评论", "回复评论"], ["collect", "like"], ["点赞", "收藏", "评论"]),
        ]
        for index, (kinds, controls, returned) in enumerate(cases):
            with self.subTest(kinds=kinds):
                key = f"example-{index}"
                event = dict(self.event, kinds=kinds)
                self.task.interact.reset_mock()
                self.task.ensure_comment.reset_mock()
                page = self.task.context.new_page.return_value
                page.close.reset_mock()

                def store_interaction(_, article_id, control, *, offer_recheck):
                    self.assertTrue(offer_recheck)
                    field = "liked" if control == "like" else "collected"
                    self.task.store.set_article(article_id, **{field: 1})

                self.task.interact.side_effect = store_interaction
                self.task.ensure_comment.side_effect = lambda article_id, _: self.task.store.set_article(
                    article_id, comment_state="confirmed", comment_id="123")
                self.task.send_receipt = MagicMock()
                self.task.revisit(key, event, None)

                self.assertEqual(self.task.interact.call_args_list,
                                 [call(page, "22", control, offer_recheck=True) for control in controls])
                self.assertEqual(self.task.ensure_comment.call_count, int("评论" in returned))
                page.close.assert_called_once()
                self.task.send_receipt.assert_called_once_with(key, event, [], "interacted", -1)
                self.assertEqual(event["return_actions"], returned)
                self.assertEqual(event["receipt"].splitlines()[2], f"我已回访您的文章，确认完成{'、'.join(returned)}：")

    def test_legacy_ready_plan_uses_matching_actions_but_pending_keeps_original_receipt(self):
        old_receipt = "旧版已生成的三项回执"
        event = dict(self.event, kinds=["收藏"], target=TARGET, receipt=old_receipt)
        self.task.checked_article = MagicMock(return_value=True)
        self.task.interact.side_effect = lambda _page, article_id, _control, **_: self.task.store.set_article(
            article_id, collected=1)
        self.task.send_receipt = MagicMock()

        self.task.save_plan(KEY, event, "ready")
        self.task.revisit(KEY, dict(event), self.read_plan())
        saved = json.loads(self.read_plan()["details"])
        self.assertEqual(saved["return_actions"], ["收藏"])
        self.assertIn("确认完成收藏", saved["receipt"])

        self.task.save_plan("old-attempt", event, "pending")
        self.task.interact.reset_mock()
        self.task.send_receipt.reset_mock()
        self.task.revisit("old-attempt", event, {"state": "pending", "before_count": 0})
        self.task.send_receipt.assert_called_once_with("old-attempt", event, [], "pending", 0)
        self.assertEqual(self.task.send_receipt.call_args.args[1]["receipt"], old_receipt)
        self.task.interact.assert_not_called()

    def test_article_selection_checks_only_requested_action(self):
        page = self.task.context.new_page.return_value
        self.task.checked_article = MagicMock(return_value=True)
        self.task.article_state.side_effect = [
            {"like": False, "collect": True, "side": False},
            {"like": False, "collect": False, "side": False},
        ]
        self.task.find_comment = MagicMock()
        other = TARGET.rsplit("/", 1)[0] + "/23"
        candidates = {"22": {"href": TARGET, "pinned": False}, "23": {"href": other, "pinned": False}}
        with patch("activity_workflow.DailyWorkflow.candidate_urls", return_value=(candidates, False)):
            result = ActivityWorkflow.pick_article(self.task, dict(self.event, kinds=["收藏"]), page)
        self.assertEqual(result, other)
        self.task.find_comment.assert_not_called()

    def test_failed_chat_is_retried_even_if_notice_leaves_scan_window(self):
        stamp = now_shanghai().date().isoformat()
        row = {"name": "作者", "actor": "https://blog.csdn.net/Author", "action": "点赞了你的文章",
               "article": SOURCE, "stamp": stamp, "single": True}
        self.task.stopped = MagicMock()
        self.task.guard = MagicMock()
        self.task.notification_rows = MagicMock(side_effect=[[row], []])
        self.task.chat_history.side_effect = Uncertain("会话暂时打不开")
        self.task.execute()
        self.task.execute()
        self.assertEqual(self.task.chat_history.call_count, 2)
        with self.task.store.connect() as db:
            self.assertEqual(db.execute("SELECT state FROM activity_revisit").fetchone()["state"], "queued")

    def test_pending_receipt_requires_new_visible_exact_links(self):
        receipt = activity_receipt(self.event, TARGET)
        event = dict(self.event, target=TARGET, receipt=receipt)
        self.task.save_plan(KEY, event, "pending")
        item = {"own": True, "text": receipt, "delivery": "visible", "links": [SOURCE, TARGET]}
        with self.assertRaisesRegex(Uncertain, "待回读"):
            self.task.send_receipt(KEY, event, [dict(item, links=[TARGET])], "pending", 0)
        with self.assertRaisesRegex(Uncertain, "待回读"):
            self.task.send_receipt(KEY, event, [item], "pending", 1)
        self.task.send_receipt(KEY, event, [item], "pending", 0)
        self.assertEqual(self.read_plan()["state"], "sent")

    def test_unread_old_receipt_does_not_block_new_notice_with_text_only_chat(self):
        now = now_shanghai()
        old_date = (now.date() - timedelta(days=3)).isoformat()
        today = now.date().isoformat()
        old_key, new_key = f"author:{old_date}", f"author:{today}"
        old = dict(self.event, date=old_date, target=TARGET + "3")
        old["receipt"] = activity_receipt(old, old["target"])
        self.task.save_plan(old_key, old, "pending")
        self.task.guard = MagicMock()
        self.task.chat_history.return_value = [{"own": False, "text": "随便评"}]
        row = {"name": "作者", "actor": "https://blog.csdn.net/Author", "action": "回复了你的评论",
               "article": SOURCE, "stamp": today, "single": False, "lead": True}
        self.task.notification_rows = MagicMock(return_value=[
            row, dict(row, action="点赞了你的文章", single=True),
            dict(row, action="收藏了你的博客", single=True),
        ])

        def set_interaction(_, article_id, control, **kwargs):
            self.task.store.set_article(article_id, **{"liked" if control == "like" else "collected": 1})

        self.task.interact.side_effect = set_interaction
        self.task.ensure_comment.side_effect = lambda aid, page: self.task.store.set_article(
            aid, comment_state="confirmed", comment_id="123")
        send = self.task.send_receipt

        def receipt(key, event, messages, state, count):
            if key == old_key:
                return send(key, event, messages, state, count)
            self.assertEqual((key, state), (new_key, "interacted"))
            self.task.record_state(key, state, "sent")

        self.task.send_receipt = MagicMock(side_effect=receipt)
        result = self.task.execute()
        self.assertIn("核验完成 1 批", result)
        self.assertIn("待核验 1 批", result)
        with self.task.store.connect() as db:
            plans = {row["key"]: (row["state"], json.loads(row["details"]))
                     for row in db.execute("SELECT * FROM activity_revisit")}
        self.assertEqual(plans[old_key], ("pending", old))
        self.assertEqual(plans[new_key][1]["return_actions"], ["点赞", "收藏", "评论"])
        self.task.execute()
        self.task.pick_article.assert_called_once()

    def test_link_arriving_after_visit_still_gets_original_receipt(self):
        stamp = now_shanghai().strftime("%Y-%m-%d %H:%M")
        new_share = [{"own": False, "time": stamp, "text": TARGET}]
        self.task.chat_history.side_effect = [[], new_share, new_share]
        self.task.interact.side_effect = lambda _page, article_id, _control, **_: self.task.store.set_article(
            article_id, liked=1)
        self.task.send_receipt = MagicMock(side_effect=Uncertain("会话超时"))
        with self.assertRaisesRegex(Uncertain, "会话超时"):
            self.task.revisit(KEY, self.event, None)
        plan = self.read_plan()
        self.assertEqual(plan["state"], "interacted")
        self.task.send_receipt.side_effect = None
        self.task.revisit(KEY, json.loads(plan["details"]), plan)
        self.assertEqual(self.task.send_receipt.call_count, 2)
        self.task.pick_article.assert_called_once()

    def test_partial_notice_scan_retains_rows_and_checks_second_category(self):
        first, second = MagicMock(), MagicMock()
        self.task.context.new_page.side_effect = [first, second]
        self.task.verify_login = MagicMock()
        self.task.goto_checked = MagicMock()
        self.task.stopped = MagicMock()
        self.task.guard = MagicMock()
        first.locator.return_value.evaluate_all.return_value = [{"stamp": "刚刚"}]
        second.locator.return_value.evaluate_all.return_value = [{"stamp": "昨天"}]
        second.locator.return_value.first.is_visible.return_value = False
        first.wait_for_function.side_effect = BrowserTimeout("timeout")
        self.assertEqual(self.task.notification_rows(), [{"stamp": "刚刚"}, {"stamp": "昨天"}])
        self.assertEqual(self.task.scan_issues, ["评论通知第 2 页读取超时"])

    def test_prioritizes_receipts_persists_reason_and_reports_partial_scan(self):
        tasks = [("one", "queued"), ("two", "interacted"), ("three", "pending")]
        for key, state in tasks:
            self.task.save_plan(key, dict(self.event, session=key, contact=key), state)

        def incomplete_scan():
            self.task.scan_issues.append("赞和收藏通知第 1 页读取超时")
            return []

        self.task.notification_rows = incomplete_scan
        self.task.stopped = MagicMock()
        self.task.guard = MagicMock()
        self.task.revisit = MagicMock(side_effect=Uncertain("等待回读"))
        result = self.task.execute()
        self.assertEqual([c.args[0] for c in self.task.revisit.call_args_list], ["three", "two", "one"])
        self.assertIn("通知扫描未完整", result)
        self.assertIn("待核验 3 位", result)
        progress = self.task.bridge.progress.call_args_list[-4:]
        self.assertEqual([call.args[1] for call in progress], [0, 0, 0, 0])
        self.assertIn("已检查 3/3 位", progress[-1].args[3])
        self.task.task_state = result
        report = self.task.write_report().read_text(encoding="utf-8")
        for expected in ["赞和收藏通知第 1 页读取超时", "对应动作已确认，待发回执", "待核验原因 等待回读",
                         "回执已尝试，待回读", "待检查", SOURCE]:
            self.assertIn(expected, report)

    def test_platform_denial_pauses_notification_queue(self):
        for key in ("one", "two"):
            self.task.save_plan(key, dict(self.event, session=key, contact=key), "queued")
        self.task.notification_rows = lambda: []
        self.task.revisit = MagicMock(side_effect=InteractionPaused("HTTP 403"))
        with self.assertRaisesRegex(InteractionPaused, "HTTP 403"):
            self.task.execute()
        self.task.revisit.assert_called_once()
        self.assertEqual(list(self.task.activity_notes.values()).count("HTTP 403"), 1)

    def test_empty_partial_scan_does_not_claim_no_visitors(self):
        self.task.notification_rows = lambda: self.task.scan_issues.append("评论通知第 1 页读取超时") or []
        result = self.task.execute()
        self.assertIn("通知扫描未完整", result)
        self.assertNotIn("未发现", result)

    def test_visible_notices_for_archived_contacts_do_not_requeue_or_resend(self):
        stamp = now_shanghai().date().isoformat()
        notices = []
        for account, state in (("author", "sent"), ("also_shared", "shared")):
            event = dict(self.event, session=account, date=stamp)
            self.task.save_plan(f"{account}:{stamp}", event, state)
            notices.append({"name": event["contact"], "actor": f"https://blog.csdn.net/{account}",
                            "action": "点赞了你的文章", "article": SOURCE, "stamp": stamp, "single": True})
        self.task.notification_rows = MagicMock(return_value=notices)
        self.assertIn("未发现需要互动回访的人", self.task.execute())
        self.task.chat_history.assert_not_called()
        self.assertFalse(self.task.activity_notes)

    def test_stopped_run_records_stop_and_pending_recipient_in_report(self):
        task = self.task
        task.bridge.stop = threading.Event()
        task.guard = MagicMock()
        task.probe_comment_mode = MagicMock()
        task.current_user = MagicMock(return_value="me")
        task.load_manual_handoff = MagicMock()

        def stop_while_scanning():
            task.bridge.stop.set()
            task.stopped()

        task.notification_rows = stop_while_scanning
        task.store = Store(task.root / "progress-me.sqlite3")
        task.save_plan(KEY, self.event, "queued")
        with patch("workflow.sync_playwright"), self.assertRaises(Stopped):
            task.run()
        report = task.report_path.read_text(encoding="utf-8")
        self.assertIn("任务已停止", report)
        self.assertIn("待检查", report)

    def test_inactive_reminder_waits_for_a_full_day_and_is_sent_only_once_until_reply(self):
        from activity_workflow import QUIET_REMINDER

        task = MutualVisitWorkflow(self.task.root, "edge", "model", 0, self.task.bridge)
        task.store, task.page = self.task.store, MagicMock()
        task.verify_send_target = MagicMock()
        task.research_action = MagicMock()
        task.confirm_sent_bubble = MagicMock(return_value={"text": QUIET_REMINDER, "failed": False})
        editor = MagicMock()
        editor.input_value.return_value = ""
        sent = MagicMock()
        sent.count.return_value = 0
        task.page.locator.side_effect = lambda selector: editor if selector == "#messageText" else MagicMock(get_by_text=MagicMock(return_value=sent))
        date = datetime(2026, 11, 23, 12, tzinfo=SHANGHAI)
        messages = [{"own": False, "time": "2026-11-22 12:00", "text": "之前的互动"}]
        with patch("activity_workflow.now_shanghai", return_value=date):
            self.assertFalse(task.send_quiet_reminder_if_due("作者", "author", messages))
        with patch("activity_workflow.now_shanghai", return_value=date.replace(minute=1)):
            self.assertTrue(task.send_quiet_reminder_if_due("作者", "author", messages))
            self.assertFalse(task.send_quiet_reminder_if_due("作者", "author", messages))
        editor.press.assert_called_once_with("Enter")
        self.assertEqual(task.store.quiet_reminder("author")["state"], "sent")

    def test_one_unconfirmed_reminder_does_not_block_the_next_contact(self):
        task = MutualVisitWorkflow(self.task.root, "edge", "model", 0, self.task.bridge)
        task.store = self.task.store
        today = now_shanghai().date().isoformat()
        for user in ("user1", "user2"):
            task.store.save_batch(Batch(user, user, user, today, [("22", TARGET)], "sent"))
            task.store.save_daily_scan(today, user, user, user, [], [], False, [], preview_hash="sig")
            task.reminder_contacts[(user, user)] = "sig"
        task.open_chat_or_skip = task.load_history_or_skip = MagicMock(return_value=True)
        task.read_messages = MagicMock(return_value=[])
        task.send_quiet_reminder_if_due = MagicMock(side_effect=[DeliveryUnconfirmed("未回读"), True])
        self.assertEqual(task.send_quiet_reminders(self.task), 1)
        self.assertEqual(task.send_quiet_reminder_if_due.call_count, 2)

    def test_inactive_reminder_only_reads_back_a_pending_attempt(self):
        from activity_workflow import QUIET_REMINDER

        task = MutualVisitWorkflow(self.task.root, "edge", "model", 0, self.task.bridge)
        task.store, task.page = self.task.store, MagicMock()
        task.store.begin_quiet_reminder("author", "old", 0)
        self.assertFalse(task.send_quiet_reminder_if_due("作者", "author", []))
        confirmed = [{"own": True, "text": QUIET_REMINDER, "delivery": "visible"}]
        self.assertTrue(task.send_quiet_reminder_if_due("作者", "author", confirmed))
        task.page.locator.assert_not_called()
        self.assertEqual(task.store.quiet_reminder("author")["state"], "sent")

    def test_mutual_visit_starts_comment_scan_only_after_private_stage_returns(self):
        workflow = MutualVisitWorkflow(self.task.root, "edge", "model", 0, MagicMock())
        workflow.bridge.stop = threading.Event()
        workflow.own = "me"
        workflow.store = self.task.store
        order = []
        workflow.checkpoint_report = MagicMock(side_effect=lambda: order.append("private report"))
        workflow.send_quiet_reminders = MagicMock(side_effect=lambda activity: order.append("reminders") or 0)
        workflow.review_recent_chats = MagicMock(side_effect=lambda: order.append("final review") or "最近会话复查 20/20")

        def scan_after_private(activity):
            self.assertTrue(activity.comments_only)
            self.assertIs(activity.store, workflow.store)
            order.append("comments")
            return "评论区可处理项目已结束"

        with patch.object(Workflow, "execute", side_effect=lambda: order.append("private")), \
             patch.object(ActivityWorkflow, "execute", autospec=True, side_effect=scan_after_private):
            result = workflow.execute()

        self.assertEqual(order, ["private", "private report", "comments", "reminders", "final review"])
        self.assertIn("评论区可处理项目已结束", result)
        self.assertIn("最近会话复查 20/20", result)

    def test_final_review_rereads_first_twenty_and_reports_unconfirmed_receipt(self):
        task = MutualVisitWorkflow(self.task.root, "edge", "model", 0, self.task.bridge)
        task.store, task.own = self.task.store, "me"
        task.current_user = MagicMock(return_value="me")
        task.guard = MagicMock()
        entries = [{"name": f"作者{number}", "relation": "好友"} for number in range(1, 23)]
        task.chat_sidebar_rows = MagicMock(return_value=[{"name": "CSDN系统", "relation": "官方"}, *entries])
        now = datetime.now()
        source = [{"text": TARGET, "time": now.strftime("%Y-%m-%d %H:%M"), "own": False}]
        batch, = batches_from_messages("作者1", "author", source, task.own, now)
        task.store.save_batch(batch)
        task.store.set_source_ownership(batch.key, "22", "own")
        task.store.set_article("22", liked=1, collected=1, comment_state="confirmed", comment_id="123")
        task.store.record_receipt(batch.key, "本地存过但聊天里找不到的回执", "sent")

        def read(entry):
            return {"作者1": ("author", source), "作者2": ("second", source), "作者3": None}.get(entry["name"], ("other", []))

        task.read_sidebar_chat = MagicMock(side_effect=read)
        task.log = MagicMock()
        summary = task.review_recent_chats()

        self.assertEqual(task.read_sidebar_chat.call_args_list, [call(entry) for entry in entries[:20]])
        self.assertIn("19/20 · 1 位未核验 · 互动待核验 1 位 · 回执待核验 2 位", summary)
        task.log.assert_any_call("结束复查 · 作者1：互动待核验 无，回执待核验 22。")
        self.assertEqual(len(task.store.batches()), 1)
        self.assertEqual(task.store.batches()[0]["receipt_state"], "sent")

    def test_comment_stage_checks_message_history_and_excludes_contacts_who_sent_links(self):
        self.task.comments_only = True
        now = now_shanghai()
        self.task.stopped = MagicMock()
        row = {"name": "作者", "actor": "https://blog.csdn.net/Author", "action": "评论了你的文章",
               "article": SOURCE, "stamp": now.date().isoformat(), "single": True}
        self.task.managed_comment_rows.return_value = [row]
        self.task.notification_rows = MagicMock()
        self.task.chat_history.return_value = [{"own": False, "time": now.strftime("%Y-%m-%d %H:%M"), "text": TARGET}]
        self.assertIn("已按私信记录排除", self.task.execute())
        self.task.chat_history.assert_called_once()
        self.task.pick_article.assert_not_called()
        self.task.notification_rows.assert_not_called()

    def save_completed_private_visit(self, stamp):
        self.task.store.save_batch(Batch("old-verified", "作者", "Author", stamp,
                                         [("22", TARGET)], "sent"))
        self.task.store.set_source_ownership("old-verified", "22", "own")
        self.task.store.set_article("22", liked=1, collected=1, comment_state="confirmed", comment_id="123")

    @patch("activity_workflow.now_shanghai", return_value=datetime(2026, 11, 22, 12, tzinfo=SHANGHAI))
    def test_verified_recent_private_exchange_does_not_open_profile_again(self, _now):
        self.save_completed_private_visit("2026-11-16T09:00")
        self.assertIs(self.task.revisit(KEY, self.event, None), False)
        self.assertEqual(self.read_plan()["state"], "shared")
        self.task.chat_history.assert_not_called()
        self.task.pick_article.assert_not_called()

    @patch("activity_workflow.now_shanghai", return_value=datetime(2026, 12, 12, 12, tzinfo=SHANGHAI))
    def test_verified_old_private_exchange_never_opens_profile_again(self, _now):
        self.save_completed_private_visit("2026-11-01T09:00")
        self.assertIs(self.task.revisit(KEY, self.event, None), False)
        self.assertEqual(self.read_plan()["state"], "shared")
        self.task.chat_history.assert_not_called()
        self.task.pick_article.assert_not_called()

    @patch("activity_workflow.now_shanghai", return_value=datetime(2026, 11, 22, 12, tzinfo=SHANGHAI))
    def test_old_private_exchange_does_not_hide_a_new_interaction(self, _now):
        self.save_completed_private_visit("2026-11-15T23:59")
        self.task.save_plan(KEY, self.event, "queued")
        self.task.complete_visit = MagicMock()
        self.task.send_receipt = MagicMock()
        self.task.revisit(KEY, self.event, self.read_plan())
        self.task.complete_visit.assert_called_once_with(KEY, self.event, "queued")
        self.task.send_receipt.assert_called_once()

    def test_completed_private_exchange_cannot_replace_a_selected_target(self):
        self.save_completed_private_visit(now_shanghai().isoformat())
        event = dict(self.event, target=TARGET + "3")
        self.task.complete_visit = MagicMock()
        self.task.send_receipt = MagicMock()
        for state in ("ready", "interacted"):
            key = "author:" + state
            self.task.save_plan(key, event, state)
            self.task.revisit(key, event, {"state": state})
            self.task.send_receipt.assert_called_with(key, event, [], "interacted", -1)
        self.task.complete_visit.assert_called_once_with("author:ready", event, "ready")

    def test_interacted_plan_does_not_send_if_its_target_is_under_review(self):
        event = dict(self.event, target=TARGET, receipt=activity_receipt(self.event, TARGET))
        self.task.save_plan(KEY, event, "interacted")
        self.task.unconfirmed_articles.add("22")
        self.task.page = MagicMock()
        with self.assertRaisesRegex(Uncertain, "待核验"):
            self.task.revisit(KEY, event, self.read_plan())
        self.assertEqual(self.read_plan()["state"], "interacted")
        self.task.page.locator.assert_not_called()
