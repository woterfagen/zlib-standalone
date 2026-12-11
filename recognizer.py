# -*- coding: utf-8 -*-
"""书目识别层：文本/图片 → 书名清单。

针对“思考型模型”（deepseek-reasoner / deepseek-flash 等）的关键处理：
1. 这类模型把输出分成 ``reasoning_content``（思考）和 ``content``（正文），
   **思考同样消耗 max_tokens**。max_tokens 给小了，思考就吃满配额，content 为空，
   只有 finish_reason="length"。所以这里：默认 4096，遇到空正文/被截断自动升到 8192 重试。
2. 用 ``stream=True`` 拿 SSE，增量回调 reasoning / content 给界面，进度条才有真进度。
3. 正文为空时，尝试从 ``reasoning_content`` 里兜底抠 JSON（有的模型会把答案写在思考里）。
4. 兼容不支持 ``response_format``/``stream`` 的网关：失败自动降级重试。
"""

from __future__ import annotations

import base64
import json
import os
import re
from typing import Callable, Iterable, Optional

import requests

SYSTEM_PROMPT = (
    "你是书目信息抽取器。从用户给的文字或图片里抽出书目，**每条只要三个字段**，不要任何多余内容。\n"
    "只输出 JSON，不要解释，不要 Markdown 代码块，格式严格为：\n"
    '{"books":[{"title":"书名","author":"作者","publisher":"出版社"}]}\n'
    "字段规则：\n"
    "- title：书封/正文上印的正式书名。**去掉**销量/印次/版本等宣传语和括注，"
    "例如“【连续加印10次】”“（2022修订版）”“（套装5册）”“（插图本）”都不要；"
    "保留真正的副标题（如 “Maps and Colours: A Complex Relationship”）。\n"
    "- author：只保留作者人名，多作者用英文逗号分隔；去掉“主编/编著/编/著/译”等字样。\n"
    "- publisher：只写出版社名称；不知道就空字符串。\n"
    "other：同一本书不要重复；最多 30 条；认不出书名就返回 {\"books\":[]}；不要编造。"
)

IMAGE_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
}

MAX_IMAGE_MB = 12
DEFAULT_MAX_TOKENS = 4096
RETRY_MAX_TOKENS = 8192


class RecognizerError(Exception):
    def __init__(self, message: str, detail: str = ""):
        super().__init__(message)
        self.message = message
        self.detail = detail

    def __str__(self) -> str:
        return self.message


# --------------------------------------------------------------------------- #
# 请求构造
# --------------------------------------------------------------------------- #
def _data_url(path: str) -> str:
    ext = os.path.splitext(path)[1].lower()
    mime = IMAGE_MIME.get(ext, "image/jpeg")
    size_mb = os.path.getsize(path) / 1024 / 1024
    if size_mb > MAX_IMAGE_MB:
        raise RecognizerError(f"图片过大（{size_mb:.1f} MB）：{os.path.basename(path)}",
                              f"上限 {MAX_IMAGE_MB} MB，请先压缩")
    with open(path, "rb") as f:
        b64 = base64.b64encode(f.read()).decode("ascii")
    return f"data:{mime};base64,{b64}"


def endpoint(api_base: str) -> str:
    base = (api_base or "").strip().rstrip("/")
    if not base:
        raise RecognizerError("还没填 API 地址", "例如 https://api.openai.com/v1")
    if base.endswith("/chat/completions"):
        return base
    return base + "/chat/completions"


def build_payload(model: str, text: str, image_paths: Iterable[str],
                  max_tokens: int = DEFAULT_MAX_TOKENS,
                  stream: bool = True, json_mode: bool = True) -> dict:
    content: list[dict] = []
    user_text = (text or "").strip()
    parts = []
    if user_text:
        parts.append(user_text)
    if image_paths:
        parts.append("（图片里可能是书封、书架、目录页或参考文献截图）")
    content.append({"type": "text",
                    "text": "\n".join(parts) if parts else "请识别这些内容里的书籍。"})
    for p in image_paths:
        content.append({"type": "image_url", "image_url": {"url": _data_url(p)}})

    payload = {
        "model": (model or "").strip() or "gpt-4o-mini",
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": content},
        ],
        "temperature": 0.1,
        "max_tokens": max_tokens,
        "stream": stream,
    }
    if json_mode:
        payload["response_format"] = {"type": "json_object"}
    return payload


# --------------------------------------------------------------------------- #
# 单次请求（流式）
# --------------------------------------------------------------------------- #
def _iter_sse(resp) -> Iterable[dict]:
    """把 SSE 响应拆成 JSON 块；有些网关直接回整包 JSON，也在这里兜住。"""
    ctype = (resp.headers.get("Content-Type") or "").lower()
    if "text/event-stream" not in ctype:
        raw = resp.content.decode("utf-8", "replace")
        try:
            yield json.loads(raw)
        except json.JSONDecodeError:
            raise RecognizerError("接口返回的不是 JSON / SSE", raw[:300])
        return

    for raw_line in resp.iter_lines(decode_unicode=False):
        if not raw_line:
            continue
        line = raw_line.decode("utf-8", "replace")
        if not line.startswith("data:"):
            continue
        chunk = line[5:].strip()
        if not chunk or chunk == "[DONE]":
            if chunk == "[DONE]":
                break
            continue
        try:
            yield json.loads(chunk)
        except json.JSONDecodeError:
            continue


def _stream_once(api_base: str, api_key: str, model: str, text: str,
                 images: list[str], max_tokens: int, json_mode: bool,
                 timeout: float, proxy: str,
                 on_reasoning: Callable[[str], None],
                 on_content: Callable[[str], None],
                 on_usage: Callable[[dict], None],
                 cancel: Optional[Callable[[], bool]] = None) -> dict:
    """发一次流式请求，返回 {content, reasoning, finish_reason, usage}。"""
    url = endpoint(api_base)
    payload = build_payload(model, text, images, max_tokens=max_tokens,
                            stream=True, json_mode=json_mode)
    headers = {"Content-Type": "application/json", "Accept": "text/event-stream"}
    if (api_key or "").strip():
        headers["Authorization"] = f"Bearer {api_key.strip()}"
    proxies = {"http": proxy, "https": proxy} if proxy else None

    try:
        resp = requests.post(url, headers=headers, json=payload, timeout=timeout,
                             proxies=proxies, stream=True)
    except requests.RequestException as e:
        raise RecognizerError("请求识别接口失败（网络层）", f"{type(e).__name__}: {e}")

    with resp:
        if resp.status_code != 200:
            body = resp.content.decode("utf-8", "replace")
            raise _http_error(resp.status_code, body)

        content, reasoning, finish, usage = [], [], None, {}
        for chunk in _iter_sse(resp):
            if cancel and cancel():          # 用户点了「停止」
                raise RecognizerError("aborted", "已停止识别")
            if isinstance(chunk, dict) and chunk.get("error"):
                err = chunk["error"]
                raise RecognizerError(
                    "接口报错：" + str(err.get("message") if isinstance(err, dict) else err),
                    json.dumps(chunk, ensure_ascii=False)[:300])
            usage = chunk.get("usage") or usage
            for choice in chunk.get("choices") or []:
                delta = choice.get("delta") or {}
                r_piece = delta.get("reasoning_content") or delta.get("reasoning") or ""
                c_piece = delta.get("content") or ""
                if r_piece:
                    reasoning.append(r_piece)
                    on_reasoning(r_piece)
                if c_piece:
                    content.append(c_piece)
                    on_content(c_piece)
                if choice.get("finish_reason"):
                    finish = choice["finish_reason"]

    return {
        "content": "".join(content),
        "reasoning": "".join(reasoning),
        "finish_reason": finish,
        "usage": usage,
    }


def _http_error(status: int, body: str) -> RecognizerError:
    if status == 401:
        return RecognizerError("API Key 无效或没填（401）", body[:300])
    if status == 402 or status == 429:
        return RecognizerError("接口限流或余额不足（%d）" % status, body[:300])
    if status == 404:
        return RecognizerError("API 地址不对（404）",
                               "确认地址形如 https://api.openai.com/v1，"
                               "程序会自动补 /chat/completions。" + body[:200])
    if status == 413:
        return RecognizerError("请求体过大（413）", "图片太多或太大，减少图片再试")
    if status == 400 and ("response_format" in body or "json" in body.lower()):
        return RecognizerError("该接口不支持 JSON 模式（400）", body[:300])
    if status == 400 and ("image" in body.lower() or "vision" in body.lower()):
        return RecognizerError("当前模型不支持图片输入（400）",
                               "换视觉模型（gpt-4o / qwen-vl-max / glm-4v 等）。" + body[:200])
    return RecognizerError(f"接口返回 HTTP {status}", body[:400])


# --------------------------------------------------------------------------- #
# 主入口：带重试的流式识别
# --------------------------------------------------------------------------- #
def recognize_stream(api_base: str, api_key: str, model: str, text: str,
                     image_paths: Optional[list[str]] = None,
                     on_event: Optional[Callable[[str, object], None]] = None,
                     timeout: float = 300.0,
                     proxy: str = "",
                     cancel: Optional[Callable[[], bool]] = None) -> dict:
    """流式识别。on_event(kind, payload)，kind 取：

    - ``stage``    ({"percent": int, "text": str})
    - ``reasoning``(增量字符串)
    - ``content``  (增量字符串)
    - ``retry``    ({"reason": str, "max_tokens": int})
    """
    emit = on_event or (lambda _k, _p: None)
    images = list(image_paths or [])
    if not (text or "").strip() and not images:
        raise RecognizerError("没有可识别的内容", "请先输入文字或选择图片")

    attempts = [
        {"max_tokens": DEFAULT_MAX_TOKENS, "json_mode": True},
        {"max_tokens": RETRY_MAX_TOKENS, "json_mode": True},
        {"max_tokens": RETRY_MAX_TOKENS, "json_mode": False},
    ]
    last_note = ""
    reasoning_total = ""
    content_total = ""

    for idx, opt in enumerate(attempts, 1):
        emit("stage", {"percent": 5 if idx == 1 else 40,
                       "text": f"第 {idx} 次请求（max_tokens={opt['max_tokens']}"
                               + ("，JSON 模式" if opt["json_mode"] else "")
                               + "）"})
        try:
            result = _stream_once(
                api_base, api_key, model, text, images,
                max_tokens=opt["max_tokens"], json_mode=opt["json_mode"],
                timeout=timeout, proxy=proxy,
                on_reasoning=lambda s: emit("reasoning", s),
                on_content=lambda s: emit("content", s),
                on_usage=lambda u: emit("usage", u),
                cancel=cancel,
            )
        except RecognizerError as e:
            # JSON 模式不被支持时换下一档重试
            if e.message.startswith("该接口不支持 JSON 模式") and idx < len(attempts):
                emit("retry", {"reason": e.message, "max_tokens": opt["max_tokens"]})
                continue
            raise

        reasoning_total += result["reasoning"]
        content_total += result["content"]
        emit("stage", {"percent": 88, "text": "解析结果"})

        books = parse_books(result["content"])
        if not books and result["reasoning"]:
            # 兜底：有的模型把 JSON 写在思考里
            books = parse_books(result["reasoning"])

        if books:
            emit("stage", {"percent": 100, "text": f"识别到 {len(books)} 本"})
            return {
                "books": books,
                "content": result["content"],
                "reasoning": reasoning_total,
                "finish_reason": result["finish_reason"],
                "attempts": idx,
            }

        # 没有书：区分“被截断”与“真的没有”
        truncated = (result["finish_reason"] == "length") or bool(result["reasoning"]) and not result["content"]
        if truncated and idx < len(attempts):
            last_note = (f"正文为空/被截断（finish_reason={result['finish_reason']}，"
                         f"思考 {len(result['reasoning'])} 字），已自动提高上限重试")
            emit("retry", {"reason": last_note, "max_tokens": attempts[idx]["max_tokens"]})
            continue

        emit("stage", {"percent": 100, "text": "没有识别到书名"})
        return {
            "books": [],
            "content": result["content"],
            "reasoning": reasoning_total,
            "finish_reason": result["finish_reason"],
            "attempts": idx,
            "note": last_note,
        }

    raise RecognizerError("识别失败：模型没有给出可用结果",
                          last_note or "多次重试仍无正文输出")


# --------------------------------------------------------------------------- #
# 非流式兼容入口（CLI / 旧调用方）
# --------------------------------------------------------------------------- #
def call_api(api_base: str, api_key: str, model: str, text: str,
             image_paths: Optional[list[str]] = None,
             timeout: float = 300.0, proxy: str = "") -> str:
    result = recognize_stream(api_base, api_key, model, text, image_paths,
                              timeout=timeout, proxy=proxy)
    return result["content"]


def recognize(api_base: str, api_key: str, model: str, text: str,
              image_paths: Optional[list[str]] = None,
              timeout: float = 300.0, proxy: str = "",
              on_event=None) -> tuple[list[dict], str, str]:
    """返回 (书籍列表, 正文, 思考过程)。"""
    result = recognize_stream(api_base, api_key, model, text, image_paths,
                              on_event=on_event, timeout=timeout, proxy=proxy)
    return result["books"], result["content"], result["reasoning"]


# --------------------------------------------------------------------------- #
# 清洗：只保留 书名 / 作者 / 出版社，剥掉宣传语与括注
# --------------------------------------------------------------------------- #
# 【…】一律去掉（常见为“连续加印10次”“赠电子版”）
_RE_SQUARE = re.compile(r"【[^】]{0,40}】|\[[^\]]{0,40}\]")
# （…）/(...) 只在含噪音关键词时去掉，避免误伤真正的副标题
_RE_PAREN = re.compile(r"[（(][^）)]{0,40}?(?:加印|畅销|新版|修订|增订|套装|全书|册|插图|彩图|图版|影印|扫描|高清|珍藏|典藏|第[一二三四五六七八九十\d]+版|pdf|epub|mobi)[^）)]{0,40}?[）)]", re.I)
_RE_AUTHOR_JUNK = re.compile(r"[，,]?\s*(主编|编著|编写|编|著|译|校注|整理)$")
_RE_SPACES = re.compile(r"\s{2,}")
# 剩下没被关键词命中的括注：内容长（≥12 字）或带逗号的，基本都是营销性副标题，也删掉
_RE_LONG_PAREN = re.compile(r"[（(]([^）)]{0,60})[）)]")


def _drop_marketing_paren(m) -> str:
    inner = m.group(1)
    if len(inner) >= 12 or any(ch in inner for ch in "，,、;"):
        return " "
    return m.group(0)


def clean_title(raw: str) -> str:
    t = (raw or "").strip()
    t = _RE_SQUARE.sub(" ", t)
    t = _RE_PAREN.sub(" ", t)
    t = _RE_LONG_PAREN.sub(_drop_marketing_paren, t)
    t = _RE_SPACES.sub(" ", t).strip(" ·—-_|｜:：,，")
    return t


def clean_author(raw: str) -> str:
    a = (raw or "").strip()
    a = _RE_AUTHOR_JUNK.sub("", a).strip()
    a = _RE_SPACES.sub(" ", a).strip(" ，,;；|")
    return a


def clean_publisher(raw: str) -> str:
    p = (raw or "").strip()
    p = _RE_SQUARE.sub(" ", p)
    p = _RE_SPACES.sub(" ", p).strip(" ，,;；|")
    return p


# --------------------------------------------------------------------------- #
# 引文格式拆分："作者. 书名. 出版地: 出版社, 年份." -> 三个字段
# --------------------------------------------------------------------------- #
# 分期符号：中文句点、英文句点+空格、句号
_RE_CITE_SPLIT = re.compile(r"[.．。]\s*")
_RE_YEAR = re.compile(r"\b(1[5-9]\d{2}|20\d{2})\b")
_RE_BRACKET_TAG = re.compile(r"\[[A-Za-z]{1,3}\]|\[[^\]]{0,8}\]")
_RE_AUTHOR_HINT = re.compile(r"著|编|译|校|(\(\w+\))|（[^）]{1,6}）")


def _looks_like_author(seg: str) -> bool:
    seg = seg.strip()
    if not (1 < len(seg) <= 60):
        return False
    if _RE_AUTHOR_HINT.search(seg):
        return True
    # 纯人名：2~6 个汉字，或用逗号隔开的若干人名（无数字）
    if re.fullmatch(r"[\u4e00-\u9fa5·]{2,8}", seg):
        return True
    if re.fullmatch(r"[A-Za-z.\-·' ]{3,50}", seg) and "," not in seg:
        return True
    if seg.count(",") >= 1 and not re.search(r"\d{4}", seg):
        return True
    return False


def split_citation(text: str) -> dict | None:
    """把参考文献式的一行拆成 {title, author, publisher}；拆不出来返回 None。

    典型输入：
      "吴国盛. 技术哲学讲演录. 北京: 中国人民大学出版社, 2008."
      "（美）麦克莱伦三世，王鸣阳 译. 世界史上的科学技术[M]. 上海: 上海科技教育出版社, 2008: 200."
      "Diana Lange. Maps and Colours. Leiden: Brill, 2024."
    """
    raw = (text or "").strip()
    if not raw:
        return None
    segs = [s.strip(" 　") for s in _RE_CITE_SPLIT.split(raw) if s.strip(" 　")]
    if len(segs) < 2:
        return None
    # 去掉 [M] / [J] 之类的文献类型标记
    segs = [_RE_BRACKET_TAG.sub("", s).strip() for s in segs]

    author = ""
    title = ""
    rest = ""
    if len(segs) >= 2 and _looks_like_author(segs[0]):
        author, title = segs[0], segs[1]
        rest = " ".join(segs[2:]) if len(segs) > 2 else ""
    else:
        title = segs[0]
        rest = " ".join(segs[1:])

    title = clean_title(title)
    if not title:
        return None

    publisher = ""
    if rest:
        # 优先取「出版地: 出版社」
        m = re.search(r"[:：]\s*([^,，;；:：]{1,40})", rest)
        if m:
            publisher = m.group(1)
        else:
            publisher = re.split(r"[,，]", rest)[0]
        publisher = _RE_YEAR.sub("", publisher)
        publisher = re.sub(r"[:：]\s*\d+\s*$", "", publisher)
        publisher = clean_publisher(publisher)

    author = clean_author(re.sub(r"[\[\]]", "", author))
    if not (author or publisher):
        return None
    return {"title": title, "author": author, "publisher": publisher}


def normalize_book_item(item: dict) -> dict:
    """单条书目归一化：字段齐全就清洗，字段缺失或书名里塞了引文就尝试拆分。"""
    title = clean_title(str(item.get("title") or item.get("name") or ""))
    author = clean_author(str(item.get("author") or ""))
    publisher = clean_publisher(str(item.get("publisher") or ""))

    needs_split = (not publisher) or ("." in title) or ("．" in title) or ("。" in title)
    if needs_split:
        parsed = split_citation(str(item.get("title") or item.get("name") or ""))
        if parsed:
            title = parsed["title"] or title
            author = author or parsed["author"]
            publisher = publisher or parsed["publisher"]

    if not title:
        return {}
    return {"title": title, "author": author, "publisher": publisher}


def merge_books(groups) -> list[dict]:
    """多批识别结果合并去重（按归一化书名）。"""
    seen, out = set(), []
    for group in groups:
        for b in group or []:
            key = re.sub(r"[\s\W_]+", "", (b.get("title") or "").lower())
            if key and key not in seen:
                seen.add(key)
                out.append(b)
    return out


# --------------------------------------------------------------------------- #
# 解析
# --------------------------------------------------------------------------- #
def _loads_loose(s: str):
    try:
        return json.loads(s)
    except json.JSONDecodeError:
        return None


def _books_from_obj(data) -> list[dict]:
    books: list[dict] = []

    def push(item):
        if isinstance(item, str):
            normalized = normalize_book_item({"title": item})
            if normalized:
                books.append(normalized)
        elif isinstance(item, dict):
            normalized = normalize_book_item(item)
            if normalized:
                books.append(normalized)

    if isinstance(data, dict):
        raw = data.get("books")
        if raw is None and isinstance(data.get("data"), list):
            raw = data["data"]
        if isinstance(raw, list):
            for item in raw:
                push(item)
    elif isinstance(data, list):
        for item in data:
            push(item)
    return books


def parse_books(content: str) -> list[dict]:
    """从模型输出里抽书籍数组；容忍代码块/前后废话/纯行列表。"""
    if not content:
        return []
    text = content.strip()

    data = _loads_loose(text)
    if data is None:
        m = re.search(r"```(?:json)?\s*(.+?)```", text, re.S)
        if m:
            data = _loads_loose(m.group(1).strip())
    if data is None:
        i, j = text.find("{"), text.rfind("}")
        if i != -1 and j > i:
            data = _loads_loose(text[i:j + 1])

    books = _books_from_obj(data)
    if not books:
        # 兜底：从「思考」里捞 {"books": ...} 片段
        m = re.search(r'\{"books"\s*:\s*\[.*?\]\s*\}', text, re.S)
        if m:
            books = _books_from_obj(_loads_loose(m.group(0)))
    if not books:
        for line in text.splitlines():
            line = line.strip().strip(",，;；")
            line = re.sub(r"^[\-\*\d]+[\.\)、]?\s*", "", line)
            if 1 < len(line) <= 120 and not line.lower().startswith(
                    ("title", "books", "{", "}", "we ", "need ")):
                cleaned = clean_title(line)
                if cleaned:
                    books.append({"title": cleaned, "author": "", "publisher": ""})

    # 去重：按清洗后的书名（忽略大小写与标点）
    seen, out = set(), []
    for b in books:
        key = re.sub(r"[\s\W_]+", "", b["title"].lower())
        if key and key not in seen:
            seen.add(key)
            out.append(b)
    return out[:30]
