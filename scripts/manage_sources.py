#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""按工作流输入停用/恢复站源，并在停用时删除对应的独立输出文件。"""
import argparse
import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "config" / "sources.json"
DISABLED = ROOT / "config" / "disabled_sources.json"
OUTPUT = ROOT / "output"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--action", choices=("disable", "enable"), required=True)
    parser.add_argument("--numbers", required=True)
    args = parser.parse_args()

    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    sources = cfg.get("sources", [])
    raw_numbers = [part.strip() for part in args.numbers.split(",") if part.strip()]
    if not raw_numbers:
        raise SystemExit("请至少输入一个站源序号，例如：1 或 1,3,5")
    if any(not part.isdigit() or int(part) < 1 or int(part) > len(sources) for part in raw_numbers):
        raise SystemExit(f"序号无效；请输入 1 到 {len(sources)} 之间的数字。")

    numbers = list(dict.fromkeys(int(part) for part in raw_numbers))
    selected = [(number, sources[number - 1]) for number in numbers]
    current = set()
    if DISABLED.exists():
        saved = json.loads(DISABLED.read_text(encoding="utf-8"))
        current = {str(item) for item in saved.get("disabled_ids", [])}

    if args.action == "disable":
        for _number, source in selected:
            sid = str(source.get("id", source.get("name", "")))
            current.add(sid)
            target = OUTPUT / f"{sid}.json"
            if target.exists():
                target.unlink()
                print(f"[删除] {source.get('name', sid)}：output/{sid}.json")
            else:
                print(f"[已停用] {source.get('name', sid)}：独立输出文件原本不存在")
    else:
        for _number, source in selected:
            sid = str(source.get("id", source.get("name", "")))
            if sid in current:
                current.remove(sid)
                print(f"[恢复] {source.get('name', sid)}：已取消停用")
            else:
                print(f"[无需操作] {source.get('name', sid)}：当前未停用")

    DISABLED.parent.mkdir(parents=True, exist_ok=True)
    temp = DISABLED.with_suffix(".json.tmp")
    temp.write_text(
        json.dumps({"disabled_ids": sorted(current)}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    os.replace(temp, DISABLED)
    print("当前停用列表：" + ("、".join(sorted(current)) if current else "无"))
    print("已保存停用状态；后续自动运行会持续遵守该列表。")


if __name__ == "__main__":
    main()
