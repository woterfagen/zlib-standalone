# -*- coding: utf-8 -*-
"""Z-Library 独立客户端 —— 核心网络层。

从 DSH 插件 zlib-assistant-dsh（zlib_eapi.py）抽离、补齐并解耦：
  * 保留全部 eapi 端点 / cookie 登录态 / mojibake 修复 / 文件名清洗 / 错误分类
  * 新增：邮箱+密码换取 remix 凭证（并从 Set-Cookie 兜底捞 key）
  * 新增：域名存活探测（先探活再登录，避免每个域名都撞一次 login 风控）
  * 新增：流式下载 + 进度回调（大文件不再一次性读进内存）
  * 新增：断点安全（先写 .part 再改名）、重名自动加序号

端点（域名前缀 https://{domain}）：
    POST /eapi/user/login              email+password -> remix 凭证
    GET  /eapi/user/profile            remix id/key 验证登录态 + 额度
    POST /eapi/book/search             message / limit / languages[] / extensions[]
    GET  /eapi/book/{id}/{hash}/file   返回 file.downloadLink，再 GET 该直链
"""

from __future__ import annotations

import html
import json
import logging
import os
import re
import socket
import time
import uuid
from dataclasses import dataclass
from typing import Callable, Optional

import requests

try:
    import urllib3

    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
except Exception:  # pragma: no cover
    pass

logger = logging.getLogger("zlib-app")

EP_LOGIN = "/eapi/user/login"
EP_PROFILE = "/eapi/user/profile"
EP_SEARCH = "/eapi/book/search"
EP_FILE = "/eapi/book/{book_id}/{hash_id}/file"

# 中文网络环境下主域常被污染，按顺序回退（与插件保持同一份镜像表）
DEFAULT_DOMAINS = (
    "lexlib.tw",
    "librella.tw",
    "bookabooki.fi",
    "lexlib.fi",
    "z-library.sk",
)

DEFAULT_HEADERS = {
    "Content-Type": "application/x-www-form-urlencoded",
    "Accept": "application/json, text/plain, */*",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
}


# --------------------------------------------------------------------------- #
# 错误类型
# --------------------------------------------------------------------------- #
class ZlibError(Exception):
    """统一异常。category: network_error / rate_limited / auth_failed /
    quota_exhausted / domain_invalid / api_error"""

    def __init__(self, category: str, message: str, detail: str = ""):
        super().__init__(message)
        self.category = category
        self.message = message
        self.detail = detail

    def __str__(self) -> str:
        return f"[{self.category}] {self.message}"


def _is_rate_limited(text: str) -> bool:
    return "Too many requests" in text or "#ipd3" in text or "Err #" in text


CHALLENGE_MARKERS = (
    "just a moment",
    "__cf_chl",
    "cf-browser-verification",
    "cf-challenge",
    "checking your browser",
    "attention required",
    "verify you are human",
    "cf_chl_opt",
)


def _is_cf_challenge(text: str, headers=None) -> bool:
    low = (text or "").lower()
    if headers is not None:
        try:
            if (headers.get("cf-mitigated") or "").lower() == "challenge":
                return True
            if (headers.get("x-cf-chl-bypass") or ""):
                return True
        except Exception:
            pass
    if any(m in low for m in CHALLENGE_MARKERS):
        return True
    return "<html" in low and "challenge" in low


# --------------------------------------------------------------------------- #
# 文本 / 文件名工具
# --------------------------------------------------------------------------- #
def fix_mojibake(text: str) -> str:
    """修复服务端双重编码（Frédéric -> FrÃ©dÃ©ric）。中文原样返回。"""
    try:
        return text.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return text


def fix_mojibake_recursive(obj):
    if isinstance(obj, str):
        return fix_mojibake(obj)
    if isinstance(obj, list):
        return [fix_mojibake_recursive(i) for i in obj]
    if isinstance(obj, dict):
        return {k: fix_mojibake_recursive(v) for k, v in obj.items()}
    return obj


def sanitize_filename(filename: str, limit: int = 120) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", filename or "").strip(" .")
    if len(cleaned) > limit:
        cleaned = cleaned[:limit].rstrip(" .")
    return cleaned or "book"


def normalize_domain(domain: str) -> str:
    d = (domain or "").strip()
    for prefix in ("https://", "http://"):
        if d.lower().startswith(prefix):
            d = d[len(prefix):]
            break
    return d.strip("/")


def domain_candidates(domain: str = "") -> list[str]:
    ordered, seen = [], set()
    for d in ([domain] if domain else []) + list(DEFAULT_DOMAINS):
        d = normalize_domain(d)
        if d and d not in seen:
            seen.add(d)
            ordered.append(d)
    return ordered


def _proxies(proxy: str):
    return {"http": proxy, "https": proxy} if proxy else None


def _clean_server_message(raw: str) -> str:
    """把 Z-Library 的 HTML 提示语压成纯文本（它会在文案里塞 <span style=...>）。"""
    if not raw:
        return ""
    text = re.sub(r"<[^>]+>", " ", raw)
    text = html.unescape(text)
    text = text.replace("\xa0", " ")
    return re.sub(r"\s+", " ", text).strip()


def _friendly_disallow(raw: str) -> str:
    """从拒绝下载的文案里提炼出一句中文结论；提炼不出来就回原话。"""
    text = _clean_server_message(raw)
    low = text.lower()
    if not text:
        return "Z-Library 拒绝提供下载直链"
    m_limit = re.search(r"daily limit\s+(\d+)\s*downloads", low)
    m_wait = re.search(r"wait\s+(\d+)\s*hours?(?:\s*(\d+)\s*minutes?)?", low)
    if m_limit or m_wait:
        parts = []
        if m_limit:
            parts.append(f"今日 {m_limit.group(1)} 本额度已用完")
        else:
            parts.append("账号额度已用完")
        if m_wait:
            wait = f"{m_wait.group(1)} 小时"
            if m_wait.group(2):
                wait += f" {m_wait.group(2)} 分钟"
            parts.append(f"约 {wait} 后重置")
        parts.append("（Z-Library 原文：" + text[:80] + "）")
        return "，".join(parts[:2]) + parts[2]
    return text[:200]


def ensure_writable_dir(path: str) -> None:
    """确认目录存在且真的能落盘：建目录 -> 写探针文件 -> 删掉。

    只靠 os.makedirs 判断不够——目录存在但被安全软件/权限策略挡住时，
    makedirs 成功、真正写文件才报 Permission denied。失败抛 ZlibError，
    message 里带系统原因，detail 带 winerror/errno。

    探针文件名用 uuid：并发下载时多个线程同时探活，同名会互相删对方的探针，
    表现为莫名其妙的「系统找不到指定的文件」。
    """
    if not (path or "").strip():
        raise ZlibError("api_error", "保存目录为空")
    try:
        os.makedirs(path, exist_ok=True)
    except OSError as e:
        raise ZlibError("api_error",
                        f"无法创建保存目录「{path}」（{e.strerror or e}）", str(e))
    probe = os.path.join(path, f".zlib_probe_{uuid.uuid4().hex[:12]}")
    try:
        with open(probe, "wb") as f:
            f.write(b"ok")
        os.remove(probe)
    except OSError as e:
        raise ZlibError("api_error",
                        f"保存目录「{path}」不可写（{e.strerror or e}）",
                        f"errno={e.errno} winerror={getattr(e, 'winerror', None)}")


def pick_writable_dir(candidates) -> tuple[str, list[str]]:
    """依次试用候选目录，返回 (第一个可写的, 失败原因列表)。全不可写时返回 ("", 原因)。"""
    failures = []
    for path in candidates:
        if not path:
            continue
        try:
            ensure_writable_dir(path)
            return path, failures
        except ZlibError as e:
            failures.append(f"{path}: {e.message}")
    return "", failures


# --------------------------------------------------------------------------- #
# 账号
# --------------------------------------------------------------------------- #
@dataclass
class Account:
    name: str = "default"
    email: str = ""
    password: str = ""
    remix_userid: str = ""
    remix_userkey: str = ""
    logged_in: bool = False
    downloads_today: int = 0
    downloads_limit: int = 0       # 0 = 尚未从服务器拿到（不要用假默认值 10 冒充）
    last_error: str = ""
    domain: str = ""

    @property
    def downloads_left(self) -> int:
        if self.downloads_limit <= 0:
            return 0
        return max(0, self.downloads_limit - self.downloads_today)


# --------------------------------------------------------------------------- #
# 客户端
# --------------------------------------------------------------------------- #
class ZlibClient:
    """Z-Library eAPI 同步客户端。一次实例复用一个 requests.Session。"""

    def __init__(
        self,
        remix_userid: str = "",
        remix_userkey: str = "",
        email: str = "",
        password: str = "",
        domain: str = "z-library.sk",
        proxy: str = "",
        timeout: float = 30.0,
        extra_cookies: Optional[dict] = None,
    ):
        self.account = Account(
            email=email,
            password=password,
            remix_userid=str(remix_userid or ""),
            remix_userkey=str(remix_userkey or ""),
            domain=normalize_domain(domain),
        )
        self.domain = normalize_domain(domain)
        self.proxy = proxy or None
        self.timeout = timeout
        # 额外 Cookie：浏览器里拿到的 cf_clearance 等，原样带到每个请求上
        self.extra_cookies = {k: v for k, v in (extra_cookies or {}).items() if v}
        self.session = requests.Session()
        self.session.headers.update(DEFAULT_HEADERS)
        if self.proxy:
            self.session.proxies.update({"https": self.proxy, "http": self.proxy})
        self.book_cache: dict[int, dict] = {}

    # ---------- 基础 ---------- #
    def _base_url(self) -> str:
        return f"https://{self.domain}"

    def _apply_cookies(self, account: Optional[Account] = None):
        acc = account or self.account
        jar = {"siteLanguageV2": "en", "remix_userid": "", "remix_userkey": ""}
        if acc.remix_userid and acc.remix_userkey:
            jar["remix_userid"] = acc.remix_userid
            jar["remix_userkey"] = acc.remix_userkey
        jar.update(self.extra_cookies)
        self.session.cookies.update(jar)

    def request_json(
        self,
        method: str,
        path: str,
        *,
        data: Optional[dict] = None,
        params: Optional[dict] = None,
        account: Optional[Account] = None,
        timeout: Optional[float] = None,
    ) -> dict:
        self._apply_cookies(account)
        url = self._base_url() + path
        # 5xx 是服务端瞬时故障（lexlib.tw 时不时抽风），重试两次而不是直接判域名失效
        resp = None
        text = ""
        for attempt in range(3):
            try:
                resp = self.session.request(
                    method,
                    url,
                    data=data,
                    params=params,
                    timeout=timeout or self.timeout,
                    verify=False if self.proxy else True,
                )
                text = resp.content.decode("utf-8", errors="replace")
            except requests.RequestException as e:
                raise ZlibError("network_error", "网络异常（连接失败或超时）",
                                f"{type(e).__name__}: {e}")
            if resp.status_code >= 500 and attempt < 2:
                time.sleep(1.0 + attempt)
                continue
            break

        if resp.status_code == 404:
            raise ZlibError("domain_invalid",
                            f"域名 {self.domain} 接口 404，可能已失效", text[:200])
        if resp.status_code >= 500:
            raise ZlibError("network_error",
                            f"服务器瞬时故障（HTTP {resp.status_code}，已重试 2 次），"
                            f"稍后重试即可", text[:200])
        if resp.status_code == 429:
            # 服务端限流（实测响应体为空，只能按状态码判）
            ra = getattr(resp, "headers", {}).get("Retry-After") or ""
            raise ZlibError(
                "rate_limited",
                "当前 IP 被 Z-Library 限流（HTTP 429），搜索/登录端点暂时不可用；"
                "稍后重试，或换网络 / 配一个代理节点" + (f"（Retry-After={ra}）" if ra else ""),
                f"HTTP 429 body={text[:200]!r}",
            )
        if _is_cf_challenge(text, getattr(resp, "headers", None)):
            raise ZlibError(
                "challenge",
                f"域名 {self.domain} 返回了 Cloudflare 人机验证页（不是账号问题）；"
                f"换一个镜像/代理，或把浏览器的 cf_clearance Cookie 带进来",
                text[:200])
        if _is_rate_limited(text):
            raise ZlibError("rate_limited",
                            "当前 IP 被 Z-Library 限流（#ipd3），稍后再试或更换代理节点",
                            text[:200])
        try:
            return fix_mojibake_recursive(json.loads(text))
        except json.JSONDecodeError:
            raise ZlibError("api_error", "Z-Library 返回了无法解析的内容", text[:200])

    # ---------- 登录 ---------- #
    @staticmethod
    def _quota_from_user(user: dict):
        """从 profile/login 的 user 字典里取 (今日已用, 每日上限)。

        返回 None 表示响应里没带这个字段。兼容不同镜像/接口版本的字段名与嵌套位置，
        并且绝不把缺失值兜底成 10（历史上 10 的硬编码会让 20 次上限的账号也显示 10）。
        """
        if not isinstance(user, dict):
            return None, None
        containers = [user]
        for k in ("quota", "limits", "download", "downloads"):
            v = user.get(k)
            if isinstance(v, dict):
                containers.append(v)
        today = None
        limit = None
        for c in containers:
            if today is None:
                for k in ("downloads_today", "download_today", "today_downloads",
                          "daily_downloads_today", "downloads_used"):
                    v = c.get(k)
                    if v is not None:
                        try:
                            today = int(v)
                            break
                        except (TypeError, ValueError):
                            pass
            if limit is None:
                for k in ("downloads_limit", "download_limit", "daily_download_limit",
                          "daily_limit", "downloads_per_day"):
                    v = c.get(k)
                    if v is not None:
                        try:
                            n = int(v)
                            if n > 0:
                                limit = n
                                break
                        except (TypeError, ValueError):
                            pass
        return today, limit

    def _apply_login_response(self, resp: dict):
        if not resp.get("success"):
            raise ZlibError("auth_failed",
                            f"登录失败：{resp.get('error') or '邮箱或密码不正确'}",
                            json.dumps(resp, ensure_ascii=False)[:200])
        user = resp.get("user") or {}
        acc = self.account
        acc.email = user.get("email", acc.email) or acc.email
        acc.remix_userid = str(user.get("id", acc.remix_userid) or acc.remix_userid)
        acc.remix_userkey = str(user.get("remix_userkey", acc.remix_userkey) or acc.remix_userkey)
        # 兜底：部分版本把凭证只放在 Set-Cookie 里
        if not acc.remix_userkey:
            jar = self.session.cookies.get_dict()
            acc.remix_userid = jar.get("remix_userid", acc.remix_userid)
            acc.remix_userkey = jar.get("remix_userkey", acc.remix_userkey)
        today, limit = self._quota_from_user(user)
        if today is not None:
            acc.downloads_today = max(0, today)
        if limit is not None:
            acc.downloads_limit = limit
        acc.logged_in = True
        acc.last_error = ""
        acc.domain = self.domain

    def login_with_password(self) -> Account:
        """邮箱 + 密码登录取 remix 凭证。login 端点风控较严，失败会明确分类。"""
        acc = self.account
        if not (acc.email and acc.password):
            raise ZlibError("auth_failed", "缺少邮箱或密码")
        try:
            resp = self.request_json(
                "POST", EP_LOGIN,
                data={"email": acc.email, "password": acc.password},
                account=acc,
            )
        except ZlibError as e:
            if e.category == "rate_limited":
                raise ZlibError(
                    "rate_limited",
                    "登录端点被限流。可在下方填 remix_userid / remix_userkey 走 profile 验证，"
                    "或更换代理后再试",
                )
            raise
        self._apply_login_response(resp)
        # login 响应里个别镜像不带 downloads_limit；以 profile 为准再拉一次
        try:
            prof = self.request_json("GET", EP_PROFILE, account=acc)
            self._apply_login_response(prof)
        except ZlibError as e:
            logger.warning("登录后拉取 profile 失败，沿用登录响应里的额度：%s", e.message)
        return acc

    def login_with_remix(self) -> Account:
        """用 cookie 里的 remix_userid + remix_userkey 验证登录态（几乎不受登录风控）。"""
        acc = self.account
        if not (acc.remix_userid and acc.remix_userkey):
            raise ZlibError("auth_failed", "缺少 remix_userid / remix_userkey")
        resp = self.request_json("GET", EP_PROFILE, account=acc)
        self._apply_login_response(resp)
        return acc

    def login(self) -> Account:
        """remix 凭证优先，否则邮箱密码；两者都没有则报错。"""
        acc = self.account
        if acc.remix_userid and acc.remix_userkey:
            return self.login_with_remix()
        if acc.email and acc.password:
            return self.login_with_password()
        raise ZlibError("auth_failed",
                        "缺少凭据：需邮箱+密码，或 remix_userid + remix_userkey")

    def refresh_status(self) -> dict:
        """重新拉 profile，拿到服务器侧最新的今日用量。
        eAPI 被限流/挑战/断面时，改用本机浏览器会话（带同一套 Cookie）查 profile。"""
        if not (self.account.remix_userid and self.account.remix_userkey):
            raise ZlibError("auth_failed", "尚未登录，无法刷新额度")
        try:
            resp = self.request_json("GET", EP_PROFILE, account=self.account)
            self._apply_login_response(resp)
            return self.get_status()
        except ZlibError as e:
            if e.category not in ("network_error", "challenge", "rate_limited", "api_error"):
                raise
            try:
                payload = self._browser_profile(self.domain)
            except Exception as be:
                raise ZlibError(e.category,
                                f"{e.message}；浏览器查额度也未成功：{be}", e.detail)
            self._apply_login_response(payload)
            host = str(payload.get("_browser_host") or "")
            if host:
                self.domain = host
                self.account.domain = host
            logger.info("额度刷新改用浏览器会话（%s）", host or self.domain)
            return self.get_status()

    def _browser_profile(self, host: str = "") -> dict:
        """经本机浏览器页面上下文 GET /eapi/user/profile（带 cf_clearance/remix Cookie）。"""
        import zl_browser
        zl_browser.set_credentials(self.account.remix_userid, self.account.remix_userkey)
        return zl_browser.browser_profile(host or "")

    # ---------- 搜索 ---------- #
    def search(
        self,
        message: str,
        limit: int = 10,
        language: str = "",
        extension: str = "",
        year_from: str = "",
        year_to: str = "",
    ) -> list[dict]:
        if not self.account.logged_in:
            try:
                self.login()
            except ZlibError:
                pass  # 匿名兜底，部分镜像允许
        data: dict = {"message": message, "limit": max(1, int(limit))}
        if language:
            data["languages[]"] = language
        if extension:
            data["extensions[]"] = extension
        if year_from:
            data["yearFrom"] = year_from
        if year_to:
            data["yearTo"] = year_to
        # 500 条结果响应体很大，实测要 20~40 秒，单独放宽超时
        try:
            resp = self.request_json("POST", EP_SEARCH, data=data,
                                     timeout=max(self.timeout, 90.0))
            if not resp.get("success"):
                raise ZlibError("api_error", "搜索失败",
                                json.dumps(resp, ensure_ascii=False)[:200])
        except ZlibError as e:
            # eAPI 搜索被限流/拒绝/返回非 JSON（HTTP 429、502、挑战页…）时，
            # 回退到本机 Chrome/Edge 打开网页版搜索结果页（真实浏览器能通过挑战）。
            if e.category in ("rate_limited", "api_error", "challenge", "network_error"):
                try:
                    return self._search_via_browser(
                        message, limit=limit, language=language, extension=extension,
                        year_from=year_from, year_to=year_to)
                except Exception as be:
                    raise ZlibError(
                        e.category,
                        f"{e.message}；浏览器网页搜索也未成功：{be}",
                        e.detail)
            raise
        books = resp.get("books") or []
        for b in books:
            try:
                self.book_cache[int(b["id"])] = b
            except (KeyError, TypeError, ValueError):
                continue
        return books

    def _search_via_browser(
        self,
        message: str,
        limit: int = 10,
        language: str = "",
        extension: str = "",
        year_from: str = "",
        year_to: str = "",
    ) -> list[dict]:
        """eAPI 搜索受限时的回退：用本机浏览器打开 Z-Library 网页版搜索结果页。"""
        import zl_browser

        zl_browser.set_credentials(self.account.remix_userid, self.account.remix_userkey)
        books = zl_browser.search_books(
            message, limit=limit, language=language, extension=extension,
            year_from=year_from, year_to=year_to)
        for b in books:
            try:
                self.book_cache[int(b["id"])] = b
            except (KeyError, TypeError, ValueError):
                continue
        return books

    # ---------- 下载 ---------- #
    def get_download_link(self, book: dict) -> tuple[str, str, str]:
        book_id, hash_id = book.get("id"), book.get("hash")
        if not book_id or not hash_id:
            raise ZlibError("api_error", "书籍缺少 id/hash，无法下载", str(book)[:200])
        resp = self.request_json(
            "GET", EP_FILE.format(book_id=book_id, hash_id=hash_id))
        file_info = resp.get("file") or {}

        # Z-Library 拒绝下载时依然返回 success:1，靠 allowDownload + 一句提示语表达原因
        # （典型：当天/当小时额度用完 —— "Hey, thank you for being such an active user..."）
        if file_info.get("allowDownload") is False or not file_info.get("downloadLink"):
            msg = (file_info.get("disallowDownloadMessage") or "").strip()
            detail = json.dumps(resp, ensure_ascii=False)[:400]
            friendly = _friendly_disallow(msg)
            category = ("quota_exhausted"
                        if (file_info.get("allowDownload") is False or msg)
                        else "api_error")
            raise ZlibError(category, friendly, detail)

        ext = (file_info.get("extension") or "bin").lstrip(".")
        description = file_info.get("description") or ""
        name = description.split(" (")[0].strip() or f"book_{book_id}"
        name = sanitize_filename(name)
        if not name.lower().endswith("." + ext.lower()):
            name = f"{name}.{ext}"
        return file_info["downloadLink"], name, ext

    def download_to(
        self,
        book: dict,
        save_dir: str,
        progress: Optional[Callable[[int, int], None]] = None,
        chunk_size: int = 262144,
        cancel: Optional[Callable[[], bool]] = None,
    ) -> dict:
        """流式下载到 save_dir。progress(已下载字节, 总字节/0)。

        顺序很重要：**先做可写自检，再取直链**。额度是真正开始传文件才扣，但目录不可写
        会白跑一趟（还留下半截 .part），所以写前先验。

        cancel：返回 True 时立刻中断，并把写了一半的 .part 删掉（用户按「停止」时用）。
        """
        if not self.account.logged_in:
            self.login()
        ensure_writable_dir(save_dir)
        if book.get("_via_browser"):
            # 这条结果来自网页搜索：它的 hash 与 eAPI 口径对不上，/file 直链接不出来，
            # 改由本机浏览器打开详情页→原生下载（/dl/<token>）。
            return self._download_via_browser(book, save_dir, progress=progress, cancel=cancel)
        # 取直链：镜像偶发 502/限流，重试几次（并发下载时更容易撞上）
        last_err: Optional[ZlibError] = None
        url = filename = ext = ""
        for attempt in range(3):
            if cancel and cancel():
                raise ZlibError("aborted", "已停止")
            try:
                url, filename, ext = self.get_download_link(book)
                break
            except ZlibError as e:
                last_err = e
                if e.category in ("quota_exhausted", "auth_failed", "challenge"):
                    raise
                if attempt < 2:
                    time.sleep(1.5 + attempt * 1.5)
                    continue
                raise
        if not url:
            raise last_err or ZlibError("network_error", "取下载直链失败")

        target = os.path.join(save_dir, filename)
        stem, suffix = os.path.splitext(filename)
        n = 2
        while os.path.exists(target):
            target = os.path.join(save_dir, f"{stem} ({n}){suffix}")
            n += 1
        part = target + ".part"

        try:
            with self.session.get(url, stream=True, timeout=self.timeout,
                                  verify=False if self.proxy else True) as r:
                if r.status_code != 200:
                    raise ZlibError("api_error", f"下载失败（HTTP {r.status_code}）",
                                    url[:200])
                total = int(r.headers.get("Content-Length") or 0)
                done = 0
                t0 = time.time()
                with open(part, "wb") as f:
                    for chunk in r.iter_content(chunk_size=chunk_size):
                        if cancel and cancel():
                            raise ZlibError("aborted", "已停止（未完成的文件已删除）")
                        if not chunk:
                            continue
                        f.write(chunk)
                        done += len(chunk)
                        if progress:
                            progress(done, total)
                        # 链接过期会返回一坨 JSON/HTML 而非文件
                        if done <= len(chunk) and chunk[:1] in (b"{", b"<"):
                            raise ZlibError("api_error", "直链返回的不是文件（可能已过期）",
                                            chunk[:120].decode("utf-8", "replace"))
            if done == 0:
                raise ZlibError("api_error", "下载到的文件为空", url[:200])
            os.replace(part, target)
        except requests.RequestException as e:
            if os.path.exists(part):
                try:
                    os.remove(part)
                except OSError:
                    pass
            raise ZlibError("network_error", "下载网络异常",
                            f"{type(e).__name__}: {e}")
        except ZlibError:
            if os.path.exists(part):
                try:
                    os.remove(part)
                except OSError:
                    pass
            raise
        except OSError as e:
            # 注意：不能挪到 requests.RequestException 之前——后者是 IOError 子类
            if os.path.exists(part):
                try:
                    os.remove(part)
                except OSError:
                    pass
            raise ZlibError("api_error", f"写文件失败（{e.strerror or e}）",
                            f"{save_dir} / {target}")

        self.account.downloads_today += 1
        return {
            "path": target,
            "filename": os.path.basename(target),
            "size_bytes": done,
            "size": f"{done / 1024 / 1024:.1f} MB",
            "seconds": round(time.time() - t0, 1),
            "downloads_today": self.account.downloads_today,
            "downloads_left": self.account.downloads_left,
            "book": {
                "id": book.get("id"),
                "title": book.get("title"),
                "author": book.get("author"),
            },
        }

    def _download_via_browser(self, book: dict, save_dir: str, progress=None,
                              cancel=None) -> dict:
        """用本机浏览器原生下载一条网页搜索结果（详见 zl_browser.download_book）。"""
        import zl_browser
        zl_browser.set_credentials(self.account.remix_userid, self.account.remix_userkey)
        try:
            info = zl_browser.download_book(book, save_dir, progress=progress, cancel=cancel)
        except zl_browser.DownloadCancelled:
            raise ZlibError("aborted", "已停止（未完成的文件已删除）")
        except zl_browser.BrowserSearchError as e:
            raise ZlibError("api_error", f"浏览器下载失败：{e}")
        self.account.downloads_today += 1
        size = int(info.get("size_bytes") or 0)
        logger.info("浏览器下载完成：%s（%s）", info.get("filename"), info.get("seconds"))
        return {
            "path": info["path"],
            "filename": info["filename"],
            "size_bytes": size,
            "size": f"{size / 1024 / 1024:.1f} MB",
            "seconds": info.get("seconds", 0),
            "downloads_today": self.account.downloads_today,
            "downloads_left": self.account.downloads_left,
            "book": {
                "id": book.get("id"),
                "title": book.get("title"),
                "author": book.get("author"),
            },
        }

    # ---------- 状态 ---------- #
    def get_status(self) -> dict:
        acc = self.account
        return {
            "logged_in": acc.logged_in,
            "email": acc.email,
            "domain": self.domain,
            "has_remix_key": bool(acc.remix_userid and acc.remix_userkey),
            "downloads_today": acc.downloads_today,
            "downloads_limit": acc.downloads_limit,
            "downloads_left": acc.downloads_left,
        }

    def close(self):
        try:
            self.session.close()
        except Exception:
            pass

    def clone(self) -> "ZlibClient":
        """复制一个同凭证、同域名、同 Cookie 的独立会话——并发下载时每个线程一个，
        避免共用 requests.Session（它并非线程安全）。"""
        c = ZlibClient(
            remix_userid=self.account.remix_userid,
            remix_userkey=self.account.remix_userkey,
            domain=self.domain,
            proxy=self.proxy or "",
            timeout=self.timeout,
            extra_cookies=dict(self.extra_cookies),
        )
        c.account.email = self.account.email
        c.account.logged_in = self.account.logged_in
        c.account.downloads_today = self.account.downloads_today
        c.account.downloads_limit = self.account.downloads_limit
        c.book_cache = self.book_cache
        return c

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


# --------------------------------------------------------------------------- #
# 域名探活 + 连接
# --------------------------------------------------------------------------- #
KIND_LABELS = {
    "ok": "可用",
    "dns": "DNS 解析失败（域名被污染/本机断网）",
    "timeout": "连接超时（端口不通，多半是网络/代理问题）",
    "connect": "连接被拒或被重置（GFW/防火墙/代理未启动）",
    "tls": "TLS 握手失败（证书被劫持或中间设备干扰）",
    "challenge": "要求人机验证（Cloudflare 挑战页）",
    "http5xx": "服务器 5xx",
    "http4xx": "服务器 4xx（非挑战页）",
    "bad_json": "返回的不是 JSON（可能被劫持）",
}


def probe_domain_detail(domain: str, proxy: str = "", timeout: float = 4.0) -> dict:
    """给单个镜像做体检，返回精确失败形态，而不是一个笼统的 False。

    返回 {domain, ok, kind, detail, status, ip}
    kind 见 KIND_LABELS：dns / timeout / connect / tls / challenge / http5xx / http4xx / bad_json / ok
    """
    d = normalize_domain(domain)
    url = f"https://{d}{EP_PROFILE}"
    out = {"domain": d, "ok": False, "kind": "", "detail": "", "status": None, "ip": ""}

    # 先单独判 DNS：被污染时解析会立即失败，和"端口不通"是两种不同的病
    try:
        out["ip"] = socket.gethostbyname(d)
    except OSError as e:
        out.update(kind="dns", detail=f"{type(e).__name__}: {e}")
        return out

    try:
        r = requests.get(url, headers=DEFAULT_HEADERS, timeout=timeout,
                         proxies=_proxies(proxy),
                         verify=False if proxy else True,
                         allow_redirects=False)
        text = r.content.decode("utf-8", "replace")
        out["status"] = r.status_code
    except requests.exceptions.Timeout as e:
        out.update(kind="timeout", detail=type(e).__name__)
        return out
    except requests.exceptions.SSLError as e:
        out.update(kind="tls", detail=str(e)[:120])
        return out
    except requests.exceptions.ConnectionError as e:
        out.update(kind="connect", detail=str(e)[:120])
        return out
    except requests.RequestException as e:
        out.update(kind="connect", detail=f"{type(e).__name__}: {e}"[:120])
        return out

    if _is_cf_challenge(text, r.headers):
        out.update(kind="challenge",
                   detail=f"HTTP {r.status_code}，cf-mitigated={r.headers.get('cf-mitigated', '-')}")
        return out
    if r.status_code >= 500:
        out.update(kind="http5xx", detail=f"HTTP {r.status_code}")
        return out
    # 未登录时 profile 返回 400 + {"success":0,"error":"Please login"}，这是健康的
    if text.strip().startswith("{"):
        out.update(kind="ok", ok=True,
                   detail=f"HTTP {r.status_code}，匿名 profile 正常")
        return out
    out.update(kind="http4xx" if 400 <= r.status_code < 500 else "bad_json",
               detail=f"HTTP {r.status_code}，body={text[:60]!r}")
    return out


def probe_domain(domain: str, proxy: str = "", timeout: float = 4.0) -> bool:
    """兼容旧接口：只关心能不能用。"""
    return probe_domain_detail(domain, proxy, timeout)["ok"]


def connect(
    email: str = "",
    password: str = "",
    remix_userid: str = "",
    remix_userkey: str = "",
    domain: str = "",
    proxy: str = "",
    log: Optional[Callable[[str], None]] = None,
    timeout: float = 30.0,
    extra_cookies: Optional[dict] = None,
    skip: Optional[set] = None,
) -> ZlibClient:
    """探测可用域名 -> 建立客户端 -> 完成登录。返回已登录的 ZlibClient。

    认证类错误直接抛（换域名没有意义）；网络/挑战类错误继续换下一个镜像，
    最后把所有镜像的**具体失败形态**汇总成一条错误，方便对症下药。
    """
    say = log or (lambda _m: None)
    skip = set(skip or ())
    cands = [d for d in domain_candidates(domain) if d not in skip]
    if not cands:
        raise ZlibError("network_error", "没有可用的 Z-Library 域名（候选被全部跳过）")

    last_error: Optional[ZlibError] = None
    reasons: list[str] = []
    challenged: list[str] = []
    for cand in cands:
        # 逐个探活 + 登录：命中即用，绝不预先探测全部镜像（死域会拖几十秒）
        info = probe_domain_detail(cand, proxy, timeout=4.0)
        if not info["ok"]:
            label = KIND_LABELS.get(info["kind"], info["kind"])
            say(f"跳过 {cand} · {label}｜{info['detail']}")
            reasons.append(f"{cand}: {label}")
            if info["kind"] == "challenge":
                challenged.append(cand)
            continue
        say(f"尝试域名 {cand} ...")
        client = ZlibClient(
            remix_userid=remix_userid, remix_userkey=remix_userkey,
            email=email, password=password, domain=cand,
            proxy=proxy, timeout=timeout, extra_cookies=extra_cookies,
        )
        try:
            client.login()
            lim = client.account.downloads_limit
            say(f"域名 {cand} 登录成功（今日 {client.account.downloads_today}/"
                f"{lim if lim > 0 else '未知'}）")
            return client
        except ZlibError as e:
            client.close()
            last_error = e
            if e.category == "auth_failed":
                raise
            if e.category == "rate_limited":
                say(f"域名 {cand} 登录端点被限流，后续改用浏览器会话")
                reasons.append(f"{cand}: 登录端点限流")
                continue
            if e.category == "challenge":
                challenged.append(cand)
            say(f"域名 {cand} 不可用：{e.message}")
            reasons.append(f"{cand}: {e.message}")
            continue

    # 所有 eAPI 路径都不通/受限（挑战、限流、返回非 JSON、断网）：改用本机浏览器的
    # 网页会话登录——remix 凭证走页面内 profile；只有邮箱密码时在页面里请求登录接口。
    browser_error = ""
    if remix_userid and remix_userkey:
        try:
            say("eAPI 不可用，改用浏览器会话（remix 凭证）...")
            import zl_browser
            zl_browser.set_credentials(remix_userid, remix_userkey)
            payload = zl_browser.browser_profile()
            host = str(payload.get("_browser_host") or "en.librella.tw")
            client = ZlibClient(remix_userid=remix_userid, remix_userkey=remix_userkey,
                                email=email, password=password, domain=host,
                                proxy=proxy, timeout=timeout, extra_cookies=extra_cookies)
            client._apply_login_response(payload)
            client._browser_login = True
            lim = client.account.downloads_limit
            say(f"浏览器会话登录成功（{host}，今日 {client.account.downloads_today}/"
                f"{lim if lim > 0 else '未知'}）")
            return client
        except Exception as be:
            browser_error = str(be)
            say(f"浏览器会话（remix）也未成功：{be}")
    if email and password:
        try:
            say("eAPI 不可用，改用浏览器页面登录（邮箱+密码）...")
            import zl_browser
            payload = zl_browser.browser_login(email, password)
            host = str(payload.get("_browser_host") or "en.librella.tw")
            cookies = payload.get("cookies") or {}
            rid = str(cookies.get("remix_userid") or "")
            rkey = str(cookies.get("remix_userkey") or "")
            if not (rid and rkey):
                u = payload.get("user") or {}
                rid = str(u.get("id") or "")
                rkey = str(u.get("remix_userkey") or "")
            if not (rid and rkey):
                raise RuntimeError("浏览器登录成功但未拿到 remix 凭证")
            client = ZlibClient(remix_userid=rid, remix_userkey=rkey,
                                email=email, password=password, domain=host,
                                proxy=proxy, timeout=timeout, extra_cookies=extra_cookies)
            client._apply_login_response(payload)
            client._browser_login = True
            lim = client.account.downloads_limit
            say(f"浏览器登录成功（{host}，今日 {client.account.downloads_today}/"
                f"{lim if lim > 0 else '未知'}）")
            return client
        except Exception as be:
            browser_error = str(be)
            say(f"浏览器页面登录也未成功：{be}")
    if browser_error:
        reasons.append("浏览器会话: " + browser_error)

    if challenged:
        raise ZlibError(
            "challenge",
            "镜像要求人机验证（Cloudflare 挑战页）：" + "、".join(challenged)
            + "。这不是账号问题——换代理节点（住宅 IP 最稳），或用浏览器登录后把整串 Cookie"
              "（含 cf_clearance）粘进程序。",
            "；".join(reasons))
    if last_error:
        last_error.detail = "；".join(reasons) or last_error.detail
        raise last_error
    raise ZlibError("network_error",
                    "所有镜像都不可达：" + "；".join(reasons) if reasons else
                    "没有可用的 Z-Library 域名",
                    "；".join(reasons))


def probe_all(domain: str = "", proxy: str = "", timeout: float = 6.0) -> list[dict]:
    """镜像体检：把所有候选域名过一遍，返回明细（不消耗任何额度）。"""
    return [probe_domain_detail(d, proxy, timeout) for d in domain_candidates(domain)]


LANGUAGE_CHOICES = [
    ("不限", ""),
    ("英语", "english"),
    ("中文", "chinese"),
    ("法语", "french"),
    ("德语", "german"),
    ("意大利语", "italian"),
    ("西班牙语", "spanish"),
    ("俄语", "russian"),
    ("日语", "japanese"),
]

EXTENSION_CHOICES = [
    ("不限", ""),
    ("PDF", "pdf"),
    ("EPUB", "epub"),
    ("MOBI", "mobi"),
    ("AZW3", "azw3"),
    ("DJVU", "djvu"),
    ("TXT", "txt"),
]
