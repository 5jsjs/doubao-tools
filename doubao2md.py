#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
doubao2md —— 批量把豆包分享链接（www.doubao.com/thread/xxx）保存成 Markdown 文件。

设计要点
--------
豆包分享页是客户端渲染（SPA），页面骨架里没有对话正文，直接 curl 拿不到内容。
所以本工具提供三种后端，按可靠性从高到低自动回退：

1. cdp   —— 连接一个开着调试端口的浏览器（--remote-debugging-port=9222），
             脚本自己导航、等正文渲染完、抽 DOM 转 Markdown。最可靠，能批量。
2. html  —— 解析你手动「另存为」的 HTML 文件（浏览器保存的是渲染后的 DOM），离线可用。
3. text  —— 解析纯文本粘贴文件（复制的对话内容），只做规整和分轮。

用法
----
    python3 doubao2md.py links.txt                 # 批量，自动选后端
    python3 doubao2md.py links.txt --out _posts --front-matter jekyll
    python3 doubao2md.py --mode cdp --port 9222 links.txt
    python3 doubao2md.py --mode html saved1.html saved2.html
    python3 doubao2md.py --mode text pasted.txt
    python3 doubao2md.py links.txt --dry-run        # 只看计划不落盘

依赖：requests, beautifulsoup4, markdownify；cdp 模式另需 websocket-client。
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

THREAD_RE = re.compile(r"https?://(?:www\.)?doubao\.com/(?:thread|share)/([A-Za-z0-9_\-]+)")
STATE_NAME = ".doubao2md-state.json"

# 分享页上不属于正文的界面文字
NOISE_PATTERNS = [
    r"^AI 生成可能有误.*$",
    r"^和豆包继续聊$",
    r"^复制$",
    r"^分享$",
    r"^登录$",
    r"^下载豆包.*$",
    r"^打开豆包.*$",
    r"^继续追问$",
    r"^内容由 AI 生成.*$",
    r"^\s*$",
]

# 登录墙的特征文字：出现这些说明正文没渲染出来
AUTH_HINTS = ["登录后查看", "扫码登录", "请先登录", "登录以继续", "手机号登录", "验证码登录"]

# 消息节点候选选择器（豆包改版时用 --selector 覆盖即可）
MESSAGE_SELECTORS = [
    "[data-testid*='message']",
    "[data-message-id]",
    "[class*='message-item']",
    "[class*='messageItem']",
    "[class*='message-block']",
    "[class*='messageBlock']",
    "[class*='chat-message']",
    "[class*='message-content']",
    "[class*='messageContent']",
    "[class*='msg-content']",
]

CONTAINER_SELECTORS = [
    "[class*='message-list']",
    "[class*='messageList']",
    "[class*='chat-container']",
    "main",
    "[role='main']",
    "body",
]

USER_HINTS = ["user", "self", "right", "mine", "question", "human"]
BOT_HINTS = ["assistant", "bot", "left", "answer", "reply", "ai-"]


# ----------------------------------------------------------------------------
# 数据结构
# ----------------------------------------------------------------------------
@dataclass
class Turn:
    role: str  # "user" | "assistant" | "unknown"
    text: str  # Markdown


@dataclass
class Doc:
    url: str
    title: str
    turns: list[Turn] = field(default_factory=list)
    date: str = ""
    source: str = "cdp"

    @property
    def slug_title(self) -> str:
        return self.title.strip() or "豆包对话"


# ----------------------------------------------------------------------------
# 工具函数
# ----------------------------------------------------------------------------
def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def http_json(url: str, timeout: float = 5.0) -> dict:
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def sanitize_filename(name: str, max_len: int = 60) -> str:
    name = re.sub(r"[\\/:*?\"<>|\r\n\t]+", " ", name)
    name = re.sub(r"\s+", " ", name).strip()
    name = name.strip(". ")
    if len(name) > max_len:
        name = name[:max_len].rstrip()
    return name or "豆包对话"


def is_noise(line: str) -> bool:
    s = line.strip()
    if not s:
        return True
    return any(re.match(p, s) for p in NOISE_PATTERNS if p)


MATH_RE = re.compile(r"\\\(.+?\\\)|\\\[.+?\\\]|\$\$.+?\$\$", re.S)


def normalize_blocks(md: str) -> str:
    """保证标题、代码块、列表、引用前后有空行，否则 Markdown 会把它们粘成一段。"""
    out: list[str] = []
    in_code = False
    for ln in md.split("\n"):
        stripped = ln.strip()
        if stripped.startswith("```"):
            if not in_code and out and out[-1].strip():
                out.append("")
            out.append(ln)
            in_code = not in_code
            if not in_code:
                out.append("")
            continue
        if in_code:
            out.append(ln)
            continue
        if re.match(r"^#{1,6}\s", stripped):
            if out and out[-1].strip():
                out.append("")
            out.append(stripped)
            out.append("")
            continue
        is_list = bool(re.match(r"^([-*+]|\d+\.)\s", stripped))
        if is_list:
            prev = out[-1].strip() if out else ""
            if prev and not re.match(r"^([-*+]|\d+\.)\s", prev):
                out.append("")
            out.append(ln)
            continue
        if stripped.startswith(">"):
            if out and out[-1].strip() and not out[-1].strip().startswith(">"):
                out.append("")
            out.append(stripped)
            continue
        # 列表结束后紧跟正文时补空行
        if stripped and out and re.match(r"^([-*+]|\d+\.)\s", out[-1].strip()):
            out.append("")
        out.append(ln)
    md = "\n".join(out)
    return re.sub(r"\n{3,}", "\n\n", md)


def clean_markdown(md: str) -> str:
    md = md.replace("\u200b", "").replace("\xa0", " ")
    md = re.sub(r"[ \t]+\n", "\n", md)          # 行尾空白
    md = re.sub(r"\n{3,}", "\n\n", md)          # 连续空行压成一段
    lines = [ln for ln in md.split("\n")]
    # 掉纯噪声行（不碰代码块内部）
    out, in_code = [], False
    for ln in lines:
        if ln.strip().startswith("```"):
            in_code = not in_code
            out.append(ln)
            continue
        if not in_code and is_noise(ln):
            continue
        out.append(ln)
    md = normalize_blocks("\n".join(out))
    return md.strip() + "\n"



BLOCK_TAGS = {"div", "p", "ul", "ol", "pre", "blockquote", "table", "figure",
              "section", "h1", "h2", "h3", "h4", "h5", "h6"}



def promote_leaf_divs(soup) -> None:
    """把只含行内内容的 <div> 升级成 <p>，让 markdownify 用空行分段。"""
    for div in soup.find_all("div"):
        if div.find(BLOCK_TAGS):
            continue
        if not div.get_text(strip=True):
            continue
        div.name = "p"

def split_li_trailing(soup) -> None:
    """把 <li> 末尾的块级内容挪到列表后面，避免和列表项粘成一段。"""
    holders = []
    for li in soup.find_all("li"):
        kids = list(li.children)
        idx = None
        for i, k in enumerate(kids):
            if getattr(k, "name", None) in BLOCK_TAGS:
                idx = i
                break
        if idx is None or idx == 0:
            continue
        prefix = "".join(str(x) for x in kids[:idx])
        if len(re.sub(r"<[^>]+>", "", prefix).strip()) < 3:
            continue  # 整条 li 就是一个块，不拆
        moved = kids[idx:]
        text = re.sub(r"<[^>]+>", "", "".join(str(x) for x in moved)).strip()
        if len(text) < 5:
            continue
        holder = soup.new_tag("div")
        for x in moved:
            holder.append(x.extract())
        holders.append((li, holder))

    for li, holder in holders:
        lst = li.find_parent(["ul", "ol"]) or li
        # 同列表多个 holder 依次插在列表后
        prev = getattr(lst, "_last_holder", None)
        if prev is None:
            lst.insert_after(holder)
        else:
            prev.insert_after(holder)
        if lst is not None:
            try:
                lst._last_holder = holder
            except Exception:
                pass

def guess_role(node) -> str:
    """按 class / 祖先 class 判断这条消息是提问还是回答。"""
    chain = []
    cur = node
    depth = 0
    while cur is not None and depth < 6:
        cls = " ".join(cur.get("class", []) or [])
        chain.append(cls.lower())
        cur = cur.parent
        depth += 1
    blob = " ".join(chain)
    if any(h in blob for h in USER_HINTS):
        return "user"
    if any(h in blob for h in BOT_HINTS):
        return "assistant"
    return "unknown"


def html_to_md(html: str) -> str:
    """HTML → Markdown，并保护 LaTeX（markdownify 会把 c_x 转义成 c\\_x，公式就废了）。"""
    from markdownify import markdownify as md

    stash: list[str] = []

    def _stash(m):
        stash.append(m.group(0))
        return "\x00MATH%d\x00" % (len(stash) - 1)

    def _code_lang(pre):
        code = pre.find("code")
        for el in (code, pre):
            if el is None:
                continue
            for cls in el.get("class", []) or []:
                if cls.startswith("language-"):
                    return cls[len("language-"):]
        return None

    protected = MATH_RE.sub(_stash, html)
    out = md(protected, heading_style="ATX", bullets="-",
             strip=["button", "svg", "img"], code_language_callback=_code_lang)
    for i, expr in enumerate(stash):
        out = out.replace("\x00MATH%d\x00" % i, expr)
    return out


# ----------------------------------------------------------------------------
# HTML → Doc
# ----------------------------------------------------------------------------
def extract_from_html(html: str, url: str = "", selector: str = "") -> Doc:
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "svg", "iframe"]):
        tag.decompose()

    # 1) 还原公式：豆包用 KaTeX 排版，公式在 DOM 里是拼出来的字形，直接取文本会变成 C=(cx,cy,cz)。
    #    公式外层带 copy-text 属性，里面存的就是原始 TeX，优先用它。
    for el in soup.select("[copy-text]"):
        cls = " ".join(el.get("class", []) or []).lower()
        tex = (el.get("copy-text") or "").strip()
        if tex and "math" in cls:
            block = "block" in cls or "display" in cls
            el.replace_with("\n\n%s\n\n" % tex if block else tex)

    # 2) 代码块左上角的语言角标是界面文字，但语言名有用来给围栏标语言
    for el in soup.select("[data-copy-ignore='true'], [class*='code-lang'], [class*='codeLang']"):
        lang = el.get_text(strip=True).lower()
        block = el.find_parent(class_=re.compile("code-block|codeBlock")) or el.find_parent("pre")
        if block is not None and re.fullmatch(r"[a-z+#]{1,12}", lang or ""):
            code = block.find("code") or block.find("pre")
            if code is not None:
                code["class"] = list(code.get("class") or []) + ["language-" + lang]
        el.decompose()

    # 3) 豆包把段落塞在 <li> 里（<li>…<div></div>后续段落</li>），markdownify 会把它们
    #    粘成一条列表项，这里把 li 内的尾部块拆到列表外面。
    split_li_trailing(soup)

    # 4) 豆包用 <div> 当段落，转成 <p> 才能在 Markdown 里保住段落空行
    promote_leaf_divs(soup)

    title = ""
    for sel in ["[class*='thread-title']", "[class*='share-title']", "h1", "title"]:
        el = soup.select_one(sel)
        if el and el.get_text(strip=True):
            title = el.get_text(" ", strip=True)
            break
    title = re.sub(r"\s*[-|]\s*豆包.*$", "", title).strip()

    body_text = soup.get_text("\n", strip=True)
    if any(h in body_text for h in AUTH_HINTS) and len(body_text) < 400:
        raise AuthRequired(
            "页面停在登录墙（检测到「%s」字样）。请在已登录豆包的浏览器里打开该链接，"
            "或用 cdp 模式连一个已登录的浏览器。" % " / ".join(AUTH_HINTS[:2])
        )

    nodes = []
    sels = [selector] if selector else MESSAGE_SELECTORS
    for sel in sels:
        nodes = soup.select(sel)
        if nodes:
            break
    # 只保留最内层消息节点，避免父子重复
    if nodes:
        ids = {id(n) for n in nodes}
        inner = [n for n in nodes if not any(id(c) in ids for c in n.find_all(True))]
        nodes = inner or nodes
    else:
        # 退化：整块正文当一条 assistant 消息
        container = None
        for sel in CONTAINER_SELECTORS:
            container = soup.select_one(sel)
            if container and len(container.get_text(strip=True)) > 80:
                break
        container = container or soup.body or soup
        nodes = [container]

    turns: list[Turn] = []
    prev_role = "assistant"
    for n in nodes:
        md = clean_markdown(html_to_md(str(n)))
        if len(md.strip()) < 2:
            continue
        role = guess_role(n)
        if role == "unknown":
            role = "user" if prev_role == "assistant" else "assistant"
        prev_role = role
        turns.append(Turn(role=role, text=md))

    if not turns:
        raise ExtractError("没能从页面里提取到任何正文节点。")

    # 页面上的日期
    date = ""
    m = re.search(r"(20\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日", body_text)
    if m:
        date = "%04d-%02d-%02d" % tuple(int(x) for x in m.groups())
    return Doc(url=url, title=title, turns=turns, date=date)


class AuthRequired(RuntimeError):
    pass


class ExtractError(RuntimeError):
    pass


# ----------------------------------------------------------------------------
# CDP 后端
# ----------------------------------------------------------------------------
WAIT_JS = r"""
new Promise((resolve) => {
  const started = Date.now();
  let last = -1, stable = 0;
  const tick = () => {
    const t = document.body ? document.body.innerText : "";
    if (t.length === last && t.length > 0) { stable++; } else { stable = 0; }
    last = t.length;
    if ((stable >= 3 && t.length > 150) || Date.now() - started > 25000) {
      resolve({len: t.length, ready: stable >= 3});
      return;
    }
    setTimeout(tick, 400);
  };
  tick();
})
"""


class CDP:
    def __init__(self, ws_url: str, timeout: float = 40.0):
        import websocket  # websocket-client

        self.ws = websocket.create_connection(ws_url, timeout=timeout, max_size=None,
                                              suppress_origin=True)
        self._id = 0

    def send(self, method: str, params: dict | None = None, session_id: str | None = None,
             timeout: float = 40.0) -> dict:
        self._id += 1
        mid = self._id
        msg = {"id": mid, "method": method, "params": params or {}}
        if session_id:
            msg["sessionId"] = session_id
        self.ws.send(json.dumps(msg))
        deadline = time.time() + timeout
        while time.time() < deadline:
            raw = self.ws.recv()
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if data.get("id") == mid:
                if "error" in data:
                    raise RuntimeError("%s: %s" % (method, data["error"]))
                return data.get("result", {})
        raise TimeoutError("CDP %s 超时" % method)

    def close(self) -> None:
        try:
            self.ws.close()
        except Exception:
            pass


CHROME_CANDIDATES = ["google-chrome", "google-chrome-stable", "chromium",
                    "chromium-browser", "microsoft-edge", "msedge", "brave-browser"]


def launch_browser(profile: Path, port: int, wait: float = 25.0) -> subprocess.Popen | None:
    """起一个带调试端口的浏览器（独立 profile，不碰你日常的浏览器配置）。"""
    exe = next((shutil.which(c) for c in CHROME_CANDIDATES if shutil.which(c)), None)
    if not exe:
        log("没找到 Chrome/Chromium/Edge，无法自动启动。请手动开调试端口。")
        return None
    profile.mkdir(parents=True, exist_ok=True)
    log("启动 %s（profile: %s，端口 %d）" % (exe, profile, port))
    proc = subprocess.Popen(
        [exe, "--remote-debugging-port=%d" % port, "--user-data-dir=%s" % profile,
         "--no-first-run", "--no-default-browser-check", "--disable-features=Translate",
         "about:blank"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    deadline = time.time() + wait
    while time.time() < deadline:
        try:
            http_json("http://127.0.0.1:%d/json/version" % port, timeout=2)
            log("调试端口就绪")
            return proc
        except Exception:  # noqa: BLE001
            time.sleep(0.8)
    log("浏览器起来了但调试端口没响应，请检查端口是否被占用。")
    return proc


def fetch_via_cdp(url: str, host: str = "127.0.0.1", port: int = 9222,
                  selector: str = "", wait_ms: int = 25000) -> Doc:
    ver = http_json("http://%s:%d/json/version" % (host, port))
    cdp = CDP(ver["webSocketDebuggerUrl"])
    target_id = None
    try:
        target_id = cdp.send("Target.createTarget", {"url": "about:blank"})["targetId"]
        sid = cdp.send("Target.attachToTarget", {"targetId": target_id, "flatten": True})["sessionId"]
        cdp.send("Page.enable", session_id=sid)
        cdp.send("Page.navigate", {"url": url}, session_id=sid)
        res = cdp.send("Runtime.evaluate", {
            "expression": WAIT_JS, "awaitPromise": True, "returnByValue": True,
        }, session_id=sid, timeout=wait_ms / 1000 + 10)
        info = res.get("result", {}).get("value") or {}
        html = cdp.send("Runtime.evaluate", {
            "expression": "document.documentElement.outerHTML",
            "returnByValue": True,
        }, session_id=sid)["result"]["value"]
        if not info.get("ready", False):
            log("  ! 页面 25s 内没有稳定下来（可能仍在加载或被登录墙挡住），继续尝试解析")
        doc = extract_from_html(html, url=url, selector=selector)
        doc.source = "cdp"
        return doc
    finally:
        if target_id:
            try:
                cdp.send("Target.closeTarget", {"targetId": target_id})
            except Exception:
                pass
        cdp.close()


# ----------------------------------------------------------------------------
# text 后端
# ----------------------------------------------------------------------------
def extract_from_text(raw: str, url: str = "") -> Doc:
    text = raw.replace("\r\n", "\n").strip()
    if not text:
        raise ExtractError("文本文件是空的。")
    title = ""
    lines = text.split("\n")
    if lines and lines[0].startswith("#"):
        title = lines[0].lstrip("#").strip()
        lines = lines[1:]
    blocks = re.split(r"\n(?=\s*(?:你|我|用户|提问|User|Q)\s*[：:]|\s*(?:豆包|助手|回答|Assistant|A)\s*[：:])",
                      "\n".join(lines))
    turns: list[Turn] = []
    for b in blocks:
        b = b.strip()
        if not b:
            continue
        m = re.match(r"^\s*(你|我|用户|提问|User|Q|豆包|助手|回答|Assistant|A)\s*[：:]\s*", b)
        if m:
            tag = m.group(1)
            role = "user" if tag in ("你", "我", "用户", "提问", "User", "Q") else "assistant"
            turns.append(Turn(role=role, text=clean_markdown(b[m.end():])))
        else:
            turns.append(Turn(role="unknown", text=clean_markdown(b)))
    if not turns:
        turns = [Turn(role="unknown", text=clean_markdown(text))]
    return Doc(url=url, title=title or "豆包对话", turns=turns, source="text")


# ----------------------------------------------------------------------------
# 渲染
# ----------------------------------------------------------------------------
def render_md(doc: Doc, front_matter: str = "jekyll", date: str | None = None,
              categories: list[str] | None = None, tags: list[str] | None = None) -> str:
    date = date or doc.date or dt.date.today().isoformat()
    title = doc.slug_title.replace('"', "'")
    parts: list[str] = []

    if front_matter == "jekyll":
        cats = ", ".join(categories or ["对话整理"])
        tg = ", ".join(tags or [])
        parts += [
            "---",
            "layout: post",
            'title: "%s"' % title,
            "date: %s" % date[:10],
            "categories: [%s]" % cats,
        ]
        if tg:
            parts.append("tags: [%s]" % tg)
        if doc.url:
            parts.append('source: "%s"' % doc.url)
        parts += ["---", ""]

    if doc.url:
        parts += ["> 来源：<%s>" % doc.url, ""]

    for i, t in enumerate(doc.turns, 1):
        body = t.text.strip()
        if not body:
            continue
        if t.role == "user":
            parts += ["## 问题" if i == 1 else "## 追问 %d" % (i // 2), "", body, ""]
        elif t.role == "assistant":
            parts += ["## 回答" if i <= 2 else "## 补充", "", body, ""]
        else:
            parts += [body, ""]
    return "\n".join(parts).rstrip() + "\n"


# ----------------------------------------------------------------------------
# 主流程
# ----------------------------------------------------------------------------
def read_urls(paths: Iterable[str]) -> list[str]:
    urls: list[str] = []
    for p in paths:
        path = Path(p)
        if not path.exists():
            if THREAD_RE.search(p):
                urls.append(p.strip())
            else:
                log("跳过不存在的路径：%s" % p)
            continue
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            m = THREAD_RE.search(line)
            if m:
                urls.append(m.group(0))
            elif line.startswith("http"):
                log("跳过非豆包链接：%s" % line)
    seen, out = set(), []
    for u in urls:
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out


def load_state(out_dir: Path) -> dict:
    f = out_dir / STATE_NAME
    if f.exists():
        try:
            return json.loads(f.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pass
    return {}


def save_state(out_dir: Path, state: dict) -> None:
    (out_dir / STATE_NAME).write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def unique_path(out_dir: Path, date: str, title: str) -> Path:
    base = "%s-%s" % (date[:10], sanitize_filename(title))
    p = out_dir / (base + ".md")
    n = 2
    while p.exists():
        p = out_dir / ("%s-%d.md" % (base, n))
        n += 1
    return p


def run(args: argparse.Namespace) -> int:
    out_dir = Path(args.out).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    state = load_state(out_dir)
    ok = skipped = failed = 0

    # 1) HTML 文件模式
    if args.mode == "html" or (args.mode == "auto" and args.inputs and
                               all(Path(p).suffix.lower() in (".html", ".htm") for p in args.inputs)):
        for p in args.inputs:
            path = Path(p)
            if not path.exists():
                log("文件不存在：%s" % p)
                failed += 1
                continue
            log("解析 %s" % path.name)
            try:
                doc = extract_from_html(path.read_text(encoding="utf-8", errors="ignore"),
                                        url=args.source_url or "", selector=args.selector)
                doc.title = doc.title or path.stem
                md = render_md(doc, args.front_matter, args.date,
                               args.categories, args.tags)
                target = unique_path(out_dir, args.date or doc.date or dt.date.today().isoformat(), doc.title)
                if args.dry_run:
                    log("  [dry-run] 将写入 %s（%d 轮）" % (target.name, len(doc.turns)))
                else:
                    target.write_text(md, encoding="utf-8")
                    log("  → %s" % target.name)
                ok += 1
            except AuthRequired as e:
                log("  ! 登录墙：%s" % e)
                failed += 1
            except Exception as e:  # noqa: BLE001
                log("  ! 失败：%s" % e)
                failed += 1
        log("完成：成功 %d，失败 %d" % (ok, failed))
        return 0 if failed == 0 else 1

    # 2) 纯文本模式
    if args.mode == "text":
        for p in args.inputs:
            path = Path(p)
            log("解析 %s" % path.name)
            try:
                doc = extract_from_text(path.read_text(encoding="utf-8", errors="ignore"),
                                        url=args.source_url or "")
                doc.title = doc.title or path.stem
                md = render_md(doc, args.front_matter, args.date, args.categories, args.tags)
                target = unique_path(out_dir, args.date or dt.date.today().isoformat(), doc.title)
                if not args.dry_run:
                    target.write_text(md, encoding="utf-8")
                    log("  → %s" % target.name)
                ok += 1
            except Exception as e:  # noqa: BLE001
                log("  ! 失败：%s" % e)
                failed += 1
        log("完成：成功 %d，失败 %d" % (ok, failed))
        return 0 if failed == 0 else 1

    # 3) 链接模式（cdp）
    urls = read_urls(args.inputs)
    if not urls:
        log("没有解析到任何豆包分享链接。把链接放进 links.txt，一行一个。")
        return 2
    log("共 %d 条链接，后端 cdp（127.0.0.1:%d）" % (len(urls), args.port))

    proc = None
    if args.launch:
        try:
            http_json("http://%s:%d/json/version" % (args.host, args.port), timeout=2)
        except Exception:  # noqa: BLE001
            profile = Path(args.profile).expanduser() if args.profile else \
                Path.home() / ".cache" / "doubao2md" / "profile"
            proc = launch_browser(profile, args.port)

    for idx, url in enumerate(urls, 1):
        key = hashlib.sha1(url.encode()).hexdigest()[:12]
        prev = state.get(url)
        if prev and not args.force:
            exist = out_dir / prev
            if exist.exists():
                log("[%d/%d] 已存在，跳过：%s" % (idx, len(urls), exist.name))
                skipped += 1
                continue
        log("[%d/%d] %s" % (idx, len(urls), url))
        try:
            doc = fetch_via_cdp(url, args.host, args.port, args.selector, args.wait_ms)
            doc.title = doc.title or ("豆包对话-" + key)
            md = render_md(doc, args.front_matter, args.date, args.categories, args.tags)
            target = unique_path(out_dir, args.date or doc.date or dt.date.today().isoformat(), doc.title)
            if args.dry_run:
                log("  [dry-run] → %s（%d 轮、%d 字）" % (target.name, len(doc.turns), len(md)))
            else:
                target.write_text(md, encoding="utf-8")
                state[url] = target.name
                save_state(out_dir, state)
                log("  → %s（%d 轮、%d 字）" % (target.name, len(doc.turns), len(md)))
            ok += 1
        except AuthRequired as e:
            log("  ! 登录墙：%s" % e)
            failed += 1
        except Exception as e:  # noqa: BLE001
            log("  ! 失败：%s" % e)
            failed += 1

    log("完成：成功 %d，跳过 %d，失败 %d" % (ok, skipped, failed))
    if proc is not None and not args.keep_browser:
        log("关闭本次启动的浏览器")
        proc.terminate()
    return 0 if failed == 0 else 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="批量把豆包分享链接 / 已保存的分享页 / 粘贴文本转成 Markdown。")
    p.add_argument("inputs", nargs="+", help="links.txt、HTML 文件或纯文本文件（可多个）")
    p.add_argument("--out", default="./_posts", help="输出目录，默认 ./_posts")
    p.add_argument("--mode", choices=["auto", "cdp", "html", "text"], default="auto")
    p.add_argument("--front-matter", choices=["jekyll", "none"], default="jekyll")
    p.add_argument("--date", default="", help="强制指定日期 YYYY-MM-DD，默认取页面日期或今天")
    p.add_argument("--categories", nargs="*", default=None, help="Jekyll categories")
    p.add_argument("--tags", nargs="*", default=None, help="Jekyll tags")
    p.add_argument("--host", default="127.0.0.1", help="CDP 主机，默认 127.0.0.1")
    p.add_argument("--port", type=int, default=9222, help="CDP 端口，默认 9222")
    p.add_argument("--wait-ms", type=int, default=25000, help="单页最长等待毫秒数")
    p.add_argument("--selector", default="", help="自定义消息节点 CSS 选择器（豆包改版时用）")
    p.add_argument("--source-url", default="", help="html/text 模式下补写的原始链接")
    p.add_argument("--launch", action="store_true",
                   help="端口不通时自动启动一个带调试端口的浏览器（独立 profile，需自己登录一次）")
    p.add_argument("--profile", default="", help="--launch 使用的 profile 目录")
    p.add_argument("--keep-browser", action="store_true", help="脚本结束后不关浏览器")
    p.add_argument("--force", action="store_true", help="已保存过的链接也重新抓")
    p.add_argument("--dry-run", action="store_true", help="只打印计划，不写文件")
    return p


if __name__ == "__main__":
    sys.exit(run(build_parser().parse_args()))
