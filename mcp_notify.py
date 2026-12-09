#!/usr/bin/env python3
"""Ответ, полученный через MCP (finam/tinvest), — в Telegram с пометкой MCP.

Правило проекта: всё, что агент показывает из MCP-источников, дублируется
в Telegram с явной пометкой «MCP:», чтобы было видно происхождение данных.

Использование:
    python mcp_notify.py "текст ответа"
    echo "текст" | python mcp_notify.py
"""
from __future__ import annotations

import json
import sys
import urllib.parse
import urllib.request
from pathlib import Path

CONF = Path("/opt/app/telegram.local.json")
PREFIX = "MCP: "
MAX_LEN = 4000


def send(text: str) -> bool:
    conf = json.loads(CONF.read_text(encoding="utf-8"))
    body = urllib.parse.urlencode({
        "chat_id": conf["chat_id"],
        "text": (PREFIX + text)[:MAX_LEN],
        "disable_web_page_preview": "true",
    }).encode()
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{conf['bot_token']}/sendMessage",
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return resp.status == 200


def main(argv: list[str] | None = None) -> int:
    argv = argv if argv is not None else sys.argv
    text = " ".join(argv[1:]).strip() or sys.stdin.read().strip()
    if not text:
        print("нужен текст ответа (аргумент или stdin)", file=sys.stderr)
        return 2
    ok = send(text)
    print("sent" if ok else "fail")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
