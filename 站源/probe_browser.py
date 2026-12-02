#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""用真实浏览器探测江江 TVBox 单仓卡片的展开请求。"""
import asyncio
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from playwright.async_api import async_playwright

URL = "https://tv.xn--9swa.com/api.php"
OUT = Path("站源/probe-output")
OUT.mkdir(parents=True, exist_ok=True)
events = []
responses = []

def save(name, data):
    (OUT / name).write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

async def main():
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page(viewport={"width": 1440, "height": 1000})
        page.on("request", lambda req: events.append({
            "type": "request", "method": req.method, "url": req.url,
            "resource_type": req.resource_type, "post_data": req.post_data
        }))
        async def on_response(resp):
            item = {"url": resp.url, "status": resp.status, "content_type": resp.headers.get("content-type", "")}
            try:
                if any(t in item["content_type"].lower() for t in ("json", "text", "javascript")):
                    body = await resp.text()
                    if len(body) <= 1_000_000:
                        item["body"] = body
                    else:
                        item["body_preview"] = body[:5000]
                        item["body_length"] = len(body)
            except Exception as exc:
                item["body_error"] = str(exc)
            responses.append(item)
        page.on("response", lambda resp: asyncio.create_task(on_response(resp)))

        await page.goto(URL, wait_until="domcontentloaded", timeout=60000)
        await page.wait_for_timeout(10000)
        (OUT / "page-before-click.html").write_text(await page.content(), encoding="utf-8")
        await page.screenshot(path=str(OUT / "page-before-click.png"), full_page=True)

        # 记录页面上所有含中文的可见文本，辅助识别卡片名称和点击目标。
        texts = await page.locator("body").inner_text()
        (OUT / "visible-text.txt").write_text(texts, encoding="utf-8")

        # 尝试点击肥猫卡片；若页面名称被包在卡片内，优先点击其最小可见祖先。
        target = page.get_by_text("肥猫", exact=False).first
        try:
            await target.wait_for(state="visible", timeout=15000)
            await target.click(timeout=10000)
            await page.wait_for_timeout(5000)
        except Exception as exc:
            events.append({"type": "click_error", "target": "肥猫", "error": str(exc)})

        (OUT / "page-after-click.html").write_text(await page.content(), encoding="utf-8")
        await page.screenshot(path=str(OUT / "page-after-click.png"), full_page=True)
        save("network-requests.json", events)
        save("network-responses.json", responses)
        save("summary.json", {
            "source": URL,
            "captured_at": datetime.now(timezone.utc).isoformat(),
            "request_count": len(events),
            "response_count": len(responses),
            "clicked_target": "肥猫",
            "note": "请检查点击前后新增的 fetch/xhr 请求及其响应内容，确认详情接口字段。"
        })
        await browser.close()

if __name__ == "__main__":
    asyncio.run(main())
