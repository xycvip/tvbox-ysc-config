#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
影视仓 / TVBox 配置自动更新脚本

保留原仓库功能：
- 从 config/sources.json 依次尝试主地址和备用地址
- 支持中文域名、普通 JSON/JSONC 和部分图片伪装的 Base64 JSON
- 校验 TVBox 单仓配置或多仓订阅
- 写入 output/<id>.json、output/多仓订阅.json、output/单仓聚合.json
- 保留旧缓存；生成 status.json、shield.json；更新 README 状态和直链状态
"""
import base64
import binascii
import datetime
import json
import os
import re
import sys
import time
import urllib.parse

import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_FILE = os.path.join(ROOT, "config", "sources.json")
OUTPUT_DIR = os.path.join(ROOT, "output")
README_PATH = os.path.join(ROOT, "README.md")
DISABLED_FILE = os.path.join(ROOT, "config", "disabled_sources.json")

DEFAULT_REPO = "xycvip/tvbox-ysc-config"
USER_AGENT = "okhttp/3.14.9"
TIMEOUT = 20
MAX_RETRIES = 2
RETRY_BACKOFF = 2
URL_INTERVAL = 1.0
SOURCE_INTERVAL = 2

TVBOX_KEYS = ("sites", "spiders", "lives", "store", "exts", "parses", "flags")
STATUS_START = "<!-- STATUS_START -->"
STATUS_END = "<!-- STATUS_END -->"
ARTIFACTS_START = "<!-- ARTIFACT_LINKS_START -->"
ARTIFACTS_END = "<!-- ARTIFACT_LINKS_END -->"


def load_disabled_ids():
    """读取持久化停用列表；不存在时视为空列表。"""
    if not os.path.isfile(DISABLED_FILE):
        return set()
    with open(DISABLED_FILE, "r", encoding="utf-8") as file:
        data = json.load(file)
    ids = data.get("disabled_ids", []) if isinstance(data, dict) else []
    return {str(item) for item in ids}

def load_previous_jar_base_urls():
    """读取上一次成功抓取时实际使用的配置地址，供缓存和 JAR 相对路径续用。"""
    status_path = os.path.join(OUTPUT_DIR, "status.json")
    if not os.path.isfile(status_path):
        return {}
    try:
        with open(status_path, "r", encoding="utf-8") as file:
            previous = json.load(file)
    except (OSError, json.JSONDecodeError):
        return {}
    result = {}
    for source in previous.get("sources", []):
        if not isinstance(source, dict):
            continue
        sid = str(source.get("id", ""))
        base_url = source.get("jar_base_url")
        if not isinstance(base_url, str) or not urllib.parse.urlsplit(base_url).scheme:
            # 兼容修复前的 status.json：旧字段 used_url 在成功抓取时保存的就是真实地址。
            base_url = source.get("used_url")
        if isinstance(base_url, str) and urllib.parse.urlsplit(base_url).scheme:
            result[sid] = base_url
    return result


def _strip_js_comments(text):
    """删除整行 // 注释；避免破坏 URL 中的 //。"""
    return "\n".join(line for line in text.splitlines()
                     if not line.lstrip().startswith("//"))


def parse_json_lenient(text):
    text = text.lstrip("\ufeff").strip()
    text = _strip_js_comments(text)
    try:
        return json.loads(text, strict=False)
    except json.JSONDecodeError:
        obj, _ = json.JSONDecoder(strict=False).raw_decode(text)
        return obj


def idn_encode(url):
    parsed = urllib.parse.urlsplit(url)
    host = parsed.hostname or ""
    try:
        encoded_host = host.encode("idna").decode("ascii")
    except Exception:
        encoded_host = host
    netloc = encoded_host
    if parsed.port:
        netloc = f"{encoded_host}:{parsed.port}"
    if parsed.username:
        auth = parsed.username
        if parsed.password:
            auth += ":" + parsed.password
        netloc = auth + "@" + netloc
    return urllib.parse.urlunsplit(
        (parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment)
    )


def is_valid_tvbox_config(data):
    if not isinstance(data, dict):
        return False
    if any(key in data for key in TVBOX_KEYS):
        return True
    urls = data.get("urls")
    return isinstance(urls, list) and bool(urls)


def _looks_like_json(raw):
    sample = raw.lstrip(b"\xef\xbb\xbf \t\r\n")
    return sample.startswith((b"{", b"["))


def _parse_json_bytes(raw):
    text = raw.decode("utf-8-sig", errors="strict")
    return parse_json_lenient(text)


def _decode_base64_candidate(payload):
    """尝试解码图片伪装载荷里的 Base64 JSON。"""
    payload = payload.strip()
    if not payload:
        return None
    candidates = [payload, b"".join(payload.split())]
    for candidate in candidates:
        if len(candidate) < 16:
            continue
        try:
            decoded = base64.b64decode(candidate, validate=True)
        except (binascii.Error, ValueError):
            continue
        try:
            data = _parse_json_bytes(decoded)
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            continue
        if is_valid_tvbox_config(data):
            return data
    return None


def _parse_image_wrapped_config(raw):
    """
    兼容部分公开 TVBox 源的图片伪装方式。
    已知一种方式是在 JPEG EOI (FF D9) 后追加内容，并以 ** 分隔后跟 Base64 JSON。
    也会扫描完整响应，以兼容其他图片头；最终仍必须通过 JSON 结构校验。
    """
    payloads = []
    eoi = raw.find(b"\xff\xd9")
    if eoi >= 0:
        payloads.append(raw[eoi + 2:])
    payloads.append(raw)

    seen = set()
    for payload in payloads:
        start = 0
        while True:
            marker = payload.find(b"**", start)
            if marker < 0:
                break
            start = marker + 2
            candidate = payload[start:].strip()
            if not candidate or candidate in seen:
                continue
            seen.add(candidate)
            data = _decode_base64_candidate(candidate)
            if data is not None:
                return data
    raise ValueError("没有找到可解码的 '**' + Base64 JSON 载荷")


FATCAT_API_URL = "http://xn--z7x900a.net/api/parse"
FATCAT_TOOL_URL = "http://xn--z7x900a.net/tool"


def _parse_fatcat_result(result):
    """提取肥猫 /api/parse 返回的明文 JSON，并再次校验 TVBox 结构。"""
    if not isinstance(result, dict):
        raise ValueError("肥猫接口返回的不是 JSON 对象")

    candidates = [result]
    for key in ("data", "result", "payload"):
        value = result.get(key)
        if isinstance(value, dict):
            candidates.append(value)

    api_error = result.get("error") or result.get("message")
    for item in candidates:
        if "json" not in item:
            continue
        value = item.get("json")
        if isinstance(value, str):
            data = parse_json_lenient(value)
        elif isinstance(value, dict):
            data = value
        else:
            continue
        if is_valid_tvbox_config(data):
            return data
        raise ValueError("肥猫接口返回了内容，但缺少 TVBox 配置关键字段")

    if api_error:
        raise ValueError(f"肥猫接口错误：{api_error}")
    raise ValueError("肥猫接口响应中没有找到 data.json")


def fetch_via_fatcat(url):
    """
    调用肥猫在线解析服务作为兜底解密方式。
    该接口由肥猫服务器下载原始 URL 并完成解码/解密，工作流只接收明文 JSON。
    """
    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; TVBoxConfigUpdater/1.0)",
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json",
        "X-Requested-With": "fetch",
        "Origin": "http://xn--z7x900a.net",
        "Referer": FATCAT_TOOL_URL,
    }
    resp = requests.post(
        FATCAT_API_URL,
        headers=headers,
        json={"url": url, "content": ""},
        timeout=60,
    )
    if not resp.ok:
        preview = " ".join(resp.text[:300].split())
        raise ValueError(
            f"肥猫接口 HTTP {resp.status_code}：{preview or '无错误详情'}"
        )
    try:
        result = resp.json()
    except ValueError as exc:
        preview = " ".join(resp.text[:300].split())
        raise ValueError(
            f"肥猫接口没有返回 JSON：{preview or '响应为空'}"
        ) from exc
    return _parse_fatcat_result(result)


def _response_diagnostic(resp, raw):
    if resp is None:
        return "没有收到 HTTP 响应"
    preview_bytes = raw[:96]
    preview = preview_bytes.decode("utf-8", errors="replace")
    preview = " ".join(preview.split())
    if not preview:
        preview = repr(preview_bytes)
    return (
        f"HTTP={resp.status_code}; final_url={resp.url}; "
        f"Content-Type={resp.headers.get('Content-Type', '')!r}; "
        f"Content-Disposition={resp.headers.get('Content-Disposition', '')!r}; "
        f"bytes={len(raw)}; preview={preview[:96]!r}"
    )


def _should_retry(err, resp_text_len=-1):
    if isinstance(err, (requests.exceptions.Timeout,
                        requests.exceptions.ConnectionError)):
        return True
    if isinstance(err, requests.exceptions.HTTPError):
        return False
    return resp_text_len <= 0


def fetch_config(url):
    """下载并解析 TVBox 配置；普通 JSON 优先，图片伪装解析其次。"""
    target = idn_encode(url)
    last_err = None
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "*/*",
        "Accept-Encoding": "identity",
        "Connection": "close",
    }

    for attempt in range(1, MAX_RETRIES + 1):
        resp = None
        raw = b""
        try:
            resp = requests.get(
                target, headers=headers, timeout=TIMEOUT, allow_redirects=True
            )
            raw = resp.content
            resp.raise_for_status()

            direct_error = None
            try:
                data = _parse_json_bytes(raw)
                if is_valid_tvbox_config(data):
                    return data
                direct_error = "响应可解析为 JSON，但缺少 TVBox 单仓/多仓关键字段"
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                direct_error = f"普通 JSON 解析失败：{exc}"

            try:
                data = _parse_image_wrapped_config(raw)
                if is_valid_tvbox_config(data):
                    print(f"      [解码] 图片伪装配置解析成功：{url}")
                    return data
            except Exception as wrapped_exc:
                print(f"      [在线解密] 本地解析未命中，尝试肥猫 /api/parse：{url}")
                try:
                    data = fetch_via_fatcat(url)
                    print(f"      [在线解密] 肥猫接口解析成功：{url}")
                    return data
                except Exception as api_exc:
                    raise ValueError(
                        f"{direct_error}；本地伪装载荷解析失败：{wrapped_exc}；"
                        f"肥猫在线解密失败：{api_exc}；"
                        f"响应诊断：{_response_diagnostic(resp, raw)}"
                    ) from api_exc

        except Exception as exc:
            last_err = exc
            if _should_retry(exc, len(raw)) and attempt < MAX_RETRIES:
                wait = RETRY_BACKOFF * attempt * 2
                print(f"      (第 {attempt} 次失败：{exc}，{wait}s 后重试)")
                time.sleep(wait)
            else:
                break
    if last_err is None:
        raise RuntimeError(f"请求失败：{url}")
    raise last_err


def check_http_url(url, timeout=10):
    """检测链接可用性并记录从请求开始到响应头返回的耗时。"""
    started = time.monotonic()
    result = {
        "url": url, "http_status": None, "final_url": None,
        "elapsed_ms": None, "error": None,
    }
    try:
        with requests.get(
            url,
            headers={"User-Agent": USER_AGENT, "Accept": "*/*"},
            timeout=timeout,
            allow_redirects=True,
            stream=True,
        ) as resp:
            result["http_status"] = resp.status_code
            result["final_url"] = resp.url
    except requests.exceptions.Timeout:
        result["error"] = "请求超时"
    except requests.exceptions.RequestException as exc:
        result["error"] = f"连接失败：{exc.__class__.__name__}"
    except Exception as exc:
        result["error"] = f"检测异常：{exc.__class__.__name__}"
    finally:
        result["elapsed_ms"] = round((time.monotonic() - started) * 1000)
    return result


def build_subscription_entries(name, source_id, repo):
    """
    只生成两条代理订阅入口：
    - 名称1：通过 gh-proxy.com 访问本仓库已生成的 output JSON
    - 名称2：通过 gh-proxy.org 访问本仓库已生成的 output JSON
    不再发布上游原始地址，也不对上游地址测速择优。
    """
    filename = urllib.parse.quote(f"{source_id}.json", safe="")
    output_url = (
        f"https://raw.githubusercontent.com/{repo}/main/output/{filename}"
    )
    return [
        {"name": f"{name}1", "url": f"https://gh-proxy.com/{output_url}"},
        {"name": f"{name}2", "url": f"https://gh-proxy.org/{output_url}"},
    ]


def _merge_list(fetched, field):
    seen, out = set(), []
    for _sid, _name, data in fetched:
        values = data.get(field, []) or []
        if not isinstance(values, list):
            continue
        for item in values:
            if isinstance(item, dict):
                ident = item.get("name") or item.get("url") or json.dumps(
                    item, ensure_ascii=False, sort_keys=True
                )
            else:
                ident = str(item)
            if ident not in seen:
                seen.add(ident)
                out.append(item)
    return out


def merge_configs(fetched):
    if not fetched:
        return None
    _base_sid, base_name, base = fetched[0]
    merged = {}
    skip = {"sites", "lives", "parses", "doh", "rules", "flags", "exts", "ads"}
    for key, value in base.items():
        if key not in skip:
            merged[key] = value
    merged["warningText"] = (
        f"本配置由 {len(fetched)} 个公开源自动聚合（含{base_name}等），"
        "仅供学习交流，请勿商用"
    )

    seen_keys, sites = set(), []
    for sid, source_name, data in fetched:
        for source_site in data.get("sites", []) or []:
            if not isinstance(source_site, dict):
                continue

            key = source_site.get("key")
            if key is None:
                key = json.dumps(
                    source_site,
                    ensure_ascii=False,
                    sort_keys=True
                )

            new_key = key
            if key in seen_keys:
                new_key = f"{sid}_{key}"
            if new_key in seen_keys:
                continue
            seen_keys.add(new_key)

            # 复制站点，避免修改原始独立线路配置
            site = dict(source_site)

            # 所有站点名称统一添加线路前缀
            current_name = site.get("name")
            if isinstance(current_name, str) and current_name.strip():
                # 去除已有的线路前缀，避免重复添加
                display_name = re.sub(
                    r"^[^|]+\|",
                    "",
                    current_name
                )
                site["name"] = f"{source_name}|{display_name}"

            # 保留原来的重复 key 处理逻辑
            if new_key != key:
                site["key"] = new_key

            sites.append(site)
    merged["sites"] = sites
    for field in ("lives", "parses", "doh", "rules", "flags", "exts"):
        merged[field] = _merge_list(fetched, field)
    return merged


def update_readme(status, ok_count, total):
    if not os.path.exists(README_PATH):
        return
    with open(README_PATH, "r", encoding="utf-8") as file:
        readme = file.read()
    # 修正 README 中残留的上游仓库地址，统一指向当前仓库。
    readme = readme.replace("Lightconer/tvbox-ysc-config", "xycvip/tvbox-ysc-config")
    if STATUS_START not in readme or STATUS_END not in readme:
        return

    # 状态表只展示每个源的总体更新结果，避免与下方逐条链接重复显示。
    lines = [
        f"> 🔄 最近更新：{status['updated_at']}（北京时间） · 成功 **{ok_count}/{total}** 个源",
        "",
        "| 配置源 | 更新状态 |",
        "| --- | --- |",
    ]
    for source in status["sources"]:
        if source.get("disabled"):
            result = "—"
        elif source.get("cached"):
            result = "📦 缓存沿用（本次未抓取成功）"
        elif source.get("ok"):
            result = "✅ 更新成功"
        else:
            error = (source.get("error") or "所有地址均失败").replace("|", "/")
            if len(error) > 100:
                error = error[:97] + "..."
            result = f"❌ 更新失败：{error}"
        source_label = f"{source['name']}（停用）" if source.get("disabled") else source["name"]
        lines.append(f"| {source_label} | {result} |")

    # 逐条检测所有主/备用地址，并为每条链接显示独立的可用性结果。
    lines.extend([
        "",
        "### 源配置链接（每条地址单独检测，点击代码框右上角复制）",
        "",
        "> 可用性按 GitHub Actions 运行环境的 HTTP 检测结果判断；不同地区、运营商或客户端的访问结果可能不同。",
        "",
    ])
    for source in status["sources"]:
        if source.get("disabled"):
            continue
        source_urls = source.get("source_urls") or []
        used_url = source.get("used_url")
        # 兼容旧状态数据。
        if not source_urls and used_url and used_url != "(缓存)":
            source_urls = [used_url]
        if not source_urls:
            continue
        lines.extend([f"**{source['name']}**", ""])
        for index, url in enumerate(source_urls, start=1):
            label = "配置地址" if len(source_urls) == 1 else f"地址 {index}"
            check = check_http_url(str(url), timeout=5)
            code = check.get("http_status")
            if code is not None and 200 <= code < 300:
                availability = f"✅ 可用（HTTP {code}）"
            elif code is not None:
                availability = f"❌ 不可用（HTTP {code}）"
            else:
                availability = f"❌ 不可用（{check.get('error') or '检测失败'}）"
            print(f"[源链接检测] {source['name']} / {label}: {url} -> {availability}")
            lines.extend([
                f"**{label}：{availability}**",
                "",
                "```text",
                str(url),
                "```",
                "",
            ])

    block = "\n".join(lines)
    prefix = readme.split(STATUS_START, 1)[0]
    suffix = readme.split(STATUS_END, 1)[1]
    with open(README_PATH, "w", encoding="utf-8") as file:
        file.write(f"{prefix}{STATUS_START}\n{block}\n{STATUS_END}{suffix}")


def http_status_text(result):
    code = result.get("http_status")
    error = result.get("error")
    if code is None:
        return f"⚠️ 未检测成功（{error or '未知错误'}）"
    if 200 <= code < 300:
        return f"✅ HTTP {code}"
    if code in (301, 302, 303, 307, 308):
        return f"↪️ HTTP {code}（发生跳转）"
    if code in (401, 403):
        return f"🔒 HTTP {code}（需要授权或访问被拒绝）"
    if code == 404:
        return "❌ HTTP 404（地址不存在）"
    return f"⚠️ HTTP {code}"


def update_artifact_links(cfg, repo):
    """生成三种访问方式的 README 链接，并实测可用性和响应耗时。"""
    if not os.path.exists(README_PATH):
        return
    with open(README_PATH, "r", encoding="utf-8") as file:
        readme = file.read()
    if ARTIFACTS_START not in readme or ARTIFACTS_END not in readme:
        print("[WARN] README 缺少地址区域标记，跳过地址更新")
        return

    files = [("多仓订阅", "多仓订阅.json"), ("单仓聚合", "单仓聚合.json")]
    disabled_ids = load_disabled_ids()
    for source in cfg.get("sources", []):
        sid = source.get("id", source.get("name", "未知"))
        if str(sid) in disabled_ids:
            continue
        files.append((f"线路 · {source.get('name', sid)}", f"{sid}.json"))

    lines = [
        "以下地址由 GitHub Actions 自动更新，每个代码框右上角可复制。",
        "",
        "> 每个配置提供三条独立访问线路：原始直链、gh-proxy.com、gh-proxy.org。",
        "> 下方耗时为 GitHub Actions 运行环境从发起请求到收到响应头的实测时间；不代表所有地区和运营商的实际速度。",
        "",
    ]
    route_templates = [
        ("原始直链", lambda raw_url: raw_url),
        ("gh-proxy.com", lambda raw_url: f"https://gh-proxy.com/{raw_url}"),
        ("gh-proxy.org", lambda raw_url: f"https://gh-proxy.org/{raw_url}"),
    ]

    for label, filename in files:
        encoded = urllib.parse.quote(filename, safe="")
        raw_url = f"https://raw.githubusercontent.com/{repo}/main/output/{encoded}"
        checks = []
        for route_name, make_url in route_templates:
            route_url = make_url(raw_url)
            print(f"[测速] {label} / {route_name}: {route_url}")
            result = check_http_url(route_url, timeout=10)
            checks.append((route_name, route_url, result))
            print(f"       {http_status_text(result)} · {result.get('elapsed_ms')} ms")

        working = [
            item for item in checks
            if item[2].get("http_status") is not None
            and 200 <= item[2]["http_status"] < 300
        ]
        fastest = min(
            working,
            key=lambda item: item[2].get("elapsed_ms") or float("inf")
        ) if working else None

        lines.extend([f"### {label}", ""])
        for route_name, route_url, result in checks:
            code = result.get("http_status")
            elapsed = result.get("elapsed_ms")
            if code is not None and 200 <= code < 300:
                availability = f"可用（HTTP {code}，{elapsed} ms）"
            elif code is not None:
                availability = f"不可用（HTTP {code}，{elapsed} ms）"
            else:
                availability = f"不可用（{result.get('error') or '检测失败'}，{elapsed} ms）"
            fastest_mark = " 🏁 当前最快" if fastest and fastest[0] == route_name else ""
            lines.extend([
                f"**{route_name}：{availability}{fastest_mark}**",
                "",
                "\u0060\u0060\u0060text",
                route_url,
                "\u0060\u0060\u0060",
                "",
            ])

    block = "\n".join(lines).rstrip()
    prefix = readme.split(ARTIFACTS_START, 1)[0]
    suffix = readme.split(ARTIFACTS_END, 1)[1]
    with open(README_PATH, "w", encoding="utf-8") as file:
        file.write(f"{prefix}{ARTIFACTS_START}\n{block}\n{ARTIFACTS_END}{suffix}")


def write_badge(ok_count, total):
    color = "red" if total == 0 or ok_count == 0 else (
        "orange" if ok_count < total else "green"
    )
    badge = {
        "schemaVersion": 1,
        "label": "TVBox 配置",
        "message": f"{ok_count}/{total} 可用",
        "color": color,
    }
    with open(os.path.join(OUTPUT_DIR, "shield.json"), "w", encoding="utf-8") as file:
        json.dump(badge, file, ensure_ascii=False, indent=2)


def cleanup_orphan_source_outputs(cfg):
    """
    删除 output 中已不再配置的独立源 JSON。
    仅清理普通 *.json 文件；保留多仓订阅、单仓聚合及运行状态文件。
    """
    configured_ids = {
        str(source.get("id", source.get("name", "未知")))
        for source in cfg.get("sources", [])
    }
    disabled_ids = load_disabled_ids()
    protected_names = {
        "多仓订阅.json",
        "单仓聚合.json",
        "status.json",
        "shield.json",
    }
    removed = []

    for filename in os.listdir(OUTPUT_DIR):
        if not filename.lower().endswith(".json"):
            continue
        if filename in protected_names:
            continue
        path = os.path.join(OUTPUT_DIR, filename)
        if not os.path.isfile(path):
            continue
        source_id = filename[:-5]
        if source_id not in configured_ids or source_id in disabled_ids:
            os.remove(path)
            removed.append(filename)

    if removed:
        print("[清理] 删除 config/sources.json 中已不存在的源文件：" +
              "、".join(sorted(removed)))
    else:
        print("[清理] output 中没有多余的源 JSON 文件")


def main():
    with open(CONFIG_FILE, "r", encoding="utf-8") as file:
        cfg = json.load(file)
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    cleanup_orphan_source_outputs(cfg)

    tz = datetime.timezone(datetime.timedelta(hours=8))
    now_str = datetime.datetime.now(tz).strftime("%Y-%m-%d %H:%M:%S")
    repo = (os.environ.get("GITHUB_REPOSITORY")
            or os.environ.get("REPO") or DEFAULT_REPO)

    disabled_ids = load_disabled_ids()
    previous_jar_base_urls = load_previous_jar_base_urls()
    status = {"updated_at": now_str, "repo": repo, "sources": [], "disabled_ids": sorted(disabled_ids)}
    subscriptions, fetched = [], []
    ok_count = 0

    for source in cfg.get("sources", []):
        name = source.get("name", "未知")
        sid = source.get("id", name)
        urls = source.get("urls", [])
        entry = {
            "id": sid, "name": name, "ok": False,
            "used_url": None, "error": None,
            # 将主地址和备用地址写入状态，供 README 生成可复制代码框。
            "source_urls": urls,
        }
        if str(sid) in disabled_ids:
            entry.update({"disabled": True, "source_urls": [], "error": None})
            status["sources"].append(entry)
            print(f"[停用] {name}：跳过抓取和缓存回退")
            continue
        saved = False
        first_success = None
        phase1_results = []

        # 第一阶段：生成 output/<id>.json。
        # 严格按 config 中的顺序尝试，遇到第一个可解析的 TVBox JSON 就停止；
        # 这一阶段不做速度比较，确保 output 文件采用顺序上第一个可用源。
        for index, url in enumerate(urls):
            started = time.monotonic()
            try:
                data = fetch_config(url)
                elapsed_ms = round((time.monotonic() - started) * 1000)
                phase1_results.append({
                    "url": url, "ok": True, "elapsed_ms": elapsed_ms,
                    "data": data, "error": None,
                })
                first_success = (index, url, data, elapsed_ms)
                print(f"[OK]   {name} <- {url}（按配置顺序首次获取成功）")
                break
            except Exception as exc:
                error = str(exc)
                elapsed_ms = round((time.monotonic() - started) * 1000)
                phase1_results.append({
                    "url": url, "ok": False, "elapsed_ms": elapsed_ms,
                    "data": None, "error": error,
                })
                entry["error"] = error
                print(f"[FAIL] {name} / 原始地址 {index + 1}: {url} -> {error}")
                if index < len(urls) - 1:
                    time.sleep(URL_INTERVAL)

        if first_success:
            _first_index, first_url, first_data, _first_elapsed = first_success
            out_path = os.path.join(OUTPUT_DIR, f"{sid}.json")
            with open(out_path, "w", encoding="utf-8") as file:
                json.dump(first_data, file, ensure_ascii=False, indent=2)
            entry.update({
                "ok": True, "used_url": first_url,
                "jar_base_url": first_url,
                "output_url": first_url, "error": None,
            })
            fetched.append((sid, name, first_data))
            ok_count += 1
            saved = True

            # 不再对上游原始地址测速择优；无论来源有几条上游地址，
            # 订阅中都只发布名称1和名称2两条代理线路。
            subscriptions.extend(build_subscription_entries(name, sid, repo))
        elif len(urls) > 1:
            # output 更新阶段全部失败时，记录失败地址的请求耗时；缓存回退逻辑保持不变。
            entry["speed_checks"] = [
                {
                    "url": result["url"], "ok": result["ok"],
                    "elapsed_ms": result["elapsed_ms"],
                    "error": result["error"],
                }
                for result in phase1_results
            ]

        if not saved:
            cache_path = os.path.join(OUTPUT_DIR, f"{sid}.json")
            if os.path.exists(cache_path):
                try:
                    with open(cache_path, "r", encoding="utf-8") as file:
                        cached = json.load(file)
                    if is_valid_tvbox_config(cached):
                        # 使用缓存时同样只发布名称1和名称2两条代理线路。
                        subscriptions.extend(build_subscription_entries(name, sid, repo))
                        fetched.append((sid, name, cached))
                        entry.update({
                            "ok": True, "cached": True,
                            "used_url": "(缓存)",
                            "jar_base_url": previous_jar_base_urls.get(str(sid)),
                        })
                        ok_count += 1
                        saved = True
                        print(f"[CACHE] {name} 使用上次缓存配置")
                except Exception as exc:
                    print(f"[WARN] {name} 缓存不可用：{exc}")
            if not saved:
                entry["error"] = entry["error"] or "所有地址均失败"
                print(f"[FAIL] {name} 全部地址失败")

        status["sources"].append(entry)
        time.sleep(SOURCE_INTERVAL)

    sub_path = os.path.join(OUTPUT_DIR, "多仓订阅.json")
    with open(sub_path, "w", encoding="utf-8") as file:
        json.dump({"urls": subscriptions}, file, ensure_ascii=False, indent=2)

    merged = merge_configs(fetched)
    if merged is not None:
        merged_path = os.path.join(OUTPUT_DIR, "单仓聚合.json")
        with open(merged_path, "w", encoding="utf-8") as file:
            json.dump(merged, file, ensure_ascii=False, indent=2)
        print(f"聚合单仓：{merged_path}（共 {len(merged.get('sites', []))} 个站点）")

    status["updated_at"] = datetime.datetime.now(tz).strftime("%Y-%m-%d %H:%M:%S")
    with open(os.path.join(OUTPUT_DIR, "status.json"), "w", encoding="utf-8") as file:
        json.dump(status, file, ensure_ascii=False, indent=2)

    total = len(cfg.get("sources", []))
    active_total = total - len(disabled_ids)
    write_badge(ok_count, active_total)

    print("\n" + "=" * 50)
    print(f"本次更新：{ok_count}/{active_total} 个启用源成功（总源数 {total}，停用 {len(disabled_ids)}）")
    print(f"多仓订阅：{sub_path}")
    if ok_count == 0:
        print("没有任何启用源更新成功，返回非 0 退出码。")
        return 1
    return 0


def finalize_link_checks():
    """在来源文件及聚合文件（包括 JAR 修正）全部生成后，最后检测链接并更新 README。"""
    with open(CONFIG_FILE, "r", encoding="utf-8") as file:
        cfg = json.load(file)
    with open(os.path.join(OUTPUT_DIR, "status.json"), "r", encoding="utf-8") as file:
        status = json.load(file)

    disabled_ids = load_disabled_ids()
    total = len(cfg.get("sources", [])) - len(disabled_ids)
    ok_count = sum(1 for source in status.get("sources", []) if source.get("ok") and not source.get("disabled"))
    repo = (os.environ.get("GITHUB_REPOSITORY")
            or os.environ.get("REPO") or DEFAULT_REPO)

    update_readme(status, ok_count, total)
    update_artifact_links(cfg, repo)


def rebuild_from_cache():
    """只使用现有 output/*.json 重建聚合，不访问任何上游站源。"""
    with open(CONFIG_FILE, "r", encoding="utf-8") as file:
        cfg = json.load(file)
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    disabled_ids = load_disabled_ids()
    previous_jar_base_urls = load_previous_jar_base_urls()
    repo = (os.environ.get("GITHUB_REPOSITORY")
            or os.environ.get("REPO") or DEFAULT_REPO)
    tz = datetime.timezone(datetime.timedelta(hours=8))
    now_str = datetime.datetime.now(tz).strftime("%Y-%m-%d %H:%M:%S")
    status = {"updated_at": now_str, "repo": repo, "sources": [],
              "disabled_ids": sorted(disabled_ids)}
    fetched, subscriptions = [], []

    for source in cfg.get("sources", []):
        sid = str(source.get("id", source.get("name", "未知")))
        name = source.get("name", "未知")
        if sid in disabled_ids:
            status["sources"].append({
                "id": sid, "name": name, "ok": False, "disabled": True,
                "used_url": None, "error": None, "source_urls": [],
            })
            continue
        cache_path = os.path.join(OUTPUT_DIR, f"{sid}.json")
        entry = {
            "id": sid, "name": name, "ok": False, "used_url": "(现有文件)",
            "error": None, "source_urls": source.get("urls", []),
        }
        try:
            with open(cache_path, "r", encoding="utf-8") as file:
                data = json.load(file)
            if not is_valid_tvbox_config(data):
                raise ValueError("文件不是有效的 TVBox 配置")
            fetched.append((sid, name, data))
            subscriptions.extend(build_subscription_entries(name, sid, repo))
            entry.update({
                "ok": True, "cached": True,
                "jar_base_url": previous_jar_base_urls.get(sid),
            })
            print(f"[保留] {name}：使用现有 output/{sid}.json")
        except Exception as exc:
            entry["error"] = f"没有可用的现有输出文件：{exc}"
            print(f"[缺失] {name}：{entry['error']}")
        status["sources"].append(entry)

    if not fetched:
        raise SystemExit("没有可用于聚合的启用源 JSON，已停止，未生成空聚合文件。")

    with open(os.path.join(OUTPUT_DIR, "多仓订阅.json"), "w", encoding="utf-8") as file:
        json.dump({"urls": subscriptions}, file, ensure_ascii=False, indent=2)
    merged = merge_configs(fetched)
    with open(os.path.join(OUTPUT_DIR, "单仓聚合.json"), "w", encoding="utf-8") as file:
        json.dump(merged, file, ensure_ascii=False, indent=2)
    with open(os.path.join(OUTPUT_DIR, "status.json"), "w", encoding="utf-8") as file:
        json.dump(status, file, ensure_ascii=False, indent=2)
    active_total = len(cfg.get("sources", [])) - len(disabled_ids)
    write_badge(len(fetched), active_total)
    print(f"仅用现有文件完成重建：{len(fetched)}/{active_total} 个启用源；未请求上游接口。")
    return 0


if __name__ == "__main__":
    if "--finalize" in sys.argv[1:]:
        finalize_link_checks()
        sys.exit(0)
    if "--rebuild" in sys.argv[1:]:
        sys.exit(rebuild_from_cache())
    sys.exit(main())
