#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""采集江江 TVBox 页面中的中文单仓源，并探测动态详情接口。"""
import json
import re
import sys
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests

ROOT = Path(__file__).resolve().parent
PAGE_URL = "https://tv.xn--9swa.com/api.php"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/json,*/*",
}
TIMEOUT = 25
CN_RE = re.compile(r"[\u4e00-\u9fff]")
API_RE = re.compile(r"""(?:(?:https?:)?//[^\s"'<>]+|/[^\s"'<>]+)""", re.I)


class PageProbe(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.scripts = []
        self.links = []
        self.inline_scripts = []
        self._script = False
        self._script_src = None
        self._script_text = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag.lower() == "script":
            self._script = True
            self._script_src = attrs.get("src")
            self._script_text = []
        if tag.lower() in ("a", "link") and attrs.get("href"):
            self.links.append({"tag": tag, "href": attrs["href"], "text": ""})

    def handle_data(self, data):
        if self._script:
            self._script_text.append(data)

    def handle_endtag(self, tag):
        if tag.lower() == "script" and self._script:
            if self._script_src:
                self.scripts.append(self._script_src)
            text = "".join(self._script_text).strip()
            if text:
                self.inline_scripts.append(text)
            self._script = False
            self._script_src = None
            self._script_text = []


def dump_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main():
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    session = requests.Session()
    session.headers.update(HEADERS)
    response = session.get(PAGE_URL, timeout=TIMEOUT)
    response.raise_for_status()
    response.encoding = response.apparent_encoding or "utf-8"
    html = response.text

    parser = PageProbe()
    parser.feed(html)

    script_urls = [urljoin(PAGE_URL, item) for item in parser.scripts]
    api_candidates = set()
    for text in parser.inline_scripts:
        for match in API_RE.findall(text):
            candidate = match.rstrip(");,")
            if any(token in candidate.lower() for token in ("api", "json", "source", "detail", "interface")):
                api_candidates.add(urljoin(PAGE_URL, candidate))
    for script_url in script_urls:
        try:
            js = session.get(script_url, timeout=TIMEOUT)
            if not js.ok:
                continue
            for match in API_RE.findall(js.text):
                candidate = match.rstrip(");,")
                if any(token in candidate.lower() for token in ("api", "json", "source", "detail", "interface")):
                    api_candidates.add(urljoin(script_url, candidate))
        except requests.RequestException as exc:
            print(f"[脚本探测失败] {script_url}: {exc}")

    # 记录页面中所有中文文本和链接，供后续将动态卡片与详情请求精准关联。
    visible_text = re.sub(r"<[^>]+>", " ", html)
    visible_text = re.sub(r"\s+", " ", visible_text).strip()
    chinese_fragments = []
    for fragment in re.findall(r"[\u4e00-\u9fffA-Za-z0-9_·（）() -]{2,50}", visible_text):
        fragment = fragment.strip()
        if CN_RE.search(fragment) and fragment not in chinese_fragments:
            chinese_fragments.append(fragment)

    discovery = {
        "source_page": PAGE_URL,
        "checked_at": now,
        "http_status": response.status_code,
        "page_title": re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.S).group(1).strip()
                      if re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.S) else "",
        "script_urls": script_urls,
        "api_candidates": sorted(api_candidates),
        "links": parser.links,
        "chinese_text_candidates": chinese_fragments,
        "note": "本文件是接口探测记录；需确认详情接口后再生成完整单仓数据，不会将未识别字段或统计数猜测填入正式数据。",
    }
    dump_json(ROOT / "discovery.json", discovery)

    # 若网站直接在 HTML 中输出完整单仓卡片，先保留可识别的统计字段。
    # 若卡片由前端异步加载，discovery.json 会提供脚本及接口线索供下一步定位。
    cards = []
    for match in re.finditer(r"(?is)<([a-z0-9]+)([^>]*(?:class|id)=['\"][^'\"]*(?:card|item|source|api)[^'\"]*['\"][^>]*)>(.*?)</\1>", html):
        block = match.group(0)
        text = re.sub(r"<[^>]+>", " ", block)
        text = re.sub(r"\s+", " ", text).strip()
        if not CN_RE.search(text):
            continue
        name_match = re.search(r"[\u4e00-\u9fff][\u4e00-\u9fffA-Za-z0-9·（）()_-]{0,24}", text)
        if not name_match:
            continue
        counts = {}
        for label in ("站点", "直播", "网盘"):
            count_match = re.search(r"(\d+)\s*" + label, text)
            counts[label] = int(count_match.group(1)) if count_match else None
        urls = re.findall(r"""(?:href|data-url|data-src)=['\"]([^'\"]+)['\"]""", block, re.I)
        cards.append({
            "name": name_match.group(0).strip(),
            "urls": [urljoin(PAGE_URL, item) for item in urls],
            "site_count": counts["站点"],
            "live_count": counts["直播"],
            "cloud_count": counts["网盘"],
            "raw_text": text,
            "captured_at": now,
        })

    if cards:
        # 以名称和链接去重，避免卡片嵌套导致重复记录。
        unique = {}
        for card in cards:
            key = (card["name"], tuple(card["urls"]))
            unique[key] = card
        dump_json(ROOT / "单仓源.json", {
            "source": PAGE_URL,
            "captured_at": now,
            "filter": "名称包含至少一个汉字",
            "count": len(unique),
            "items": list(unique.values()),
        })
        print(f"[完成] 页面静态识别到 {len(unique)} 条中文单仓卡片")
    else:
        print("[待定位] 页面 HTML 未包含可确认的完整详情卡片，已保存 discovery.json")
        print(f"[探测] script={len(script_urls)}，API 候选={len(api_candidates)}，中文文本片段={len(chinese_fragments)}")
        print("需要根据 discovery.json 中的脚本/API 线索定位点击详情时的真实请求，再补齐备用源及统计字段。")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"[错误] {exc}", file=sys.stderr)
        raise
