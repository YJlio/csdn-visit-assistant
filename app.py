"""Windows interface for the CSDN mutual-visit workflow."""

from __future__ import annotations

import msvcrt
import queue
import sys
import threading
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, font as tkfont, messagebox, ttk

from activity_workflow import ActivityWorkflow, MutualVisitWorkflow
from core import PRIVATE_MESSAGE_LIMIT, private_message_length
from daily_workflow import DailyWorkflow
from image_workflow import ImageWorkflow
from workflow import Stopped, Workflow, normalize_cdp_endpoint

ROOT = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve().parent
TASKS = ("只读盘点", "互访回执", "互动回访", "每日六篇推送", "批量发图")


class Bridge:
    def __init__(self, events):
        self.events = events
        self.stop = threading.Event()
        self.start = threading.Event()
        self.ready = threading.Event()
        self.interrupted = False

    def log(self, message):
        self.events.put(("log", message))

    def status(self, message):
        self.events.put(("status", message))

    def progress(self, label, done, total, detail):
        self.events.put(("progress", (self, label, done, total, detail)))

    def opened(self):
        self.ready.set()
        self.events.put(("opened", self))

    def comment_mode(self, mode):
        self.events.put(("comment_mode", (self, mode)))

    def wait_user(self, kind, detail):
        if kind in ("halt", "http_403"):
            self.interrupted = True
        signal = threading.Event()
        signal.choice = None
        self.events.put(("prompt", (kind, detail, signal)))
        while not signal.wait(0.2):
            if self.stop.is_set():
                raise Stopped()
        return signal.choice


class App:
    def __init__(self, window):
        self.window = window
        self.events = queue.Queue()
        self.bridge = self.worker = self.dialog = None
        window.title("CSDN 互访助手")
        window.geometry("820x630")
        window.minsize(680, 480)
        window.protocol("WM_DELETE_WINDOW", self.close)
        window.configure(background="#F4F6F8")

        self.ui_font = tkfont.nametofont("TkDefaultFont").copy()
        self.ui_font.configure(size=10)
        self.title_font = self.ui_font.copy()
        self.title_font.configure(family="Microsoft YaHei UI", size=20, weight="bold")
        self.badge_font = self.ui_font.copy()
        self.badge_font.configure(weight="bold")
        self.log_font = tkfont.nametofont("TkTextFont").copy()
        self.style = ttk.Style(window)
        self.style.configure(".", font=self.ui_font)
        self.style.configure("App.TFrame", background="#F4F6F8")
        self.style.configure("Muted.TLabel", background="#F4F6F8", foreground="#56616F")
        self.style.configure("Title.TLabel", background="#F4F6F8", foreground="#20252B", font=self.title_font)
        self.style.configure("Badge.TLabel", background="#E8F0FC", foreground="#245EA8",
                             padding=(8, 3), font=self.badge_font)
        self.style.configure("ApiBadge.TLabel", background="#E6F4EA", foreground="#21643B",
                             padding=(8, 3), font=self.badge_font)
        self.style.configure("LocalBadge.TLabel", background="#FFF4E5", foreground="#815A19",
                             padding=(8, 3), font=self.badge_font)
        self.style.configure("Surface.TLabel", background="#FFFFFF", foreground="#20252B")
        self.style.configure("SurfaceMuted.TLabel", background="#FFFFFF", foreground="#56616F")
        self.style.configure("Action.TButton", padding=(12, 6))
        self.style.configure("Primary.TButton", padding=(14, 6), font=self.badge_font)
        self.style.configure("Status.TLabel", background="#F4F6F8", foreground="#56616F", padding=(0, 3))

        frame = ttk.Frame(window, padding=16, style="App.TFrame")
        frame.pack(fill="both", expand=True)
        heading = ttk.Frame(frame, style="App.TFrame")
        heading.pack(fill="x")
        ttk.Label(heading, text="CSDN 互访助手", style="Title.TLabel").pack(side="left")
        self.comment_mode = tk.StringVar(value="评论模式：待检测")
        self.comment_mode_label = ttk.Label(heading, textvariable=self.comment_mode, style="Badge.TLabel")
        self.comment_mode_label.pack(side="left", padx=(18, 0))
        self.api_retry_button = ttk.Button(heading, text="重新检测 API", command=self.retry_api, state="disabled")
        self.api_retry_button.configure(style="Action.TButton")
        self.api_retry_button.pack(side="right")
        ttk.Label(frame, text="仅供测试使用，请勿违规使用，仅用于学习交流。默认只读盘点，其他模式可能真实发送消息或互动。",
                  wraplength=760, style="Muted.TLabel").pack(anchor="w", pady=(6, 14))
        settings = tk.Frame(frame, background="#FFFFFF", highlightbackground="#D8DEE6",
                            highlightthickness=1, borderwidth=0, padx=12, pady=12)
        settings.pack(fill="x")
        ttk.Label(settings, text="浏览器", style="Surface.TLabel").grid(row=0, column=0, sticky="w")
        self.browser = tk.StringVar(value="chrome")
        ttk.Combobox(settings, textvariable=self.browser, values=("chrome",), state="readonly", width=10).grid(row=0, column=1, padx=(6, 18))
        ttk.Label(settings, text="模型", style="Surface.TLabel").grid(row=0, column=2)
        self.model = tk.StringVar(value="gpt-6-luna")
        ttk.Entry(settings, textvariable=self.model, width=20).grid(row=0, column=3, sticky="ew", padx=(6, 18))
        ttk.Label(settings, text="任务", style="Surface.TLabel").grid(row=1, column=0, sticky="w", pady=(10, 0))
        self.mode = tk.StringVar(value="只读盘点")
        self.mode_box = ttk.Combobox(settings, textvariable=self.mode, values=TASKS, state="readonly", width=20)
        self.mode_box.grid(row=1, column=1, columnspan=3, sticky="w", padx=(6, 0), pady=(10, 0))
        ttk.Label(settings, text="Chrome 连接方式", style="Surface.TLabel").grid(row=2, column=0, sticky="w", pady=(10, 0))
        self.cdp_url = tk.StringVar(value="chrome")
        ttk.Entry(settings, textvariable=self.cdp_url, width=40).grid(row=2, column=1, columnspan=3, sticky="ew", padx=(6, 0), pady=(10, 0))
        ttk.Label(settings, text="每提交 3 次评论后等待 60 秒；手动评论不计入。", style="SurfaceMuted.TLabel").grid(row=3, column=0, columnspan=6, sticky="w", pady=(8, 0))
        settings.grid_columnconfigure(3, weight=1)

        buttons = ttk.Frame(frame, style="App.TFrame")
        buttons.pack(fill="x", pady=14)
        self.open_button = ttk.Button(buttons, text="连接 Chrome", command=self.open_browser)
        self.open_button.configure(style="Action.TButton")
        self.open_button.pack(side="left")
        self.start_button = ttk.Button(buttons, text="开始任务", command=self.start)
        self.start_button.configure(style="Primary.TButton")
        self.start_button.pack(side="left", padx=8)
        self.stop_button = ttk.Button(buttons, text="停止", command=self.stop, state="disabled")
        self.stop_button.configure(style="Action.TButton")
        self.stop_button.pack(side="left")
        self.status = tk.StringVar(value="等待连接 Chrome")
        self.status_label = ttk.Label(frame, textvariable=self.status, style="Status.TLabel")
        self.status_label.pack(anchor="w")
        self.progress_text = tk.StringVar()
        self.progress_label = ttk.Label(frame, textvariable=self.progress_text, style="Muted.TLabel", wraplength=760)
        self.progress_bar = ttk.Progressbar(frame, mode="determinate", maximum=1)
        logs = ttk.Frame(frame, style="App.TFrame")
        logs.pack(fill="both", expand=True, pady=(8, 0))
        self.logbox = tk.Text(logs, wrap="word", state="disabled", height=18, font=self.log_font,
                              background="#FFFFFF", foreground="#20252B", insertbackground="#245EA8",
                              selectbackground="#DCE9FA", relief="flat", borderwidth=0,
                              highlightthickness=1, highlightbackground="#D8DEE6",
                              highlightcolor="#245EA8", padx=8, pady=6)
        bar = ttk.Scrollbar(logs, command=self.logbox.yview)
        self.logbox.configure(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y")
        self.logbox.pack(side="left", fill="both", expand=True)
        ttk.Label(frame, text="API 评论会发送公开文章标题与正文，可能产生费用；无密钥时使用本地固定评论。私信内容不会发送给模型。",
                  wraplength=760, style="Muted.TLabel").pack(anchor="w", pady=(8, 0))
        window.after(100, self.drain)

    def open_browser(self):
        if self.worker and self.worker.is_alive():
            return
        try:
            mode = self.mode.get()
            if mode not in TASKS or (mode in ("互访回执", "互动回访") and not self.model.get().strip()):
                raise ValueError()
            cdp_url = normalize_cdp_endpoint(self.cdp_url.get())
        except ValueError:
            messagebox.showerror("设置错误", "请检查任务、模型和 Chrome 连接方式（chromedriver、chrome 或本机地址）。", parent=self.window)
            return
        self.bridge = Bridge(self.events)
        self.comment_mode.set("评论模式：待检测")
        self.comment_mode_label.configure(style="Badge.TLabel")
        self.running_mode = mode
        if mode == "只读盘点":
            workflow = Workflow(ROOT, self.browser.get(), self.model.get().strip(), 0, self.bridge,
                                audit_only=True, cdp_url=cdp_url)
        else:
            workflow_type = {"互访回执": MutualVisitWorkflow, "互动回访": ActivityWorkflow,
                             "批量发图": ImageWorkflow, "每日六篇推送": DailyWorkflow}[mode]
            workflow = workflow_type(ROOT, self.browser.get(), self.model.get().strip(), 0, self.bridge,
                                     cdp_url=cdp_url)
            if mode == "批量发图":
                self.comment_mode.set("批量发图")
        self.workflow = workflow
        self.mode_box.configure(state="disabled")
        self.open_button.configure(state="disabled")
        self.stop_button.configure(state="normal")
        self.status.set("正在连接 Chrome")

        def run():
            try:
                workflow.run()
            except Stopped:
                self.bridge.log("任务已停止。")
            except Exception as exc:
                self.bridge.interrupted = True
                self.bridge.log(f"任务暂停：{type(exc).__name__}。请检查浏览器状态或 API 配置。")
            finally:
                self.events.put(("finished", None))

        self.worker = threading.Thread(target=run, daemon=True)
        self.worker.start()
        return True

    def start(self):
        connected = self.worker and self.worker.is_alive()
        mode = self.running_mode if connected else self.mode.get()
        if mode == "批量发图":
            paths = filedialog.askopenfilenames(title="选择要发送的图片", parent=self.window,
                                               filetypes=[("图片", ("*.png", "*.jpg", "*.jpeg", "*.gif"))])
            if not paths:
                return
        if not connected and not self.open_browser():
            return
        if mode == "批量发图":
            self.workflow.image_paths = paths
            self.show_progress("批量发图", 0, 0, "正在读取会话列表")
        elif self.running_mode == "互访回执":
            self.show_progress("扫描私信", 0, 0, "先处理私信列表，随后补查评论区")
        elif self.running_mode == "互动回访":
            self.show_progress("扫描互动来源", 0, 0, "正在读取「我的文章评论」及互动通知")
        else:
            self.progress_label.pack_forget()
            self.progress_bar.pack_forget()
        self.bridge.start.set()
        self.start_button.configure(state="disabled")
        self.api_retry_button.configure(state="disabled")
        if self.bridge.ready.is_set():
            self.status.set(f"正在执行{self.running_mode}")

    def show_progress(self, label, done, total, detail):
        self.progress_text.set(f"{label}  {done}/{total}  {detail}" if total else f"{label}  {detail}")
        self.progress_bar.configure(maximum=max(total, 1), value=done)
        if not self.progress_label.winfo_manager():
            self.progress_bar.pack(after=self.status_label, fill="x", pady=(2, 5))
            self.progress_label.pack(after=self.progress_bar, anchor="w")

    def retry_api(self):
        if not self.bridge or self.bridge.start.is_set():
            return
        self.api_retry_button.configure(state="disabled")
        self.start_button.configure(state="disabled")
        workflow, bridge = self.workflow, self.bridge

        def run():
            try:
                workflow.probe_comment_mode()
            finally:
                self.events.put(("api_rechecked", bridge))

        threading.Thread(target=run, daemon=True).start()

    def stop(self):
        if self.bridge:
            self.bridge.stop.set()
        if self.dialog:
            self.dialog.destroy()
            self.dialog = None
        self.status.set("正在停止")

    def close(self):
        self.stop()
        if self.worker and self.worker.is_alive():
            self.window.after(200, self.close)
        else:
            self.window.destroy()

    def show_image_recipients(self, detail, signal):
        names, filenames = detail
        dialog = self.dialog = tk.Toplevel(self.window)
        dialog.title("选择发图联系人")
        dialog.transient(self.window)
        dialog.grab_set()
        frame = ttk.Frame(dialog, padding=16)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="图片：" + "、".join(filenames), wraplength=440).pack(anchor="w")
        ttk.Label(frame, text=f"当前私信列表有 {len(names)} 位可选联系人").pack(anchor="w", pady=(8, 0))
        people = ttk.Frame(frame)
        people.pack(fill="both", expand=True, pady=6)
        listing = tk.Listbox(people, selectmode="multiple", exportselection=False, height=12)
        scrollbar = ttk.Scrollbar(people, command=listing.yview)
        listing.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        listing.pack(side="left", fill="both", expand=True)
        listing.insert("end", *names)
        selection = ttk.Label(frame, text="点击联系人可多选 · 已选 0 位")
        selection.pack(anchor="w")
        listing.bind("<<ListboxSelect>>", lambda _: selection.configure(
            text=f"点击联系人可多选 · 已选 {len(listing.curselection())} 位"))
        ttk.Label(frame, text="图片确认后发送的附言（可留空）").pack(anchor="w", pady=(8, 0))
        caption = ttk.Entry(frame, width=48)
        caption.insert(0, "欢迎进入互访群")
        caption.pack(fill="x")
        buttons = ttk.Frame(frame)
        buttons.pack(fill="x", pady=(10, 0))

        def close(choice=None):
            self.dialog = None
            dialog.destroy()
            signal.choice = choice
            signal.set()

        def submit(selected):
            selected = list(selected)
            text = caption.get().strip()
            if not selected or private_message_length(text) > PRIVATE_MESSAGE_LIMIT:
                messagebox.showwarning("请检查发送内容", "请至少选择一位联系人，附言最多 500 字符。", parent=dialog)
                return
            close((selected, text))

        dialog.protocol("WM_DELETE_WINDOW", close)
        ttk.Button(buttons, text="取消", command=close).pack(side="right")
        ttk.Button(buttons, text="发送给选中联系人",
                   command=lambda: submit(names[i] for i in listing.curselection())).pack(side="right", padx=6)
        ttk.Button(buttons, text=f"发送给全部 {len(names)} 位",
                   command=lambda: submit(names)).pack(side="left")
        listing.focus_set()
        dialog.lift()

    def show_prompt(self, kind, detail, signal):
        if self.dialog:
            return
        if kind == "image_recipients":
            self.show_image_recipients(detail, signal)
            return
        title, label = {
            "verification": ("请手动验证", "验证完成，继续"),
            "network": ("检查网络连接", "连接已恢复"),
            "http_403": ("HTTP 403 · 检查或切换网络", "已核对，结束本轮"),
            "interaction_403": ("HTTP 403 · 检查或切换网络", "已切换网络，继续"),
            "interaction_network": ("请检查或切换网络", "已切换，继续"),
            "batch_recheck": ("本组互动待核验", "重新核验本组"),
            "tab_capacity": ("文章标签页已满", "已腾出标签页，继续"),
            "recheck": ("请核对互动结果", "只核对结果"),
            "comment_api": ("评论生成失败", "重试 API"),
            "review": ("请核对页面", "核对完成，继续"),
            "panel": ("请检查评论侧栏", "已核对，继续"),
            "halt": ("任务已暂停", "已查看，结束本轮"),
        }[kind]
        dialog = self.dialog = tk.Toplevel(self.window)
        dialog.title(title)
        dialog.transient(self.window)
        dialog.protocol("WM_DELETE_WINDOW", lambda: None)
        dialog.resizable(False, False)
        ttk.Label(dialog, text=detail, wraplength=430, justify="left", padding=18).pack(fill="x")
        buttons = ttk.Frame(dialog, padding=(18, 0, 18, 18))
        buttons.pack(fill="x")

        def resume(choice=None):
            self.dialog = None
            dialog.destroy()
            signal.choice = choice
            signal.set()

        if kind == "review":
            ttk.Button(buttons, text="已手动发表，继续核验", command=lambda: resume("check")).pack(side="left")
            ttk.Button(buttons, text="已核对无评论，允许重试", command=lambda: resume("retry")).pack(side="left", padx=8)
            ttk.Button(buttons, text="暂时跳过，继续其他任务", command=lambda: resume("skip")).pack(side="left")
        elif kind in ("recheck", "interaction_network", "batch_recheck"):
            ttk.Button(buttons, text=label, command=resume).pack(side="left")
            ttk.Button(buttons, text="暂时跳过，继续其他任务", command=lambda: resume("skip")).pack(side="left", padx=8)
        elif kind == "comment_api":
            ttk.Button(buttons, text=label, command=lambda: resume("retry")).pack(side="left")
            ttk.Button(buttons, text="本轮使用固定评论", command=lambda: resume("local")).pack(side="left", padx=8)
            ttk.Button(buttons, text="暂时跳过此篇", command=lambda: resume("skip")).pack(side="left")
        else:
            ttk.Button(buttons, text=label, command=resume).pack(side="left")
        ttk.Button(buttons, text="停止任务", command=self.stop).pack(side="left", padx=8)
        self.status.set(title)
        dialog.lift()

    def drain(self):
        try:
            while True:
                kind, value = self.events.get_nowait()
                if kind == "log":
                    line = f"{datetime.now():%H:%M:%S}  {value}\n"
                    self.logbox.configure(state="normal")
                    self.logbox.insert("end", line)
                    self.logbox.see("end")
                    self.logbox.configure(state="disabled")
                    with (ROOT / "runtime.log").open("a", encoding="utf-8") as stream:
                        stream.write(line)
                elif kind == "status":
                    self.status.set(value)
                elif kind == "progress":
                    bridge, label, done, total, detail = value
                    if bridge is self.bridge:
                        self.show_progress(label, done, total, detail)
                elif kind == "comment_mode":
                    bridge, mode = value
                    if bridge is self.bridge:
                        self.comment_mode.set(f"评论模式：{mode}")
                        self.comment_mode_label.configure(style={
                            "API 模式": "ApiBadge.TLabel",
                            "本地模式": "LocalBadge.TLabel",
                        }.get(mode, "Badge.TLabel"))
                elif kind == "opened" and value is self.bridge:
                    if self.bridge.start.is_set():
                        self.status.set(f"正在执行{self.running_mode}")
                    else:
                        self.start_button.configure(state="normal")
                        if self.workflow.uses_comment_mode:
                            self.api_retry_button.configure(state="normal")
                        self.status.set("请登录 CSDN 后点击开始任务")
                elif kind == "api_rechecked":
                    if value is self.bridge and not value.stop.is_set() and not value.start.is_set():
                        self.start_button.configure(state="normal")
                        self.api_retry_button.configure(state="normal")
                elif kind == "prompt":
                    self.show_prompt(*value)
                elif kind == "finished":
                    if self.dialog:
                        self.dialog.destroy()
                        self.dialog = None
                    self.open_button.configure(state="normal")
                    self.mode_box.configure(state="readonly")
                    self.start_button.configure(state="normal")
                    self.stop_button.configure(state="disabled")
                    self.api_retry_button.configure(state="disabled")
                    self.status.set("本轮已中断，请查看日志后重新开始" if self.bridge.interrupted else "任务已结束；可查看日志")
        except queue.Empty:
            pass
        self.window.after(100, self.drain)


def main():
    lock = (ROOT / "run.lock").open("a+b")
    try:
        lock.seek(0, 2)
        if lock.tell() == 0:
            lock.write(b"0")
            lock.flush()
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            messagebox.showerror("程序已运行", "CSDN 互访助手已经打开，请使用现有窗口。")
            return
        window = tk.Tk()
        App(window)
        window.mainloop()
    finally:
        lock.close()


if __name__ == "__main__":
    main()
