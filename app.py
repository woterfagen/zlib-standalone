# -*- coding: utf-8 -*-
"""Z-Library 独立客户端（Tkinter 桌面 GUI）。

功能：邮箱/密码（或 Cookie 凭证）登录 -> 查今日额度 -> 搜索 -> 多选/双击下载，
带流式进度、实时日志、额度自动刷新。

零第三方 UI 依赖：只用标准库 tkinter + requests。
启动：python app.py      打包：见 build_exe.ps1
"""

from __future__ import annotations

import base64
import json
import logging
import logging.handlers
import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import webbrowser

import tkinter as tk
from tkinter import ttk, filedialog, messagebox

from PIL import ImageTk

import covers
from zlib_core import (
    EXTENSION_CHOICES,
    KIND_LABELS,
    LANGUAGE_CHOICES,
    ZlibError,
    connect,
    pick_writable_dir,
    probe_all,
)
from scan_window import ScanWindow

APP_NAME = "Z-Library 独立客户端"
APP_VERSION = "2.0"

BASE_DIR = (
    os.path.dirname(os.path.abspath(sys.executable))
    if getattr(sys, "frozen", False)
    else os.path.dirname(os.path.abspath(__file__))
)
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
PENDING_PATH = os.path.join(BASE_DIR, "pending.json")
LOG_DIR = os.path.join(BASE_DIR, "logs")


# --------------------------------------------------------------------------- #
# 「待下载」清单：下载失败/被停止/额度用尽的书记在这里，额度恢复后一键续传
# --------------------------------------------------------------------------- #
def load_pending() -> list[dict]:
    try:
        with open(PENDING_PATH, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
        return [x for x in data if isinstance(x, dict) and x.get("title")]
    except Exception:
        return []


def save_pending(items: list[dict]) -> None:
    try:
        with open(PENDING_PATH, "w", encoding="utf-8") as f:
            json.dump(items, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


# --------------------------------------------------------------------------- #
# 文件日志：界面里那份会滚走，落盘这份才是排查依据
# --------------------------------------------------------------------------- #
def setup_logging() -> logging.Logger:
    logger = logging.getLogger("zlib-app")
    if logger.handlers:
        return logger
    logger.setLevel(logging.DEBUG)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s",
                            "%Y-%m-%d %H:%M:%S")
    targets = []
    # 程序目录优先；不可写（装在 Program Files 之类）就退到 %TEMP%
    candidates = [LOG_DIR, os.path.join(tempfile.gettempdir(), "zlib-app-logs")]
    for d in candidates:
        try:
            os.makedirs(d, exist_ok=True)
            probe = os.path.join(d, ".probe")
            with open(probe, "wb") as f:
                f.write(b"ok")
            os.remove(probe)
            targets.append(os.path.join(d, "app.log"))
            break
        except OSError:
            continue
    for path in targets:
        try:
            h = logging.handlers.RotatingFileHandler(
                path, maxBytes=2 * 1024 * 1024, backupCount=5, encoding="utf-8")
            h.setFormatter(fmt)
            logger.addHandler(h)
        except OSError:
            pass
    if not logger.handlers:
        logger.addHandler(logging.NullHandler())
    return logger


# --------------------------------------------------------------------------- #
# 配置（密码 base64 混淆，避免明文落盘）
# --------------------------------------------------------------------------- #
def _enc(plain: str) -> str:
    return "b64:" + base64.b64encode(plain.encode("utf-8")).decode("ascii") if plain else ""


def _dec(stored: str) -> str:
    if not stored:
        return ""
    if stored.startswith("b64:"):
        try:
            return base64.b64decode(stored[4:]).decode("utf-8")
        except Exception:
            return ""
    return stored


def load_config() -> dict:
    if not os.path.exists(CONFIG_PATH):
        return {}
    try:
        # utf-8-sig：兼容记事本/PowerShell 写出的带 BOM 配置，避免 json 解析失败
        with open(CONFIG_PATH, "r", encoding="utf-8-sig") as f:
            raw = json.load(f)
        raw["password"] = _dec(raw.get("password", ""))
        raw["api_key"] = _dec(raw.get("api_key", ""))
        return raw
    except Exception:
        return {}


def save_config(cfg: dict):
    """写回配置；password / api_key 先做 base64 混淆，避免明文躺在盘上。

    注意：传进来的 api_key 可能是已混淆过的（从 load_config 读出来又原样写回），
    已带 b64: 前缀就不再二次编码。
    """
    data = dict(cfg)
    for key in ("password", "api_key"):
        val = cfg.get(key, "")
        data[key] = val if str(val).startswith("b64:") else _enc(val)
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def parse_cookie_string(raw: str) -> dict:
    """解析浏览器里复制出来的 Cookie 串（也接受单条 name=value 或带 Cookie: 前缀）。"""
    out: dict = {}
    if not raw:
        return out
    text = raw.strip()
    if text.lower().startswith("cookie:"):
        text = text[7:]
    for part in re.split(r"[;\n]", text):
        part = part.strip()
        if not part or "=" not in part:
            continue
        k, v = part.split("=", 1)
        k, v = k.strip(), v.strip().strip('"')
        if k:
            out[k] = v
    return out


# --------------------------------------------------------------------------- #
# 主窗口
# --------------------------------------------------------------------------- #
class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.q: queue.Queue = queue.Queue()
        self.client = None
        self.books: list[dict] = []
        self.busy = False
        self._busy_depth = 0      # 多个任务并存时，谁结束都不能把别人置空
        self.cfg = load_config()
        self.logger = setup_logging()
        self._log_lock = threading.Lock()
        self.last_saved_path = ""
        # 封面/详情
        self._thumb_refs: dict = {}      # iid -> PhotoImage（必须留引用，否则被 GC）
        self._poster_ref: object = None  # 右侧大图引用
        self._cover_paths: dict = {}     # url -> 本地缓存路径
        self._current_book: dict | None = None
        self.extra_cookies: dict = dict(self.cfg.get("extra_cookies") or {})
        # 下载控制：暂停 / 停止，以及失败的「待下载」清单
        self._dl_pause = threading.Event()
        self._dl_stop = threading.Event()
        self._dl_state: dict = {}
        self._pending_lock = threading.Lock()
        self.pending: list[dict] = load_pending()

        root.title(f"{APP_NAME} v{APP_VERSION}")
        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
        root.geometry(f"{min(1120, max(880, sw - 160))}x{min(800, max(620, sh - 120))}")
        root.minsize(860, 560)

        self._init_style()
        self._build()
        self._pump()

        self.logger.info("=" * 70)
        self.logger.info("启动 %s v%s | frozen=%s", APP_NAME, APP_VERSION,
                         bool(getattr(sys, "frozen", False)))
        self.logger.info("程序目录=%s", BASE_DIR)
        self.logger.info("日志文件=%s", self.log_path())
        self.logger.info("保存目录=%s", self.var_dir.get())

        self.root.after(200, self.ensure_save_dir)
        if self.cfg.get("email") or self.cfg.get("remix_userkey"):
            self.root.after(400, self.login)

    # ---------------- 样式 ---------------- #
    def _init_style(self):
        style = ttk.Style()
        try:
            style.theme_use("vista")
        except tk.TclError:
            pass
        base = ("Microsoft YaHei UI", 10)
        self.root.option_add("*Font", base)
        style.configure("Treeview", rowheight=56, font=base)
        style.configure("Treeview.Heading", font=("Microsoft YaHei UI", 10, "bold"))
        style.configure("Quota.TLabel", font=("Microsoft YaHei UI", 10, "bold"))
        style.configure("Go.TButton", font=("Microsoft YaHei UI", 10, "bold"))
        style.configure("Hint.TLabel", foreground="#666")

    # ---------------- 界面 ---------------- #
    def _build(self):
        root = self.root
        root.columnconfigure(0, weight=1)
        root.rowconfigure(3, weight=3)   # 结果列表
        root.rowconfigure(5, weight=2)   # 日志

        # ===== 账号 ===== #
        frm = ttk.LabelFrame(root, text=" 账号 / 登录 ")
        frm.grid(row=0, column=0, sticky="ew", padx=8, pady=(8, 2))
        frm.columnconfigure(1, weight=1)
        frm.columnconfigure(3, weight=1)

        ttk.Label(frm, text="邮箱").grid(row=0, column=0, padx=(8, 4), pady=3, sticky="e")
        self.var_email = tk.StringVar(value=self.cfg.get("email", ""))
        ttk.Entry(frm, textvariable=self.var_email).grid(
            row=0, column=1, padx=(0, 10), pady=3, sticky="ew")

        ttk.Label(frm, text="密码").grid(row=0, column=2, padx=(0, 4), pady=3, sticky="e")
        self.var_pwd = tk.StringVar(value=self.cfg.get("password", ""))
        self.ent_pwd = ttk.Entry(frm, textvariable=self.var_pwd, show="●")
        self.ent_pwd.grid(row=0, column=3, padx=(0, 10), pady=3, sticky="ew")
        self.ent_pwd.bind("<Return>", lambda _e: self.login())

        ttk.Label(frm, text="域名").grid(row=1, column=0, padx=(8, 4), pady=3, sticky="e")
        self.var_domain = tk.StringVar(value=self.cfg.get("domain", ""))
        ttk.Entry(frm, textvariable=self.var_domain).grid(
            row=1, column=1, padx=(0, 10), pady=3, sticky="ew")

        ttk.Label(frm, text="代理").grid(row=1, column=2, padx=(0, 4), pady=3, sticky="e")
        self.var_proxy = tk.StringVar(value=self.cfg.get("proxy", ""))
        ttk.Entry(frm, textvariable=self.var_proxy).grid(
            row=1, column=3, padx=(0, 10), pady=3, sticky="ew")

        # 按钮独占一行，窗口再窄也不会被挤出可视区
        row2 = ttk.Frame(frm)
        row2.grid(row=2, column=0, columnspan=4, sticky="ew", padx=8, pady=(4, 6))
        self.btn_login = ttk.Button(row2, text="登 录", style="Go.TButton", command=self.login)
        self.btn_login.pack(side="left")
        self.btn_logout = ttk.Button(row2, text="退出登录", command=self.logout, state="disabled")
        self.btn_logout.pack(side="left", padx=(6, 14))

        self.var_remember = tk.BooleanVar(value=bool(self.cfg.get("remember", True)))
        ttk.Checkbutton(row2, text="记住密码", variable=self.var_remember).pack(side="left")

        self.var_use_remix = tk.BooleanVar(value=bool(self.cfg.get("remix_userkey")))
        ttk.Checkbutton(row2, text="用 Cookie 凭证登录", variable=self.var_use_remix,
                        command=self._toggle_remix).pack(side="left", padx=(14, 0))
        ttk.Label(row2, text="（域名/代理留空即自动探测）", style="Hint.TLabel").pack(
            side="left", padx=(12, 0))
        ttk.Button(row2, text="镜像体检", width=10,
                   command=self.check_mirrors).pack(side="right")
        ttk.Button(row2, text="粘贴 Cookie", width=12,
                   command=self.paste_cookie).pack(side="right", padx=(0, 6))

        self.frm_remix = ttk.Frame(frm)
        self.frm_remix.grid(row=3, column=0, columnspan=4, sticky="ew", padx=8, pady=(0, 6))
        ttk.Label(self.frm_remix, text="remix_userid").pack(side="left")
        self.var_rid = tk.StringVar(value=self.cfg.get("remix_userid", ""))
        ttk.Entry(self.frm_remix, textvariable=self.var_rid, width=14).pack(side="left", padx=(4, 12))
        ttk.Label(self.frm_remix, text="remix_userkey").pack(side="left")
        self.var_rkey = tk.StringVar(value=self.cfg.get("remix_userkey", ""))
        ttk.Entry(self.frm_remix, textvariable=self.var_rkey, width=30).pack(side="left", padx=(4, 8))
        ttk.Label(self.frm_remix, text="登录后自动回填", style="Hint.TLabel").pack(side="left")
        ttk.Button(self.frm_remix, text="清除凭证", width=10,
                   command=self.clear_remix).pack(side="left", padx=(12, 0))
        self._toggle_remix()

        # ===== 额度 ===== #
        bar = ttk.Frame(root)
        bar.grid(row=1, column=0, sticky="ew", padx=10, pady=(2, 0))
        bar.columnconfigure(2, weight=1)
        self.lbl_state = ttk.Label(bar, text="未登录", style="Quota.TLabel", foreground="#b3261e")
        self.lbl_state.grid(row=0, column=0, sticky="w")
        self.pb_quota = ttk.Progressbar(bar, length=150, mode="determinate", maximum=10)
        self.pb_quota.grid(row=0, column=1, padx=10, sticky="w")
        self.lbl_quota = ttk.Label(bar, text="今日额度：-")
        self.lbl_quota.grid(row=0, column=2, sticky="w")
        self.btn_refresh = ttk.Button(bar, text="刷新额度", width=9,
                                      command=self.refresh_quota, state="disabled")
        self.btn_refresh.grid(row=0, column=3, padx=(6, 0))

        # ===== 搜索 ===== #
        sf = ttk.LabelFrame(root, text=" 搜索 ")
        sf.grid(row=2, column=0, sticky="ew", padx=8, pady=4)
        sf.columnconfigure(1, weight=1)
        ttk.Label(sf, text="关键词").grid(row=0, column=0, padx=(8, 4), pady=6, sticky="e")
        self.var_query = tk.StringVar(value=self.cfg.get("last_query", ""))
        self.ent_query = ttk.Entry(sf, textvariable=self.var_query)
        self.ent_query.grid(row=0, column=1, padx=(0, 8), pady=6, sticky="ew")
        self.ent_query.bind("<Return>", lambda _e: self.search())

        ttk.Label(sf, text="语言").grid(row=0, column=2, padx=(0, 3), pady=6)
        self.var_lang = tk.StringVar(value=self.cfg.get("lang_label", "不限"))
        ttk.Combobox(sf, textvariable=self.var_lang, width=7, state="readonly",
                     values=[l for l, _v in LANGUAGE_CHOICES]).grid(
            row=0, column=3, padx=(0, 8), pady=6)

        ttk.Label(sf, text="格式").grid(row=0, column=4, padx=(0, 3), pady=6)
        self.var_ext = tk.StringVar(value=self.cfg.get("ext_label", "不限"))
        ttk.Combobox(sf, textvariable=self.var_ext, width=6, state="readonly",
                     values=[e for e, _v in EXTENSION_CHOICES]).grid(
            row=0, column=5, padx=(0, 8), pady=6)

        ttk.Label(sf, text="数量").grid(row=0, column=6, padx=(0, 3), pady=6)
        self.var_limit = tk.IntVar(value=int(self.cfg.get("limit", 100) or 100))
        # 服务端实测上限 500（>500 会被回落成 20），所以这里就开到 500
        ttk.Spinbox(sf, from_=1, to=500, width=5, textvariable=self.var_limit).grid(
            row=0, column=7, padx=(0, 8), pady=6)

        ttk.Label(sf, text="并发").grid(row=0, column=8, padx=(0, 3), pady=6)
        self.var_threads = tk.IntVar(value=int(self.cfg.get("dl_threads", 2) or 2))
        ttk.Spinbox(sf, from_=1, to=8, width=3, textvariable=self.var_threads).grid(
            row=0, column=9, padx=(0, 8), pady=6)

        self.btn_search = ttk.Button(sf, text="搜 索", style="Go.TButton", width=8,
                                     command=self.search)
        self.btn_search.grid(row=0, column=10, padx=(0, 6), pady=6)

        self.btn_scan = ttk.Button(sf, text="识别书籍…", width=11,
                                   command=self.open_scan_window)
        self.btn_scan.grid(row=0, column=11, padx=(0, 8), pady=6)

        # ===== 结果 ===== #
        rf = ttk.Frame(root)
        rf.grid(row=3, column=0, sticky="nsew", padx=8)
        rf.columnconfigure(0, weight=1)
        rf.rowconfigure(0, weight=1)

        cols = ("idx", "title", "author", "year", "lang", "ext", "size", "src", "st")
        heads = {"idx": ("#", 26), "title": ("书名", 170), "author": ("作者", 100),
                 "year": ("年份", 38), "lang": ("语言", 44), "ext": ("格式", 34),
                 "size": ("大小", 56), "src": ("来源关键词", 100),
                 "st": ("状态", 70)}
        # show 里带上 tree，才能用 #0 列放封面缩略图
        self.tree = ttk.Treeview(rf, columns=cols, show="tree headings",
                                 selectmode="extended", height=6)
        self.tree.heading("#0", text="封面")
        self.tree.column("#0", width=48, minwidth=48, stretch=False, anchor="center")
        for c in cols:
            text, width = heads[c]
            self.tree.heading(c, text=text)
            anchor = "center" if c in ("idx", "year", "ext", "size") else "w"
            self.tree.column(c, width=width, minwidth=30, anchor=anchor,
                             stretch=(c == "title"))
        vsb = ttk.Scrollbar(rf, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        self.tree.bind("<Double-1>", lambda _e: self.download_selected())
        self.tree.bind("<<TreeviewSelect>>", lambda _e: self._on_select_book())

        # ===== 右侧：封面 + 书目详情 ===== #
        side = ttk.Frame(rf, width=246)
        side.grid(row=0, column=2, sticky="nsew", padx=(8, 0))
        side.grid_propagate(False)   # 固定宽度、按行高裁剪，避免撑破布局
        side.columnconfigure(0, weight=1)

        self.lbl_cover = ttk.Label(side, text="（选中一行\n显示封面）", anchor="center",
                                   background="#f2f2f2", foreground="#888",
                                   font=("Microsoft YaHei UI", 9))
        self.lbl_cover.grid(row=0, column=0, sticky="ew", ipady=52)

        self.lbl_d_title = ttk.Label(side, text="", wraplength=232, justify="left",
                                     font=("Microsoft YaHei UI", 9, "bold"))
        self.lbl_d_title.grid(row=1, column=0, sticky="ew", pady=(4, 0))
        self.lbl_d_info = ttk.Label(side, text="", wraplength=232, justify="left",
                                    foreground="#444", font=("Microsoft YaHei UI", 9))
        self.lbl_d_info.grid(row=2, column=0, sticky="new", pady=(2, 0))
        self.lbl_d_desc = ttk.Label(side, text="", wraplength=232, justify="left",
                                    foreground="#777", font=("Microsoft YaHei UI", 8))
        self.lbl_d_desc.grid(row=3, column=0, sticky="new", pady=(2, 0))
        self.btn_open_web = ttk.Button(side, text="浏览器打开该书页面", width=20,
                                       command=self.open_book_page, state="disabled")
        self.btn_open_web.grid(row=4, column=0, sticky="ew", pady=(4, 0))

        # ===== 下载 ===== #
        df = ttk.Frame(root)
        df.grid(row=4, column=0, sticky="ew", padx=10, pady=4)
        df.columnconfigure(1, weight=1)

        ttk.Label(df, text="保存到").grid(row=0, column=0, padx=(0, 4), sticky="e")
        default_dir = self.cfg.get("save_dir") or os.path.join(
            os.path.expanduser("~"), "Downloads", "ZLibrary")
        self.var_dir = tk.StringVar(value=default_dir)
        ttk.Entry(df, textvariable=self.var_dir).grid(row=0, column=1, sticky="ew")
        ttk.Button(df, text="浏览", width=6, command=self.pick_dir).grid(row=0, column=2, padx=4)
        ttk.Button(df, text="打开目录", width=9, command=self.open_dir).grid(row=0, column=3)
        self.btn_reveal = ttk.Button(df, text="打开所在文件夹", width=14,
                                     command=self.reveal_last_file, state="disabled")
        self.btn_reveal.grid(row=0, column=4, padx=(6, 0))
        self.btn_open_file = ttk.Button(df, text="打开文件", width=9,
                                        command=self.open_last_file, state="disabled")
        self.btn_open_file.grid(row=0, column=5, padx=(6, 0))

        self.btn_dl = ttk.Button(df, text="下载选中", style="Go.TButton", width=10,
                                 command=self.download_selected, state="disabled")
        self.btn_dl.grid(row=1, column=0, sticky="w", pady=(5, 0))

        self.btn_pause = ttk.Button(df, text="暂停", width=6, state="disabled",
                                    command=self.toggle_pause)
        self.btn_pause.grid(row=1, column=1, sticky="w", padx=(120, 0), pady=(5, 0))
        self.btn_stop = ttk.Button(df, text="停止", width=6, state="disabled",
                                   command=self.stop_downloads)
        self.btn_stop.grid(row=1, column=1, sticky="w", padx=(178, 0), pady=(5, 0))

        self.pb = ttk.Progressbar(df, mode="determinate", maximum=100)
        self.pb.grid(row=1, column=1, sticky="ew", pady=(5, 0), padx=(240, 0))
        self.lbl_pb = ttk.Label(df, text="", width=20)
        self.lbl_pb.grid(row=1, column=2, sticky="w", padx=(4, 0), pady=(5, 0))

        self.btn_pending = ttk.Button(df, text="待下载 0", width=11,
                                      command=self.open_pending_window)
        self.btn_pending.grid(row=1, column=3, sticky="w", pady=(5, 0))

        self.var_auto_open = tk.BooleanVar(
            value=bool(self.cfg.get("auto_open_folder", True)))
        ttk.Checkbutton(df, text="下载后自动打开文件夹", variable=self.var_auto_open).grid(
            row=1, column=4, sticky="e", pady=(5, 0))

        # ===== 日志 ===== #
        lf = ttk.LabelFrame(root, text=" 日志 ")
        lf.grid(row=5, column=0, sticky="nsew", padx=8, pady=(2, 4))
        lf.columnconfigure(0, weight=1)
        lf.rowconfigure(0, weight=1)
        self.txt = tk.Text(lf, height=5, wrap="word", state="disabled",
                           background="#1e1f22", foreground="#d7dae0",
                           insertbackground="#d7dae0", relief="flat")
        lsb = ttk.Scrollbar(lf, orient="vertical", command=self.txt.yview)
        self.txt.configure(yscrollcommand=lsb.set)
        self.txt.grid(row=0, column=0, sticky="nsew", padx=(6, 0), pady=5)
        lsb.grid(row=0, column=1, sticky="ns", pady=5, padx=(0, 6))

        # 状态行：按钮放左边，和窗口左边缘对齐，不再戳出窗口外
        status_row = ttk.Frame(root)
        status_row.grid(row=6, column=0, sticky="ew", padx=10, pady=(0, 5))
        status_row.columnconfigure(1, weight=1)
        ttk.Button(status_row, text="打开日志", width=10,
                   command=self.open_log).grid(row=0, column=0, sticky="w")
        self.lbl_status = ttk.Label(status_row, text="就绪", anchor="w", foreground="#555")
        self.lbl_status.grid(row=0, column=1, sticky="ew", padx=(10, 0))

        self._refresh_pending_btn()
        if self.pending:
            self._log(f"⚠ 有 {len(self.pending)} 本上次没下完，点「待下载」可续传")
        self._log(f"{APP_NAME} v{APP_VERSION} · 配置：{CONFIG_PATH}")
        self._log("填邮箱+密码点「登录」；额度见上方额度条；双击结果行即可下载。")

    # ---------------- 小工具 ---------------- #
    def _toggle_remix(self):
        if self.var_use_remix.get():
            self.frm_remix.grid()
        else:
            self.frm_remix.grid_remove()

    def _log(self, msg: str):
        """界面一份 + 文件一份；文件日志是排查依据。"""
        self.q.put(("log", msg))
        try:
            self.logger.info(msg)
        except Exception:
            pass

    def log_path(self) -> str:
        for h in self.logger.handlers:
            base = getattr(h, "baseFilename", "")
            if base:
                return base
        return LOG_DIR

    def open_log(self):
        """直接用记事本打开日志文本（不是打开文件夹、也不弹路径）。"""
        path = self.log_path()
        if not path or not os.path.exists(path):
            messagebox.showinfo("日志", f"日志文件还不存在：{path}")
            return
        try:
            subprocess.Popen(["notepad.exe", path])
            return
        except Exception:
            pass
        try:
            os.startfile(path)  # noqa: S606  退回到系统默认关联
        except Exception as e:
            messagebox.showinfo("日志", f"打开失败：{e}\n\n路径：{path}")

    # ---------------- 镜像体检 ---------------- #
    def check_mirrors(self):
        """把候选镜像逐个探活，打出精确原因（DNS/超时/TLS/挑战/5xx），不消耗额度。"""
        if self.busy:
            return
        domain = self.var_domain.get().strip()
        proxy = self.var_proxy.get().strip()
        self._set_busy(True)
        self._log("镜像体检开始（不消耗下载额度）…")

        def job():
            results = probe_all(domain, proxy)
            for info in results:
                label = KIND_LABELS.get(info["kind"], info["kind"])
                mark = "✓" if info["ok"] else "✗"
                self._log(f"  {mark} {info['domain']:<16} {label}｜{info['detail']}")
            ok = sum(1 for r in results if r["ok"])
            challenged = [r["domain"] for r in results if r["kind"] == "challenge"]
            verdict = f"体检完成：{ok}/{len(results)} 个镜像可用"
            if challenged:
                verdict += f"；{len(challenged)} 个要求人机验证"
            self._log(verdict)
            self.q.put(("summary", (verdict, False)))

        self._worker(job)

    # ---------------- 粘贴 Cookie ---------------- #
    def paste_cookie(self):
        """从浏览器 DevTools 直接粘 Cookie：能一次性把 cf_clearance 一起带进来。"""
        win = tk.Toplevel(self.root)
        win.title("粘贴浏览器 Cookie")
        win.transient(self.root)
        win.grab_set()
        win.geometry("760x300")

        ttk.Label(
            win, justify="left",
            text=("在浏览器里登录 Z-Library（能正常打开网页即可），然后：\n"
                  "F12 → Network → 点任意一个 eapi 请求 → Request Headers → 复制 Cookie 整串，粘到下面。\n"
                  "程序会自动挑出 remix_userid / remix_userkey，其余（如 cf_clearance）原样带上，"
                  "用来绕过人机验证。"),
        ).pack(anchor="w", padx=10, pady=(10, 6))

        txt = tk.Text(win, height=7, wrap="word", font=("Consolas", 9))
        txt.pack(fill="both", expand=True, padx=10)
        status = ttk.Label(win, text="", foreground="#555")
        status.pack(anchor="w", padx=10, pady=(4, 0))

        def preview(*_a):
            cookies = parse_cookie_string(txt.get("1.0", "end"))
            keys = list(cookies)
            status.configure(
                text=f"识别到 {len(keys)} 个字段：{', '.join(keys[:8])}"
                     + ("…" if len(keys) > 8 else "")
                     + ("  ✓含 cf_clearance" if "cf_clearance" in cookies else ""))

        txt.bind("<KeyRelease>", preview)

        row = ttk.Frame(win)
        row.pack(fill="x", padx=10, pady=8)

        def apply():
            cookies = parse_cookie_string(txt.get("1.0", "end"))
            if not cookies:
                messagebox.showwarning("没识别到 Cookie", "粘进来的内容里没找到 name=value。", parent=win)
                return
            rid = cookies.pop("remix_userid", "")
            rkey = cookies.pop("remix_userkey", "")
            if rid:
                self.var_rid.set(rid)
            if rkey:
                self.var_rkey.set(rkey)
            self.extra_cookies = cookies
            self.var_use_remix.set(True)
            self._toggle_remix()
            self._log(f"已导入 Cookie {len(cookies)} 个：" + ", ".join(list(cookies)[:8])
                      + ("…" if len(cookies) > 8 else ""))
            self._persist(self._read_form())
            win.destroy()
            if messagebox.askyesno("已导入", "Cookie 已导入，现在登录吗？"):
                self.login()

        ttk.Button(row, text="取消", command=win.destroy).pack(side="right")
        ttk.Button(row, text="导入并登录", style="Go.TButton", command=apply).pack(
            side="right", padx=(0, 8))
        txt.focus_set()

    # ---------------- 保存目录自检 ---------------- #
    def _dir_candidates(self) -> list[str]:
        home = os.path.expanduser("~")
        return [
            self.var_dir.get().strip(),
            os.path.join(home, "Documents", "ZLibrary"),
            os.path.join(home, "ZLibrary"),
            os.path.join(BASE_DIR, "downloads"),
        ]

    def ensure_save_dir(self) -> bool:
        """确认保存目录真的能写；不能写就按优先级换一个，并把原因写进日志。

        这一步必须在取直链之前做——取直链就等于扣额度，目录不可写会白烧配额。
        """
        chosen, failures = pick_writable_dir(self._dir_candidates())
        for f in failures:
            self._log(f"目录自检未通过 · {f}")
        if not chosen:
            self._log("✗ 所有候选目录都不可写，下载会失败；请在「保存到」里手动换一个目录")
            self.lbl_status.configure(text="保存目录不可写，请更换")
            return False
        if chosen != self.var_dir.get().strip():
            self.var_dir.set(chosen)
            self._log(f"保存目录已自动切到：{chosen}")
            self._persist(self._read_form())
        else:
            self._log(f"保存目录可写：{chosen}")
        return True

    def _pump(self):
        """主线程事件泵：worker 只投递消息，所有 Tk 操作都在主线程执行。"""
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == "log":
                    self._append_log(payload)
                elif kind == "status":
                    self._apply_status(payload)
                elif kind == "books":
                    self._apply_books(payload)
                elif kind == "progress":
                    done, total = payload
                    if total:
                        self.pb["value"] = min(100, done * 100.0 / total)
                        self.lbl_pb.configure(text=f"{done/1048576:.1f} / {total/1048576:.1f} MB")
                    else:
                        self.pb["value"] = 0
                        self.lbl_pb.configure(text=f"{done/1048576:.1f} MB")
                elif kind == "progress_reset":
                    self.pb["value"] = 0
                    self.lbl_pb.configure(text="")
                elif kind == "busy":
                    self._set_busy(payload)
                elif kind == "logged_in":
                    self._after_login(payload)
                elif kind == "persist":
                    self._persist(payload)
                elif kind == "done":
                    self._after_download(payload)
                elif kind == "dl_status":
                    iid, text = payload
                    try:
                        self.tree.set(iid, "st", text)
                    except tk.TclError:
                        pass
                elif kind == "dl_progress":
                    done, total = payload
                    state = getattr(self, "_dl_state", {})
                    d_sum = sum(v[0] for v in state.values())
                    t_sum = sum(v[1] for v in state.values())
                    if t_sum:
                        self.pb["value"] = min(100, d_sum * 100.0 / t_sum)
                        self.lbl_pb.configure(
                            text=f"{d_sum/1048576:.1f} / {t_sum/1048576:.1f} MB")
                elif kind == "thumb":
                    iid, path = payload
                    self._set_thumb(iid, path)
                elif kind == "poster":
                    url, path = payload
                    if self._current_book and self._cover_url(self._current_book) == url:
                        self._set_poster(path)
                elif kind == "summary":
                    text, stopped = payload
                    self.lbl_status.configure(text=text)
                    if self.last_saved_path and self.var_auto_open.get():
                        self.reveal_in_explorer(self.last_saved_path)
                    if stopped:
                        messagebox.showwarning("下载额度受限", text)
                elif kind == "pending_count":
                    self._refresh_pending_btn(payload)
                elif kind == "dl_buttons":
                    self.btn_pause.configure(state="disabled", text="暂停")
                    self.btn_stop.configure(state="disabled")
                elif kind == "error":
                    self._append_log("✗ " + str(payload))
                    self.lbl_status.configure(text=f"失败：{payload}")
        except queue.Empty:
            pass
        self.root.after(120, self._pump)

    def _append_log(self, msg: str):
        self.txt.configure(state="normal")
        self.txt.insert("end", msg + "\n")
        self.txt.see("end")
        self.txt.configure(state="disabled")

    def _set_busy(self, busy: bool):
        # 引用计数：登录、搜索、下载可能同时存在，早结束的那个不能把 busy 清掉
        if busy:
            self._busy_depth += 1
        else:
            self._busy_depth = max(0, self._busy_depth - 1)
        self.busy = self._busy_depth > 0
        state = "disabled" if busy else "normal"
        self.btn_search.configure(state=state)
        self.btn_login.configure(state=state)
        self.btn_dl.configure(state="disabled" if busy or not self.books else "normal")
        self.btn_refresh.configure(
            state="disabled" if busy or not self.client else "normal")

    def _after_login(self, st: dict):
        self.btn_logout.configure(state="normal")
        self.btn_refresh.configure(state="normal")
        self.lbl_state.configure(text=f"已登录 {st.get('email', '')}", foreground="#1a7f37")
        self._apply_status(st)

    def _apply_status(self, st: dict):
        today, limit = st.get("downloads_today", 0), st.get("downloads_limit", 10)
        left = st.get("downloads_left", 0)
        over = "（已超限）" if today > limit else ""
        self.pb_quota.configure(maximum=max(1, limit), value=min(today, limit))
        self.lbl_quota.configure(
            text=f"今日额度：已用 {today} / {limit}{over}，剩余 {left}"
                 f"（域名 {st.get('domain', '-')}）",
            foreground="#1a7f37" if left > 0 else "#b3261e")
        self.lbl_status.configure(text=f"额度已更新 · 剩余 {left} 次")

    def _apply_books(self, books: list[dict]):
        self.books = books
        self._thumb_refs.clear()
        self.tree.delete(*self.tree.get_children())
        for i, b in enumerate(books):
            self.tree.insert("", "end", iid=str(i), text="", values=(
                i + 1, b.get("title", ""), b.get("author", ""), b.get("year", ""),
                b.get("language", ""), b.get("extension", ""), b.get("filesizeString", ""),
                b.get("_query", ""), ""))
        self.btn_dl.configure(state="normal" if books else "disabled")
        self.lbl_status.configure(text=f"共 {len(books)} 条结果 · 双击任意行直接下载")
        self._reset_detail()
        self._load_thumbs(books)

    # ---------------- 封面 ---------------- #
    def _reset_detail(self):
        self._current_book = None
        self._poster_ref = None
        self.lbl_cover.configure(image="", text="（选中一行显示封面）")
        self.lbl_d_title.configure(text="")
        self.lbl_d_info.configure(text="")
        self.lbl_d_desc.configure(text="")
        self.btn_open_web.configure(state="disabled")

    def _cover_url(self, book: dict) -> str:
        return (book.get("cover") or "").strip()

    def _cover_domain(self) -> str:
        """当前登录用的镜像域名，用于推导 covers.<domain> 备用主机。"""
        if self.client:
            return self.client.domain
        return self.var_domain.get().strip()

    def _load_thumbs(self, books: list[dict]):
        """后台并发抓封面做缩略图：6 线程，先到先显示，不阻塞界面。"""
        session = self.client.session if self.client else None
        domain = self._cover_domain()

        def one(i: int, book: dict):
            url = self._cover_url(book)
            if not url:
                return
            path = self._cover_paths.get(url)
            if not path:
                try:
                    path = covers.fetch(url, session, domain=domain)
                    self._cover_paths[url] = path
                except Exception as e:
                    self.logger.warning("封面下载失败 %s: %s", url, e)
                    return
            self.q.put(("thumb", (str(i), path)))

        def job():
            from concurrent.futures import ThreadPoolExecutor

            with ThreadPoolExecutor(max_workers=6) as pool:
                for i, b in enumerate(books[:24]):   # 只抓当前几屏，结果多时别把 CDN 打爆
                    pool.submit(one, i, b)

        threading.Thread(target=job, daemon=True).start()

    def _set_thumb(self, iid: str, path: str):
        try:
            img = ImageTk.PhotoImage(covers.open_thumb(path, 46))
        except Exception as e:
            self.logger.warning("缩略图失败 %s: %s", path, e)
            return
        self._thumb_refs[iid] = img
        try:
            self.tree.item(iid, image=img)
        except tk.TclError:
            pass

    def _on_select_book(self):
        sel = self.tree.selection()
        if not sel:
            return
        try:
            idx = int(sel[0])
        except ValueError:
            return
        if not (0 <= idx < len(self.books)):
            return
        book = self.books[idx]
        self._current_book = book

        title = book.get("title") or "（无标题）"
        author = book.get("author") or "—"
        bits = [f"作者：{author}"]
        meta = " · ".join(str(x) for x in (
            book.get("publisher"), book.get("year"), book.get("language"),
            book.get("extension", "").upper()) if x)
        if meta:
            bits.append(meta)
        extra = []
        if book.get("pages"):
            extra.append(f"{book['pages']} 页")
        if book.get("series"):
            extra.append(f"系列：{book['series']}")
        if book.get("filesizeString"):
            extra.append(book["filesizeString"])
        if extra:
            bits.append(" · ".join(str(x) for x in extra))

        self.lbl_d_title.configure(text=title)
        self.lbl_d_info.configure(text="\n".join(bits))
        desc = (book.get("description") or "").strip()
        if len(desc) > 100:
            desc = desc[:100] + "…"
        self.lbl_d_desc.configure(text=desc or "（这本书没有简介）")
        self.btn_open_web.configure(
            state="normal" if book.get("href") else "disabled")

        url = self._cover_url(book)
        if not url:
            self.lbl_cover.configure(image="", text="（这本书没有封面）")
            return
        cached = self._cover_paths.get(url)
        if cached:
            self._set_poster(cached)
            return
        self.lbl_cover.configure(image="", text="封面加载中…")
        session = self.client.session if self.client else None

        def job():
            try:
                path = covers.fetch(url, session, domain=self._cover_domain())
                self._cover_paths[url] = path
                self.q.put(("poster", (url, path)))
            except Exception as e:
                self.logger.warning("封面下载失败 %s: %s", url, e)

        threading.Thread(target=job, daemon=True).start()

    def _set_poster(self, path: str):
        try:
            img = ImageTk.PhotoImage(covers.open_poster(path, (104, 140)))
        except Exception as e:
            self.logger.warning("大图失败 %s: %s", path, e)
            return
        self._poster_ref = img
        self.lbl_cover.configure(image=img, text="")

    def open_book_page(self):
        if self._current_book and self._current_book.get("href"):
            webbrowser.open(self._current_book["href"])

    # ---------------- 业务 ---------------- #
    def _worker(self, fn):
        def run():
            try:
                fn()
            except ZlibError as e:
                self.logger.error("操作失败 [%s] %s | detail=%s",
                                  e.category, e.message, e.detail)
                if e.category == "quota_exhausted":
                    # 服务端文案已经是一句完整的结论，别再把原始 JSON 拼上去
                    msg = e.message
                else:
                    msg = e.message + (f"（{e.detail}）" if e.detail else "")
                self.q.put(("error", msg))
            except Exception:
                tb = traceback.format_exc()
                self.logger.error("未预期异常\n%s", tb)
                self.q.put(("error", "未预期错误：" + tb.strip().splitlines()[-1]))
            finally:
                self.q.put(("busy", False))

        threading.Thread(target=run, daemon=True).start()

    def _read_form(self):
        return dict(
            email=self.var_email.get().strip(),
            password=self.var_pwd.get(),
            remix_userid=self.var_rid.get().strip() if self.var_use_remix.get() else "",
            remix_userkey=self.var_rkey.get().strip() if self.var_use_remix.get() else "",
            domain=self.var_domain.get().strip(),
            proxy=self.var_proxy.get().strip(),
        )

    def login(self):
        if self.busy:
            return
        form = self._read_form()
        if not form["remix_userkey"] and not form["email"]:
            messagebox.showwarning("缺少信息", "请填写邮箱与密码，或勾选「用 Cookie 凭证登录」。")
            return
        if not form["remix_userkey"] and not form["password"]:
            messagebox.showwarning("缺少信息", "请填写密码。")
            return

        self._set_busy(True)
        self.lbl_status.configure(text="登录中 ...")
        self._log(f"登录：{form['email'] or form['remix_userid']} ...")

        def job():
            client = connect(log=self._log, extra_cookies=self.extra_cookies, **form)
            self.client = client
            st = client.get_status()
            self.q.put(("logged_in", st))
            self.q.put(("persist", form))
            self._log(f"✓ 登录成功：{st['email']} @ {st['domain']}，"
                      f"剩余 {st['downloads_left']} 次")

        self._worker(job)

    def _persist(self, form: dict):
        """只在主线程调用：把表单与最新 remix 凭证写回 config.json。"""
        if self.client:
            self.var_rid.set(self.client.account.remix_userid)
            self.var_rkey.set(self.client.account.remix_userkey)
            # 记住真实命中的镜像，下次启动直接用它，省掉探测
            self.var_domain.set(self.client.domain)
        cfg = {
            # 先继承旧配置，避免把 api_base / api_key / api_model 这类键冲掉
            **self.cfg,
            "email": form["email"],
            "password": form["password"] if self.var_remember.get() else "",
            "remember": self.var_remember.get(),
            "domain": self.client.domain if self.client else form["domain"],
            "proxy": form["proxy"],
            "save_dir": self.var_dir.get(),
            "last_query": self.var_query.get(),
            "lang_label": self.var_lang.get(),
            "ext_label": self.var_ext.get(),
            "limit": int(self.var_limit.get() or 100),
            "dl_threads": int(self.var_threads.get() or 2),
            "auto_open_folder": bool(self.var_auto_open.get()),
            "extra_cookies": self.extra_cookies,
            "remix_userid": self.var_rid.get().strip(),
            "remix_userkey": self.var_rkey.get().strip(),
        }
        self.cfg = cfg
        save_config(cfg)

    def logout(self):
        self._dl_pause.clear()
        self._dl_stop.clear()
        try:
            self.btn_pause.configure(state="disabled", text="暂停")
            self.btn_stop.configure(state="disabled")
        except Exception:
            pass
        if self.client:
            self.client.close()
        self.client = None
        self.books = []
        self.tree.delete(*self.tree.get_children())
        self.btn_logout.configure(state="disabled")
        self.btn_refresh.configure(state="disabled")
        self.btn_dl.configure(state="disabled")
        self.lbl_state.configure(text="未登录", foreground="#b3261e")
        self.lbl_quota.configure(text="今日额度：-")
        self.pb_quota["value"] = 0
        self._log("已退出登录。")

    def clear_remix(self):
        """清空 remix_userid / remix_userkey（及附带 Cookie），回到“用邮箱+密码登录”的干净状态。"""
        had = bool(self.var_rid.get().strip() or self.var_rkey.get().strip())
        was_logged = self.client is not None
        self.var_rid.set("")
        self.var_rkey.set("")
        self.extra_cookies = {}
        # 关掉「用 Cookie 凭证登录」，否则登录会优先走 remix 分支
        self.var_use_remix.set(False)
        self._toggle_remix()
        if was_logged:
            self.logout()
        self._persist(self._read_form())
        self._log("已清除 remix_userid / remix_userkey（含附带 Cookie）"
                  + ("，并退出当前登录态" if was_logged else "")
                  + "；现在可直接用邮箱+密码登录。")
        self.lbl_status.configure(text="remix 凭证已清除 · 请用邮箱+密码登录")
        if had or was_logged:
            self.ent_pwd.focus_set()

    def refresh_quota(self):
        if not self.client or self.busy:
            return
        self._set_busy(True)

        def job():
            st = self.client.refresh_status()
            self.q.put(("status", st))
            self._log(f"额度：今日 {st['downloads_today']}/{st['downloads_limit']}，"
                      f"剩余 {st['downloads_left']}")

        self._worker(job)

    def search(self):
        if self.busy:
            self._log("上一个任务还没结束，稍等再搜（按钮变灰就是这个原因）")
            return
        if not self.client:
            messagebox.showinfo("请先登录", "搜索前请先登录账号。")
            return
        q = self.var_query.get().strip()
        if not q:
            return
        lang = dict(LANGUAGE_CHOICES).get(self.var_lang.get(), "")
        ext = dict(EXTENSION_CHOICES).get(self.var_ext.get(), "")
        limit = int(self.var_limit.get() or 20)
        self._set_busy(True)
        self.lbl_status.configure(text="搜索中 ...")
        self._log(f"搜索「{q}」（数量={limit}，语言={lang or '不限'}，格式={ext or '不限'}）"
                  + ("—— 500 条要 20~40 秒，请稍等" if limit >= 300 else "") + " ...")

        def job():
            books = self.client.search(q, limit=limit, language=lang, extension=ext)
            for b in books:
                b["_query"] = q
            self.q.put(("books", books))
            self._log(f"✓ 搜索到 {len(books)} 条结果")

        self._worker(job)

    # ---------------- 多书名批量搜索（来自识别窗口） ---------------- #
    def search_many(self, queries: list[str]):
        if not queries:
            return
        if not self.client:
            messagebox.showinfo("请先登录", "搜索前请先登录账号。")
            return
        if self.busy:
            messagebox.showinfo("正在忙", "当前还有任务在跑，稍等一下再投递。")
            return
        lang = dict(LANGUAGE_CHOICES).get(self.var_lang.get(), "")
        ext = dict(EXTENSION_CHOICES).get(self.var_ext.get(), "")
        limit = int(self.var_limit.get() or 20)
        queries = [q.strip() for q in queries if q.strip()]
        self._set_busy(True)
        self._log(f"批量搜索 {len(queries)} 个书名（每个取 {limit} 条，语言={lang or '不限'}，"
                  f"格式={ext or '不限'}）")
        self.lbl_status.configure(text=f"批量搜索 0/{len(queries)} ...")

        def job():
            merged: list[dict] = []
            index: dict = {}
            failed = 0
            for i, q in enumerate(queries, 1):
                self.lbl_status.configure(text=f"批量搜索 {i}/{len(queries)}：「{q}」")
                try:
                    books = self.client.search(q, limit=limit, language=lang,
                                               extension=ext)
                except ZlibError as e:
                    failed += 1
                    self.logger.error("批量搜索失败「%s」[%s] %s", q, e.category, e.message)
                    self._log(f"  ✗ 「{q}」失败：{e.message}")
                    continue
                for b in books:
                    key = b.get("id")
                    if key in index:
                        first = index[key]
                        if q not in first.get("_sources", [first.get("_query", "")]):
                            first.setdefault("_sources", [first.get("_query", "")]).append(q)
                            first["_query"] = "、".join(s for s in first["_sources"] if s)
                        continue
                    b["_query"] = q
                    b["_sources"] = [q]
                    index[key] = b
                    merged.append(b)
                self.q.put(("books", list(merged)))
                self._log(f"  ✓ 「{q}」{len(books)} 条，累计 {len(merged)} 条"
                          + ("（已去重）" if len(books) else ""))
            self.q.put(("books", merged))
            summary = (f"批量搜索完成：{len(queries) - failed}/{len(queries)} 个书名成功，"
                       f"合并去重后 {len(merged)} 条结果")
            self._log(summary)
            self.q.put(("summary", (summary, False)))

        self._worker(job)

    # ---------------- 识别窗口 ---------------- #
    def open_scan_window(self):
        """旁边开一个非模态窗口：文字/图片 -> 书名 -> 回这里批量搜索。"""
        if getattr(self, "scan_win", None) is not None and self.scan_win.winfo_exists():
            self.scan_win.deiconify()
            self.scan_win.lift()
            self.scan_win.focus_set()
            return
        cfg = dict(self.cfg)
        cfg["api_key"] = _dec(self.cfg.get("api_key", "")) if self.cfg.get("api_key") else ""
        self.scan_win = ScanWindow(
            self.root, cfg,
            on_search=self.search_many,
            on_save=self.save_api_cfg,
            log=self._log,
            proxy_getter=lambda: self.var_proxy.get().strip(),
        )
        self._log("已打开识别窗口（文字/图片 → 书名 → 批量搜索）")

    def save_api_cfg(self, values: dict):
        self.cfg.update(values)
        self.cfg["api_key"] = _enc(values.get("api_key", ""))
        save_config(self.cfg)

    def pick_dir(self):
        d = filedialog.askdirectory(initialdir=self.var_dir.get() or os.path.expanduser("~"))
        if d:
            self.var_dir.set(d)

    def open_dir(self):
        d = self.var_dir.get()
        os.makedirs(d, exist_ok=True)
        try:
            os.startfile(d)  # noqa: S606
        except AttributeError:
            webbrowser.open("file://" + d)

    def download_selected(self):
        if self.busy:
            self._log("上一个任务还没结束，稍后再点下载")
            return
        if not self.client:
            return
        idxs = sorted(int(i) for i in self.tree.selection())
        if not idxs:
            messagebox.showinfo("未选择", "请先选中要下载的行（Ctrl/Shift 可多选）。")
            return
        if not self.var_dir.get().strip():
            messagebox.showwarning("缺少目录", "请先选择保存目录。")
            return
        if not self.ensure_save_dir():
            messagebox.showerror(
                "保存目录不可写",
                "当前保存目录写不进去（权限被拒）。请在「保存到」里换一个目录，"
                "例如用户目录下的 Documents\\ZLibrary。\n\n详细原因见日志。")
            return
        books = [self.books[i] for i in idxs if 0 <= i < len(self.books)]
        self._start_download(books, [str(i) for i in idxs])

    # ---------------- 暂停 / 停止 ---------------- #
    def toggle_pause(self):
        if not self.busy:
            return
        if self._dl_pause.is_set():
            self._dl_pause.clear()
            self.btn_pause.configure(text="暂停")
            self._log("▶ 继续下载")
            self.lbl_status.configure(text="继续下载…")
        else:
            self._dl_pause.set()
            self.btn_pause.configure(text="继续")
            self._log("⏸ 已暂停：正在传的那本会下完，排队的不再启动")
            self.lbl_status.configure(text="已暂停（正在传的那本会完成）")

    def stop_downloads(self):
        if not self.busy:
            return
        self._dl_stop.set()
        self._dl_pause.clear()
        self._log("■ 正在停止：中断传输，未完成的 .part 会删除并记入「待下载」")
        self.lbl_status.configure(text="正在停止…")

    # ---------------- 下载核心（「待下载」复用同一套） ---------------- #
    def _start_download(self, books, iids=None, note=""):
        if not books:
            return
        save_dir = self.var_dir.get().strip()
        threads = max(1, min(8, int(self.var_threads.get() or 2)))
        iids = list(iids or [])
        self._dl_pause.clear()
        self._dl_stop.clear()
        self._dl_state = {}
        for iid in iids:
            self._dl_state[iid] = [0, 0]
            try:
                self.tree.set(iid, "st", "排队")
            except tk.TclError:
                pass
        self._set_busy(True)
        self.btn_pause.configure(state="normal", text="暂停")
        self.btn_stop.configure(state="normal")
        self._log(f"开始下载 {len(books)} 本 -> {save_dir}（并发 {threads}）{note}")

        def job():
            import queue as _q

            work = _q.Queue()
            for n, b in enumerate(books):
                work.put((iids[n] if n < len(iids) else f"p{n}", b))

            lock = threading.Lock()
            stats = {"ok": 0, "fail": 0, "stopped": "", "aborted": 0}
            state = self._dl_state

            def wait_if_paused():
                while self._dl_pause.is_set() and not self._dl_stop.is_set():
                    time.sleep(0.2)

            def worker():
                client = self.client.clone() if hasattr(self.client, "clone") else self.client
                try:
                    while True:
                        if self._dl_stop.is_set():
                            return
                        wait_if_paused()
                        if self._dl_stop.is_set():
                            return
                        try:
                            iid, book = work.get_nowait()
                        except _q.Empty:
                            return
                        title = book.get("title", "?")
                        self.q.put(("dl_status", (iid, "下载中")))
                        self._log(f"  ↓ 《{title}》开始")

                        def cb(done, total, _iid=iid):
                            if _iid in state:
                                state[_iid][0] = done
                                state[_iid][1] = total
                                self.q.put(("dl_progress", tuple(state[_iid])))

                        try:
                            info = client.download_to(book, save_dir, progress=cb,
                                                      cancel=self._dl_stop.is_set)
                        except ZlibError as e:
                            aborted = (e.category == "aborted")
                            with lock:
                                if aborted:
                                    stats["aborted"] += 1
                                else:
                                    stats["fail"] += 1
                                if e.category == "quota_exhausted":
                                    stats["stopped"] = e.message[:160]
                            self.logger.error("下载失败 id=%s《%s》[%s] %s",
                                              book.get("id"), title, e.category, e.message)
                            self.q.put(("dl_status", (iid, "已停止" if aborted else "失败")))
                            self._pending_add(book, "已停止" if aborted else e.message)
                            if not aborted:
                                self.q.put(("error", f"《{title}》：{e.message}"))
                            if e.category == "quota_exhausted":
                                # 额度用尽：排队的也记进「待下载」，等恢复后一键续传
                                rest = []
                                while True:
                                    try:
                                        _iid, b = work.get_nowait()
                                    except _q.Empty:
                                        break
                                    rest.append((_iid, b))
                                    self.q.put(("dl_status", (_iid, "待续传")))
                                for _iid, b in rest:
                                    self._pending_add(b, "额度用尽未开始")
                                if rest:
                                    self._log(f"  额度已用完：另外 {len(rest)} 本已记入「待下载」")
                            work.task_done()
                            continue
                        except Exception as e:
                            with lock:
                                stats["fail"] += 1
                            self.logger.error("下载异常《%s》：%s", title, e)
                            self.q.put(("dl_status", (iid, "异常")))
                            self._pending_add(book, f"异常：{e}"[:120])
                            work.task_done()
                            continue

                        with lock:
                            stats["ok"] += 1
                        self._pending_remove(book)
                        self.q.put(("dl_status", (iid, "✓")))
                        self._log(f"  ✓ {info['filename']}  {info['size']}  "
                                  f"{info['seconds']}s  文件位置：{info['path']}"
                                  f"  剩余额度 {info['downloads_left']}")
                        self.q.put(("done", info))
                        work.task_done()
                finally:
                    if client is not self.client:
                        client.close()

            pool = [threading.Thread(target=worker, daemon=True) for _ in range(threads)]
            for t in pool:
                t.start()
            for t in pool:
                t.join()

            # 停止/额度用尽后，仍排队的书标记「未开始」并记入「待下载」
            leftover = []
            while True:
                try:
                    _iid, b = work.get_nowait()
                except _q.Empty:
                    break
                leftover.append((_iid, b))
            for _iid, b in leftover:
                try:
                    self.tree.set(_iid, "st", "未开始")
                except tk.TclError:
                    pass
                self._pending_add(b, "已停止未开始")
            if leftover:
                self._log(f"  另有 {len(leftover)} 本未开始，已记入「待下载」")

            self.q.put(("dl_buttons", None))
            try:
                self.q.put(("status", self.client.refresh_status()))
            except ZlibError:
                pass
            summary = f"结束：成功 {stats['ok']} 本，失败 {stats['fail']} 本"
            if stats["aborted"]:
                summary += f"，中断 {stats['aborted']} 本"
            if stats["stopped"]:
                summary += f"（额度用尽：{stats['stopped']}）"
            self._log(summary)
            self.q.put(("summary", (summary, bool(stats["stopped"]))))

        self._worker(job)

    # ---------------- 「待下载」清单 ---------------- #
    @staticmethod
    def _pending_key(book: dict) -> str:
        return str(book.get("id") or book.get("title") or "")

    def _pending_add(self, book: dict, reason: str = ""):
        key = self._pending_key(book)
        if not key:
            return
        with self._pending_lock:
            if any(str(x.get("key")) == key for x in self.pending):
                return
            self.pending.append({
                "key": key,
                "id": book.get("id"),
                "hash": book.get("hash"),
                "title": book.get("title", ""),
                "author": book.get("author", ""),
                "publisher": book.get("publisher", ""),
                "extension": book.get("extension", ""),
                "filesizeString": book.get("filesizeString", ""),
                "reason": reason[:160],
                "ts": time.strftime("%Y-%m-%d %H:%M"),
            })
            save_pending(self.pending)
            n = len(self.pending)
        self.q.put(("pending_count", n))

    def _pending_remove(self, book: dict):
        key = self._pending_key(book)
        with self._pending_lock:
            before = len(self.pending)
            self.pending = [x for x in self.pending if str(x.get("key")) != key]
            if len(self.pending) != before:
                save_pending(self.pending)
            n = len(self.pending)
        self.q.put(("pending_count", n))

    def _refresh_pending_btn(self, n=None):
        n = len(self.pending) if n is None else n
        self.btn_pending.configure(text=f"待下载 {n}")

    def open_pending_window(self):
        """未成功下载的书目：列表 + 续传。"""
        if getattr(self, "pending_win", None) is not None and self.pending_win.winfo_exists():
            self.pending_win.deiconify(); self.pending_win.lift(); return

        win = tk.Toplevel(self.root)
        self.pending_win = win
        win.title("待下载（未成功的书目，额度恢复后可续传）")
        win.geometry("820x520")
        win.minsize(700, 420)
        win.transient(self.root)
        # 用 grid 排版：列表占满中间，按钮条固定在窗口底部通栏
        win.columnconfigure(0, weight=1)
        win.rowconfigure(0, weight=1)

        cols = ("title", "author", "size", "reason", "ts")
        heads = {"title": ("书名", 300), "author": ("作者", 130),
                 "size": ("大小", 70), "reason": ("原因", 170), "ts": ("时间", 110)}
        wrap = ttk.Frame(win)
        wrap.grid(row=0, column=0, sticky="nsew", padx=8, pady=(8, 0))
        wrap.rowconfigure(0, weight=1)
        wrap.columnconfigure(0, weight=1)
        tree = ttk.Treeview(wrap, columns=cols, show="headings", selectmode="extended")
        for c in cols:
            tree.heading(c, text=heads[c][0])
            tree.column(c, width=heads[c][1], anchor="w",
                        stretch=(c == "title"))
        sb = ttk.Scrollbar(wrap, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=sb.set)
        tree.grid(row=0, column=0, sticky="nsew")
        sb.grid(row=0, column=1, sticky="ns")

        def refresh():
            tree.delete(*tree.get_children())
            for i, item in enumerate(self.pending):
                tree.insert("", "end", iid=str(i), values=(
                    item.get("title", ""), item.get("author", ""),
                    item.get("filesizeString", ""), item.get("reason", ""),
                    item.get("ts", "")))
            lbl.configure(text=f"共 {len(self.pending)} 本")

        bar = ttk.Frame(win)
        bar.grid(row=1, column=0, sticky="ew", padx=8, pady=8)
        lbl = ttk.Label(bar, text="")
        lbl.pack(side="right")

        def retry(sel_only: bool):
            if not self.pending:
                messagebox.showinfo("待下载", "清单是空的。", parent=win)
                return
            if self.busy:
                messagebox.showinfo("正在忙", "当前还有下载任务在跑。", parent=win)
                return
            if sel_only:
                idxs = [int(i) for i in tree.selection()]
                if not idxs:
                    messagebox.showinfo("未选择", "先选中要续传的书。", parent=win)
                    return
                items = [self.pending[i] for i in idxs]
            else:
                items = list(self.pending)
            books = [{"id": it.get("id"), "hash": it.get("hash"),
                      "title": it.get("title", ""), "author": it.get("author", ""),
                      "extension": it.get("extension", "")} for it in items]
            self._log(f"从「待下载」续传 {len(books)} 本")
            self._start_download(books, [], note="（续传）")
            win.after(800, refresh)

        def delete_sel():
            idxs = sorted((int(i) for i in tree.selection()), reverse=True)
            if not idxs:
                return
            with self._pending_lock:
                for i in idxs:
                    if 0 <= i < len(self.pending):
                        self.pending.pop(i)
                save_pending(self.pending)
                n = len(self.pending)
            self.q.put(("pending_count", n))
            refresh()

        def clear_all():
            if not self.pending:
                return
            if not messagebox.askyesno("清空", f"确定删除全部 {len(self.pending)} 条记录？",
                                       parent=win):
                return
            with self._pending_lock:
                self.pending = []
                save_pending(self.pending)
            self.q.put(("pending_count", 0))
            refresh()

        ttk.Button(bar, text="重试选中", width=10,
                   command=lambda: retry(True)).pack(side="left")
        ttk.Button(bar, text="全部续传", width=10,
                   command=lambda: retry(False)).pack(side="left", padx=6)
        ttk.Button(bar, text="删除选中", width=10,
                   command=delete_sel).pack(side="left")
        ttk.Button(bar, text="清空", width=8, command=clear_all).pack(side="left", padx=6)

        refresh()

    # ---------------- 下载完把文件夹位置亮出来 ---------------- #
    def reveal_in_explorer(self, path: str):
        """资源管理器打开父目录并选中该文件。

        坑：`/select,<路径>` 后面不能裸跟路径——文件名里带逗号（如
        "Art, Aesthetics, and the Br_.pdf"）会在第一个逗号处被截断，
        Explorer 弹「Windows 找不到文件」。必须把路径整体加引号。
        """
        try:
            if os.name != "nt":
                webbrowser.open("file://" + os.path.dirname(path))
                return
            target = os.path.normpath(path)
            if os.path.exists(target):
                cmd = f'explorer /select,"{target}"'
            else:                      # 文件不在（被移动/删除）就退回到打开目录
                cmd = f'explorer "{os.path.dirname(target)}"'
            self.logger.info("打开资源管理器：%s", cmd)
            subprocess.Popen(cmd)
        except Exception as e:
            self._log(f"打开所在文件夹失败：{e}")

    def open_last_file(self):
        """用系统默认程序打开刚下载的文件（不想翻文件夹时用这个）。"""
        path = self.last_saved_path
        if not path or not os.path.exists(path):
            messagebox.showinfo("打开文件", "还没有可打开的文件。")
            return
        try:
            os.startfile(path)  # noqa: S606
            self.logger.info("打开文件：%s", path)
        except Exception as e:
            self._log(f"打开文件失败：{e}")
            messagebox.showerror("打开文件", f"打不开：{e}\n\n路径：{path}")

    def reveal_last_file(self):
        if self.last_saved_path and os.path.exists(self.last_saved_path):
            self.reveal_in_explorer(self.last_saved_path)
        else:
            self.open_dir()

    def _after_download(self, info: dict):
        self.last_saved_path = info.get("path", "")
        self.btn_reveal.configure(state="normal")
        try:
            self.btn_open_file.configure(state="normal")
        except Exception:
            pass
        folder = os.path.dirname(self.last_saved_path)
        self.lbl_status.configure(
            text=f"已保存到 {folder} · {info['filename']}"
                 f"（剩余额度 {info['downloads_left']}）")
        self.lbl_pb.configure(text=f"✓ {info['size']}")


def main():
    if sys.platform == "win32":
        try:
            from ctypes import windll

            windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
    root = tk.Tk()
    _set_icon(root)
    App(root)
    root.mainloop()


def _set_icon(root: tk.Tk):
    """窗口/任务栏图标：源码运行时读同目录 icon.png，打包后读 _internal。"""
    for cand in (
        os.path.join(BASE_DIR, "icon.png"),
        os.path.join(getattr(sys, "_MEIPASS", BASE_DIR), "icon.png"),
    ):
        if os.path.exists(cand):
            try:
                img = tk.PhotoImage(file=cand)
                root.iconphoto(True, img)
                root._icon_ref = img  # 防止被 GC
                return
            except Exception:
                pass


if __name__ == "__main__":
    main()
