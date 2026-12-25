"""Send selected pictures through the CSDN private-message composer."""

from collections import Counter
from hashlib import sha256
from pathlib import Path
import re
from urllib.parse import urlsplit

from core import ordinary_contact, same_account
from workflow import BrowserError, BrowserTimeout, MESSAGE_DELIVERY_JS, Uncertain, Workflow


IMAGE_TYPES = {".png": ("image/png", (b"\x89PNG\r\n\x1a\n",)),
               ".jpg": ("image/jpeg", (b"\xff\xd8\xff",)),
               ".jpeg": ("image/jpeg", (b"\xff\xd8\xff",)),
               ".gif": ("image/gif", (b"GIF87a", b"GIF89a"))}
PICTURES = ".chatMsg .msg-item-right .img-box .csdn_img img"
OUTGOING = ".chatMsg .msg-item-right .text-box .msg"


class ImageWorkflow(Workflow):
    uses_comment_mode = False

    def execute(self):
        files = {}
        for path in map(Path, self.image_paths):
            file_type = IMAGE_TYPES.get(path.suffix.lower())
            try:
                with path.open("rb") as source:
                    data = source.read(5 * 1024 * 1024 + 1)
            except OSError as exc:
                raise Uncertain(f"无法读取图片 {path.name}。") from exc
            if len(data) > 5 * 1024 * 1024:
                raise Uncertain(f"{path.name} 超过 CSDN 私信图片 5 MB 限制。")
            if not file_type or not data.startswith(file_type[1]):
                raise Uncertain(f"{path.name} 不是有效的 PNG、JPEG 或 GIF 图片。")
            files.setdefault("image:" + sha256(data).hexdigest(),
                             {"name": path.name, "mimeType": file_type[0], "buffer": data})
        self.page.locator(".msg-item_inner .who-msg:visible").first.wait_for(timeout=30000)
        rows = self.page.locator(".msg-item_inner:visible").evaluate_all("""nodes => nodes.map(e => [
            e.querySelector('.who-msg')?.innerText.trim() || '',
            e.querySelector('.msg-relation')?.innerText.trim() || ''
        ])""")
        counts = Counter(name for name, _ in rows)
        names = [name for name, relation in rows if ordinary_contact(name, relation) and counts[name] == 1]
        if not names:
            self.log("当前列表没有可确认的普通联系人。")
            return
        choice = self.bridge.wait_user("image_recipients", (names, [item["name"] for item in files.values()]))
        if not choice:
            self.bridge.progress("批量发图已取消", 0, 0, "")
            return
        recipients, caption = choice
        completed = already = 0
        for index, name in enumerate(recipients, 1):
            self.stopped()
            self.bridge.progress("批量发图", index - 1, len(recipients), f"当前 {name}")
            try:
                result = self.send_images(name, files, caption)
            except (BrowserError, Uncertain) as exc:
                if self.page.is_closed():
                    raise
                self.guard(self.page)
                detail = str(exc) if isinstance(exc, Uncertain) else type(exc).__name__
                self.log(f"{name}：{detail} 请查看聊天和本地记录。")
                continue
            if result:
                completed += 1
                already += result == "already"
                self.log(f"{name}：{'已发过，跳过' if result == 'already' else '图片及所选附言已确认'}。")
        detail = f"新增完成 {completed - already} 位 · 已发跳过 {already} 位 · 待处理 {len(recipients) - completed} 位"
        self.log(f"批量发图结果：{detail}")
        self.bridge.progress("批量发图已完成" if completed == len(recipients) else "批量发图有待处理",
                             completed, len(recipients), detail)

    def sent_pictures(self):
        script = r"""nodes => { const statusOf = __STATUS__; return nodes.filter(e =>
            e.getAttribute('src') && /^(https:\/\/|blob:|data:image\/)/.test(e.src) &&
            statusOf(e.closest('.msg-item')) === 'visible'
        ).map(e => e.src); }""".replace("__STATUS__", MESSAGE_DELIVERY_JS)
        return Counter(self.page.locator(PICTURES).evaluate_all(script))

    def send_images(self, name, files, caption):
        if not self.open_chat_or_skip(name):
            return
        chat_url = self.page.url
        target = urlsplit(chat_url)
        session = target.path.rsplit("/", 1)[-1]
        if (target.scheme != "https" or target.netloc != "im.csdn.net"
                or not re.fullmatch(r"/ichat/[A-Za-z0-9_-]+", target.path) or same_account(session, self.own)
                or not same_account(self.current_user(self.page), self.own) or not self.contact_matches(name)):
            raise Uncertain("会话账号无法确认。")
        caption_key = "caption:" + sha256(caption.encode("utf-8")).hexdigest()
        keys = list(files) + ([caption_key] if caption else [])
        states = {key: self.store.image_delivery(session, key) for key in keys}
        if all(state == "sent" for state in states.values()):
            return "already"
        if "pending" in states.values():
            raise Uncertain("上次发送结果待确认，已保留记录。")
        if not self.load_history_or_skip(name):
            return
        editor = self.page.locator("#messageText")
        for key, payload in list(files.items()) + ([(caption_key, None)] if caption else []):
            if states[key] == "sent":
                continue
            messages = self.read_messages()
            if self.message_limit_active(messages) or not editor.is_enabled() or editor.input_value().strip():
                raise Uncertain("会话受限或编辑框已有草稿，等待核对。")
            history = self.history_snapshot(messages)
            if payload is not None:
                upload = self.page.locator(".chatToolBar #upload_file[type=file]")
                upload.wait_for(state="attached", timeout=5000)
                before = self.sent_pictures()
                self.verify_send_target(editor, session, "", history, name)
                if not self.store.begin_image_delivery(session, key):
                    raise Uncertain("本地已有发图记录，请核对。")
                self.verify_send_target(editor, session, "", history, name)
                if self.page.url != chat_url:
                    raise Uncertain("会话地址已变化，未上传图片。")
                upload.set_input_files(payload, timeout=10000)
                for _ in range(30):
                    self.guard(self.page)
                    new = self.sent_pictures() - before
                    if sum(new.values()) == 1 and not upload.input_value():
                        break
                    self.page.wait_for_timeout(500)
                else:
                    raise Uncertain(f"{payload['name']} 的发送结果待确认。")
                self.verify_send_target(editor, session, "", self.history_snapshot(self.read_messages()), name)
                self.reload_checked(self.page, "图片私信回读")
                self.load_history()
                self.verify_send_target(editor, session, "", self.history_snapshot(self.read_messages()), name)
                # CSDN initially shows a local blob, then renders the stored image URL after reload.
                confirmed = self.sent_pictures() - before
                if sum(confirmed.values()) != 1 or not next(iter(confirmed)).startswith("https://"):
                    raise Uncertain(f"{payload['name']} 刷新后未能回读。")
            else:
                sent = self.page.locator(OUTGOING).get_by_text(caption, exact=True)
                before = sent.count()
                editor.fill(caption)
                self.verify_send_target(editor, session, caption, history, name)
                if not self.store.begin_image_delivery(session, key):
                    raise Uncertain("本地已有附言记录，请核对。")
                self.verify_send_target(editor, session, caption, history, name)
                if self.page.url != chat_url:
                    raise Uncertain("会话地址已变化，未发送附言。")
                editor.press("Enter")
                try:
                    sent.nth(before).wait_for(timeout=10000)
                except BrowserTimeout as exc:
                    raise Uncertain("附言发送结果待确认。") from exc
                bubble = self.confirm_sent_bubble(sent, session, before, name)
                if bubble.get("text") != caption or bubble.get("failed"):
                    raise Uncertain("附言未能回读。")
            self.store.finish_image_delivery(session, key)
        return "sent"
