"""
PhotoFinder — пошук і скачування фото та відео з перевіркою ліцензії (авторських прав).

Джерела (безкоштовні, без ключів API, і віддають ліцензію кожного файлу):
  * Wikimedia Commons  — фото і відео (зокрема офіційні відео уряду США у суспільному надбанні)
  * Openverse          — ~800 млн фото під Creative Commons (Flickr, музеї тощо)
  * Internet Archive   — відео з ліцензією, яку вказав автор завантаження

Програма НЕ скачує файли з невідомою ліцензією.
Для кожного скачаного файлу записує автора, ліцензію і посилання в АВТОРСТВО.txt і credits.csv.

Запуск:  python photo_finder.py
Потрібен Python 3.9+ і Pillow (pip install pillow) для мініатюр.
"""

import csv
import html
import io
import json
import os
import queue
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from concurrent.futures import ThreadPoolExecutor
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

try:
    from PIL import Image, ImageTk
    HAS_PIL = True
except ImportError:
    HAS_PIL = False

APP_VERSION = "1.3"
# Вікімедія просить вказувати в User-Agent контакт програми: https://w.wiki/CX6
USER_AGENT = f"PhotoFinder/{APP_VERSION} (https://github.com/rabizhan18-dotcom/PhotoFinder) python-urllib"
TIMEOUT = 30
SETTINGS_PATH = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "PhotoFinder", "settings.json")

# ---------------------------------------------------------------- ліцензії

# «без авторських прав» = суспільне надбання / CC0; решта — з авторськими правами
CATEGORIES = {
    # ключ: (значок, колір, пояснення, порядок сортування)
    "free": ("Без ©", "#1b7f3b",
             "Без авторських прав (суспільне надбання / CC0): можна використовувати як завгодно, "
             "навіть комерційно, без зазначення автора.", 0),
    "attribution": ("© вказати автора", "#2a6fb0",
                    "З авторськими правами, але вільна ліцензія: можна використовувати (і комерційно), "
                    "якщо ОБОВ'ЯЗКОВО вказати автора та ліцензію.", 1),
    "noderiv": ("© без змін", "#c77700",
                "З авторськими правами: не можна змінювати файл (обрізати, монтувати), "
                "треба вказати автора.", 2),
    "noncommercial": ("© некомерційне", "#c77700",
                      "З авторськими правами: тільки некомерційне використання "
                      "(монетизоване відео — це комерційне!), з зазначенням автора.", 3),
    "unknown": ("⛔ невідомо", "#b00020",
                "Ліцензію не вдалося визначити — цей файл скачати не можна.", 4),
}
FREE = {"free"}
DEFAULT_CHECKED = {"free", "attribution"}

SORTS = ["За релевантністю", "Спочатку без ©", "Спочатку з ©", "Спочатку великі"]
SIZES = {"Будь-який розмір": 0, "від 1280 px": 1280, "від 1920 px (Full HD)": 1920, "від 3840 px (4K)": 3840}


def classify_license(name: str) -> str:
    """Перетворює назву ліцензії на одну з категорій CATEGORIES."""
    s = (name or "").strip().lower().replace("_", "-")
    if not s:
        return "unknown"
    if s in ("cc0", "pdm") or s.startswith("cc0") or "public domain" in s or s.startswith("pd"):
        return "free"
    parts = re.split(r"[\s\-/.]+", s)
    if "nc" in parts:
        return "noncommercial"
    if "nd" in parts:
        return "noderiv"
    if s.startswith(("cc by", "cc-by", "by", "gfdl", "attribution", "free art", "fal", "ogl", "lal")):
        return "attribution"
    return "unknown"


def license_from_url(url: str) -> str:
    u = (url or "").lower()
    if "publicdomain/zero" in u:
        return "CC0"
    if "publicdomain" in u:
        return "Public Domain"
    m = re.search(r"licenses/([a-z\-]+)/([\d.]+)", u)
    if m:
        return f"CC {m.group(1).upper()} {m.group(2)}"
    return "невідомо"


def strip_html(text: str) -> str:
    text = re.sub(r"<[^>]+>", "", text or "")
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def shorten(text: str, n: int) -> str:
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


def fmt_bytes(n) -> str:
    try:
        n = float(n)
    except (TypeError, ValueError):
        return "?"
    for unit in ("Б", "КБ", "МБ", "ГБ"):
        if n < 1024 or unit == "ГБ":
            return f"{n:.0f} {unit}" if unit in ("Б", "КБ") else f"{n:.1f} {unit}"
        n /= 1024


def fmt_duration(sec) -> str:
    try:
        sec = int(float(sec))
    except (TypeError, ValueError):
        return ""
    h, rest = divmod(sec, 3600)
    m, s = divmod(rest, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


# ---------------------------------------------------------------- мережа

# Вікімедія обмежує частоту запитів (HTTP 429). Тому скачування з її серверів іде
# рівномірно (не частіше ніж раз на PACE_SECONDS), а після 429/503 програма чекає
# стільки, скільки просить сервер (Retry-After), і повторює спробу.
PACE_SECONDS = {"upload.wikimedia.org": 1.5, "commons.wikimedia.org": 0.5}
RETRY_STATUS = {429, 503}
_pace_lock = threading.Lock()
_last_hit = {}


def _pace(url: str):
    host = urllib.parse.urlparse(url).hostname or ""
    gap = PACE_SECONDS.get(host)
    if not gap:
        return
    with _pace_lock:
        wait = _last_hit.get(host, 0) + gap - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _last_hit[host] = time.monotonic()


def _retry_wait(err, attempt: int) -> float:
    ra = err.headers.get("Retry-After") if getattr(err, "headers", None) else None
    try:
        return min(max(float(ra), 1.0), 120.0)
    except (TypeError, ValueError):
        return min(10.0 * 2 ** attempt, 120.0)


def _open(url: str, tries: int, max_wait: float = 120.0):
    """urlopen з рівномірним темпом і повторами після 429/503."""
    for attempt in range(tries):
        _pace(url)
        try:
            return urllib.request.urlopen(
                urllib.request.Request(url, headers={"User-Agent": USER_AGENT}), timeout=TIMEOUT)
        except urllib.error.HTTPError as e:
            if e.code not in RETRY_STATUS or attempt == tries - 1:
                raise
            wait = _retry_wait(e, attempt)
            if wait > max_wait:
                raise
            time.sleep(wait)


def http_get(url: str) -> bytes:
    # прев'ю й пошук: кілька коротких повторів, щоб вікно програми не «зависало»
    with _open(url, tries=3, max_wait=10) as resp:
        return resp.read()


def http_json(url: str) -> dict:
    return json.loads(http_get(url).decode("utf-8"))


def http_download(url: str, path: str, progress=None) -> int:
    """Скачує файл частинами (для великих відео), повертає кількість байтів."""
    done = 0
    with _open(url, tries=6) as resp, open(path, "wb") as f:
        total = int(resp.headers.get("Content-Length") or 0)
        while True:
            chunk = resp.read(256 * 1024)
            if not chunk:
                break
            f.write(chunk)
            done += len(chunk)
            if progress:
                progress(done, total)
    return done


def _result(**kw) -> dict:
    base = {"kind": "photo", "warnings": [], "width": 0, "height": 0, "duration": "",
            "filesize": None, "license_url": "", "fallback_url": "", "resolve": None}
    base.update(kw)
    base["category"] = classify_license(base["license"])
    return base


def search_commons(query: str, limit: int, offset: int = 0, kind: str = "photo"):
    params = {
        "action": "query", "format": "json", "generator": "search",
        "gsrsearch": f"{query} filetype:{'video' if kind == 'video' else 'bitmap'}",
        "gsrnamespace": "6", "gsrlimit": str(min(limit, 50)), "gsroffset": str(offset),
        "prop": "imageinfo", "iiprop": "url|extmetadata|mime|size",
        "iiurlwidth": "330" if kind == "video" else "1920",
    }
    data = http_json("https://commons.wikimedia.org/w/api.php?" + urllib.parse.urlencode(params))
    pages = sorted(data.get("query", {}).get("pages", {}).values(), key=lambda p: p.get("index", 0))
    results = []
    for page in pages:
        info = (page.get("imageinfo") or [{}])[0]
        meta = info.get("extmetadata", {})
        get = lambda k: strip_html(meta.get(k, {}).get("value", ""))
        warnings = []
        restr = get("Restrictions").lower()
        if "personality" in restr:
            warnings.append("у кадрі людина — для реклами потрібна її згода (право на зображення)")
        if "trademark" in restr:
            warnings.append("містить торговельну марку")
        title = page.get("title", "").removeprefix("File:")
        thumb = info.get("thumburl") or ""
        if kind == "video":
            image_url, thumb_url = info.get("url", ""), thumb
        else:
            image_url = thumb or info.get("url", "")
            thumb_url = re.sub(r"/\d+px-", "/330px-", thumb) if thumb else image_url
        results.append(_result(
            kind=kind, source="Wikimedia Commons",
            title=get("ObjectName") or os.path.splitext(title)[0],
            author=get("Artist") or "невідомий",
            license=get("LicenseShortName") or "невідомо",
            license_url=get("LicenseUrl"),
            page_url=info.get("descriptionurl", ""),
            image_url=image_url, fallback_url=info.get("url", ""), thumb_url=thumb_url,
            width=info.get("width") or 0, height=info.get("height") or 0,
            duration=fmt_duration(info.get("duration")) if kind == "video" else "",
            filesize=info.get("size") if kind == "video" else None,
            warnings=warnings,
        ))
    nxt = data.get("continue", {}).get("gsroffset")
    return results, nxt


def search_openverse(query: str, limit: int, page: int = 1):
    params = {"q": query, "page_size": str(min(limit, 20)), "page": str(page), "mature": "false"}
    data = http_json("https://api.openverse.org/v1/images/?" + urllib.parse.urlencode(params))
    results = []
    for item in data.get("results", []):
        code = item.get("license", "")
        version = item.get("license_version") or ""
        if code in ("cc0", "pdm"):
            lic = "CC0" if code == "cc0" else "Public Domain"
        else:
            lic = f"CC {code.upper()} {version}".strip()
        thumb = f"https://api.openverse.org/v1/images/{item.get('id')}/thumb/"
        results.append(_result(
            source=f"Openverse / {item.get('provider') or item.get('source') or ''}".rstrip(" /"),
            title=item.get("title") or "без назви",
            author=item.get("creator") or "невідомий",
            license=lic, license_url=item.get("license_url") or "",
            page_url=item.get("foreign_landing_url") or "",
            image_url=item.get("url") or "", fallback_url=thumb, thumb_url=thumb,
            width=item.get("width") or 0, height=item.get("height") or 0,
        ))
    nxt = page + 1 if page < min(data.get("page_count") or 0, 12) else None
    return results, nxt


def search_archive(query: str, limit: int, page: int = 1):
    params = {"q": f"({query}) AND mediatype:(movies) AND licenseurl:*",
              "fl[]": ["identifier", "title", "creator", "licenseurl"],
              "rows": str(min(limit, 50)), "page": str(page), "output": "json"}
    data = http_json("https://archive.org/advancedsearch.php?" + urllib.parse.urlencode(params, doseq=True))
    resp = data.get("response", {})
    results = []
    for doc in resp.get("docs", []):
        ident = doc["identifier"]
        creator = doc.get("creator") or "невідомий"
        if isinstance(creator, list):
            creator = ", ".join(creator)
        lic_url = doc.get("licenseurl") or ""
        if isinstance(lic_url, list):
            lic_url = lic_url[0]
        results.append(_result(
            kind="video", source="Internet Archive",
            title=doc.get("title") if isinstance(doc.get("title"), str) else ident,
            author=creator, license=license_from_url(lic_url), license_url=lic_url,
            page_url=f"https://archive.org/details/{ident}",
            image_url="", thumb_url=f"https://archive.org/services/img/{ident}",
            resolve=ident,
            warnings=["ліцензію вказав той, хто завантажив відео на archive.org, — переконайтесь, "
                      "що він справді автор (новинні канали часто перезаливають чужі записи)"],
        ))
    nxt = page + 1 if page * min(limit, 50) < resp.get("numFound", 0) else None
    return results, nxt


def resolve_archive_file(ident: str):
    """Обирає відеофайл з елемента Internet Archive: стиснений h.264, інакше найменший."""
    meta = http_json("https://archive.org/metadata/" + urllib.parse.quote(ident))
    vids = [f for f in meta.get("files", []) if f["name"].lower().endswith((".mp4", ".webm", ".ogv", ".m4v"))]
    if not vids:
        raise RuntimeError("у цьому елементі немає відеофайлу")
    preferred = [f for f in vids if f["name"].lower().endswith(".ia.mp4") or
                 (f.get("format") or "").lower() in ("h.264", "h.264 ia", "512kb mpeg4")]
    pick = min(preferred or vids, key=lambda f: int(f.get("size") or 1 << 60))
    url = f"https://archive.org/download/{urllib.parse.quote(ident)}/{urllib.parse.quote(pick['name'])}"
    return url, pick.get("size")


def safe_filename(text: str, maxlen: int = 80) -> str:
    text = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", text).strip(" ._")
    return (text[:maxlen] or "file").strip(" ._")


def sniff_ext(path: str, url: str) -> str:
    with open(path, "rb") as f:
        data = f.read(16)
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    ext = os.path.splitext(urllib.parse.urlparse(url).path)[1].lower()
    known = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".tif", ".tiff", ".webm", ".ogv", ".mp4", ".m4v", ".ogg")
    return ext if ext in known else ".bin"


def attribution_line(r: dict) -> str:
    line = f"«{r['title']}» — автор: {r['author']}, ліцензія: {r['license']}"
    if r["license_url"]:
        line += f" ({r['license_url']})"
    line += f", джерело: {r['page_url']}"
    return line


def credit_text(r: dict) -> str:
    """Короткий підпис для опису відео / публікації."""
    what = "Відео" if r["kind"] == "video" else "Фото"
    if r["category"] in FREE:
        return f"{what}: {r['title']} — {r['author']} ({r['license']}). Джерело: {r['page_url']}"
    lic = r["license"] + (f" — {r['license_url']}" if r["license_url"] else "")
    return f"{what}: «{r['title']}», автор {r['author']}, ліцензія {lic}. Джерело: {r['page_url']}"


def download_one(r: dict, folder: str, index: int, progress=None) -> str:
    urls = [r["image_url"], r["fallback_url"]]
    if r.get("resolve"):
        urls = [resolve_archive_file(r["resolve"])[0]]
    tmp = os.path.join(folder, f".part_{index:03d}")
    used = None
    for url in urls:
        if not url:
            continue
        try:
            if http_download(url, tmp, progress) > 1000:
                used = url
                break
        except Exception:
            continue
    if not used:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise RuntimeError("не вдалося скачати файл")
    name = f"{index:03d}_{safe_filename(r['title'])}{sniff_ext(tmp, used)}"
    os.replace(tmp, os.path.join(folder, name))

    csv_path = os.path.join(folder, "credits.csv")
    new_csv = not os.path.exists(csv_path)
    with open(csv_path, "a", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f, delimiter=";")
        if new_csv:
            w.writerow(["файл", "тип", "назва", "автор", "ліцензія", "статус", "посилання на ліцензію",
                        "сторінка", "джерело", "попередження"])
        w.writerow([name, r["kind"], r["title"], r["author"], r["license"], CATEGORIES[r["category"]][2],
                    r["license_url"], r["page_url"], r["source"], "; ".join(r["warnings"])])
    with open(os.path.join(folder, "АВТОРСТВО.txt"), "a", encoding="utf-8") as f:
        f.write(f"{name}\n  {attribution_line(r)}\n")
        for wmsg in r["warnings"]:
            f.write(f"  ⚠ {wmsg}\n")
        f.write("\n")
    return name


def load_thumb(url: str, w: int, h: int):
    data = http_get(url)
    img = Image.open(io.BytesIO(data))
    img.draft("RGB", (w * 2, h * 2))
    img = img.convert("RGB")
    img.thumbnail((w, h))
    return img


def load_settings() -> dict:
    try:
        with open(SETTINGS_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_settings(data: dict):
    try:
        os.makedirs(os.path.dirname(SETTINGS_PATH), exist_ok=True)
        with open(SETTINGS_PATH, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


# ---------------------------------------------------------------- інтерфейс

BG = "#f1f3f6"
CARD_BG = "#ffffff"
ACCENT = "#3b5bdb"
TEXT = "#1f2933"
MUTED = "#6b7785"
CARD_W, THUMB_W, THUMB_H = 232, 216, 150
FONT = "Segoe UI"


class Card(tk.Frame):
    """Картка одного файлу: мініатюра, назва, ліцензія, автор, галочка «Скачати»."""

    def __init__(self, master, app, idx, r):
        super().__init__(master, bg=CARD_BG, width=CARD_W, height=300,
                         highlightthickness=2, highlightbackground="#dde2e8")
        self.pack_propagate(False)
        self.app, self.idx, self.r = app, idx, r
        name, color, _, _ = CATEGORIES[r["category"]]

        holder = tk.Frame(self, bg="#e9ecf1", width=THUMB_W, height=THUMB_H)
        holder.pack_propagate(False)
        holder.pack(padx=6, pady=(6, 4))
        self.thumb = tk.Label(holder, bg="#e9ecf1", fg=MUTED, font=(FONT, 9), compound="center",
                              text="⏳ завантаження…" if HAS_PIL else "без прев'ю\n(потрібен Pillow)")
        self.thumb.pack(fill="both", expand=True)
        if r["kind"] == "video":
            tk.Label(holder, text="▶ ВІДЕО" + (f"  {r['duration']}" if r["duration"] else ""),
                     bg="#111", fg="white", font=(FONT, 8, "bold")).place(x=4, y=4)

        badge = f" {name}" + (" ⚠" if r["warnings"] else "") + f"  ·  {shorten(r['license'], 18)} "
        tk.Label(self, text=badge, bg=color, fg="white", font=(FONT, 8, "bold"),
                 anchor="w").pack(fill="x", padx=6)
        tk.Label(self, text=shorten(r["title"], 60), bg=CARD_BG, fg=TEXT, font=(FONT, 9, "bold"),
                 wraplength=CARD_W - 16, justify="left", anchor="w", height=2).pack(fill="x", padx=6, pady=(4, 0))
        tk.Label(self, text="👤 " + shorten(r["author"], 32), bg=CARD_BG, fg=MUTED, font=(FONT, 8),
                 anchor="w").pack(fill="x", padx=6)
        size = f"{r['width']}×{r['height']}" if r["width"] else "?"
        extra = f"💾 {fmt_bytes(r['filesize'])}" if r["kind"] == "video" else f"📐 {size}"
        tk.Label(self, text=f"🌐 {shorten(r['source'], 24)}   {extra}", bg=CARD_BG, fg=MUTED,
                 font=(FONT, 8), anchor="w").pack(fill="x", padx=6)

        self.var = tk.BooleanVar(value=r["category"] in DEFAULT_CHECKED)
        self.check = tk.Checkbutton(self, text="Скачати", variable=self.var, bg=CARD_BG,
                                    activebackground=CARD_BG, font=(FONT, 9), anchor="w",
                                    command=app.update_counts)
        self.check.pack(fill="x", padx=4, pady=(2, 4))
        if r["category"] == "unknown":
            self.var.set(False)
            self.check.configure(state="disabled", text="Скачати не можна")

        widgets = [self, holder, self.thumb] + list(holder.winfo_children()) + \
                  [c for c in self.winfo_children() if c is not self.check]
        for w in widgets:
            w.bind("<Button-1>", lambda e: app.select(self.idx))
            w.bind("<Double-1>", lambda e: app.open_preview(self.idx))

    def set_selected(self, on: bool):
        self.configure(highlightbackground=ACCENT if on else "#dde2e8")

    def set_locked(self, locked: bool):
        """Автовимкнення: файли з © знімаються з галочки і блокуються."""
        if self.r["category"] == "unknown" or self.r["category"] in FREE:
            return
        if locked:
            self.var.set(False)
            self.check.configure(state="disabled", text="Вимкнено (©)")
        else:
            self.var.set(self.r["category"] in DEFAULT_CHECKED)
            self.check.configure(state="normal", text="Скачати")


class Preview(tk.Toplevel):
    """Велике прев'ю з деталями ліцензії та кнопками."""

    def __init__(self, app, card):
        super().__init__(app)
        r = card.r
        self.app, self.card = app, card
        self.title(shorten(r["title"], 80))
        self.configure(bg=BG)
        self.geometry("860x700")
        self.transient(app)

        self.img_label = tk.Label(self, bg="#20242a", fg="#ccc", text="⏳ завантаження…", font=(FONT, 11))
        self.img_label.pack(fill="both", expand=True, padx=10, pady=(10, 6))

        name, color, explain, _ = CATEGORIES[r["category"]]
        tk.Label(self, text=f"  {name}  ·  {r['license']}  ", bg=color, fg="white",
                 font=(FONT, 10, "bold")).pack(anchor="w", padx=10)
        info = f"{r['title']}\n👤 {r['author']}    🌐 {r['source']}"
        if r["width"]:
            info += f"    📐 {r['width']}×{r['height']}"
        if r["kind"] == "video":
            info += f"    ⏱ {r['duration'] or '?'}    💾 {fmt_bytes(r['filesize'])}"
        info += f"\n{explain}"
        for w in r["warnings"]:
            info += f"\n⚠ {w}"
        tk.Label(self, text=info, bg=BG, fg=TEXT, font=(FONT, 9), justify="left", anchor="w",
                 wraplength=830).pack(fill="x", padx=10, pady=6)

        bar = ttk.Frame(self, padding=(10, 0, 10, 10))
        bar.pack(fill="x")
        ttk.Button(bar, text="🌐 Відкрити сторінку", command=lambda: webbrowser.open(r["page_url"])).pack(side="left")
        ttk.Button(bar, text="📋 Копіювати підпис", command=lambda: app.copy_credit([r])).pack(side="left", padx=6)
        if str(card.check.cget("state")) != "disabled":
            ttk.Button(bar, text="⬇ Скачати це", style="Accent.TButton",
                       command=lambda: (self.destroy(), app.download([r]))).pack(side="right")

        if HAS_PIL:
            url = r["thumb_url"]
            if r["kind"] == "video" and "Wikimedia" in r["source"]:
                url = re.sub(r"/\d+px-", "/960px-", r["thumb_url"])  # Wikimedia дозволяє лише стандартні розміри
            elif r["kind"] == "photo" and "Wikimedia" in r["source"]:
                url = re.sub(r"/\d+px-", "/960px-", r["image_url"])
            elif r["kind"] == "photo" and r["image_url"]:
                url = r["image_url"]
            app.pool.submit(self._load, url, r["thumb_url"])

    def _load(self, url, fallback):
        img = None
        for u in (url, fallback):
            try:
                img = load_thumb(u, 840, 470)
                break
            except Exception:
                continue
        self.app.ui(lambda: self._show(img))

    def _show(self, img):
        if not self.winfo_exists():
            return
        if img is None:
            self.img_label.configure(text="🖼 прев'ю недоступне")
            return
        self._photo = ImageTk.PhotoImage(img)
        self.img_label.configure(image=self._photo, text="")


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(f"PhotoFinder {APP_VERSION} — фото і відео з перевіркою авторських прав")
        self.geometry("1200x800")
        self.minsize(860, 600)
        self.configure(bg=BG)
        self.cards, self.thumbs = [], {}
        self.selected = None
        self.generation = 0
        self.last_query = ""
        self.next_state = {}
        self.ui_q = queue.Queue()
        self.pool = ThreadPoolExecutor(max_workers=8)
        self.settings = load_settings()
        self._style()
        self._build()
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.after(80, self._poll_ui)

    # --- оформлення
    def _style(self):
        s = ttk.Style(self)
        s.theme_use("clam")
        s.configure(".", background=BG, foreground=TEXT, font=(FONT, 10))
        s.configure("TCheckbutton", background=BG)
        s.configure("TLabel", background=BG)
        s.configure("Accent.TButton", background=ACCENT, foreground="white", padding=(14, 6),
                    font=(FONT, 10, "bold"), borderwidth=0)
        s.map("Accent.TButton", background=[("active", "#2f4ac0"), ("disabled", "#9aa8e0")])
        s.configure("TButton", padding=(10, 5))
        s.layout("Seg.TRadiobutton", [("Radiobutton.padding", {"sticky": "nswe", "children": [
            ("Radiobutton.label", {"sticky": "nswe"})]})])
        s.configure("Seg.TRadiobutton", padding=(12, 5), background="#e3e7ee", font=(FONT, 10))
        s.map("Seg.TRadiobutton", background=[("selected", ACCENT), ("active", "#d3d9e4")],
              foreground=[("selected", "white")])
        s.configure("Horizontal.TProgressbar", background=ACCENT)

    def _build(self):
        st = self.settings
        header = tk.Frame(self, bg=ACCENT)
        header.pack(fill="x")
        tk.Label(header, text="📷 PhotoFinder", bg=ACCENT, fg="white",
                 font=(FONT, 15, "bold")).pack(side="left", padx=14, pady=8)
        tk.Label(header, text="фото і відео з перевіркою авторських прав", bg=ACCENT, fg="#dfe5ff",
                 font=(FONT, 10)).pack(side="left", pady=8)

        # рядок пошуку
        top = ttk.Frame(self, padding=(12, 10, 12, 4))
        top.pack(fill="x")
        self.kind = tk.StringVar(value=st.get("kind", "photo"))
        for key, text in (("photo", "📷 Фото"), ("video", "🎬 Відео")):
            ttk.Radiobutton(top, text=text, value=key, variable=self.kind, style="Seg.TRadiobutton",
                            command=self.on_kind).pack(side="left", padx=(0, 1))
        self.query = ttk.Combobox(top, font=(FONT, 12), values=st.get("history", []))
        self.query.pack(side="left", fill="x", expand=True, ipady=3, padx=(8, 0))
        self.query.bind("<Return>", lambda e: self.search())
        self.query.bind("<<ComboboxSelected>>", lambda e: self.search())
        self.query.focus()
        ttk.Label(top, text="  Кількість:").pack(side="left")
        self.count = tk.IntVar(value=st.get("count", 20))
        ttk.Spinbox(top, from_=5, to=50, textvariable=self.count, width=4).pack(side="left", padx=4)
        self.search_btn = ttk.Button(top, text="🔍 Шукати", style="Accent.TButton", command=self.search)
        self.search_btn.pack(side="left", padx=(8, 0))

        src = ttk.Frame(self, padding=(12, 2))
        src.pack(fill="x")
        ttk.Label(src, text="Джерела:").pack(side="left", padx=(0, 4))
        saved_src = st.get("sources", {})
        self.src_vars, self.src_checks = {}, {}
        for key, text in (("commons", "Wikimedia Commons"), ("openverse", "Openverse (фото)"),
                          ("archive", "Internet Archive (відео)")):
            self.src_vars[key] = tk.BooleanVar(value=saved_src.get(key, True))
            cb = ttk.Checkbutton(src, text=text, variable=self.src_vars[key])
            cb.pack(side="left", padx=4)
            self.src_checks[key] = cb
        tk.Label(src, text="💡 Підказка: шукайте англійською — «Thomas Massie», «Capitol building»",
                 bg=BG, fg=MUTED, font=(FONT, 9)).pack(side="right")

        # фільтри
        bar = ttk.Frame(self, padding=(12, 4))
        bar.pack(fill="x")
        ttk.Label(bar, text="Показати:").pack(side="left", padx=(0, 6))
        self.filter = tk.StringVar(value="all")
        self.seg = {}
        for key, text in (("all", "Всі"), ("free", "✅ Без авторських прав"), ("copy", "© З авторськими правами")):
            b = ttk.Radiobutton(bar, text=text, value=key, variable=self.filter,
                                style="Seg.TRadiobutton", command=self.relayout)
            b.pack(side="left", padx=1)
            self.seg[key] = (b, text)
        ttk.Label(bar, text="   Сортування:").pack(side="left")
        self.sort = tk.StringVar(value=SORTS[0])
        cb = ttk.Combobox(bar, textvariable=self.sort, values=SORTS, state="readonly", width=18)
        cb.pack(side="left", padx=4)
        cb.bind("<<ComboboxSelected>>", lambda e: self.relayout())
        ttk.Label(bar, text="  Розмір:").pack(side="left")
        self.min_size = tk.StringVar(value=list(SIZES)[0])
        cb = ttk.Combobox(bar, textvariable=self.min_size, values=list(SIZES), state="readonly", width=18)
        cb.pack(side="left", padx=4)
        cb.bind("<<ComboboxSelected>>", lambda e: self.relayout())

        bar2 = ttk.Frame(self, padding=(12, 2, 12, 6))
        bar2.pack(fill="x")
        self.auto_off = tk.BooleanVar(value=st.get("auto_off", False))
        ttk.Checkbutton(bar2, text="🚫 Автоматично вимикати всі файли з авторськими правами "
                                   "(скачуються тільки «Без ©»)",
                        variable=self.auto_off, command=self.apply_auto_off).pack(side="left")
        ttk.Button(bar2, text="Зняти всі", command=lambda: self.mark_visible(False)).pack(side="right")
        ttk.Button(bar2, text="Позначити видимі", command=lambda: self.mark_visible(True)).pack(side="right", padx=4)

        # сітка карток з прокруткою
        body = tk.Frame(self, bg=BG)
        body.pack(fill="both", expand=True, padx=8)
        self.canvas = tk.Canvas(body, bg=BG, highlightthickness=0)
        sb = ttk.Scrollbar(body, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)
        self.grid_frame = tk.Frame(self.canvas, bg=BG)
        self.canvas.create_window((0, 0), window=self.grid_frame, anchor="nw")
        self.grid_frame.bind("<Configure>", lambda e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", self._on_resize)
        self.bind_all("<MouseWheel>", self._on_wheel)
        self._cols = 0
        self.empty = tk.Label(self.grid_frame, bg=BG, fg=MUTED, font=(FONT, 12), justify="center",
                              text="\n\n\nОберіть «Фото» або «Відео», введіть запит угорі "
                                   "(наприклад «Eiffel Tower» або «Thomas Massie») і натисніть Enter.\n\n"
                                   "Зелені — без авторських прав, сині — з правами, але з вільною ліцензією "
                                   "(вкажіть автора).\nПодвійний клік по картці — велике прев'ю.")
        self.empty.grid(row=0, column=0, padx=20)
        self.more_btn = ttk.Button(self.grid_frame, text="⬇ Завантажити ще результати", command=self.load_more)

        # панель деталей
        det = ttk.Frame(self, padding=(12, 6, 12, 0))
        det.pack(fill="x")
        self.details = tk.Text(det, height=4, wrap="word", font=(FONT, 9), relief="flat",
                               bg="#e8ebf0", fg=TEXT, padx=10, pady=6)
        self.details.pack(side="left", fill="x", expand=True)
        self._set_details("Клікніть на картку, щоб побачити деталі ліцензії. "
                          "Подвійний клік — велике прев'ю.")
        side = ttk.Frame(det)
        side.pack(side="left", padx=(6, 0), fill="y")
        ttk.Button(side, text="🔍 Прев'ю", command=lambda: self.selected is not None and
                   self.open_preview(self.selected)).pack(fill="x")
        ttk.Button(side, text="📋 Підпис", command=lambda: self.selected is not None and
                   self.copy_credit([self.cards[self.selected].r])).pack(fill="x", pady=2)
        ttk.Button(side, text="🌐 Сторінка", command=lambda: self.selected is not None and
                   webbrowser.open(self.cards[self.selected].r["page_url"])).pack(fill="x")

        # низ
        bottom = ttk.Frame(self, padding=(12, 8))
        bottom.pack(fill="x")
        ttk.Label(bottom, text="Папка:").pack(side="left")
        self.folder = tk.StringVar(value=st.get("folder") or
                                   os.path.join(os.path.expanduser("~"), "Pictures", "PhotoFinder"))
        ttk.Entry(bottom, textvariable=self.folder, width=34).pack(side="left", padx=4)
        ttk.Button(bottom, text="…", width=3, command=self.pick_folder).pack(side="left")
        ttk.Button(bottom, text="📂", width=3, command=self.open_folder).pack(side="left", padx=4)
        ttk.Button(bottom, text="📋 Підписи позначених",
                   command=lambda: self.copy_credit([c.r for c in self.cards if c.var.get()])).pack(side="left")
        self.dl_btn = ttk.Button(bottom, text="⬇ Скачати позначені (0)", style="Accent.TButton",
                                 command=self.download)
        self.dl_btn.pack(side="right")
        self.progress = ttk.Progressbar(bottom, length=150)
        self.progress.pack(side="right", padx=8)
        self.status = tk.StringVar(value="")
        ttk.Label(bottom, textvariable=self.status, foreground=MUTED).pack(side="right", padx=4)
        self.on_kind()

    # --- службове
    def ui(self, fn):
        """Виконати fn у головному потоці (з фонових потоків)."""
        self.ui_q.put(fn)

    def _poll_ui(self):
        try:
            while True:
                self.ui_q.get_nowait()()
        except queue.Empty:
            pass
        self.after(80, self._poll_ui)

    def _on_wheel(self, e):
        if isinstance(e.widget, str) or e.widget.winfo_toplevel() is not self:
            return
        if str(e.widget).startswith(str(self.details)):
            return
        self.canvas.yview_scroll(int(-e.delta / 120), "units")

    def _set_details(self, text):
        self.details.configure(state="normal")
        self.details.delete("1.0", "end")
        self.details.insert("1.0", text)
        self.details.configure(state="disabled")

    def on_kind(self):
        video = self.kind.get() == "video"
        self.src_checks["openverse"].configure(state="disabled" if video else "normal")
        self.src_checks["archive"].configure(state="normal" if video else "disabled")

    def on_close(self):
        save_settings({
            "kind": self.kind.get(), "count": self.count.get(), "folder": self.folder.get(),
            "auto_off": self.auto_off.get(), "history": list(self.query.cget("values"))[:15],
            "sources": {k: v.get() for k, v in self.src_vars.items()},
        })
        self.pool.shutdown(wait=False, cancel_futures=True)
        self.destroy()

    # --- сітка
    def _on_resize(self, event):
        cols = max(1, event.width // (CARD_W + 12))
        if cols != self._cols:
            self._cols = cols
            self.relayout()

    def visible_cards(self):
        f = self.filter.get()
        min_px = SIZES.get(self.min_size.get(), 0)
        cards = [c for c in self.cards
                 if (f == "all" or (f == "free") == (c.r["category"] in FREE))
                 and (not min_px or not c.r["width"] or max(c.r["width"], c.r["height"]) >= min_px)]
        mode = self.sort.get()
        if mode == SORTS[1]:
            cards.sort(key=lambda c: (CATEGORIES[c.r["category"]][3], c.idx))
        elif mode == SORTS[2]:
            cards.sort(key=lambda c: (c.r["category"] in FREE, c.idx))
        elif mode == SORTS[3]:
            cards.sort(key=lambda c: (-(c.r["width"] * c.r["height"]), c.idx))
        return cards

    def relayout(self, keep_scroll=False):
        if not self.cards:
            return
        for c in self.cards:
            c.grid_forget()
        self.more_btn.grid_forget()
        cols = max(1, self._cols)
        vis = self.visible_cards()
        for i, c in enumerate(vis):
            c.grid(row=i // cols, column=i % cols, padx=6, pady=6, sticky="n")
        if any(self.next_state.values()):
            self.more_btn.grid(row=len(vis) // cols + 1, column=0, columnspan=cols, pady=12)
        if not keep_scroll:
            self.canvas.yview_moveto(0)
        self.update_counts()

    def update_counts(self):
        n_free = sum(c.r["category"] in FREE for c in self.cards)
        counts = {"all": len(self.cards), "free": n_free, "copy": len(self.cards) - n_free}
        for key, (b, text) in self.seg.items():
            b.configure(text=f"{text} ({counts[key]})")
        n = sum(c.var.get() for c in self.cards)
        self.dl_btn.configure(text=f"⬇ Скачати позначені ({n})")

    def mark_visible(self, on: bool):
        for c in self.visible_cards():
            if str(c.check.cget("state")) != "disabled":
                c.var.set(on)
        self.update_counts()

    def apply_auto_off(self):
        for c in self.cards:
            c.set_locked(self.auto_off.get())
        self.update_counts()

    def select(self, idx):
        if self.selected is not None and self.selected < len(self.cards):
            self.cards[self.selected].set_selected(False)
        self.selected = idx
        card = self.cards[idx]
        card.set_selected(True)
        r = card.r
        text = CATEGORIES[r["category"]][2] + "\n" + attribution_line(r)
        for w in r["warnings"]:
            text += f"\n⚠ {w}"
        self._set_details(text)

    def open_preview(self, idx):
        self.select(idx)
        Preview(self, self.cards[idx])

    def copy_credit(self, items):
        if not items:
            messagebox.showinfo("PhotoFinder", "Не позначено жодного файлу.")
            return
        text = "\n".join(credit_text(r) for r in items)
        self.clipboard_clear()
        self.clipboard_append(text)
        self.status.set(f"📋 Скопійовано підписів: {len(items)} — вставте в опис відео (Ctrl+V)")

    # --- мініатюри
    def _fetch_thumb(self, gen, idx, url):
        if gen != self.generation:
            return
        try:
            img = load_thumb(url, THUMB_W, THUMB_H)
        except Exception:
            img = None
        self.ui(lambda: self._set_thumb(gen, idx, img))

    def _set_thumb(self, gen, idx, img):
        if gen != self.generation or idx >= len(self.cards):
            return
        label = self.cards[idx].thumb
        if img is None:
            label.configure(text="🖼 прев'ю недоступне")
        else:
            photo = ImageTk.PhotoImage(img)
            self.thumbs[idx] = photo
            label.configure(image=photo, text="")

    # --- пошук
    def pick_folder(self):
        d = filedialog.askdirectory(initialdir=self.folder.get())
        if d:
            self.folder.set(d)

    def open_folder(self):
        os.makedirs(self.folder.get(), exist_ok=True)
        if os.name == "nt":
            os.startfile(self.folder.get())

    def set_busy(self, busy: bool):
        for b in (self.search_btn, self.dl_btn, self.more_btn):
            b.configure(state="disabled" if busy else "normal")

    def active_sources(self):
        allowed = ("commons", "archive") if self.kind.get() == "video" else ("commons", "openverse")
        return [k for k in allowed if self.src_vars[k].get()]

    def search(self):
        q = self.query.get().strip()
        if not q:
            return
        sources = self.active_sources()
        if not sources:
            messagebox.showwarning("PhotoFinder", "Оберіть хоча б одне джерело для цього типу пошуку.")
            return
        hist = [q] + [h for h in self.query.cget("values") if h != q]
        self.query.configure(values=hist[:15])
        self.search_kind = self.kind.get()
        self.next_state = {k: (0 if k == "commons" else 1) for k in sources}
        self._fetch(q, new=True)

    def load_more(self):
        if any(self.next_state.values()):
            self._fetch(self.last_query, new=False)

    def _fetch(self, q, new):
        self.set_busy(True)
        self.status.set("Шукаю…")
        n = max(1, int(self.count.get()))
        kind = self.search_kind
        state = dict(self.next_state)

        def work():
            found, errors, nxt = [], [], {}
            for src, pos in state.items():
                if pos is None:
                    nxt[src] = None
                    continue
                try:
                    if src == "commons":
                        res, nxt[src] = search_commons(q, n, pos, kind)
                    elif src == "openverse":
                        res, nxt[src] = search_openverse(q, n, pos)
                    else:
                        res, nxt[src] = search_archive(q, n, pos)
                    found += res
                except Exception as e:
                    nxt[src] = None
                    errors.append(f"{src}: {e}")
            self.ui(lambda: self.show_results(q, found, errors, nxt, new))

        threading.Thread(target=work, daemon=True).start()

    def show_results(self, q, found, errors, nxt, new):
        self.next_state = nxt
        if new:
            self.generation += 1
            for c in self.cards:
                c.destroy()
            self.cards, self.thumbs, self.selected = [], {}, None
            self.last_query = q
        gen = self.generation
        self.empty.grid_forget()
        start = len(self.cards)
        for i, r in enumerate(found, start):
            card = Card(self.grid_frame, self, i, r)
            self.cards.append(card)
            if HAS_PIL and r.get("thumb_url"):
                self.pool.submit(self._fetch_thumb, gen, i, r["thumb_url"])
        if self.auto_off.get():
            self.apply_auto_off()
        if not self.cards:
            self.empty.configure(text="\n\n\nНічого не знайдено. Спробуйте інший запит англійською "
                                      "або інше джерело.")
            self.empty.grid(row=0, column=0, padx=20)
        self.relayout(keep_scroll=not new)
        n_free = sum(c.r["category"] in FREE for c in self.cards)
        msg = f"Знайдено {len(self.cards)}: без © — {n_free}, з © — {len(self.cards) - n_free}."
        if errors:
            msg += "  Помилки: " + " | ".join(errors)
        self.status.set(msg)
        self.set_busy(False)

    # --- скачування
    def download(self, items=None):
        todo = items if items is not None else [c.r for c in self.cards if c.var.get()]
        todo = [r for r in todo if r["category"] != "unknown"]
        if not todo:
            messagebox.showinfo("PhotoFinder", "Не позначено жодного файлу.")
            return
        big = sum(int(r["filesize"] or 0) for r in todo)
        if big > 500 * 1024 * 1024 and not messagebox.askyesno(
                "PhotoFinder", f"Відео займуть приблизно {fmt_bytes(big)}. Скачати?"):
            return
        folder = os.path.join(self.folder.get(), safe_filename(self.last_query or "files", 50))
        os.makedirs(folder, exist_ok=True)
        start = len([f for f in os.listdir(folder) if re.match(r"^\d{3}_", f)]) + 1
        self.set_busy(True)
        self.progress.configure(maximum=len(todo), value=0)

        def work():
            done, failed = 0, 0
            for k, r in enumerate(todo):
                def prog(got, total, k=k):
                    if got % (2 * 1024 * 1024) < 256 * 1024:
                        size = f"{fmt_bytes(got)}" + (f" / {fmt_bytes(total)}" if total else "")
                        self.ui(lambda: self.status.set(f"Скачую {k + 1}/{len(todo)}: {size}"))
                try:
                    download_one(r, folder, start + done, prog)
                    done += 1
                except Exception:
                    failed += 1
                self.ui(lambda v=k + 1: self.progress.configure(value=v))
            self.ui(lambda: self.download_finished(folder, done, failed, todo))

        threading.Thread(target=work, daemon=True).start()

    def download_finished(self, folder, done, failed, todo):
        self.set_busy(False)
        msg = f"Скачано: {done}" + (f", не вдалося: {failed}" if failed else "")
        self.status.set(msg)
        need_credit = any(r["category"] not in FREE for r in todo)
        extra = ("\nСеред них є файли з ©: при публікації вкажіть автора "
                 "(кнопка «📋 Підписи позначених» або файл АВТОРСТВО.txt)."
                 if need_credit else "\nУсі файли без авторських прав.")
        messagebox.showinfo("PhotoFinder", f"{msg}\n\nПапка: {folder}\n{extra}")


if __name__ == "__main__":
    App().mainloop()
