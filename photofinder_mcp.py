"""
PhotoFinder MCP-сервер: дає Claude інструменти для пошуку і скачування фото/відео
з перевіркою ліцензії. Працює через stdio (JSON-RPC 2.0, по одному повідомленню в рядку),
без сторонніх бібліотек.

Підключення до Claude Code (~/.claude.json → mcpServers):
  "photofinder": {"type": "stdio", "command": "python", "args": ["<шлях>/photofinder_mcp.py"]}
"""

import json
import os
import sys
import traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import photo_finder as pf  # noqa: E402

PROTOCOL = "2025-06-18"
DEFAULT_FOLDER = os.path.join(os.path.expanduser("~"), "Pictures", "PhotoFinder")
CACHE = {}          # id -> результат пошуку
_counter = [0]

TOOLS = [
    {
        "name": "search_media",
        "description": (
            "Шукає фото або відео на Wikimedia Commons, Openverse (фото) та Internet Archive (відео) "
            "і повертає ліцензію кожного файлу. category: free = без авторських прав (суспільне надбання/CC0); "
            "attribution = можна використовувати з підписом автора; noncommercial / noderiv = обмежено; "
            "unknown = не можна скачувати. Запит краще писати англійською. "
            "Повернені id передавайте в download_media або get_credits."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Що шукати, напр. 'Eiffel Tower'"},
                "kind": {"type": "string", "enum": ["photo", "video"], "default": "photo"},
                "only_free": {"type": "boolean", "default": False,
                              "description": "Лише файли без авторських прав (category free)"},
                "limit": {"type": "integer", "default": 10, "minimum": 1, "maximum": 50,
                          "description": "Скільки результатів брати з кожного джерела"},
                "min_size": {"type": "integer", "default": 0,
                             "description": "Мінімальна довша сторона в пікселях (напр. 1920)"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "download_media",
        "description": (
            "Скачує файли за id з search_media у папку (за замовчуванням ~/Pictures/PhotoFinder/<запит>). "
            "Файли з невідомою ліцензією пропускаються. Поруч записуються АВТОРСТВО.txt і credits.csv."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "ids": {"type": "array", "items": {"type": "string"}},
                "folder": {"type": "string", "description": "Необов'язкова папка для збереження"},
            },
            "required": ["ids"],
        },
    },
    {
        "name": "get_credits",
        "description": "Повертає готові підписи автора/ліцензії для опису відео чи публікації за id з search_media.",
        "inputSchema": {
            "type": "object",
            "properties": {"ids": {"type": "array", "items": {"type": "string"}}},
            "required": ["ids"],
        },
    },
]


def brief(rid, r):
    return {
        "id": rid, "kind": r["kind"], "title": r["title"], "author": r["author"],
        "license": r["license"], "category": r["category"],
        "status": pf.CATEGORIES[r["category"]][2],
        "size": f"{r['width']}x{r['height']}" if r["width"] else None,
        "duration": r["duration"] or None,
        "filesize": pf.fmt_bytes(r["filesize"]) if r["filesize"] else None,
        "source": r["source"], "page_url": r["page_url"], "thumb_url": r["thumb_url"],
        "warnings": r["warnings"],
    }


def tool_search(args):
    q = (args.get("query") or "").strip()
    if not q:
        raise ValueError("query порожній")
    kind = args.get("kind", "photo")
    limit = max(1, min(int(args.get("limit", 10)), 50))
    found, errors = [], []
    sources = [("commons", lambda: pf.search_commons(q, limit, 0, kind))]
    if kind == "video":
        sources.append(("archive", lambda: pf.search_archive(q, limit)))
    else:
        sources.append(("openverse", lambda: pf.search_openverse(q, limit)))
    for name, fn in sources:
        try:
            found += fn()[0]
        except Exception as e:
            errors.append(f"{name}: {e}")
    if args.get("only_free"):
        found = [r for r in found if r["category"] in pf.FREE]
    min_px = int(args.get("min_size") or 0)
    if min_px:
        found = [r for r in found if not r["width"] or max(r["width"], r["height"]) >= min_px]
    out = []
    for r in found:
        _counter[0] += 1
        rid = f"r{_counter[0]}"
        r["_query"] = q
        CACHE[rid] = r
        out.append(brief(rid, r))
    counts = {}
    for r in found:
        counts[r["category"]] = counts.get(r["category"], 0) + 1
    return {"query": q, "kind": kind, "total": len(out), "by_category": counts,
            "errors": errors, "results": out}


def _items(ids):
    missing = [i for i in ids if i not in CACHE]
    if missing:
        raise ValueError(f"невідомі id: {missing}. Спершу виконайте search_media.")
    return [(i, CACHE[i]) for i in ids]


def tool_download(args):
    items = _items(args.get("ids") or [])
    done, skipped, failed = [], [], []
    folders = set()
    for rid, r in items:
        if r["category"] == "unknown":
            skipped.append({"id": rid, "reason": "невідома ліцензія"})
            continue
        folder = args.get("folder") or os.path.join(DEFAULT_FOLDER, pf.safe_filename(r.get("_query", "files"), 50))
        os.makedirs(folder, exist_ok=True)
        folders.add(folder)
        start = len([f for f in os.listdir(folder) if f[:3].isdigit() and f[3:4] == "_"]) + 1
        try:
            name = pf.download_one(r, folder, start)
            done.append({"id": rid, "file": os.path.join(folder, name), "license": r["license"],
                         "needs_credit": r["category"] not in pf.FREE})
        except Exception as e:
            failed.append({"id": rid, "error": str(e)})
    return {"downloaded": done, "skipped": skipped, "failed": failed, "folders": sorted(folders),
            "note": "Для файлів з needs_credit=true вкажіть автора (див. АВТОРСТВО.txt у папці)."}


def tool_credits(args):
    return {"credits": [pf.credit_text(r) for _, r in _items(args.get("ids") or [])]}


HANDLERS = {"search_media": tool_search, "download_media": tool_download, "get_credits": tool_credits}


def send(msg):
    sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def handle(msg):
    method, mid = msg.get("method"), msg.get("id")
    if mid is None:          # сповіщення — відповідь не потрібна
        return
    if method == "initialize":
        ver = msg.get("params", {}).get("protocolVersion") or PROTOCOL
        result = {"protocolVersion": ver, "capabilities": {"tools": {}},
                  "serverInfo": {"name": "photofinder", "version": pf.APP_VERSION},
                  "instructions": "Пошук і скачування фото/відео з перевіркою авторських прав."}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        p = msg.get("params", {})
        fn = HANDLERS.get(p.get("name"))
        if not fn:
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "unknown tool"}})
            return
        try:
            data = fn(p.get("arguments") or {})
            result = {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=1)}],
                      "isError": False}
        except Exception as e:
            result = {"content": [{"type": "text", "text": f"Помилка: {e}"}], "isError": True}
    else:
        send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method not found: {method}"}})
        return
    send({"jsonrpc": "2.0", "id": mid, "result": result})


def main():
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            handle(json.loads(line))
        except Exception:
            traceback.print_exc(file=sys.stderr)


if __name__ == "__main__":
    main()
