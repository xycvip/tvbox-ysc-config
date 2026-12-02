#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""采集江江 TVBox 中文单仓，只输出 id、name、urls。"""
import json
import re
from pathlib import Path
from urllib.parse import urlparse

import requests
from pypinyin import lazy_pinyin, Style

BASE = "https://tv.xn--9swa.com/"
LIST_URL = BASE + "data.php?f=api"
OUT = Path(__file__).resolve().parent / "api.json"
CN_RE = re.compile(r"[\u4e00-\u9fff]")
SUFFIX_RE = re.compile(r"[- _]*(?:备用|备份|备|主站|主)(?:[- _]*[0-9一二三四五六七八九十]*)$", re.I)
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131 Safari/537.36",
    "Accept": "application/json,text/plain,*/*",
    "Referer": BASE + "api.php",
}


def base_name(source_name):
    name = str(source_name).strip()
    name = SUFFIX_RE.sub("", name).strip(" -_·")
    # 兼容“名称-备用1”等站点自定义后缀。
    name = re.sub(r"[- _](?:备用|备份|备|主站|主).*?$", "", name).strip()
    return name


def short_name(full_name):
    chinese = "".join(CN_RE.findall(full_name))
    if not chinese:
        return ""
    # 三个汉字保留全名，其余只取前两个汉字。
    return chinese if len(chinese) == 3 else chinese[:2]


def make_id(name):
    return "".join(lazy_pinyin(name, style=Style.NORMAL, errors=lambda chars: list(chars))).lower()


def valid_url(value):
    value = str(value).strip()
    parsed = urlparse(value)
    return value if parsed.scheme in ("http", "https") and parsed.netloc else ""


def main():
    response = requests.get(LIST_URL, headers=HEADERS, timeout=(15, 45))
    response.raise_for_status()
    payload = response.json()
    rows = payload.get("single")
    if not isinstance(rows, list):
        raise RuntimeError("单仓列表接口没有返回 single 数组")

    # 先按完整名称归并主备线路，再按最终显示名称合并重复项目。
    merged = {}
    for row in rows:
        if not isinstance(row, list) or len(row) < 2:
            continue
        full_name, url = str(row[0]).strip(), valid_url(row[1])
        if not CN_RE.search(full_name) or not url:
            continue
        brand = base_name(full_name)
        display_name = short_name(brand)
        if not display_name:
            continue
        item = merged.setdefault(display_name, {
            "id": make_id(display_name),
            "name": display_name,
            "urls": [],
            "primary_urls": [],
        })
        if url not in item["urls"]:
            item["urls"].append(url)
        if full_name.endswith(("主", "主站")) and url not in item["primary_urls"]:
            item["primary_urls"].append(url)

    # 主线路排在 urls 首位，后面依次放备用线路；所有地址去重。
    result = []
    seen_ids = {}
    for item in merged.values():
        ordered_urls = item["primary_urls"] + [
            url for url in item["urls"] if url not in item["primary_urls"]
        ]
        if item["id"] in seen_ids:
            target = seen_ids[item["id"]]
            for url in ordered_urls:
                if url not in target["urls"]:
                    target["urls"].append(url)
            continue
        seen_ids[item["id"]] = {
            "id": item["id"],
            "name": item["name"],
            "urls": ordered_urls,
        }
        result.append(seen_ids[item["id"]])

    OUT.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"原始线路：{len(rows)}")
    print(f"中文单仓：{len(result)}")
    print(f"输出文件：{OUT}")


if __name__ == "__main__":
    main()
