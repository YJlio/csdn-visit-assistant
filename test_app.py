import os
import json
import queue
import tempfile
import threading
import tkinter as tk
from tkinter import ttk
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from app import App, Bridge
from core import Store
from workflow import Workflow


class AppTests(unittest.TestCase):
    def test_terminal_prompt_keeps_interrupted_status_after_worker_exits(self):
        for kind in ("halt", "http_403"):
            with self.subTest(kind=kind):
                app = MagicMock()
                app.events = queue.Queue()
                app.bridge = Bridge(app.events)
                worker = threading.Thread(target=app.bridge.wait_user, args=(kind, "请核对。"), daemon=True)
                worker.start()
                event, (_, _, signal) = app.events.get(timeout=2)
                self.assertEqual(event, "prompt")
                signal.set()
                worker.join(timeout=2)
                app.events.put(("finished", None))
                App.drain(app)
                app.status.set.assert_called_with("本轮已中断，请查看日志后重新开始")
                app.start_button.configure.assert_called_with(state="normal")

    def test_start_connects_and_starts_without_second_click(self):
        app = MagicMock()
        app.worker = None
        app.open_browser.return_value = True
        app.bridge.start = threading.Event()
        App.start(app)
        app.open_browser.assert_called_once()
        self.assertTrue(app.bridge.start.is_set())

    def test_connection_completion_updates_status_when_daily_task_already_requested(self):
        app = MagicMock()
        app.events = queue.Queue()
        app.bridge = Bridge(app.events)
        app.running_mode = "每日六篇推送"
        app.bridge.start.set()
        app.bridge.opened()
        App.drain(app)
        app.status.set.assert_called_once_with("正在执行每日六篇推送")

    def test_image_task_waits_until_file_is_chosen(self):
        app = MagicMock()
        app.worker = None
        app.mode.get.return_value = '批量发图'
        app.bridge.start = threading.Event()
        with patch('app.filedialog.askopenfilenames', side_effect=[(), ('photo.png',)]):
            App.start(app)
            self.assertFalse(app.bridge.start.is_set())
            app.open_browser.assert_not_called()
            App.start(app)
        self.assertTrue(app.bridge.start.is_set())
        self.assertEqual(app.workflow.image_paths, ('photo.png',))

    def test_image_recipient_dialog_sends_all_or_selected(self):
        try:
            window = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f'Tk is unavailable: {exc}')
        window.withdraw()
        self.addCleanup(window.destroy)
        app = App(window)

        def descendants(widget):
            for child in widget.winfo_children():
                yield child
                yield from descendants(child)

        for send_all in (False, True):
            signal = threading.Event()
            app.show_image_recipients((['甲', '乙', '丙'], ['图.png']), signal)
            controls = list(descendants(app.dialog))
            listing = next(widget for widget in controls if isinstance(widget, tk.Listbox))
            self.assertEqual(listing.cget('selectmode'), 'multiple')
            listing.selection_set(0)
            listing.selection_set(2)
            label = '发送给全部 3 位' if send_all else '发送给选中联系人'
            next(widget for widget in controls if isinstance(widget, ttk.Button)
                 and widget.cget('text') == label).invoke()
            self.assertTrue(signal.is_set())
            self.assertEqual(signal.choice, (['甲', '乙', '丙'] if send_all else ['甲', '丙'], '欢迎进入互访群'))

    def test_failed_connection_setup_does_not_start(self):
        app = MagicMock()
        app.worker = None
        app.open_browser.return_value = False
        app.bridge.start = threading.Event()
        App.start(app)
        self.assertFalse(app.bridge.start.is_set())

    def test_manual_modes_exclude_scheduling_and_interval_settings(self):
        try:
            window = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f'Tk is unavailable: {exc}')
        window.withdraw()
        self.addCleanup(window.destroy)
        app = App(window)
        self.assertFalse(hasattr(app, 'cooldown'))
        self.assertFalse(hasattr(app, 'daily_time_entry'))
        self.assertEqual(app.mode.get(), '只读盘点')
        self.assertEqual(app.mode_box.cget('values'), ('只读盘点', '互访回执', '互动回访', '每日六篇推送', '批量发图'))
        app.show_progress('扫描完成', 1, 4, '剩余 3 位')
        self.assertIn('剩余 3 位', app.progress_text.get())
        self.assertEqual(float(app.progress_bar.cget('value')), 1)
        self.assertEqual(float(app.progress_bar.cget('maximum')), 4)
        self.assertEqual(app.cdp_url.get(), 'chrome')
        self.assertEqual(str(app.start_button.cget('state')), 'normal')

    def test_comment_batch_wait_is_shown_below_connection_settings(self):
        try:
            window = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f'Tk is unavailable: {exc}')
        window.withdraw()
        self.addCleanup(window.destroy)
        app = App(window)
        frame = window.winfo_children()[0]
        settings = next(child for child in frame.winfo_children() if any(
            isinstance(item, ttk.Label) and item.cget('text') == 'Chrome 连接方式'
            for item in child.winfo_children()))
        labels = [item for item in settings.winfo_children()
                  if isinstance(item, ttk.Label) and item.cget('text') == '每提交 3 次评论后等待 60 秒；手动评论不计入。']
        self.assertEqual(len(labels), 1)
        self.assertEqual(int(labels[0].grid_info()['row']), 3)
        self.assertEqual(app.start_button.cget('style'), 'Primary.TButton')
        self.assertEqual(app.logbox.cget('background'), '#FFFFFF')

    def test_handoff_does_not_confirm_network_without_user_signal(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'manual-handoff.json'
            path.write_text(json.dumps({'account': 'me', 'article_id': '1', 'state': 'pending'}), encoding='utf-8')
            events = queue.Queue()
            bridge = Bridge(events)
            task = Workflow(Path(directory), 'edge', 'model', 60, bridge)
            task.own = 'me'
            task.store = Store(Path(directory) / 'state.sqlite3')
            errors = []
            def run():
                try:
                    task.load_manual_handoff()
                except Exception as exc:
                    errors.append(exc)
            worker = threading.Thread(target=run, daemon=True)
            worker.start()
            kind, (prompt_type, _, signal) = events.get(timeout=3)
            try:
                self.assertEqual(kind, 'prompt')
                self.assertEqual(prompt_type, 'network')
                self.assertTrue(worker.is_alive())
                self.assertFalse(json.loads(path.read_text(encoding='utf-8')).get('network_confirmed', False))
            finally:
                signal.set()
                worker.join(timeout=3)
            self.assertFalse(worker.is_alive())
            self.assertFalse(errors)
            self.assertTrue(json.loads(path.read_text(encoding='utf-8'))['network_confirmed'])

    def test_verification_and_network_dialogs_ignore_close_until_user_action(self):
        try:
            window = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f'Tk is unavailable: {exc}')
        window.withdraw()
        self.addCleanup(window.destroy)
        app = App(window)
        toplevel = tk.Toplevel
        def hidden(parent):
            child = toplevel(parent)
            child.withdraw()
            return child
        for kind, label in (('network', '连接已恢复'), ('interaction_network', '已切换，继续'),
                            ('http_403', '已核对，结束本轮'), ('interaction_403', '已切换网络，继续'),
                            ('batch_recheck', '重新核验本组'),
                            ('tab_capacity', '已腾出标签页，继续'),
                            ('recheck', '只核对结果'), ('verification', '验证完成，继续'), ('panel', '已核对，继续')):
            with self.subTest(kind=kind), patch('app.tk.Toplevel', side_effect=hidden):
                signal = threading.Event()
                app.show_prompt(kind, '测试提示', signal)
                dialog = app.dialog
                if kind in ('http_403', 'interaction_403'):
                    self.assertIn('切换网络', dialog.title())
                window.tk.call(dialog.protocol('WM_DELETE_WINDOW'))
                self.assertTrue(dialog.winfo_exists())
                self.assertFalse(signal.is_set())
                buttons = [child for frame in dialog.winfo_children() for child in frame.winfo_children() if child.winfo_class() == 'TButton']
                next(button for button in buttons if button.cget('text') == label).invoke()
                self.assertTrue(signal.is_set())
                self.assertIsNone(app.dialog)

    def test_batch_prompt_can_defer_this_group_without_stopping(self):
        try:
            window = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f'Tk is unavailable: {exc}')
        self.addCleanup(window.destroy)
        window.withdraw()
        app = App(window)
        signal = threading.Event()
        app.show_prompt('batch_recheck', '本组仍有 2 篇待核验', signal)
        dialog = app.dialog
        buttons = [child for frame in dialog.winfo_children() for child in frame.winfo_children()
                   if child.winfo_class() == 'TButton']
        next(b for b in buttons if '跳过' in b.cget('text')).invoke()
        self.assertTrue(signal.is_set())
        self.assertEqual(signal.choice, 'skip')
        self.assertIsNone(app.dialog)

    def test_review_dialog_requires_explicit_choice_to_retry(self):
        try:
            window = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f'Tk is unavailable: {exc}')
        window.withdraw()
        self.addCleanup(window.destroy)
        app = App(window)
        signal = threading.Event()
        toplevel = tk.Toplevel
        def hidden(parent):
            child = toplevel(parent)
            child.withdraw()
            return child
        with patch('app.tk.Toplevel', side_effect=hidden):
            app.show_prompt('review', '请核对评论', signal)
            dialog = app.dialog
            buttons = [child for frame in dialog.winfo_children() for child in frame.winfo_children() if child.winfo_class() == 'TButton']
            next(button for button in buttons if button.cget('text') == '已核对无评论，允许重试').invoke()
        self.assertTrue(signal.is_set())
        self.assertEqual(signal.choice, 'retry')

    def test_comment_prompts_can_skip_without_authorizing_retry(self):
        try:
            window = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f'Tk is unavailable: {exc}')
        window.withdraw()
        self.addCleanup(window.destroy)
        app = App(window)
        for kind in ('recheck', 'review'):
            with self.subTest(kind=kind):
                signal = threading.Event()
                app.show_prompt(kind, '评论待确认', signal)
                buttons = [child for frame in app.dialog.winfo_children() for child in frame.winfo_children()
                           if child.winfo_class() == 'TButton']
                next(button for button in buttons if button.cget('text') == '暂时跳过，继续其他任务').invoke()
                self.assertTrue(signal.is_set())
                self.assertEqual(signal.choice, 'skip')

    def test_daily_mode_does_not_require_an_openai_key(self):
        app = MagicMock()
        app.running_mode = '每日六篇推送'
        app.bridge.start = threading.Event()
        with patch.dict(os.environ, {}, clear=True), patch('app.messagebox.showerror') as error:
            App.start(app)
        self.assertTrue(app.bridge.start.is_set())
        error.assert_not_called()

    def test_read_only_audit_does_not_require_an_openai_key(self):
        app = MagicMock()
        app.running_mode = '只读盘点'
        app.bridge.start = threading.Event()
        with patch.dict(os.environ, {}, clear=True), patch('app.messagebox.showerror') as error:
            App.start(app)
        self.assertTrue(app.bridge.start.is_set())
        error.assert_not_called()

    def test_mutual_visit_without_a_key_can_start_with_local_comment(self):
        app = MagicMock()
        app.running_mode = '互访回执'
        app.bridge.start = threading.Event()
        with patch.dict(os.environ, {}, clear=True), patch('app.messagebox.showerror') as error:
            App.start(app)
        self.assertTrue(app.bridge.start.is_set())
        error.assert_not_called()

    def test_comment_mode_event_updates_visible_label(self):
        try:
            window = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f'Tk is unavailable: {exc}')
        window.withdraw()
        self.addCleanup(window.destroy)
        app = App(window)
        app.bridge = Bridge(app.events)
        app.bridge.comment_mode('本地模式')
        app.drain()
        self.assertEqual(app.comment_mode.get(), '评论模式：本地模式')
        self.assertEqual(app.comment_mode_label.cget('style'), 'LocalBadge.TLabel')
        app.bridge.comment_mode('API 模式')
        app.drain()
        self.assertEqual(app.comment_mode_label.cget('style'), 'ApiBadge.TLabel')

    def test_api_retry_probes_without_starting_task(self):
        app = MagicMock()
        app.bridge = Bridge(queue.Queue())
        with patch('app.threading.Thread') as thread:
            App.retry_api(app)
            target = thread.call_args.kwargs['target']
            target()
        app.workflow.probe_comment_mode.assert_called_once()
        self.assertFalse(app.bridge.start.is_set())
        self.assertEqual(app.events.put.call_args.args[0][0], 'api_rechecked')

    def test_comment_api_prompt_offers_retry_local_and_skip(self):
        try:
            window = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f'Tk is unavailable: {exc}')
        window.withdraw()
        self.addCleanup(window.destroy)
        app = App(window)
        for label, choice in [('重试 API', 'retry'), ('本轮使用固定评论', 'local'), ('暂时跳过此篇', 'skip')]:
            with self.subTest(choice=choice):
                signal = threading.Event()
                app.show_prompt('comment_api', 'API 调用失败', signal)
                buttons = [child for frame in app.dialog.winfo_children() for child in frame.winfo_children()
                           if child.winfo_class() == 'TButton']
                next(button for button in buttons if button.cget('text') == label).invoke()
                self.assertTrue(signal.is_set())
                self.assertEqual(signal.choice, choice)

    def test_daily_mode_selects_daily_workflow_without_starting_visit(self):
        app = MagicMock()
        app.worker = None
        app.model.get.return_value = 'gpt-6-luna'
        app.cdp_url.get.return_value = 'http://127.0.0.1:9222'
        app.mode.get.return_value = '每日六篇推送'
        app.browser.get.return_value = 'chrome'
        with patch('app.DailyWorkflow') as daily, patch('app.Workflow') as visit, patch('app.threading.Thread'):
            App.open_browser(app)
        daily.assert_called_once()
        visit.assert_not_called()

    def test_read_only_mode_selects_workflow_without_write_automation(self):
        app = MagicMock()
        app.worker = None
        app.model.get.return_value = 'gpt-6-luna'
        app.cdp_url.get.return_value = 'http://127.0.0.1:9222'
        app.mode.get.return_value = '只读盘点'
        app.browser.get.return_value = 'chrome'
        with patch('app.DailyWorkflow') as daily, patch('app.Workflow') as visit, patch('app.threading.Thread'):
            App.open_browser(app)
        daily.assert_not_called()
        self.assertTrue(visit.call_args.kwargs['audit_only'])
        self.assertEqual(visit.call_args.kwargs['cdp_url'], 'http://127.0.0.1:9222')

    def test_removed_scheduled_mode_never_opens_browser(self):
        app = MagicMock()
        app.worker = None
        app.model.get.return_value = 'gpt-6-luna'
        app.cdp_url.get.return_value = 'http://127.0.0.1:9222'
        app.mode.get.return_value = '每日定时推送'
        with patch('app.DailyWorkflow') as daily, patch('app.messagebox.showerror') as error:
            App.open_browser(app)
        daily.assert_not_called()
        error.assert_called_once()

    def test_remote_cdp_address_never_starts_browser(self):
        app = MagicMock()
        app.worker = None
        app.model.get.return_value = 'gpt-6-luna'
        app.cdp_url.get.return_value = 'http://192.168.1.10:9222'
        app.mode.get.return_value = '只读盘点'
        with patch('app.Workflow') as workflow, patch('app.threading.Thread') as thread, patch('app.messagebox.showerror') as error:
            App.open_browser(app)
        workflow.assert_not_called()
        thread.assert_not_called()
        error.assert_called_once()

if __name__ == '__main__':
    unittest.main()
