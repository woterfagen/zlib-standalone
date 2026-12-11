# -*- coding: utf-8 -*-
"""「识别书籍」独立窗口：接一个 OpenAI 兼容 API，从文字/图片里抽书名，丢回主窗口批量搜索。

非模态，可与主窗口并排；支持三种投喂方式：
1. 拖文件进来（windnd 挂钩 WM_DROPFILES）
2. Ctrl+V 粘贴剪贴板里的图片/截图（PIL ImageGrab）或文件
3. 「选择图片…」走文件对话框

识别走流式：思考过程（reasoning_content）实时滚在「模型思考」里，进度条按阶段推进。
"""

from __future__ import annotations

import os
import tempfile
import threading
import time
import traceback

import tkinter as tk
from tkinter import ttk, filedialog, messagebox

import recognizer
import dnd

try:  # 剪贴板图片
    from PIL import ImageGrab
except Exception:  # pragma: no cover
    ImageGrab = None

IMAGE_TYPES = [
    ("图片", "*.png *.jpg *.jpeg *.webp *.gif *.bmp"),
    ("所有文件", "*.*"),
]
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}

# 一次投喂的上限；超了自动分批，避免模型触顶、也避免单次请求太慢
MAX_IMAGES_PER_CALL = 4
MAX_TEXT_CHARS = 8000

# 常用模型候选（地址要跟厂商对应；留空也能手填）
MODEL_PRESETS = (
    "deepseek-flash", "deepseek-chat", "deepseek-reasoner",
    "gpt-4o-mini", "gpt-4o", "qwen-vl-max", "qwen-plus",
    "glm-4v-plus", "gemini-2.0-flash", "claude-3-7-sonnet-latest",
)


def _split_text(text: str, limit: int) -> list[str]:
    """按行把长文本切成 <= limit 的块。"""
    text = (text or "").strip()
    if not text:
        return []
    if len(text) <= limit:
        return [text]
    chunks, buf = [], ""
    for line in text.splitlines(True):
        if len(buf) + len(line) > limit and buf:
            chunks.append(buf)
            buf = ""
        buf += line
        while len(buf) > limit:            # 单行过长时硬切
            chunks.append(buf[:limit])
            buf = buf[limit:]
    if buf.strip():
        chunks.append(buf)
    return chunks


class ScanWindow(tk.Toplevel):
    def __init__(self, master, cfg: dict, on_search, on_save, log, proxy_getter=None):
        super().__init__(master)
        self.title("识别书籍 · 文字 / 图片 → 书名 → 批量搜索")
        self.geometry("780x820")
        self.minsize(680, 640)
        self.on_search = on_search
        self.on_save = on_save
        self.log = log or (lambda _m: None)
        self.proxy_getter = proxy_getter or (lambda: "")

        self.images: list[str] = []
        self._total_tasks = 1
        self._scan_pause = threading.Event()
        self._scan_cancel = threading.Event()
        self.busy = False
        self._reasoning_len = 0
        self._content_len = 0
        self._tokens = 0

        self._build(cfg)
        self.protocol("WM_DELETE_WINDOW", self.destroy)
        self.after(200, self._setup_dnd)

    # ---------------- 界面 ---------------- #
    def _build(self, cfg: dict):
        self.columnconfigure(0, weight=1)
        self.rowconfigure(2, weight=1)   # 文本输入
        self.rowconfigure(4, weight=2)   # 思考
        self.rowconfigure(5, weight=2)   # 结果

        # ===== API ===== #
        api = ttk.LabelFrame(self, text=" 识别 API（OpenAI 兼容） ")
        api.grid(row=0, column=0, sticky="ew", padx=8, pady=(8, 4))
        api.columnconfigure(1, weight=1)

        ttk.Label(api, text="地址").grid(row=0, column=0, padx=(8, 4), pady=4, sticky="e")
        self.var_base = tk.StringVar(value=cfg.get("api_base", "https://api.openai.com/v1"))
        ttk.Entry(api, textvariable=self.var_base).grid(
            row=0, column=1, padx=(0, 8), pady=4, sticky="ew")

        ttk.Label(api, text="模型").grid(row=0, column=2, padx=(0, 4), pady=4, sticky="e")
        self.var_model = tk.StringVar(value=cfg.get("api_model", "deepseek-flash"))
        ttk.Combobox(api, textvariable=self.var_model, width=22,
                     values=MODEL_PRESETS).grid(
            row=0, column=3, padx=(0, 8), pady=4, sticky="w")

        ttk.Label(api, text="Key").grid(row=1, column=0, padx=(8, 4), pady=(0, 6), sticky="e")
        self.var_key = tk.StringVar(value=cfg.get("api_key", ""))
        ttk.Entry(api, textvariable=self.var_key, show="●").grid(
            row=1, column=1, padx=(0, 8), pady=(0, 6), sticky="ew")
        ttk.Button(api, text="保存配置", width=10, command=self.save_cfg).grid(
            row=1, column=3, padx=(0, 8), pady=(0, 6), sticky="e")
        ttk.Label(api, text="地址自动补 /chat/completions；图片需要视觉模型；思考型模型会额外输出思考过程",
                  style="Hint.TLabel").grid(row=2, column=0, columnspan=4,
                                            padx=8, pady=(0, 6), sticky="w")

        # ===== 图片 ===== #
        img = ttk.Frame(self)
        img.grid(row=1, column=0, sticky="ew", padx=10)
        img.columnconfigure(3, weight=1)
        ttk.Button(img, text="选择图片…", width=11, command=self.pick_images).grid(row=0, column=0)
        ttk.Button(img, text="粘贴剪贴板", width=11, command=self.paste_image).grid(
            row=0, column=1, padx=6)
        ttk.Button(img, text="清空图片", width=10, command=self.clear_images).grid(row=0, column=2)
        self.lbl_images = ttk.Label(img, text="可直接把图片拖进这个窗口（或 Ctrl+V 粘贴）",
                                    style="Hint.TLabel")
        self.lbl_images.grid(row=0, column=3, sticky="w", padx=(8, 0))

        # ===== 文本 ===== #
        tf = ttk.LabelFrame(self, text=" 文本输入（书名/目录/参考文献/书架描述，可留空只发图片） ")
        tf.grid(row=2, column=0, sticky="nsew", padx=8, pady=(6, 0))
        tf.columnconfigure(0, weight=1)
        tf.rowconfigure(0, weight=1)
        self.txt_in = tk.Text(tf, height=4, wrap="word", font=("Microsoft YaHei UI", 10))
        sb1 = ttk.Scrollbar(tf, orient="vertical", command=self.txt_in.yview)
        self.txt_in.configure(yscrollcommand=sb1.set)
        self.txt_in.grid(row=0, column=0, sticky="nsew", padx=(6, 0), pady=6)
        sb1.grid(row=0, column=1, sticky="ns", pady=6, padx=(0, 6))

        # ===== 进度 ===== #
        op = ttk.Frame(self)
        op.grid(row=3, column=0, sticky="ew", padx=10, pady=(6, 2))
        op.columnconfigure(2, weight=1)
        self.btn_run = ttk.Button(op, text="开始识别", style="Go.TButton", width=12,
                                  command=self.start)
        self.btn_run.grid(row=0, column=0)
        self.btn_pause = ttk.Button(op, text="暂停", width=6, state="disabled",
                                    command=self.toggle_pause)
        self.btn_pause.grid(row=0, column=1, padx=(6, 0), sticky="w")
        self.btn_stop = ttk.Button(op, text="停止", width=6, state="disabled",
                                   command=self.stop_scan)
        self.btn_stop.grid(row=0, column=1, padx=(62, 0), sticky="w")

        self.var_pct = tk.IntVar(value=0)
        self.pb = ttk.Progressbar(op, mode="determinate", maximum=100,
                                  variable=self.var_pct, length=240)
        self.pb.grid(row=0, column=1, padx=(128, 6), sticky="w")
        self.lbl_pct = ttk.Label(op, text="0%", width=5)
        self.lbl_pct.grid(row=0, column=2, sticky="w")

        self.lbl_stage = ttk.Label(op, text="待识别")
        self.lbl_stage.grid(row=0, column=3, sticky="e", padx=(6, 0))

        # ===== 思考 ===== #
        kf = ttk.LabelFrame(self, text=" 模型思考（reasoning，实时） ")
        kf.grid(row=4, column=0, sticky="nsew", padx=8, pady=(4, 0))
        kf.columnconfigure(0, weight=1)
        kf.rowconfigure(0, weight=1)
        self.txt_think = tk.Text(kf, height=5, wrap="word", state="disabled",
                                 font=("Consolas", 9),
                                 background="#1e1f22", foreground="#cfd3da")
        sb3 = ttk.Scrollbar(kf, orient="vertical", command=self.txt_think.yview)
        self.txt_think.configure(yscrollcommand=sb3.set)
        self.txt_think.grid(row=0, column=0, sticky="nsew", padx=(6, 0), pady=6)
        sb3.grid(row=0, column=1, sticky="ns", pady=6, padx=(0, 6))

        # ===== 结果（只要三列：书名 / 作者 / 出版社；双击单元格可直接改） ===== #
        rf = ttk.LabelFrame(self, text=" 识别结果 · 书名 / 作者 / 出版社（双击单元格可改，选中行可删） ")
        rf.grid(row=5, column=0, sticky="nsew", padx=8, pady=(4, 4))
        rf.columnconfigure(0, weight=1)
        rf.rowconfigure(0, weight=1)
        self.tree_out = ttk.Treeview(
            rf, columns=("title", "author", "publisher"), show="headings",
            height=6, selectmode="extended")
        for col, text, width, stretch in (
                ("title", "书名", 300, True),
                ("author", "作者", 160, True),
                ("publisher", "出版社", 150, False)):
            self.tree_out.heading(col, text=text)
            self.tree_out.column(col, width=width, minwidth=60, stretch=stretch,
                                 anchor="w")
        sb2 = ttk.Scrollbar(rf, orient="vertical", command=self.tree_out.yview)
        self.tree_out.configure(yscrollcommand=sb2.set)
        self.tree_out.grid(row=0, column=0, sticky="nsew", padx=(6, 0), pady=6)
        sb2.grid(row=0, column=1, sticky="ns", pady=6, padx=(0, 6))
        self.tree_out.bind("<Double-1>", self._edit_cell)

        tools = ttk.Frame(rf)
        tools.grid(row=1, column=0, columnspan=2, sticky="ew", padx=6, pady=(0, 6))
        ttk.Button(tools, text="删除选中", width=10,
                   command=self.delete_selected).pack(side="left")
        ttk.Label(tools, text="搜索用：", style="Hint.TLabel").pack(side="left", padx=(12, 4))
        self.var_mode = tk.StringVar(value="书名+作者")
        ttk.Combobox(tools, textvariable=self.var_mode, width=16, state="readonly",
                     values=("书名", "书名+作者", "书名+作者+出版社")).pack(side="left")
        self.lbl_count = ttk.Label(tools, text="0 条", style="Hint.TLabel")
        self.lbl_count.pack(side="right")

        bottom = ttk.Frame(self)
        bottom.grid(row=6, column=0, sticky="ew", padx=10, pady=(0, 8))
        self.btn_search = ttk.Button(bottom, text="搜索这些书", style="Go.TButton",
                                     width=14, command=self.send_to_search)
        self.btn_search.pack(side="left")
        ttk.Label(bottom, text="（选中行=只搜这些；不选=全搜。逐本搜索并合并到主窗口）",
                  style="Hint.TLabel").pack(side="left", padx=8)
        ttk.Button(bottom, text="关闭", width=8, command=self.destroy).pack(side="right")

        self.bind("<Control-v>", self._on_ctrl_v)
        self.bind("<Control-V>", self._on_ctrl_v)

    # ---------------- 拖拽 / 粘贴 ---------------- #
    def _setup_dnd(self):
        """用 comctl32 子类化挂 WM_DROPFILES；失败也只是没有拖拽，不会影响程序。"""
        try:
            ok = dnd.enable_drop(self, self._on_drop, log=self.log)
        except Exception as e:
            ok = False
            self.log(f"拖放初始化异常：{type(e).__name__}: {e}")
        if not ok:
            self.log("拖放不可用，可用「选择图片…」或 Ctrl+V 粘贴")

    def _on_drop(self, files):
        """注意：这个函数在窗口消息循环里被调用，任何异常都可能拖垮进程，必须全包住。"""
        try:
            added = 0
            for f in files or []:
                path = f if isinstance(f, str) else str(f)
                try:
                    if os.path.isdir(path):
                        for name in os.listdir(path):
                            p = os.path.join(path, name)
                            if (os.path.splitext(p)[1].lower() in IMAGE_EXT
                                    and p not in self.images):
                                self.images.append(p)
                                added += 1
                        continue
                    if (os.path.splitext(path)[1].lower() in IMAGE_EXT
                            and path not in self.images):
                        self.images.append(path)
                        added += 1
                except OSError as e:
                    self.log(f"读取拖入文件失败：{path}（{e}）")
            self._refresh_images()
            self.lbl_stage.configure(
                text=f"已拖入 {added} 张图片" if added else "拖入的不是图片文件")
            if added:
                self.log(f"拖入 {added} 张图片，共 {len(self.images)} 张待识别")
        except Exception as e:      # 绝不让异常穿过 ctypes 回调
            self.log(f"拖放处理异常：{type(e).__name__}: {e}")

    def _on_ctrl_v(self, event=None):
        return self.paste_image()

    def paste_image(self):
        """优先取剪贴板里的位图（截图），其次取剪贴板里的文件列表。"""
        if ImageGrab is None:
            messagebox.showinfo("剪贴板", "没装 Pillow，无法读取剪贴板图片；请用「选择图片…」。",
                                parent=self)
            return "break"
        try:
            data = ImageGrab.grabclipboard()
        except Exception as e:
            messagebox.showerror("剪贴板", f"读取剪贴板失败：{e}", parent=self)
            return "break"

        if data is None:
            messagebox.showinfo("剪贴板", "剪贴板里没有图片或文件。", parent=self)
            return "break"

        if isinstance(data, list):  # 剪贴板里是文件路径
            added = 0
            for p in data:
                p = str(p)
                if os.path.splitext(p)[1].lower() in IMAGE_EXT and p not in self.images:
                    self.images.append(p)
                    added += 1
            self._refresh_images()
            self.lbl_stage.configure(text=f"从剪贴板加入 {added} 张图片")
            return "break"

        # 位图：存成临时 PNG
        tmp_dir = os.path.join(tempfile.gettempdir(), "zlib-scan")
        os.makedirs(tmp_dir, exist_ok=True)
        path = os.path.join(tmp_dir, f"paste_{int(time.time()*1000)}.png")
        try:
            data.save(path, "PNG")
        except Exception as e:
            messagebox.showerror("剪贴板", f"保存剪贴板图片失败：{e}", parent=self)
            return "break"
        self.images.append(path)
        self._refresh_images()
        self.lbl_stage.configure(text="已从剪贴板粘贴 1 张图片")
        return "break"

    # ---------------- 图片 ---------------- #
    def pick_images(self):
        paths = filedialog.askopenfilenames(parent=self, title="选择图片", filetypes=IMAGE_TYPES)
        for p in paths or ():
            if p not in self.images:
                self.images.append(p)
        self._refresh_images()

    def clear_images(self):
        self.images.clear()
        self._refresh_images()

    def _refresh_images(self):
        if not self.images:
            self.lbl_images.configure(text="可直接把图片拖进这个窗口（或 Ctrl+V 粘贴）")
            return
        names = [os.path.basename(p) for p in self.images]
        shown = ", ".join(names[:3]) + (f" …共 {len(names)} 张" if len(names) > 3 else "")
        self.lbl_images.configure(text=shown)

    # ---------------- 配置 ---------------- #
    def save_cfg(self):
        values = {
            "api_base": self.var_base.get().strip(),
            "api_key": self.var_key.get().strip(),
            "api_model": self.var_model.get().strip(),
        }
        self.on_save(values)
        self.log(f"识别 API 配置已保存：{values['api_base']} / 模型 {values['api_model']}")
        self.lbl_stage.configure(text="配置已保存")

    # ---------------- 识别 ---------------- #
    def _set_pct(self, pct: int, text: str = ""):
        self.var_pct.set(max(0, min(100, int(pct))))
        self.lbl_pct.configure(text=f"{self.var_pct.get()}%")
        if text:
            self.lbl_stage.configure(text=text)

    def start(self):
        if self.busy:
            return
        text = self.txt_in.get("1.0", "end").strip()
        if not text and not self.images:
            messagebox.showinfo("没有内容", "先输入文字，或拖入/粘贴/选择图片。", parent=self)
            return

        self.busy = True
        self._scan_pause.clear()
        self._scan_cancel.clear()
        self.btn_run.configure(state="disabled")
        self.btn_search.configure(state="disabled")
        self.btn_pause.configure(state="normal", text="暂停")
        self.btn_stop.configure(state="normal")
        self._reasoning_len = self._content_len = self._tokens = 0
        self.txt_think.configure(state="normal")
        self.txt_think.delete("1.0", "end")
        self.txt_think.configure(state="disabled")
        self._set_pct(2, "准备请求…")

        base = self.var_base.get().strip()
        key = self.var_key.get().strip()
        model = self.var_model.get().strip()
        images = list(self.images)
        proxy = self.proxy_getter() or ""

        # 分批：一次投喂太多会让模型吃力（也容易触顶 max_tokens），自动拆成多批
        tasks: list[tuple[str, list[str]]] = []
        for chunk in _split_text(text, MAX_TEXT_CHARS):
            tasks.append((chunk, []))
        for i in range(0, len(images), MAX_IMAGES_PER_CALL):
            tasks.append(("", images[i:i + MAX_IMAGES_PER_CALL]))
        total = len(tasks)
        self._total_tasks = total
        self.log(f"识别请求：模型={model}，图片 {len(images)} 张，文本 {len(text)} 字，"
                 f"分 {total} 批（每批 ≤{MAX_IMAGES_PER_CALL} 图 / ≤{MAX_TEXT_CHARS} 字）")

        def make_handler(task_idx: int):
            def on_event(kind, payload):
                if kind == "stage":
                    sub = payload["percent"]
                    overall = int(((task_idx - 1) + sub / 100.0) / total * 100)
                    self.after(0, lambda: self._set_pct(
                        overall, f"[{task_idx}/{total}] {payload['text']}"))
                elif kind == "reasoning":
                    self._reasoning_len += len(payload)
                    self.after(0, lambda: self._append_think(payload))
                    self.after(0, lambda: self._bump_progress(task_idx))
                elif kind == "content":
                    self._content_len += len(payload)
                    self.after(0, lambda: self._bump_progress(task_idx))
                elif kind == "usage":
                    self._tokens = (payload or {}).get("completion_tokens") or self._tokens
                elif kind == "retry":
                    self.after(0, lambda: self.log(f"自动重试：{payload['reason']}"))
                    self.after(0, lambda: self.lbl_stage.configure(
                        text=f"正文为空，提高 max_tokens 到 {payload['max_tokens']} 重试…"))
            return on_event

        def job():
            groups = []
            errors = []
            aborted = False
            for idx, (chunk, imgs) in enumerate(tasks, 1):
                while self._scan_pause.is_set() and not self._scan_cancel.is_set():
                    time.sleep(0.2)
                if self._scan_cancel.is_set():
                    aborted = True
                    break
                if total > 1:
                    label = f"（第 {idx}/{total} 批：{len(imgs)} 图 / {len(chunk)} 字）"
                    self.after(0, lambda l=label: self._append_think(f"\n=== {l} ===\n"))
                try:
                    result = recognizer.recognize_stream(
                        base, key, model, chunk, imgs,
                        on_event=make_handler(idx), proxy=proxy,
                        cancel=self._scan_cancel.is_set)
                    groups.append(result["books"])
                    self.after(0, lambda i=idx, n=len(result["books"]):
                               self.log(f"第 {i}/{total} 批：{n} 本"))
                except recognizer.RecognizerError as e:
                    if "已停止" in e.message:
                        aborted = True
                        break
                    errors.append(f"第 {idx} 批：{e.message}")
                    self.after(0, lambda m=e.message, i=idx:
                               self.log(f"第 {i} 批失败：{m}"))
            books = recognizer.merge_books(groups)
            payload = {"books": books, "reasoning": "", "content": "",
                       "finish_reason": "aborted" if aborted else "stop",
                       "attempts": total, "aborted": aborted}
            if not books and errors:
                msg = "；".join(errors[:2])
                self.after(0, lambda: self._fail("识别失败", msg))
                return
            self.after(0, lambda: self._done(payload))

        threading.Thread(target=job, daemon=True).start()

    def _bump_progress(self, task_idx: int = 1):
        """按已收到的字符数平滑推进，并折算到「第几批」的总体百分比。"""
        chars = self._reasoning_len + self._content_len
        sub = 40 + min(48, chars / 60.0)
        overall = int((max(task_idx - 1, 0) + sub / 100.0) / max(1, self._total_tasks) * 100)
        if overall > self.var_pct.get():
            self.var_pct.set(min(99, overall))
            self.lbl_pct.configure(text=f"{self.var_pct.get()}%")

    def _append_think(self, piece: str):
        self.txt_think.configure(state="normal")
        self.txt_think.insert("end", piece)
        self.txt_think.see("end")
        self.txt_think.configure(state="disabled")

    def _stop_busy(self):
        self.busy = False
        self._scan_pause.clear()
        self.btn_run.configure(state="normal")
        self.btn_search.configure(state="normal")
        self.btn_pause.configure(state="disabled", text="暂停")
        self.btn_stop.configure(state="disabled")

    # ---------------- 暂停 / 停止 ---------------- #
    def toggle_pause(self):
        if not self.busy:
            return
        if self._scan_pause.is_set():
            self._scan_pause.clear()
            self.btn_pause.configure(text="暂停")
            self.lbl_stage.configure(text="继续识别…")
            self.log("▶ 继续识别")
        else:
            self._scan_pause.set()
            self.btn_pause.configure(text="继续")
            self.lbl_stage.configure(text="已暂停（下一批开始前停住）")
            self.log("⏸ 已暂停识别：当前这一批会跑完，下一批开跑前停住")

    def stop_scan(self):
        if not self.busy:
            return
        self._scan_cancel.set()
        self._scan_pause.clear()
        self.lbl_stage.configure(text="正在停止…")
        self.log("■ 停止识别：中断请求，已识别的结果仍会保留")

    def _done(self, result: dict):
        self._stop_busy()
        books = result["books"]
        self.tree_out.delete(*self.tree_out.get_children())
        n = 0
        for b in books:
            title = (b.get("title") or "").strip()
            if not title:
                continue
            self.tree_out.insert("", "end", values=(
                title, (b.get("author") or "").strip(),
                (b.get("publisher") or "").strip()))
            n += 1
        self.lbl_count.configure(text=f"{n} 条")
        self._set_pct(100, f"识别到 {n} 本")

        extra = ""
        if result.get("aborted"):
            extra = "（已手动停止，结果是停止前识别到的部分）"
        if result.get("finish_reason") == "length":
            extra = "（输出被截断，建议减少文字/图片数量）"
        self.log(f"识别完成：{n} 本，思考 {len(result['reasoning'])} 字，"
                 f"正文 {len(result['content'])} 字，尝试 {result.get('attempts')} 次{extra}")
        if not n:
            messagebox.showinfo(
                "没识别到书",
                "模型这次没给出书名" + (extra or "") +
                "\n\n思考过程见「模型思考」面板；也可以补一点文字说明，或换更强的视觉模型。",
                parent=self)

    def _fail(self, message: str, detail: str = ""):
        self._stop_busy()
        self._set_pct(0, "识别失败")
        self.log(f"识别失败：{message}" + (f"｜{detail}" if detail else ""))
        messagebox.showerror("识别失败", message + (f"\n\n{detail}" if detail else ""), parent=self)

    # ---------------- 表格编辑 / 删除 ---------------- #
    def _edit_cell(self, event):
        row = self.tree_out.identify_row(event.y)
        col = self.tree_out.identify_column(event.x)
        if not row or col not in ("#1", "#2", "#3"):
            return
        field = {"#1": "title", "#2": "author", "#3": "publisher"}[col]
        bbox = self.tree_out.bbox(row, col)
        if not bbox:
            return
        x, y, w, h = bbox
        entry = ttk.Entry(self.tree_out)
        entry.insert(0, self.tree_out.set(row, field))
        entry.select_range(0, "end")
        entry.place(x=x, y=y, width=w, height=h)
        entry.focus_set()

        def commit(_e=None):
            self.tree_out.set(row, field, entry.get().strip())
            entry.destroy()

        entry.bind("<Return>", commit)
        entry.bind("<FocusOut>", commit)
        entry.bind("<Escape>", lambda _e: entry.destroy())

    def delete_selected(self):
        sel = self.tree_out.selection()
        if not sel:
            messagebox.showinfo("未选择", "先在表格里选中要删的行。", parent=self)
            return
        for iid in sel:
            self.tree_out.delete(iid)
        self.lbl_count.configure(text=f"{len(self.tree_out.get_children())} 条")

    # ---------------- 送主窗口搜索 ---------------- #
    def _build_query(self, title: str, author: str, publisher: str) -> str:
        mode = self.var_mode.get()
        parts = [title]
        if mode in ("书名+作者", "书名+作者+出版社") and author:
            parts.append(author.split(",")[0].strip())   # 只取第一作者，避免过窄
        if mode == "书名+作者+出版社" and publisher:
            parts.append(publisher)
        return " ".join(p for p in parts if p)

    def send_to_search(self):
        rows = self.tree_out.selection() or self.tree_out.get_children()
        queries: list[str] = []
        seen = set()
        for iid in rows:
            title, author, publisher = self.tree_out.item(iid, "values")
            title = (title or "").strip()
            if not title:
                continue
            q = self._build_query(title, author or "", publisher or "")
            key = q.lower()
            if key in seen:
                continue
            seen.add(key)
            queries.append(q)
        if not queries:
            messagebox.showinfo("没有书名", "识别结果为空，先点「开始识别」。", parent=self)
            return
        self.log(f"把 {len(queries)} 条搜索式交给主窗口（模式：{self.var_mode.get()}）："
                 + "；".join(queries[:4]) + ("…" if len(queries) > 4 else ""))
        self.on_search(queries)
