#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""采集中文单仓；使用 Java OkHttp 检测线路内部站点。"""
import json
import re
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import requests
from pypinyin import lazy_pinyin, Style

BASE = "https://tv.xn--9swa.com/"
LIST_URL = BASE + "data.php?f=api"
ROOT = Path(__file__).resolve().parent.parent
SOURCE_DIR = Path(__file__).resolve().parent
OUT = SOURCE_DIR / "api.json"
STATUS_OUT = SOURCE_DIR / "status.json"
README = SOURCE_DIR / "README.md"
CHECKER_JAR = SOURCE_DIR / "target" / "site-checker-1.0.0.jar"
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
    return re.sub(r"[- _](?:备用|备份|备|主站|主).*?$", "", name).strip()


def short_name(full_name):
    chinese = "".join(CN_RE.findall(full_name))
    if not chinese:
        return ""
    return chinese if len(chinese) == 3 else chinese[:2]


def make_id(name):
    return "".join(lazy_pinyin(name, style=Style.NORMAL, errors=lambda chars: list(chars))).lower()


def valid_url(value):
    value = str(value).strip()
    parsed = urlparse(value)
    return value if parsed.scheme in ("http", "https") and parsed.netloc else ""


def ms(value):
    return f"{round(value)} ms" if value is not None else "—"


def run_okhttp(targets):
    if not CHECKER_JAR.exists():
        raise RuntimeError(f"找不到 OkHttp 检测器：{CHECKER_JAR}")
    print(f"开始检测 {len(targets)} 条线路；每个站源只抽取首条线路检测站点，其余线路只检测配置可访问性。", flush=True)
    with tempfile.TemporaryFile(mode="w+b") as stdout_file:
        process = subprocess.Popen(
            ["java", "-jar", str(CHECKER_JAR)],
            stdin=subprocess.PIPE, stdout=stdout_file, stderr=subprocess.PIPE,
            text=True, encoding="utf-8",
        )
        try:
            process.stdin.write(json.dumps(targets, ensure_ascii=False))
            process.stdin.close()
            for message in process.stderr:
                print(message.rstrip(), flush=True)
            return_code = process.wait(timeout=20 * 60)
        except Exception:
            process.kill()
            process.wait()
            raise
        if return_code != 0:
            raise RuntimeError(f"OkHttp 检测器退出异常，代码：{return_code}")
        stdout_file.seek(0)
        output = stdout_file.read().decode("utf-8")
    try:
        result = json.loads(output)
    except json.JSONDecodeError as exc:
        raise RuntimeError("OkHttp 检测器没有返回有效 JSON：" + output[-1000:]) from exc
    if not isinstance(result, list) or len(result) != len(targets):
        raise RuntimeError("OkHttp 检测结果数量与待检测线路数量不一致")
    return result


def build_readme(data, checked_at):
    sources = data["sources"]
    lines = data["lines"]
    source_total = len(sources)
    line_total = len(lines)
    site_total = sum(x.get("site_total", 0) for x in sources)
    site_available = sum(x.get("site_available", 0) for x in sources)
    site_failed = sum(x.get("site_failed", 0) for x in sources)
    site_rate = round(site_available * 100 / site_total) if site_total else 0
    rate_bar = "▰" * round(site_rate / 10) + "▱" * (10 - round(site_rate / 10))
    output = [
        "# 江江 · 影视站源", "",
        "> **线路状态一目了然，站点情况真实检测。**", "",
        f"🕒 更新于 **{checked_at}**（北京时间）", "",
        "## 总览", "",
        f"**{source_total}** 个站源　·　**{line_total}** 条有效线路", "",
        f"🟢 **{site_available}** 可用　·　🔴 **{site_failed}** 失效", "",
        f"站点可用率 **{site_rate}%**　{rate_bar}", "",
        "---", "", "## 站源列表", "",
        "每个站源只检测一条代表线路的站点；同源镜像线路不重复统计。失效站点保留记录，整条失效线路不列入有效线路。", ""
    ]
    for source in sources:
        own = [x for x in lines if x["name"] == source["name"]]
        total = source.get("site_total", 0)
        available = source.get("site_available", 0)
        failed = source.get("site_failed", 0)
        rate = round(available * 100 / total) if total else 0
        output.extend([
            f"### {source['name']}", "",
            f"🟢 **{available}** 可用　·　🔴 **{failed}** 失效", "",
            f"**{source['line_count']}** 条线路　·　站点可用率 **{rate}%**", "",
            f"<details><summary>线路明细 · {len(own)} 条</summary>", ""
        ])
        for line in own:
            line_no = line.get("line_no", 1)
            url = line["url"]
            latency = f" · {line['latency_ms']} ms" if line.get("latency_ms") is not None else ""
            if line.get("site_checked"):
                line_text = f"🟢 {line.get('site_available', 0)} 可用 · 🔴 {line.get('site_failed', 0)} 失效"
            else:
                line_text = "仅检测线路配置可访问性"
            output.append(f"- **线路 {line_no}** · [{line_text}{latency}]({url})")
        output.extend(["", "</details>", "", "---", ""])
    output.extend([
        "## 检测说明", "",
        "- 使用 OkHttp 检测线路配置及代表线路中的站点接口。",
        "- 同一站源仅统计一条代表线路的站点，避免镜像重复计数。",
        "- 站点只标记状态，不删除；完全失效的线路会从有效线路中剔除。",
        "- 牛二与王二小合并，统一显示为「王二小」。",
        "- 检测结果来自 GitHub Actions 运行环境，不同地区的访问结果可能不同。",
        "", "---", "",
        "<div align=\"center\">持续更新 · 真实检测 · 只保留有效线路</div>", ""
    ])
    return "\\n".join(output)
def main():
    response = requests.get(LIST_URL, headers=HEADERS, timeout=(15, 45))
    response.raise_for_status()
    payload = response.json()
    rows = payload.get("single")
    if not isinstance(rows, list):
        raise RuntimeError("单仓列表接口没有返回 single 数组")

    merged = {}
    for row in rows:
        if not isinstance(row, list) or len(row) < 2:
            continue
        full_name, url = str(row[0]).strip(), valid_url(row[1])
        if not CN_RE.search(full_name) or not url:
            continue
        display_name = short_name(base_name(full_name))
        if not display_name:
            continue
        # 牛二与王二小属于同一站源，所有地址归并到王二小名下。
        if display_name == "牛二":
            display_name = "王二小"
        item = merged.setdefault(display_name, {
            "id": make_id(display_name), "name": display_name, "urls": [], "primary_urls": [],
        })
        if url not in item["urls"]:
            item["urls"].append(url)
        if full_name.endswith(("主", "主站")) and url not in item["primary_urls"]:
            item["primary_urls"].append(url)

    sources = []
    for item in merged.values():
        ordered = item["primary_urls"] + [u for u in item["urls"] if u not in item["primary_urls"]]
        sources.append({"id": item["id"], "name": item["name"], "urls": ordered})

    targets = [
        {
            "name": source["name"], "url": url, "line_no": index,
            # 同一站源可能有多个镜像/备用线路，只对首条（优先主线路）检测站点，避免重复统计。
            "check_sites": index == 1,
        }
        for source in sources for index, url in enumerate(source["urls"], 1)
    ]
    checks = run_okhttp(targets)
    checked_at = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S")

    checks_by_source = {}
    for item in checks:
        checks_by_source.setdefault(item["name"], []).append(item)

    kept_sources = []
    kept_lines = []
    for source in sources:
        own = sorted(checks_by_source.get(source["name"], []), key=lambda x: x.get("line_no", 999))
        # 只淘汰整条线路无可用站点的线路；线路中的失效站点仍保留在状态数据中。
        # 代表线路必须至少有一个可用站点；同源其他镜像线路只需配置地址可访问。
        live = [
            x for x in own
            if x.get("available") and (
                not x.get("site_checked") or x.get("site_available", 0) > 0
            )
        ]
        if not live:
            continue
        source_lines = []
        for new_no, line in enumerate(live, 1):
            line["line_no"] = new_no
            source_lines.append(line)
            kept_lines.append(line)
        source["urls"] = [x["url"] for x in source_lines]
        source["line_count"] = len(source_lines)
        sampled = next((x for x in source_lines if x.get("site_checked")), None)
        source["site_total"] = sampled.get("site_total", 0) if sampled else 0
        source["site_available"] = sampled.get("site_available", 0) if sampled else 0
        source["site_failed"] = sampled.get("site_failed", 0) if sampled else 0
        source["site_sample_url"] = sampled.get("url") if sampled else None
        kept_sources.append(source)

    api_result = [
        {"id": source["id"], "name": source["name"], "urls": source["urls"]}
        for source in kept_sources
    ]
    OUT.write_text(json.dumps(api_result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    status = {
        "updated_at_beijing": checked_at,
        "source_count": len(kept_sources),
        "line_count": len(kept_lines),
        "site_total": sum(x["site_total"] for x in kept_sources),
        "site_available": sum(x["site_available"] for x in kept_sources),
        "site_failed": sum(x["site_failed"] for x in kept_sources),
        "sources": kept_sources,
        "lines": kept_lines,
    }
    STATUS_OUT.write_text(json.dumps(status, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    README.write_text(build_readme(status, checked_at), encoding="utf-8")

    print(f"上游记录：{len(rows)}")
    print(f"保留站源：{len(kept_sources)}")
    print(f"保留线路：{len(kept_lines)}（整条线路无可用站点才淘汰）")
    print(f"站点：可用 {status['site_available']}，失效 {status['site_failed']}（每个站源仅统计一条代表线路，失效站点仍保留）")
    print(f"更新时间（北京时间）：{checked_at}")


if __name__ == "__main__":
    main()
