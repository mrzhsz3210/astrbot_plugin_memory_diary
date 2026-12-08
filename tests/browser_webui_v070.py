"""Chromium / Edge 阅读页回归，使用隔离的浏览器配置和模拟插件数据。

运行（需要 Chrome、Chromium 或 Edge，以及测试依赖 aiohttp、pypdf）：
    <带 AstrBot 依赖的 python> tests/browser_webui_v070.py
可通过 CHROME_BIN 指定浏览器可执行文件。
"""

from __future__ import annotations

import asyncio
import base64
import functools
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import aiohttp
from pypdf import PdfReader


ROOT = Path(__file__).resolve().parents[1]
VIEW = ROOT / "views" / "diary-book"

MOCK = r"""
document.documentElement.dataset.theme = localStorage.getItem("diaryTestMode") || "light";
window.__saveBodies = [];
window.__materialLoads = 0;
window.__searchParams = null;
window.__failSave = false;
window.__localPanel = true;
window.__localWrites = [];
const removedDays = new Set();
window.__trashDays = 7;
window.__deleteError = "";
window.AstrBotPluginView = {
  ready: async () => {},
  apiGet: async (endpoint, params = {}) => {
    if (endpoint === "share/capabilities") return {local_save: __localPanel, max_pdf_bytes: 16777216};
    if (endpoint === "prefs") {
      const fallback = {font_size: 16, font_family: "kai", paper: "default", backdrop: "default", paper_theme: "warm"};
      return {prefs: JSON.parse(localStorage.getItem("diaryTestPrefs") || JSON.stringify(fallback)), brand: "测试"};
    }
    if (endpoint === "users") return {users: [
      {file_key: "0123456789abcdef", nickname: "阿罗", owner: "10001", owner_known: true, protected: false, day_count: 3, latest: "2026-11-28", size: 100},
      {file_key: "fedcba9876543210", nickname: "阿罗", owner: "10001::p::~sample", account: "10001", persona: "阿 栀", owner_known: true, protected: false, day_count: 0, size: 100}
    ]};
    if (endpoint === "days/fedcba9876543210") return {days: []};
    if (endpoint.startsWith("days/")) return {days: [
      {day: "20261029", label: "2026-10-29"},
      {day: "20261107", label: "2026-11-07"},
      {day: "20261128", label: "2026-11-28"}
    ].filter(entry => !removedDays.has(entry.day))};
    if (endpoint.startsWith("day/")) {
      if (!endpoint.endsWith("/20261128")) return {content: "没有批注的旧日记。"};
      return {
        content: "—— 09:30 · 完整 · 写于群聊 · 群:GROUP_PRIVATE_CANARY ——\n\n书在第二层，靠窗那一头。\n\n就把书再翻出来。\n![绿皮书](images/book.png)",
        tk: "TOKEN_PRIVATE_CANARY", owner: "3100000827", internal_id: "BOOK_PRIVATE_CANARY",
        annotations: [
          {id: "note-1", anchor: "书在第二层", note: "下回找颜色，记得先去书架。".repeat(80)},
          {id: "note-2", anchor: "就把书再翻出来", note: "找到了。"}
        ]
      };
    }
    if (endpoint.endsWith("/book.png")) return {found: true, mime: "image/png",
      image: "iVBORw0KGgoAAAANSUhEUgAAAAQAAAABCAIAAAB2XpiaAAAADUlEQVR4nGNomNAARwAorQZBRnmpvwAAAABJRU5ErkJggg=="};
    if (endpoint.startsWith("materials/")) {
      window.__materialLoads += 1;
      return {status: "ok", items: [
        {id: "item-1", status: "pending", scope: "private", source: "plugin-reading",
         submitted_at: "2026-12-08T13:16:00", text: "一起读完了第一章。",
         activity: {provider: "共读插件", participants: "together", outcome: "completed",
                    occurred_at: "2026-12-08T13:15:00+08:00", event_id: "room:3&4"}},
        {id: "item-2", status: "deferred", scope: "private", source: "旧版来源",
         submitted_at: "2026-12-07T09:00:00", text: "旧格式素材"}
      ]};
    }
    if (endpoint.startsWith("search/")) {
      window.__searchParams = JSON.parse(JSON.stringify(params));
      return {results: [{day: "20261107", source: "私聊", scope: "private", entry: "diaries/20261107.md", mode: "full", evidence_type: "mixed", evidence_label: "混合段落", has_explicit: true, source_status: "ok", snippet: "用户相关部分〔她的私人随笔〕"}], total: 1, next_offset: null, tampered: false};
    }
    return {found: false};
  },
  apiPost: async (endpoint, body) => {
    if (endpoint === "share/local") {
      __localWrites.push(body);
      return await new Promise((resolve, reject) => { window.__finishLocal = {resolve, reject}; });
    }
    if (endpoint === "delete_days") {
      if (window.__deleteError) throw new Error(window.__deleteError);
      const present = body.days.filter(day => !removedDays.has(day));
      present.forEach(day => removedDays.add(day));
      return {deleted: present.length, remaining: 3 - removedDays.size,
        missing: body.days.length - present.length, trash_retention_days: window.__trashDays};
    }
    if (endpoint === "prefs/save") {
      window.__saveBodies.push(JSON.parse(JSON.stringify(body)));
      if (window.__failSave) throw new Error("模拟保存失败");
      localStorage.setItem("diaryTestPrefs", JSON.stringify(body.prefs));
      return {saved: true, prefs: body.prefs};
    }
    return {ok: true};
  },
  upload: async () => ({saved: true}),
  download: async () => ({filename: "test.zip"}),
};
"""


def browser_executable() -> str:
    override = os.environ.get("CHROME_BIN")
    if override:
        executable = shutil.which(override)
        if not executable:
            raise RuntimeError(f"CHROME_BIN 指定的浏览器不可执行：{override}")
        return executable
    for candidate in (
        "google-chrome", "google-chrome-stable", "chromium", "msedge",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ):
        executable = shutil.which(candidate)
        if executable:
            return executable
    raise RuntimeError("请安装 Chrome、Chromium 或 Edge，或设置 CHROME_BIN")


async def wait_for_page(session, process, profile, stderr_path):
    deadline = time.monotonic() + 25
    while process.poll() is None and time.monotonic() < deadline:
        try:
            lines = (profile / "DevToolsActivePort").read_text(encoding="ascii").splitlines()
            if lines:
                port = int(lines[0])
                async with session.get(f"http://127.0.0.1:{port}/json/list", timeout=1) as response:
                    targets = await response.json()
                for target in targets:
                    if target.get("type") == "page":
                        return target
        except (OSError, ValueError, aiohttp.ClientError, asyncio.TimeoutError):
            pass
        await asyncio.sleep(0.2)
    status = "启动超时" if process.returncode is None else f"提前退出，退出码 {process.returncode}"
    with stderr_path.open("rb") as stream:
        stream.seek(max(0, stderr_path.stat().st_size - 4000))
        diagnostic = stream.read().decode("utf-8", errors="replace").strip()
    raise RuntimeError(f"{process.args[0]} CDP {status}\n{diagnostic or '浏览器没有输出错误信息'}")


async def call(ws, counter, method, params=None):
    message_id = counter[0] = counter[0] + 1
    await ws.send_json({"id": message_id, "method": method, "params": params or {}})
    while True:
        message = await ws.receive_json()
        if message.get("id") == message_id:
            if "error" in message:
                raise RuntimeError(f"{method}: {message['error']}")
            return message.get("result", {})


async def evaluate(ws, counter, expression):
    result = await call(
        ws,
        counter,
        "Runtime.evaluate",
        {"expression": expression, "returnByValue": True, "awaitPromise": True},
    )
    if result.get("exceptionDetails"):
        raise AssertionError(result["exceptionDetails"])
    return result.get("result", {}).get("value")


async def wait_for(ws, counter, expression):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if await evaluate(ws, counter, expression):
            return
        await asyncio.sleep(0.1)
    raise AssertionError(f"等待页面状态超时：{expression}")


async def wait_ready(ws, counter):
    await wait_for(ws, counter, "document.querySelector('#diaryBody .ann-badge') && !!document.documentElement.dataset.paperTheme")


async def click(ws, counter, selector, *, touch=False):
    point = await evaluate(ws, counter, f"""(async function(){{
      const el = document.querySelector({json.dumps(selector)});
      if (!el) throw Error('找不到 ' + {json.dumps(selector)});
      el.scrollIntoView({{block: 'nearest'}});
      await new Promise(requestAnimationFrame);
      const rect = el.getBoundingClientRect();
      const x = rect.x + rect.width / 2, y = rect.y + rect.height / 2;
      const hit = document.elementFromPoint(x, y);
      if (!rect.width || !rect.height || !el.contains(hit)) throw Error('无法点击 ' + {json.dumps(selector)});
      return {{x,y}};
    }})()""")
    if touch:
        await call(ws, counter, "Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [point]})
        await call(ws, counter, "Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
        return
    await call(ws, counter, "Input.dispatchMouseEvent", {"type": "mouseMoved", **point})
    for event in ("mousePressed", "mouseReleased"):
        await call(ws, counter, "Input.dispatchMouseEvent",
                   {"type": event, **point, "button": "left", "clickCount": 1})


async def select_theme(ws, counter, theme):
    if not await evaluate(ws, counter, "btnPaper.getClientRects().length > 0"):
        await click(ws, counter, "#btnSettings")
    await click(ws, counter, "#btnPaper")
    await click(ws, counter, f'.theme-item[data-paper-theme="{theme}"]')
    return await evaluate(
        ws,
        counter,
        f"""(function(){{
          const root = document.documentElement;
          const style = getComputedStyle(root);
          function lum(hex) {{
            const h = hex.trim().replace('#', '');
            const channels = [0, 2, 4].map(i => parseInt(h.slice(i, i + 2), 16) / 255)
              .map(v => v <= 0.04045 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4));
            return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2];
          }}
          function contrast(color) {{
            const values = [lum(style.getPropertyValue('--paper')), lum(style.getPropertyValue(color))].sort((a, b) => b - a);
            return (values[0] + 0.05) / (values[1] + 0.05);
          }}
          return {{
            theme: root.dataset.paperTheme,
            paper: style.getPropertyValue('--paper').trim(),
            body: getComputedStyle(document.body).backgroundColor,
            contrasts: ['--ink', '--ink-soft', '--accent'].map(contrast),
            active: document.querySelector('.theme-item[data-paper-theme="{theme}"]').classList.contains('active'),
            pressed: document.querySelector('.theme-item[data-paper-theme="{theme}"]').getAttribute('aria-pressed'),
            otherPressed: document.querySelector('.theme-item[data-paper-theme="{("warm" if theme == "classic" else "classic")}"]').getAttribute('aria-pressed')
          }};
        }})()""",
    )


async def check_annotation_labels(ws, counter, expected_numbers):
    labels = await evaluate(ws, counter, """[...document.querySelectorAll('.ann-badge')].flatMap(badge => {
      const card = document.getElementById(badge.getAttribute('aria-controls'));
      if (!card.getClientRects().length) return [];
      return [[badge.textContent, card.querySelector('.ann-label').innerText,
        badge.getAttribute('aria-label'), card.getAttribute('aria-label')]];
    })""")
    assert labels == [[str(n), str(n), f"第 {n} 条页边批注", f"第 {n} 条页边批注"]
                      for n in expected_numbers], labels


async def check_desktop_reader(ws, counter):
    await wait_for(ws, counter, """
      document.querySelectorAll('.month-heading').length === 2 &&
      document.querySelector('.ann-card').getBoundingClientRect().width > 0 &&
      !!document.querySelector('figure.img-loaded.landscape img')
    """)
    await check_annotation_labels(ws, counter, [1, 2])
    layout = await evaluate(ws, counter, """(() => {
      const rect = el => el.getBoundingClientRect();
      const [card, second] = [...document.querySelectorAll('.ann-card')].map(rect);
      const body = rect(diaryBody);
      return {headings: [...document.querySelectorAll('.month-heading')].map(el => el.textContent),
        directory: rect(pageLeft).width, sheet: rect(pageRight).width,
        noteInMargin: card.x >= body.right - 1 && card.right <= rect(pageRight).right + 1,
        separateNotes: card.bottom <= second.top + 1,
        checksHidden: !document.querySelector('.day-check').getClientRects().length};
    })()""")
    assert "11" in layout["headings"][0] and "10" in layout["headings"][1], layout
    assert 0 < layout["directory"] < layout["sheet"] / 2, layout
    assert layout["noteInMargin"] and layout["separateNotes"] and layout["checksHidden"], layout
    assert await evaluate(ws, counter, "btnNext.disabled && !btnPrev.disabled")
    await click(ws, counter, "#btnPrev")
    await wait_for(ws, counter, "diaryBody.textContent.includes('没有批注的旧日记')")
    centered = await evaluate(ws, counter, """(() => {
      const text = diaryBody.getBoundingClientRect(), page = pageRight.getBoundingClientRect();
      return Math.abs((text.left + text.right) - (page.left + page.right)) < 25;
    })()""")
    assert centered, "无批注的日记应在正文页居中"
    await click(ws, counter, "#btnNext")
    await wait_ready(ws, counter)


async def download_share(ws, counter, directory):
    directory.mkdir()
    await call(ws, counter, "Browser.setDownloadBehavior", {
        "behavior": "allow", "downloadPath": str(directory),
    })
    await wait_for(ws, counter, "shareDialog.open && !shareDownload.disabled")
    await click(ws, counter, "#shareDownload")
    deadline = time.monotonic() + 25
    while time.monotonic() < deadline:
        for file in directory.glob("*.pdf"):
            if file.read_bytes().rstrip().endswith(b"%%EOF"):
                return file
        await asyncio.sleep(0.1)
    raise AssertionError("点击下载后没有收到完整的 PDF")


def read_share_pdf(file):
    reader = PdfReader(file, strict=True)
    for page in reader.pages:
        assert abs(float(page.mediabox.width) - 148 * 72 / 25.4) < 0.1
        assert abs(float(page.mediabox.height) - 210 * 72 / 25.4) < 0.1
    text = "".join("".join(page.extract_text().split()) for page in reader.pages)
    raw = file.read_bytes()
    for marker in ("3100000827", "GROUP_PRIVATE_CANARY", "BOOK_PRIVATE_CANARY", "TOKEN_PRIVATE_CANARY",
                   "0123456789abcdef", "note-1", "note-2", "user_key.txt", "images/book.png"):
        assert marker not in text + file.name + str(reader.metadata), marker
        assert marker.encode() not in raw, marker
    assert not reader.attachments
    assert "MemoryDiary·记忆日记" in text, text[-200:]
    return text, len(reader.pages)


async def check_share_pdf(ws, counter, tmp):
    await click(ws, counter, "#btnSharePage")
    await wait_for(ws, counter, "shareDialog.open && !shareDownload.disabled")
    assert await evaluate(ws, counter, """!shareNotes.checked && !shareSignature.value &&
        !shareImage.value && !shareBody.value.includes("GROUP_PRIVATE_CANARY") &&
        !shareBody.value.includes("images/")""")
    await evaluate(ws, counter, "window.__plainPixels = sharePreview.toDataURL()")
    await click(ws, counter, "#shareNotes")
    assert await evaluate(ws, counter, "sharePreview.toDataURL() !== __plainPixels")
    await click(ws, counter, "#shareNotes")
    assert await evaluate(ws, counter, "sharePreview.toDataURL() === __plainPixels"), "关闭批注应恢复无角标、无下划线的纸页"
    await click(ws, counter, "#shareNotes")
    await evaluate(ws, counter, """shareImage.value = shareImage.options[1].value;
        shareImage.dispatchEvent(new Event("change", {bubbles: true}))""")
    two_notes = await download_share(ws, counter, tmp / "two-notes")
    await wait_for(ws, counter, "shareResult.textContent.includes('下载') && shareResult.textContent.includes('.pdf')")
    await check_local_save(ws, counter, two_notes)
    text, pages = read_share_pdf(two_notes)
    assert "书在第二层" in text and "就把书再翻出来" in text and "找到了。" in text
    # A footnote can continue across an intervening folio and page heading.
    assert text.count("颜") == text.count("架") == 80
    assert "书在第二层1" in text and "就把书再翻出来2" in text
    assert pages > 1

    # Reopen even if a future UI chooses to close immediately after downloading.
    if not await evaluate(ws, counter, "shareDialog.open"):
        await click(ws, counter, "#btnSharePage")
        await click(ws, counter, "#shareNotes")
    await evaluate(ws, counter, """shareBody.value = "我眼中的她\\n就把书再翻出来。\\n\\n" +
        "【这几天】\\n　　" + "甲".repeat(1800) + "\\n\\n" +
        Array.from({length: 64}, (_, i) => "第" + String(i + 1).padStart(2, "0") +
          "段，沿着石阶走到湖边，记下风从哪一面来。").join("\\n\\n") + "\\n\\n回家了。";
        shareBody.dispatchEvent(new Event("input", {bubbles: true}));
        shareSignature.value = "青禾";
        shareSignature.dispatchEvent(new Event("input", {bubbles: true}));""")
    await wait_for(ws, counter, "!shareDownload.disabled && !shareNext.disabled")
    first_pixels = await evaluate(ws, counter, "sharePreview.toDataURL()")
    await click(ws, counter, "#shareNext")
    assert not await evaluate(ws, counter, "sharePrev.disabled")
    assert first_pixels != await evaluate(ws, counter, "sharePreview.toDataURL()")
    await click(ws, counter, "#sharePrev")
    edited = await download_share(ws, counter, tmp / "edited")
    text, pages = read_share_pdf(edited)
    assert pages > 1 and "回家了。" in text and "青禾" in text and "经编辑" in text
    assert "就把书再翻出来1" in text and "1找到了。" in text
    assert "书在第二层" not in text and "下回找颜色" not in text
    assert text.count("甲") == 1800
    check_paragraph_positions(edited)
    for i in range(1, 65):
        assert text.count(f"第{i:02}段") == 1, i
    if await evaluate(ws, counter, "shareDialog.open"):
        await click(ws, counter, "#shareCancel")
    assert await evaluate(ws, counter, "diaryBody.textContent.includes('书在第二层')")

    await evaluate(ws, counter, "window.__localPanel = false")
    await click(ws, counter, "#btnPrev")
    await wait_for(ws, counter, "diaryBody.textContent.includes('没有批注的旧日记')")
    await click(ws, counter, "#btnSharePage")
    plain = await download_share(ws, counter, tmp / "plain")
    assert await evaluate(ws, counter, "shareSaveLocal.hidden && shareDownload.classList.contains('share-primary')")
    text, pages = read_share_pdf(plain)
    assert pages == 1 and "没有批注的旧日记。" in text and "星期六" in text
    assert "青禾" not in text and "找到了" not in text and "群:" not in text
    if await evaluate(ws, counter, "shareDialog.open"):
        await click(ws, counter, "#shareCancel")
    await click(ws, counter, "#btnNext")
    await wait_ready(ws, counter)


async def check_local_save(ws, counter, downloaded):
    await wait_for(ws, counter, "!shareSaveLocal.hidden && !shareSaveLocal.disabled")
    await click(ws, counter, "#shareSaveLocal")
    await wait_for(ws, counter, "__localWrites.length === 1")
    assert await evaluate(ws, counter, "shareSaveLocal.disabled")
    await evaluate(ws, counter, "shareSaveLocal.click()")
    sent = await evaluate(ws, counter, "__localWrites[0]")
    assert sent["file_key"] == "0123456789abcdef" and sent["day"] == "20261128"
    assert base64.b64decode(sent["pdf"], validate=True) == downloaded.read_bytes()
    await evaluate(ws, counter, """__finishLocal.resolve({
        saved_to: '/Downloads/记忆日记-2026-11-28.pdf', filename: '记忆日记-2026-11-28.pdf', revealed: false
    })""")
    await wait_for(ws, counter, "shareResult.textContent.includes('/Downloads/记忆日记-2026-11-28.pdf')")
    assert await evaluate(ws, counter, "__localWrites.length === 1 && !shareResult.hidden")
    assert await evaluate(ws, counter, "shareSaveLocal.disabled"), "同一预览已保存，重复点击不应再写一份"

    # A delayed save acknowledgement must not replace the result of a newer edit.
    await evaluate(ws, counter, """shareSignature.value = "第一份"; shareSignature.dispatchEvent(new Event("input"));""")
    await wait_for(ws, counter, "!shareSaveLocal.disabled")
    await click(ws, counter, "#shareSaveLocal")
    await wait_for(ws, counter, "__localWrites.length === 2")
    await evaluate(ws, counter, """window.__olderSave = __finishLocal;
        shareSignature.value = "修订稿"; shareSignature.dispatchEvent(new Event("input"));""")
    await wait_for(ws, counter, "!shareSaveLocal.disabled")
    await click(ws, counter, "#shareSaveLocal")
    await wait_for(ws, counter, "__localWrites.length === 3")
    await evaluate(ws, counter, """__olderSave.resolve({saved_to: '/Downloads/stale.pdf', revealed: true})""")
    assert await evaluate(ws, counter, "shareSaveLocal.disabled && !shareResult.textContent.includes('stale.pdf')")
    await evaluate(ws, counter, """__finishLocal.reject(new Error("本机保存请求未完成"))""")
    await wait_for(ws, counter, "!shareSaveLocal.disabled && !shareResult.hidden")
    assert await evaluate(ws, counter, "!shareDownload.disabled && shareSignature.value === '修订稿'")


def check_paragraph_positions(file):
    # Use the downloaded text layer to measure typesetting in PDF points.
    positions = {}
    wrapped = []
    for i, page in enumerate(PdfReader(file).pages):
        def collect(text, cm, tm, font, size):
            value = text.strip()
            if value in ("我眼中的她", "【这几天】", "回家了。"):
                positions[value] = tm[4]
            if value and set(value) == {"甲"}:
                wrapped.append((i, tm[4], size))
        page.extract_text(visitor_text=collect)
    margin = positions["【这几天】"]
    assert positions["我眼中的她"] == margin
    assert wrapped[0][0] < wrapped[-1][0], "长段落应跨页"
    indent = 2 * wrapped[0][2]
    assert abs(wrapped[0][1] - margin - indent) < 0.01, "已有全角空格的段落只缩进一次"
    assert abs(positions["回家了。"] - margin - indent) < 0.01
    assert all(abs(x - margin) < 0.01 for _, x, _ in wrapped[1:]), "折行与跨页续行顶格"


async def check_share_navigation(ws, counter):
    # Both books have the same date. Hold the first book's picture until the
    # second book is already open in the editor.
    await evaluate(ws, counter, """window.__originalGet = AstrBotPluginView.apiGet;
      AstrBotPluginView.apiGet = async (endpoint, params) => {
        if (endpoint.startsWith("image/0123456789abcdef/"))
          await new Promise(resolve => { window.__finishOldImage = resolve; });
        if (endpoint === "days/fedcba9876543210")
          return {days: [{day: "20261128", label: "2026-11-28"}]};
        if (endpoint.startsWith("day/fedcba9876543210/"))
          return {content: "另一本同日的橘子。"};
        return __originalGet(endpoint, params);
      };""")
    await click(ws, counter, "#btnPrev")
    await wait_for(ws, counter, "diaryBody.textContent.includes('旧日记')")
    await click(ws, counter, "#btnNext")
    await wait_for(ws, counter, "!!window.__finishOldImage && !btnSharePage.hidden")
    await click(ws, counter, "#btnSharePage")
    await wait_for(ws, counter, "shareDialog.open")
    await evaluate(ws, counter, """userSelect.value = "fedcba9876543210";
        userSelect.dispatchEvent(new Event("change"))""")
    await wait_for(ws, counter, "!shareDialog.open && diaryBody.textContent.includes('另一本同日')")
    await click(ws, counter, "#btnSharePage")
    await evaluate(ws, counter, "__finishOldImage()")
    await wait_for(ws, counter, "!shareDownload.disabled")
    assert await evaluate(ws, counter, """shareBody.value === "另一本同日的橘子。" &&
        shareImageRow.hidden && shareNotesRow.hidden""")
    await click(ws, counter, "#shareCancel")

    # A late body must not arm the share action on a failed/locked page.
    await evaluate(ws, counter, """AstrBotPluginView.apiGet = async (endpoint, params) => {
        if (endpoint.endsWith("/20261107"))
          return await new Promise(resolve => { window.__finishOldDay = resolve; });
        if (endpoint.endsWith("/20261128") && window.__tamperNext) return {tampered: true};
        return __originalGet(endpoint, params);
      };
      userSelect.value = "0123456789abcdef"; userSelect.dispatchEvent(new Event("change"))""")
    await wait_ready(ws, counter)
    await click(ws, counter, "#btnPrev")
    await wait_for(ws, counter, "!!window.__finishOldDay && (btnSharePage.disabled || btnSharePage.hidden)")
    await evaluate(ws, counter, """window.__tamperNext = true;
        document.querySelector('.day-button').click(); __finishOldDay({content:"过时的正文"});""")
    await wait_for(ws, counter, "diaryBody.textContent.includes('验签失败')")
    assert await evaluate(ws, counter, "!shareDialog.open && (btnSharePage.hidden || btnSharePage.disabled)")
    await evaluate(ws, counter, "AstrBotPluginView.apiGet = __originalGet; document.querySelector('.day-button').click()")
    await wait_ready(ws, counter)


async def check_mobile_reader(ws, counter):
    await click(ws, counter, "#btnSharePage", touch=True)
    await wait_for(ws, counter, "shareDialog.open && !shareDownload.disabled")
    await click(ws, counter, "#shareJump", touch=True)
    assert await evaluate(ws, counter, """shareDialog.scrollWidth <= shareDialog.clientWidth + 1 &&
        sharePreview.getBoundingClientRect().width > 240 &&
        sharePreview.getBoundingClientRect().right <= innerWidth + 1""")
    await click(ws, counter, "#shareCancel", touch=True)
    await click(ws, counter, "#btnToc")
    await click(ws, counter, "#btnSelectDays")
    await click(ws, counter, ".day-check")
    assert await evaluate(ws, counter, "!btnBatchDelete.disabled && !!document.querySelector('.ann-badge')")
    await click(ws, counter, "#btnBatchDelete")
    assert await evaluate(ws, counter, "!dialogMask.hidden && !!dialogWarning.textContent.trim()")
    await click(ws, counter, "#dialogCancel")
    await click(ws, counter, "#btnSelectDays")
    await click(ws, counter, ".day-button")
    await wait_for(ws, counter, "btnToc.getAttribute('aria-expanded') === 'false'")
    await click(ws, counter, ".ann-badge", touch=True)
    await wait_for(ws, counter, "document.querySelector('.ann-card').getBoundingClientRect().width > 0")
    await check_annotation_labels(ws, counter, [1])
    fits = await evaluate(ws, counter, """(() => {
      const card = document.querySelector('.ann-card'), box = card.getBoundingClientRect();
      const inside = document.elementFromPoint(box.left + 5, box.bottom - 5);
      return {within: box.left >= 0 && box.right <= innerWidth && box.top >= 0 && box.bottom <= innerHeight,
        shown: card.contains(inside), scrolls: card.scrollHeight > card.clientHeight};
    })()""")
    assert all(fits.values()), fits


async def check_delete_feedback(ws, counter):
    # 留下有批注的最新一篇继续测试，删除前一篇时先模拟回收站写入失败。
    await click(ws, counter, "#btnSelectDays")
    await click(ws, counter, ".day-row:nth-child(2) .day-check")
    await evaluate(ws, counter, "window.__deleteError = '回收站写入失败'")
    await click(ws, counter, "#btnBatchDelete")
    await click(ws, counter, "#dialogOk")
    await wait_for(ws, counter, "toast.textContent.includes('回收站写入失败') && !btnBatchDelete.disabled")
    assert await evaluate(ws, counter, "document.querySelectorAll('.day-check:checked').length === 1")
    await evaluate(ws, counter, "window.__deleteError = ''")
    await click(ws, counter, "#btnBatchDelete")
    await click(ws, counter, "#dialogOk")
    await wait_for(ws, counter, """
      toast.textContent.includes('7 天内私聊发送 /恢复日记') && document.querySelectorAll('.day-row').length === 2
    """)
    await click(ws, counter, "#btnSelectDays")
    await click(ws, counter, ".month-group:last-child .day-check")
    await evaluate(ws, counter, "window.__trashDays = 0")
    await click(ws, counter, "#btnBatchDelete")
    await click(ws, counter, "#dialogOk")
    await wait_for(ws, counter, """
      toast.textContent.includes('本次为永久删除') && document.querySelectorAll('.day-row').length === 1
    """)


async def run_browser_test():
    browser = browser_executable()
    tmp = Path(tempfile.mkdtemp(prefix="memory_diary_webui_browser_"))
    webroot = tmp / "www"
    shutil.copytree(VIEW, webroot)
    index = webroot / "index.html"
    index.write_text(
        index.read_text(encoding="utf-8").replace(
            '<script type="module"', f"<script>{MOCK}</script>\n<script type=\"module\""
        ),
        encoding="utf-8",
    )
    handler = functools.partial(SimpleHTTPRequestHandler, directory=str(webroot))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    profile = tmp / "browser-profile"
    stderr_path = tmp / "browser.stderr"
    proc = None
    try:
        with stderr_path.open("wb") as stderr:
            proc = subprocess.Popen(
                [
                    browser, "--headless=new", "--disable-gpu", "--no-first-run",
                    f"--user-data-dir={profile}", "--remote-debugging-port=0", "about:blank",
                ],
                stdout=subprocess.DEVNULL,
                stderr=stderr,
            )
        async with aiohttp.ClientSession() as session:
            page = await wait_for_page(session, proc, profile, stderr_path)
            async with session.ws_connect(page["webSocketDebuggerUrl"], max_msg_size=0) as ws:
                counter = [0]
                await call(ws, counter, "Page.enable")
                await call(ws, counter, "Runtime.enable")
                await call(
                    ws, counter, "Emulation.setDeviceMetricsOverride",
                    {"width": 1280, "height": 900, "deviceScaleFactor": 1, "mobile": False},
                )
                url = f"http://127.0.0.1:{server.server_address[1]}/index.html"
                await call(ws, counter, "Page.navigate", {"url": url})
                await wait_ready(ws, counter)
                await check_desktop_reader(ws, counter)
                await check_share_pdf(ws, counter, tmp)
                await check_share_navigation(ws, counter)
                await check_delete_feedback(ws, counter)

                state = await evaluate(ws, counter, """(function(){
                  document.getElementById('btnSearch').click();
                  return {panel: !toolsPanel.hidden, search: !searchTools.hidden,
                    materials: !materialTools.hidden,
                    aria: btnSearch.getAttribute('aria-expanded'), focus: document.activeElement.id};
                })()""")
                assert state == {"panel": True, "search": True, "materials": False, "aria": "true", "focus": "searchQuery"}
                await click(ws, counter, "#searchFilters > summary")
                evidence = await evaluate(ws, counter, """(async function(){
                  searchQuery.value = '翻出来'; searchEvidenceType.value = 'all'; btnRunSearch.click();
                  await new Promise(resolve => setTimeout(resolve, 100));
                  const badge = document.querySelector('.evidence-badge');
                  return {params: __searchParams, badge: badge && badge.textContent,
                    badgeClass: badge && badge.className, explicit: document.querySelector('.evidence-explicit')?.textContent,
                    snippet: document.querySelector('.evidence-card p')?.textContent,
                    badgeColor: badge && getComputedStyle(badge).color,
                    accent: getComputedStyle(document.documentElement).getPropertyValue('--accent').trim()};
                })()""")
                assert evidence["params"]["evidence_type"] == "all" and evidence["params"]["q"] == "翻出来"
                assert evidence["badge"] == "混合段落" and "evidence-mixed" in evidence["badgeClass"]
                assert evidence["explicit"] == "显式交代" and "〔她的私人随笔〕" in evidence["snippet"]
                assert evidence["badgeColor"] and evidence["accent"]
                state = await evaluate(ws, counter, """(function(){
                  btnSearch.click(); return {panel: toolsPanel.hidden, search: searchTools.hidden,
                    materials: materialTools.hidden, aria: btnSearch.getAttribute('aria-expanded'),
                    focus: document.activeElement.id, height: toolsPanel.getBoundingClientRect().height};
                })()""")
                assert state == {"panel": True, "search": True, "materials": True, "aria": "false", "focus": "btnSearch", "height": 0}

                await click(ws, counter, "#btnSearch")
                await click(ws, counter, "#btnMore")
                await click(ws, counter, "#btnMaterials")
                state = await evaluate(ws, counter, """(async function(){
                  await new Promise(resolve => setTimeout(resolve, 100));
                  return {search: !searchTools.hidden, materials: !materialTools.hidden,
                    searchAria: btnSearch.getAttribute('aria-expanded'),
                    materialsAria: btnMaterials.getAttribute('aria-expanded'), loads: __materialLoads};
                })()""")
                assert state == {"search": False, "materials": True, "searchAria": "false", "materialsAria": "true", "loads": 1}
                cards = await evaluate(ws, counter,
                                       "[...materialResults.querySelectorAll('article')].map(el => el.innerText)")
                assert len(cards) == 2 and all(field in cards[0] for field in (
                    "共读插件", "用户与角色共同", "已完成", "2026-12-08T13:15:00+08:00", "room:3&4")), cards
                assert "旧版来源" in cards[1] and "旧格式素材" in cards[1]
                await click(ws, counter, "#btnCloseMaterials")
                assert await evaluate(ws, counter, "toolsPanel.hidden && document.activeElement === btnMore")
                await click(ws, counter, "#btnMore")
                await click(ws, counter, "#btnMaterials")
                state = await evaluate(ws, counter, """(async function(){
                  await new Promise(resolve => setTimeout(resolve, 100));
                  return {panel: toolsPanel.hidden, loads: __materialLoads};
                })()""")
                assert state == {"panel": False, "loads": 1}, state

                state = await evaluate(ws, counter, """(function(){
                  btnSearch.click();
                  document.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape', bubbles: true}));
                  return {panel: toolsPanel.hidden, focus: document.activeElement.id};
                })()""")
                assert state == {"panel": True, "focus": "btnSearch"}
                state = await evaluate(ws, counter, """(function(){
                  btnSearch.click(); dialogMask.hidden = false;
                  document.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape', bubbles: true}));
                  const afterModal = {modal: dialogMask.hidden, panel: toolsPanel.hidden};
                  document.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape', bubbles: true}));
                  return {afterModal: afterModal, panel: toolsPanel.hidden};
                })()""")
                assert state == {"afterModal": {"modal": True, "panel": False}, "panel": True}

                all_styles = {}
                for mode in ("light", "dark"):
                    await evaluate(
                        ws, counter,
                        f"document.documentElement.dataset.theme='{mode}'; localStorage.setItem('diaryTestMode','{mode}'); true",
                    )
                    warm = await select_theme(ws, counter, "warm")
                    classic = await select_theme(ws, counter, "classic")
                    assert warm["theme"] == "warm" and classic["theme"] == "classic"
                    assert warm["paper"] != classic["paper"] or warm["body"] != classic["body"]
                    assert classic["active"] and classic["pressed"] == "true" and classic["otherPressed"] == "false"
                    assert min(warm["contrasts"] + classic["contrasts"]) >= 4.5
                    all_styles[mode] = {"warm": warm, "classic": classic}
                    await asyncio.sleep(0.65)
                    persisted = await evaluate(
                        ws, counter,
                        "JSON.parse(localStorage.getItem('diaryTestPrefs')).paper_theme",
                    )
                    assert persisted == "classic"
                    bodies = await evaluate(ws, counter, "__saveBodies")
                    assert bodies and bodies[-1]["prefs"]["paper_theme"] == "classic"
                    await call(ws, counter, "Page.reload", {"ignoreCache": True})
                    await wait_ready(ws, counter)
                    restored = await evaluate(
                        ws, counter,
                        "({theme: document.documentElement.dataset.paperTheme, paper: getComputedStyle(document.documentElement).getPropertyValue('--paper').trim()})",
                    )
                    assert restored == {"theme": "classic", "paper": classic["paper"]}

                await evaluate(ws, counter, "window.__failSave = true")
                await select_theme(ws, counter, "warm")
                failure = await evaluate(ws, counter, """(async function(){
                  await new Promise(resolve => setTimeout(resolve, 700));
                  return {text: toast.textContent, visible: !toast.hidden,
                    theme: document.documentElement.dataset.paperTheme,
                    saved: JSON.parse(localStorage.getItem('diaryTestPrefs')).paper_theme};
                })()""")
                assert failure["visible"] and "保存失败" in failure["text"]
                assert failure["theme"] == "warm" and failure["saved"] == "classic"

                custom = await evaluate(ws, counter, """(function(){
                  const root = document.documentElement;
                  root.style.setProperty('--d-paper-image', 'url("data:image/png;base64,AA==")');
                  root.style.setProperty('--d-backdrop-image', 'url("data:image/png;base64,AA==")');
                  book.classList.add('custom-paper'); document.body.classList.add('custom-backdrop');
                  return {paper: getComputedStyle(pageRight).backgroundImage,
                    backdrop: getComputedStyle(document.body).backgroundImage,
                    wash: getComputedStyle(root).getPropertyValue('--paper-wash')};
                })()""")
                assert "linear-gradient" in custom["paper"] and "data:image" in custom["paper"]
                assert "data:image" in custom["backdrop"] and custom["wash"].strip()

                await call(
                    ws, counter, "Emulation.setDeviceMetricsOverride",
                    {"width": 375, "height": 800, "deviceScaleFactor": 1, "mobile": False},
                )
                await call(ws, counter, "Emulation.setTouchEmulationEnabled", {"enabled": True})
                await check_mobile_reader(ws, counter)
                narrow = await evaluate(ws, counter, """(async function(){
                  if (!toolsPanel.hidden) {
                    if (!searchTools.hidden) btnSearch.click(); else btnMaterials.click();
                  }
                  const collapsed = {scrollWidth: document.documentElement.scrollWidth,
                    panelDisplay: getComputedStyle(toolsPanel).display,
                    panelHeight: toolsPanel.getBoundingClientRect().height};
                  btnSearch.click();
                  if (!searchFilters.open) searchFilters.querySelector('summary').click();
                  btnRunSearch.click();
                  await new Promise(resolve => setTimeout(resolve, 100));
                  const card = document.querySelector('.evidence-card');
                  return {width: innerWidth, collapsed: collapsed,
                    openScrollWidth: document.documentElement.scrollWidth,
                    panelHeight: toolsPanel.getBoundingClientRect().height,
                    filterWidth: searchEvidenceType.getBoundingClientRect().width,
                    cardWidth: card && card.getBoundingClientRect().width};
                })()""")
                assert narrow["collapsed"]["scrollWidth"] <= narrow["width"]
                assert narrow["collapsed"]["panelDisplay"] == "none" and narrow["collapsed"]["panelHeight"] == 0
                assert narrow["openScrollWidth"] <= narrow["width"] and narrow["panelHeight"] > 0
                assert narrow["filterWidth"] > 0 and narrow["cardWidth"] > 0
                labels = await evaluate(ws, counter, "Array.from(userSelect.options, o => o.textContent)")
                assert "人格「阿 栀」" in labels[1] and "QQ 10001" in labels[1]
                assert all("::p::" not in label for label in labels)
                await evaluate(ws, counter, "userSelect.focus()")
                for event in ("keyDown", "keyUp"):
                    await call(ws, counter, "Input.dispatchKeyEvent", {
                        "type": event, "key": "ArrowDown", "code": "ArrowDown", "windowsVirtualKeyCode": 40,
                    })
                await wait_for(ws, counter, "diaryBody.textContent.includes('没有日记')")
                assert await evaluate(ws, counter, """
                  !dayList.childElementCount && !searchResults.childElementCount &&
                  navbar.hidden && toolsPanel.hidden && btnToc.disabled
                """)
                print(json.dumps({
                    "desktop_reader": "passed",
                    "mobile_reader": "passed",
                    "share_pdf": "passed",
                    "fold": "passed",
                    "themes": all_styles,
                    "save_failure": "passed",
                    "custom_images": "passed",
                    "narrow_375": narrow,
                }, ensure_ascii=False, indent=2))
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        server.shutdown()
        server.server_close()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    asyncio.run(run_browser_test())
