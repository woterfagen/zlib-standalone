# -*- coding: utf-8 -*-
"""浏览器辅助搜索 + 下载（只依赖标准库）。

背景：Z-Library 的 eAPI 搜索/下载对部分 IP 或时段会返回 HTTP 429、502 或
挑战页，而真实浏览器打开网页版（搜索页 / 图书页）可以正常使用。本模块启动
一个**独立 user-data-dir 的本机 Chrome/Edge**（窗口放在屏幕外），通过 CDP
完成：

  * 网页搜索：/s/<关键词> → 提取 <z-bookcard> 书目数据，与 eAPI 搜索同构；
  * 网页下载：打开图书详情页拿到 /dl/<token>，用浏览器原生下载落到临时
    目录（Browser.setDownloadBehavior），完成后移动成目标文件名；
  * 额度查询：在页面内 fetch /eapi/user/profile，作为 eAPI 失败时的回退。

要点：
  * 不依赖 websocket-client / selenium / playwright，只用标准库。
  * 浏览器进程常驻并在多次操作间复用，进程退出时自动关闭。
  * CDP 调用都在同一把锁内串行执行（浏览器辅助下载天然串行）。
"""

from __future__ import annotations

import atexit
import base64
import json
import logging
import os
import re
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from urllib.parse import urlsplit

logger = logging.getLogger("zlib-app")

# 网页版镜像的注册域名；实际访问时再拼 en./zh. 前缀
BROWSER_DOMAINS = (
    "librella.fi",
    "librella.tw",
    "lexlib.fi",
    "lexlib.tw",
    "bookabooki.fi",
    "bookabooki.tw",
)

_PAGE_TIMEOUT = 14.0       # 单个镜像等待搜索结果的最大秒数
_SEARCH_DEADLINE = 75.0    # 一次搜索在所有镜像上总共最多等这么久
_RPC_DEADLINE = 60.0       # 额度/登录在所有镜像上总共最多等这么久
_POLL_INTERVAL = 0.6


class BrowserSearchError(Exception):
    """浏览器辅助操作失败（未找到浏览器 / 启动失败 / 所有镜像都没拿到结果）。"""


class DownloadCancelled(Exception):
    """用户停止了浏览器辅助下载。"""


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #
_ZH_EN_LANG = {
    "中文": "chinese", "简体中文": "chinese", "繁體中文": "chinese", "中文(简体)": "chinese",
    "中文(繁體)": "chinese", "英语": "english", "英文": "english", "法语": "french",
    "德语": "german", "意大利语": "italian", "西班牙语": "spanish", "俄语": "russian",
    "日语": "japanese", "葡萄牙语": "portuguese", "荷兰语": "dutch", "韩语": "korean",
    "朝鲜语": "korean", "阿拉伯语": "arabic", "波兰语": "polish", "土耳其语": "turkish",
    "拉丁语": "latin", "希腊语": "greek", "瑞典语": "swedish", "挪威语": "norwegian",
    "丹麦语": "danish", "捷克语": "czech", "匈牙利语": "hungarian", "罗马尼亚语": "romanian",
    "乌克兰语": "ukrainian", "波斯语": "persian", "印地语": "hindi", "泰语": "thai",
    "越南语": "vietnamese", "印尼语": "indonesian", "希伯来语": "hebrew", "塞尔维亚语": "serbian",
}


def normalize_language(value: str) -> str:
    """站点上语言可能是中文名（中文/英语…）或英文名，统一成 eAPI 的英文小写枚举值。"""
    v = (value or "").strip()
    if not v:
        return ""
    low = v.lower()
    if low in _ZH_EN_LANG:
        return _ZH_EN_LANG[low]
    if v in _ZH_EN_LANG:
        return _ZH_EN_LANG[v]
    low = low.replace("_", " ")
    return {"chinese simplified": "chinese", "chinese traditional": "chinese"}.get(low, low)


def _parse_size_bytes(text: str) -> int:
    """'56.75 MB' / '1.2 GB' / '420 KB' -> 字节数；解析失败返回 0。"""
    m = re.match(r"\s*([0-9.]+)\s*(KB|MB|GB|B)\b", str(text or ""), re.I)
    if not m:
        return 0
    try:
        num = float(m.group(1))
    except ValueError:
        return 0
    mult = {"B": 1, "KB": 1024, "MB": 1024 ** 2, "GB": 1024 ** 3}[m.group(2).upper()]
    return int(num * mult)


def _safe_filename(name: str, limit: int = 120) -> str:
    name = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", str(name or "")).strip().strip(".")
    name = re.sub(r"\s+", " ", name)
    if len(name) > limit:
        name = name[:limit]
    return name or "book"


def _all_hosts():
    """按顺序给出要尝试的主机：每个域名先 en. 再 zh.。"""
    for d in BROWSER_DOMAINS:
        yield "en." + d
        yield "zh." + d


def _frame_domain(host: str) -> str:
    parts = (host or "").strip(".").split(".")
    return "." + ".".join(parts[-2:]) if len(parts) >= 2 else host


# --------------------------------------------------------------------------- #
# 找浏览器
# --------------------------------------------------------------------------- #
def find_browser() -> str:
    """按优先级查找本机 Chrome / Edge / Chromium 可执行文件。"""
    env = (os.environ.get("ZL_BROWSER") or "").strip().strip('"').strip("'")
    if env and os.path.isfile(env):
        return env
    candidates = []
    for var in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        base = os.environ.get(var)
        if not base:
            continue
        candidates += [
            os.path.join(base, "Google", "Chrome", "Application", "chrome.exe"),
            os.path.join(base, "Google", "Chrome Beta", "Application", "chrome.exe"),
            os.path.join(base, "Chromium", "Application", "chrome.exe"),
            os.path.join(base, "Microsoft", "Edge", "Application", "msedge.exe"),
        ]
    for c in candidates:
        try:
            if os.path.isfile(c):
                return c
        except OSError:
            continue
    if os.name == "nt":
        try:
            import winreg
            for exe in ("chrome.exe", "msedge.exe"):
                for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
                    key_path = (
                        "SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\App Paths\\" + exe)
                    try:
                        with winreg.OpenKey(hive, key_path) as k:
                            p, _ = winreg.QueryValueEx(k, "")
                        if p and os.path.isfile(p):
                            return p
                    except OSError:
                        continue
        except Exception:
            pass
    return ""


# --------------------------------------------------------------------------- #
# 极简 WebSocket 客户端（CDP 只需要文本帧）
# --------------------------------------------------------------------------- #
class _WS:
    def __init__(self, url: str, timeout: float = 20.0):
        u = urlsplit(url)
        host = u.hostname or "127.0.0.1"
        port = u.port or 80
        self.sock = socket.create_connection((host, port), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        path = u.path or "/"
        if u.query:
            path += "?" + u.query
        tmpl = (f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\n"
                f"Upgrade: websocket\r\nConnection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n")
        self.sock.sendall(tmpl.encode("ascii"))
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise BrowserSearchError("WebSocket 握手失败：连接被关闭")
            buf += chunk
        head, _, rest = buf.partition(b"\r\n\r\n")
        status = head.split(b"\r\n", 1)[0]
        if b" 101 " not in status + b" " and not status.endswith(b" 101"):
            raise BrowserSearchError(
                "WebSocket 握手失败：" + status[:120].decode("utf-8", errors="replace"))
        self._buf = rest

    def _send_frame(self, opcode: int, data: bytes):
        header = bytearray([0x80 | (opcode & 0x0F)])
        n = len(data)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header += struct.pack(">H", n)
        else:
            header.append(0x80 | 127)
            header += struct.pack(">Q", n)
        mask = os.urandom(4)
        header += mask
        payload = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        self.sock.sendall(bytes(header) + payload)

    def send(self, text: str):
        self._send_frame(0x1, text.encode("utf-8"))

    def _read(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise BrowserSearchError("浏览器连接已断开")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def recv(self, timeout: float = 30.0) -> str:
        """读一条完整文本消息；ping 自动回 pong，close 抛错。"""
        end = time.time() + timeout
        parts = []
        while True:
            left = end - time.time()
            if left <= 0:
                raise socket.timeout("websocket 读取超时")
            self.sock.settimeout(max(0.05, left))
            h = self._read(2)
            fin = bool(h[0] & 0x80)
            opcode = h[0] & 0x0F
            masked = bool(h[1] & 0x80)
            n = h[1] & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._read(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._read(8))[0]
            mask = self._read(4) if masked else None
            payload = self._read(n) if n else b""
            if mask:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            if opcode == 0x9:            # ping
                self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:            # pong
                continue
            if opcode == 0x8:            # close
                raise BrowserSearchError("浏览器关闭了调试连接")
            if opcode in (0x0, 0x1, 0x2):
                parts.append(payload)
                if fin:
                    return b"".join(parts).decode("utf-8", errors="replace")

    def close(self):
        try:
            self._send_frame(0x8, b"")
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass


# --------------------------------------------------------------------------- #
# 页面内脚本
# --------------------------------------------------------------------------- #
_EXTRACT_JS = r"""
(function () {
  var out = [];
  var cards = document.querySelectorAll('#searchResultBox z-bookcard');
  if (!cards.length) cards = document.querySelectorAll('z-bookcard');
  cards.forEach(function (c) {
    try {
      var h = c.getAttribute('href') || '';
      var href = h ? new URL(h, location.origin).href : '';
      var m = h.match(/\/book\/([^\/?#]+)(?:\/([^\/?#]+))?/);
      var bid = (c.getAttribute('id') || '').trim();
      var bhash = '';
      if (m) {
        if (/^\d+$/.test(m[1])) { bid = bid || m[1]; bhash = m[2] || ''; }
        else { bhash = m[1]; }
      }
      var img = c.querySelector('img');
      if (!img && c.shadowRoot) img = c.shadowRoot.querySelector('img');
      var cover = img ? (img.getAttribute('data-src') || img.getAttribute('src') || '') : '';
      if (cover && cover.indexOf('//') === 0) cover = 'https:' + cover;
      var t = c.querySelector('[slot="title"]');
      var au = c.querySelector('[slot="author"]');
      out.push({
        id: bid,
        hash: bhash,
        title: t ? t.textContent.trim() : (c.getAttribute('title') || ''),
        author: au ? au.textContent.trim() : (c.getAttribute('author') || ''),
        publisher: c.getAttribute('publisher') || '',
        year: c.getAttribute('year') || '',
        language: c.getAttribute('language') || '',
        extension: (c.getAttribute('extension') || '').toLowerCase(),
        filesizeString: c.getAttribute('filesize') || '',
        cover: cover,
        href: href
      });
    } catch (e) {}
  });
  return JSON.stringify(out);
})()
"""

_STATE_JS = r"""
(function () {
  var c = document.querySelectorAll('#searchResultBox z-bookcard');
  var b = document.body ? document.body.innerText : '';
  return JSON.stringify({
    n: c.length,
    txt: b.slice(0, 400),
    title: document.title || '',
    href: location.href || ''
  });
})()
"""

_DETAIL_JS = r"""
(function () {
  var a = document.querySelector('template a[href^="/dl/"]') || document.querySelector('a[href^="/dl/"]');
  var b = document.body ? document.body.innerText : '';
  return JSON.stringify({
    dl: a ? a.getAttribute('href') : '',
    ready: document.readyState,
    href: location.href || '',
    title: document.title || '',
    txt: b.slice(0, 300)
  });
})()
"""

_PROFILE_JS = r"""
(async function () {
  try {
    var r = await fetch('/eapi/user/profile', {credentials: 'include'});
    var t = await r.text();
    return JSON.stringify({status: r.status, body: t.slice(0, 4000)});
  } catch (e) {
    return JSON.stringify({status: 0, body: 'ERR ' + e});
  }
})()
"""


# --------------------------------------------------------------------------- #
# 浏览器会话（进程 + 页面 CDP + 浏览器级 CDP）
# --------------------------------------------------------------------------- #
class BrowserSearcher:
    def __init__(self):
        self._lock = threading.RLock()
        self._proc = None
        self._ws = None
        self._bws = None
        self._profile = None
        self._msg_id = 0
        self._bmsg_id = 0
        self._browser_path = ""
        self._active_host = ""
        self._remix_userid = ""
        self._remix_userkey = ""

    # ---- 凭证 ---- #
    def set_credentials(self, remix_userid: str, remix_userkey: str):
        with self._lock:
            self._remix_userid = str(remix_userid or "")
            self._remix_userkey = str(remix_userkey or "")

    def _apply_cookies(self, host: str):
        if not (self._remix_userid and self._remix_userkey):
            return
        dom = _frame_domain(host)
        for name, value in (("remix_userid", self._remix_userid),
                            ("remix_userkey", self._remix_userkey)):
            try:
                self._cmd("Network.setCookie", {
                    "name": name, "value": value, "domain": dom,
                    "path": "/", "secure": True}, timeout=10)
            except Exception as e:
                logger.debug("设置 Cookie 失败 %s: %s", name, e)

    # ---- 生命周期 ---- #
    def _ensure(self):
        """确保浏览器进程、页面调试连接、浏览器级调试连接都可用。"""
        alive = (
            self._proc is not None
            and self._proc.poll() is None
            and self._ws is not None
        )
        if alive:
            try:
                self._ensure_bws()
                return
            except Exception:
                self.close()
        else:
            self.close()
        self._start()

    def _ensure_bws(self):
        if self._bws is not None:
            return
        port_file = os.path.join(self._profile or "", "DevToolsActivePort")
        lines = open(port_file, "r", encoding="utf-8").read().splitlines()
        if len(lines) < 2:
            raise BrowserSearchError("调试端口信息不完整")
        self._bws = _WS(f"ws://127.0.0.1:{lines[0].strip()}{lines[1].strip()}", timeout=20.0)

    def _start(self):
        exe = find_browser()
        if not exe:
            raise BrowserSearchError(
                "未找到 Chrome 或 Edge，浏览器辅助功能无法启动；"
                "请安装 Google Chrome / Microsoft Edge 后重试")
        self._browser_path = exe
        self._profile = tempfile.mkdtemp(prefix="zlib_browser_")
        args = [
            exe,
            "--remote-debugging-port=0",
            "--user-data-dir=" + self._profile,
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-blink-features=AutomationControlled",
            "--disable-features=Translate,msEdgeFirstRunExperience",
            "--disable-backgrounding-occluded-windows",
            "--disable-renderer-backgrounding",
            "--disable-sync",
            "--no-service-autorun",
            "--window-size=1000,720",
            "--window-position=-32000,-32000",
            "about:blank",
        ]
        flags = 0
        if os.name == "nt":
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            self._proc = subprocess.Popen(
                args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL, creationflags=flags)
        except OSError as e:
            self._cleanup_profile()
            raise BrowserSearchError(f"浏览器启动失败：{e}")
        port_file = os.path.join(self._profile, "DevToolsActivePort")
        deadline = time.time() + 20.0
        port = 0
        while time.time() < deadline:
            if self._proc.poll() is not None:
                rc = self._proc.returncode
                self.close()
                raise BrowserSearchError(f"浏览器启动失败（退出码 {rc}）")
            try:
                with open(port_file, "r", encoding="utf-8") as f:
                    lines = f.read().splitlines()
                if lines and lines[0].strip().isdigit():
                    port = int(lines[0].strip())
                    break
            except OSError:
                pass
            time.sleep(0.15)
        if not port:
            self.close()
            raise BrowserSearchError("浏览器启动超时（未开启调试端口）")
        ws_url = ""
        wait_until = time.time() + 8.0
        while time.time() < wait_until and not ws_url:
            try:
                with urllib.request.urlopen(
                        f"http://127.0.0.1:{port}/json/list", timeout=3) as r:
                    targets = json.loads(r.read().decode("utf-8", errors="replace"))
                for t in targets:
                    if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
                        ws_url = t["webSocketDebuggerUrl"]
                        break
            except Exception:
                pass
            if not ws_url:
                time.sleep(0.2)
        if not ws_url:
            self.close()
            raise BrowserSearchError("找不到浏览器页面调试地址")
        try:
            self._ws = _WS(ws_url, timeout=20.0)
            self._cmd("Page.enable", timeout=10)
            self._cmd("Runtime.enable", timeout=10)
            self._ensure_bws()
        except BrowserSearchError:
            self.close()
            raise
        logger.info("浏览器辅助会话已启动：%s", os.path.basename(exe))

    def close(self):
        ws, self._ws = self._ws, None
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass
        bws, self._bws = self._bws, None
        if bws is not None:
            try:
                bws.close()
            except Exception:
                pass
        proc, self._proc = self._proc, None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except Exception:
                    proc.kill()
            except Exception:
                pass
        self._cleanup_profile()
        self._active_host = ""

    def _cleanup_profile(self):
        path, self._profile = self._profile, None
        if path:
            try:
                shutil.rmtree(path, ignore_errors=True)
            except Exception:
                pass

    # ---- CDP（页面） ---- #
    def _cmd(self, method: str, params=None, timeout: float = 30.0) -> dict:
        with self._lock:
            self._msg_id += 1
            mid = self._msg_id
            self._ws.send(json.dumps(
                {"id": mid, "method": method, "params": params or {}}, ensure_ascii=False))
            deadline = time.time() + timeout
            while True:
                left = deadline - time.time()
                if left <= 0:
                    raise BrowserSearchError(f"浏览器响应超时（{method}）")
                msg = self._ws.recv(timeout=left)
                try:
                    obj = json.loads(msg)
                except ValueError:
                    continue
                if obj.get("id") == mid:
                    if "error" in obj:
                        raise BrowserSearchError(
                            "浏览器返回错误：" + str((obj.get("error") or {}).get("message")))
                    return obj.get("result") or {}

    def _eval(self, expr: str, timeout: float = 15.0, await_promise: bool = False):
        res = self._cmd("Runtime.evaluate",
                        {"expression": expr, "returnByValue": True,
                         "awaitPromise": bool(await_promise)},
                        timeout=timeout)
        if res.get("exceptionDetails"):
            raise BrowserSearchError("页面脚本执行出错")
        return (res.get("result") or {}).get("value")

    # ---- CDP（浏览器级） ---- #
    def _bcmd(self, method: str, params=None, timeout: float = 30.0) -> dict:
        with self._lock:
            self._bmsg_id += 1
            mid = self._bmsg_id
            self._bws.send(json.dumps(
                {"id": mid, "method": method, "params": params or {}}, ensure_ascii=False))
            deadline = time.time() + timeout
            while True:
                left = deadline - time.time()
                if left <= 0:
                    raise BrowserSearchError(f"浏览器响应超时（{method}）")
                try:
                    msg = self._bws.recv(timeout=min(left, 0.5))
                except socket.timeout:
                    continue
                try:
                    obj = json.loads(msg)
                except ValueError:
                    continue
                if obj.get("id") == mid:
                    if "error" in obj:
                        raise BrowserSearchError(
                            "浏览器返回错误：" + str((obj.get("error") or {}).get("message")))
                    return obj.get("result") or {}

    def _drain_bws(self, timeout: float = 0.1):
        """读取浏览器级事件（下载进度等），超时返回 None。"""
        try:
            msg = self._bws.recv(timeout=timeout)
        except socket.timeout:
            return None
        try:
            return json.loads(msg)
        except ValueError:
            return None

    # ---- 搜索 ---- #
    def _search_url(self, url: str):
        """导航到 url 并等待结果卡片。返回卡片列表；None 表示本镜像失败。"""
        self._cmd("Page.navigate", {"url": url}, timeout=15)
        deadline = time.time() + _PAGE_TIMEOUT
        bad = 0
        while time.time() < deadline:
            time.sleep(_POLL_INTERVAL)
            try:
                raw = self._eval(_STATE_JS, timeout=8)
                st = json.loads(raw or "{}")
            except Exception:
                continue
            n = int(st.get("n") or 0)
            title = (st.get("title") or "").lower()
            txt = (st.get("txt") or "").lower()
            href = st.get("href") or ""
            if n > 0 and "/s/" in href:
                try:
                    raw_cards = self._eval(_EXTRACT_JS, timeout=10)
                    cards = json.loads(raw_cards or "[]")
                except Exception:
                    continue
                if cards:
                    return cards
            low = title + " " + txt
            if "err_" in low or "this site can" in low or "无法访问此网站" in low:
                return None
            if ("bad gateway" in low or "service unavailable" in low
                    or "access denied" in low or "try again later" in low
                    or "cloudflare" in low and "502" in low):
                bad += 1
                if bad >= 2:
                    return None      # 该镜像直接拒绝，换下一个
                continue
            if "no results" in low or "nothing found" in low or "no books found" in low:
                if "/s/" in href:
                    return []
            if "checking your browser" in low or "just a moment" in title \
                    or "attention required" in title or "人机验证" in txt:
                continue
            if "not found" in low and "404" in low:
                return None
        return None

    def search(self, query: str, limit: int = 10, language: str = "",
               extension: str = "", year_from: str = "", year_to: str = "") -> list[dict]:
        with self._lock:
            self._ensure()
            errors = []
            hosts = list(_all_hosts())
            if self._active_host and self._active_host in hosts:
                hosts.remove(self._active_host)
                hosts.insert(0, self._active_host)
            deadline = time.time() + _SEARCH_DEADLINE
            for host in hosts:
                if time.time() > deadline:
                    errors.append("总超时")
                    break
                self._apply_cookies(host)
                url = f"https://{host}/s/{urllib.parse.quote(query, safe='')}"
                try:
                    cards = self._search_url(url)
                except (BrowserSearchError, socket.timeout, OSError) as e:
                    errors.append(f"{host}: {e}")
                    self.close()
                    self._ensure()
                    continue
                if cards is None:
                    errors.append(f"{host}: 结果页未加载（可能被拦截）")
                    continue
                books = self._to_books(cards, host)
                books = self._filter(books, language, extension, year_from, year_to)
                self._active_host = host
                logger.info("浏览器辅助搜索「%s」via %s：%d 条（过滤后 %d 条）",
                            query, host, len(cards), len(books))
                return books[:max(1, int(limit or 10))]
            raise BrowserSearchError(
                "所有镜像均未返回结果（" + "；".join(errors[-3:]) + "）")

    @staticmethod
    def _to_books(cards: list[dict], host: str = "") -> list[dict]:
        books = []
        for c in cards or []:
            if not isinstance(c, dict):
                continue
            bid = str(c.get("id") or "").strip()
            if not bid.isdigit():
                continue
            try:
                bid_int = int(bid)
            except ValueError:
                continue
            hash_id = urllib.parse.unquote(str(c.get("hash") or "")).strip()
            href = (c.get("href") or "").strip()
            if href and href.startswith("/"):
                href = f"https://{host}{href}" if host else href
            book = {
                "id": bid_int,
                "hash": hash_id,
                "title": (c.get("title") or "").strip(),
                "author": (c.get("author") or "").strip(),
                "publisher": (c.get("publisher") or "").strip(),
                "year": (c.get("year") or "").strip(),
                "language": normalize_language(c.get("language") or ""),
                "extension": (c.get("extension") or "").strip().lower(),
                "filesizeString": (c.get("filesizeString") or "").strip(),
                "cover": (c.get("cover") or "").strip(),
                "href": href,
                "_via_browser": True,
                "_browser_host": host,
            }
            books.append(book)
        return books

    @staticmethod
    def _filter(books: list[dict], language: str, extension: str,
                year_from: str, year_to: str) -> list[dict]:
        lang = normalize_language(language or "")
        ext = (extension or "").strip().lower().lstrip(".")

        def _year(v):
            try:
                return int(str(v).strip())
            except (TypeError, ValueError):
                return None

        yf, yt = _year(year_from), _year(year_to)
        out = []
        for b in books:
            if lang and normalize_language(b.get("language") or "") != lang:
                continue
            if ext and (b.get("extension") or "").lower() != ext:
                continue
            y = _year(b.get("year"))
            if y is not None and yf is not None and y < yf:
                continue
            if y is not None and yt is not None and y > yt:
                continue
            out.append(b)
        return out

    # ---- 网页下载 ---- #
    def _detail_dl_href(self, book: dict, timeout: float = 25.0) -> str:
        href = (book.get("href") or "").strip()
        if not href:
            return ""
        self._cmd("Page.navigate", {"url": href}, timeout=15)
        deadline = time.time() + timeout
        while time.time() < deadline:
            time.sleep(_POLL_INTERVAL)
            try:
                st = json.loads(self._eval(_DETAIL_JS, timeout=8) or "{}")
            except Exception:
                continue
            if st.get("dl"):
                return str(st["dl"])
            low = ((st.get("title") or "") + " " + (st.get("txt") or "")).lower()
            if "err_" in low or "this site can" in low or "无法访问此网站" in low:
                return ""
        return ""

    def download_book(self, book: dict, save_dir: str, progress=None,
                      cancel=None, max_seconds: float = 3600.0) -> dict:
        """用浏览器原生下载把一本书下到 save_dir，返回 {path, filename, size_bytes, seconds}。

        整个流程在锁内执行（一次只跑一个浏览器下载），页面停在图书详情页时
        再导航到 /dl/<token> 触发下载；Chrome 先写 .crdownload 再改名为最终
        文件，完成后把文件移动到 save_dir 下的「书名.扩展名」。
        """
        with self._lock:
            self._ensure()
            host = (book.get("_browser_host")
                    or urlsplit(book.get("href") or "").netloc or "").strip().lower()
            if not host:
                raise BrowserSearchError("缺少浏览器搜索来源域名，无法下载这条浏览器搜索结果")
            ext = (book.get("extension") or "").strip().lower().lstrip(".")
            if not ext:
                path = urlsplit(book.get("href") or "").path
                ext = (path.rsplit(".", 1)[-1] if "." in path else "bin").lower()[:6] or "bin"
            self._apply_cookies(host)
            dl_href = self._detail_dl_href(book)
            if not dl_href:
                logger.warning("详情页未取到下载链接，重试一次：%s", book.get("href"))
                dl_href = self._detail_dl_href(book)
            if not dl_href:
                # 页面文字里可能有原因（验证/限流/需要登录）
                try:
                    st = json.loads(self._eval(_DETAIL_JS, timeout=8) or "{}")
                    hint = ((st.get("title") or "") + " " + (st.get("txt") or "")).strip()[:160]
                except Exception:
                    hint = ""
                raise BrowserSearchError(
                    "未能从图书详情页取到下载链接（镜像可能限流、要验证或当前未登录）"
                    + (f"：{hint}" if hint else ""))
            expected = _parse_size_bytes(book.get("filesizeString") or "")
            dl_dir = tempfile.mkdtemp(prefix=".zl_dl_", dir=save_dir)
            t0 = time.time()
            try:
                self._bcmd("Browser.setDownloadBehavior", {
                    "behavior": "allow", "downloadPath": dl_dir,
                    "eventsEnabled": True}, timeout=15)
                before = set(os.listdir(dl_dir))
                dl_url = f"https://{host}{dl_href}"
                self._cmd("Page.navigate", {"url": dl_url}, timeout=15)
                guid = ""
                suggested = ""
                state = ""
                got = total = 0
                deadline = t0 + max_seconds
                while time.time() < deadline:
                    if cancel and cancel():
                        if guid:
                            try:
                                self._bcmd("Browser.cancelDownload", {"guid": guid}, timeout=5)
                            except Exception:
                                pass
                        raise DownloadCancelled("已停止")
                    ev = self._drain_bws(timeout=0.4)
                    if ev is not None:
                        m = ev.get("method") or ""
                        p = ev.get("params") or {}
                        if m == "Browser.downloadWillBegin" and not guid:
                            u = str(p.get("url") or "")
                            fn = str(p.get("suggestedFilename") or "")
                            if "/dl/" in u or fn.lower().endswith("." + ext):
                                guid = str(p.get("guid") or "")
                                suggested = fn
                        elif m == "Browser.downloadProgress" and guid and p.get("guid") == guid:
                            state = str(p.get("state") or "")
                            got = int(p.get("receivedBytes") or 0)
                            total = int(p.get("totalBytes") or 0)
                            if progress:
                                progress(got, total or expected or 0)
                            if state in ("completed", "canceled", "interrupted"):
                                break
                    else:
                        # 事件丢了也能靠目录兜底（完成文件出现才认）
                        try:
                            names = os.listdir(dl_dir)
                        except OSError:
                            names = []
                        done_files = [
                            f for f in names
                            if f not in before and not f.lower().endswith(".crdownload")
                            and f.lower().endswith("." + ext)
                        ]
                        if done_files and time.time() - t0 > 2:
                            state = "completed"
                            break
                if state != "completed":
                    if state == "canceled":
                        raise BrowserSearchError("下载被浏览器取消")
                    raise BrowserSearchError(
                        f"浏览器下载超时或中断（已收到 {got} / {total or expected or 0} 字节）")
                names = [f for f in os.listdir(dl_dir) if f not in before]
                pick = ""
                if suggested and suggested in names:
                    pick = suggested
                if not pick:
                    cands = [f for f in names
                             if not f.lower().endswith(".crdownload")
                             and f.lower().endswith("." + ext)]
                    if cands:
                        pick = max(cands, key=lambda f: os.path.getsize(os.path.join(dl_dir, f)))
                if not pick:
                    raise BrowserSearchError("浏览器提示下载完成，但临时目录里找不到文件")
                src = os.path.join(dl_dir, pick)
                # 等文件落盘（改名瞬间偶尔还没完全释放）
                for _ in range(20):
                    if os.path.exists(src) and os.path.getsize(src) > 0:
                        break
                    time.sleep(0.25)
                size = os.path.getsize(src) if os.path.exists(src) else 0
                if size <= 0:
                    raise BrowserSearchError("下载到的文件为空")
                if ext == "pdf":
                    with open(src, "rb") as fh:
                        head = fh.read(8)
                    if not head.startswith(b"%PDF"):
                        raise BrowserSearchError(
                            "下载到的内容不是 PDF（可能是验证页/额度提示页）："
                            + head[:40].decode("utf-8", "replace"))
                elif ext == "epub":
                    with open(src, "rb") as fh:
                        head = fh.read(4)
                    if head[:2] != b"PK":
                        raise BrowserSearchError(
                            "下载到的内容不是 EPUB 压缩包（可能是验证页/额度提示页）")
                base = _safe_filename(book.get("title") or os.path.splitext(pick)[0])
                filename = f"{base}.{ext}"
                target = os.path.join(save_dir, filename)
                stem, suffix = os.path.splitext(filename)
                n = 2
                while os.path.exists(target):
                    target = os.path.join(save_dir, f"{stem} ({n}){suffix}")
                    n += 1
                os.replace(src, target)
                return {
                    "path": target,
                    "filename": os.path.basename(target),
                    "size_bytes": size,
                    "seconds": round(time.time() - t0, 1),
                }
            finally:
                shutil.rmtree(dl_dir, ignore_errors=True)

    # ---- 登录（在页面里 fetch /eapi/login，拿到 remix Cookie） ---- #
    def login_with_password(self, email: str, password: str, host: str = "") -> dict:
        """在浏览器页面的上下文里请求 /eapi/login（带页面自己的 cf_clearance 等），
        成功后用 Network.getCookies 取出 remix_userid/remix_userkey，并顺手拉 profile。
        返回 {"success":1,"user":{...},"cookies":{...},"_browser_host": host}。"""
        with self._lock:
            self._ensure()
            hosts = []
            for h in [host] + list(_all_hosts()):
                h = (h or "").strip().lower()
                if h and h not in hosts:
                    hosts.append(h)
            errors = []
            end = time.time() + _RPC_DEADLINE
            for h in hosts:
                if time.time() > end:
                    errors.append("总超时")
                    break
                try:
                    self._cmd("Page.navigate", {"url": f"https://{h}/"}, timeout=15)
                except (BrowserSearchError, socket.timeout, OSError) as e:
                    errors.append(f"{h}: {e}")
                    continue
                time.sleep(0.4)
                js = (
                    "(async function(){try{var r=await fetch('/eapi/login',{method:'POST',"
                    "credentials:'include',headers:{'Content-Type':'application/x-www-form-urlencoded'},"
                    "body:'email='+encodeURIComponent(" + json.dumps(email) + ")"
                    "+'&password='+encodeURIComponent(" + json.dumps(password) + ")});"
                    "var t=await r.text();return JSON.stringify({status:r.status,body:t.slice(0,3000)});}"
                    "catch(e){return JSON.stringify({status:0,body:'ERR '+e});}})()"
                )
                try:
                    raw = self._eval(js, timeout=25, await_promise=True)
                    obj = json.loads(raw or "{}")
                except Exception as e:
                    errors.append(f"{h}: {e}")
                    continue
                try:
                    body = json.loads(obj.get("body") or "{}")
                except ValueError:
                    errors.append(f"{h}: 登录响应不是 JSON（HTTP {obj.get('status')}）")
                    continue
                if not isinstance(body, dict):
                    errors.append(f"{h}: 登录响应格式异常")
                    continue
                err = (body.get("error") or "").strip() if not body.get("success") else ""
                if err and ("incorrect" in err.lower() or "wrong" in err.lower()
                            or "password" in err.lower() or "login" in err.lower()):
                    raise BrowserSearchError("登录失败：" + err)
                if not body.get("success"):
                    errors.append(f"{h}: {err or '登录未成功'}")
                    continue
                try:
                    res = self._cmd("Network.getCookies", {"urls": [f"https://{h}/"]}, timeout=10)
                    jar = {c.get("name"): c.get("value") for c in res.get("cookies") or []}
                except Exception:
                    jar = {}
                rid = str(jar.get("remix_userid") or "")
                rkey = str(jar.get("remix_userkey") or "")
                if not (rid and rkey):
                    # 退回响应体里的字段
                    u = body.get("user") or {}
                    rid = str(u.get("id") or "")
                    rkey = str(u.get("remix_userkey") or "")
                if not (rid and rkey):
                    errors.append(f"{h}: 登录成功但未拿到 remix Cookie")
                    continue
                self._remix_userid, self._remix_userkey = rid, rkey
                self._active_host = h
                user = body.get("user") or {}
                try:
                    prof = self._eval(_PROFILE_JS, timeout=25, await_promise=True)
                    pobj = json.loads(prof or "{}")
                    pb = json.loads(pobj.get("body") or "{}")
                    if isinstance(pb, dict) and pb.get("user"):
                        user = pb["user"]
                except Exception:
                    pass
                return {"success": 1, "user": user, "cookies": jar, "_browser_host": h}
            raise BrowserSearchError(
                "浏览器页面内登录也未成功（" + "；".join(errors[-3:]) + "）")

    # ---- 额度（网页登录态 fetch profile） ---- #
    def profile(self, host: str = "") -> dict:
        with self._lock:
            self._ensure()
            hosts = []
            for h in [host, self._active_host] + list(_all_hosts()):
                h = (h or "").strip().lower()
                if h and h not in hosts:
                    hosts.append(h)
            errors = []
            end = time.time() + _RPC_DEADLINE
            for h in hosts:
                if time.time() > end:
                    errors.append("总超时")
                    break
                self._apply_cookies(h)
                try:
                    self._cmd("Page.navigate", {"url": f"https://{h}/"}, timeout=15)
                except (BrowserSearchError, socket.timeout, OSError) as e:
                    errors.append(f"{h}: {e}")
                    continue
                time.sleep(0.4)
                for _attempt in range(6):
                    try:
                        raw = self._eval(_PROFILE_JS, timeout=25, await_promise=True)
                        obj = json.loads(raw or "{}")
                    except Exception:
                        time.sleep(0.5)
                        continue
                    body = obj.get("body") or ""
                    if "user" not in body:
                        break
                    try:
                        payload = json.loads(body)
                    except ValueError:
                        break
                    if isinstance(payload, dict) and payload.get("user"):
                        self._active_host = h
                        payload["_browser_host"] = h
                        return payload
                    break
                errors.append(f"{h}: 无登录态")
            raise BrowserSearchError("浏览器会话里查不到额度（" + "；".join(errors[-2:]) + "）")


_searcher = BrowserSearcher()


def set_credentials(remix_userid: str, remix_userkey: str):
    """把当前账号的 remix 凭证交给浏览器会话（下载/额度查询时带上登录态）。"""
    _searcher.set_credentials(remix_userid, remix_userkey)


def search_books(query: str, limit: int = 10, language: str = "",
                 extension: str = "", year_from: str = "", year_to: str = "") -> list[dict]:
    """供 ZlibClient.search 回退调用：用本机浏览器网页搜索并返回同构书目列表。"""
    return _searcher.search(query, limit=limit, language=language, extension=extension,
                            year_from=year_from, year_to=year_to)


def download_book(book: dict, save_dir: str, progress=None, cancel=None) -> dict:
    """供 ZlibClient.download_to 回退调用：用浏览器原生下载一本书。"""
    return _searcher.download_book(book, save_dir, progress=progress, cancel=cancel)


def browser_profile(host: str = "") -> dict:
    """用浏览器登录态查 eAPI profile，返回 {"success":1,"user":{...}}。"""
    return _searcher.profile(host)


def browser_login(email: str, password: str, host: str = "") -> dict:
    """在浏览器页面上下文里请求 /eapi/login 拿到 remix Cookie 并返回用户信息。"""
    return _searcher.login_with_password(email, password, host=host)


def has_browser() -> bool:
    return bool(find_browser())


def shutdown_browser():
    """关闭常驻浏览器（程序退出 / 设置变化时调用）。"""
    try:
        _searcher.close()
    except Exception:
        pass


atexit.register(shutdown_browser)
