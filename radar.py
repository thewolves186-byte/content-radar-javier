#!/usr/bin/env python3
"""
Radar Konten (Bagian 1)
-----------------------
Tiap jalan:
  1. Ambil artikel terbaru dari semua sumber di config.yaml (RSS atau baca halaman).
  2. Buang artikel yang sudah pernah diproses (dicatat di data/seen.json).
  3. Saringan 1: buang judul yang mengandung "kata_buang".
  4. Saringan 2: Claude (model penilai) menilai pakai prompts/kriteria.md.
  5. Yang lolos: Claude (model penulis angle) bikin 1-2 ide angle Reels/TikTok.
  6. Kirim satu email rangkuman, lalu catat semua artikel di data/seen.json.

Cara jalan:
  python radar.py              # jalan normal
  python radar.py --dry-run    # coba jalan tanpa kirim email & tanpa nyimpen catatan
  python radar.py --test-email # cuma kirim email tes
"""
from __future__ import annotations

import argparse
import difflib
import html
import json
import os
import re
import smtplib
import ssl
import sys
import time
from datetime import datetime, timedelta, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import feedparser
import requests
import yaml
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.yaml"
STATE_PATH = ROOT / "data" / "seen.json"
KRITERIA_PATH = ROOT / "prompts" / "kriteria.md"
GAYA_PATH = ROOT / "prompts" / "gaya_channel.md"

WIB = timezone(timedelta(hours=7))
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
KEEP_DAYS = 120            # catatan artikel lebih tua dari ini dihapus biar file nggak bengkak
DUP_WINDOW_DAYS = 4        # cek judul mirip dengan yang terkirim dalam N hari terakhir
DUP_SIMILARITY = 0.80
ALERT_AFTER = {"_default": 6, "claude": 2}   # gagal berturut-turut sebelum email peringatan

# Perkiraan harga per 1 juta token (USD) untuk log biaya. Sumber: halaman pricing Anthropic.
PRICE = {
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-opus-5-5": (4.00, 20.00),
}

TRACKING_PARAMS = re.compile(r"^(utm_|fbclid|gclid|mc_|ref$|ref_|igshid)", re.I)
AD_IMAGE = re.compile(r"(doubleclick|googlesyndication|pixel|/ad\?|adservice|feedburner\.com/~r)", re.I)


def log(msg: str) -> None:
    print(f"[{datetime.now(WIB):%H:%M:%S}] {msg}", flush=True)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------- utilitas

def normalize_url(url: str) -> str:
    """Samakan bentuk URL supaya link yang sama nggak kecatat dua kali."""
    parts = urlsplit(url.strip())
    query = [(k, v) for k, v in parse_qsl(parts.query) if not TRACKING_PARAMS.match(k)]
    path = parts.path.rstrip("/") or "/"
    return urlunsplit((parts.scheme.lower() or "https", parts.netloc.lower(), path, urlencode(query), ""))


def http_get(url: str, timeout: int = 25) -> requests.Response:
    resp = requests.get(url, timeout=timeout, headers={
        "User-Agent": UA,
        "Accept-Language": "en-US,en;q=0.9",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/rss+xml,*/*;q=0.8",
    })
    resp.raise_for_status()
    return resp


def html_to_text(raw: str, limit: int = 900) -> str:
    if not raw:
        return ""
    text = BeautifulSoup(raw, "html.parser").get_text(" ", strip=True)
    text = re.sub(r"\s+", " ", text)
    text = re.sub(r"(Read more at|Click here to view full gallery at) \w+\s*$", "", text).strip()
    return text[:limit]


def clean_media(urls, limit: int) -> list[str]:
    out = []
    for u in urls:
        if not u or not isinstance(u, str):
            continue
        u = u.strip()
        if u.startswith("//"):
            u = "https:" + u
        if not u.startswith("http") or AD_IMAGE.search(u) or u in out:
            continue
        out.append(u)
        if len(out) >= limit:
            break
    return out


def slug_title(url: str) -> str:
    slug = urlsplit(url).path.rstrip("/").split("/")[-1]
    return slug.replace("-", " ").replace("_", " ").strip().title() or url


# ---------------------------------------------------------------- ambil sumber

def fetch_rss(src: dict) -> list[dict]:
    resp = http_get(src["url"])
    feed = feedparser.parse(resp.content)
    if not feed.entries:
        raise RuntimeError(f"feed kosong / nggak kebaca (bozo={feed.get('bozo_exception')})")
    items = []
    for e in feed.entries:
        link = e.get("link")
        title = html_to_text(e.get("title", ""), 300)
        if not link or not title:
            continue
        raw_body = ""
        if e.get("content"):
            raw_body = e["content"][0].get("value", "")
        raw_summary = e.get("summary", "") or raw_body
        images = []
        for m in e.get("media_content", []) or []:
            if "image" in (m.get("medium", "") + m.get("type", "")) or re.search(r"\.(jpe?g|png|webp)", m.get("url", ""), re.I):
                images.append(m.get("url"))
        for m in e.get("media_thumbnail", []) or []:
            images.append(m.get("url"))
        for l in e.get("links", []) or []:
            if l.get("rel") == "enclosure" and "image" in l.get("type", ""):
                images.append(l.get("href"))
        for raw in (raw_summary, raw_body):
            if raw:
                for img in BeautifulSoup(raw, "html.parser").find_all("img"):
                    images.append(img.get("src"))
        published = None
        if e.get("published_parsed"):
            published = datetime(*e["published_parsed"][:6], tzinfo=timezone.utc)
        items.append({
            "url": normalize_url(link),
            "title": title,
            "summary": html_to_text(raw_summary),
            "images": clean_media(images, 4),
            "videos": [],
            "published": published,
        })
    # terbaru dulu
    items.sort(key=lambda x: x["published"] or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    return items


def fetch_scrape(src: dict) -> list[dict]:
    resp = http_get(src["url"])
    soup = BeautifulSoup(resp.text, "html.parser")
    pattern = re.compile(src["link_pattern"])
    exclude = re.compile(src["exclude_pattern"], re.I) if src.get("exclude_pattern") else None
    found: dict[str, str] = {}
    for a in soup.find_all("a", href=True):
        url = normalize_url(urljoin(resp.url, a["href"]))
        if not pattern.match(url) and not pattern.match(url + "/"):
            continue
        if exclude and exclude.search(url):
            continue
        text = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
        if url not in found or len(text) > len(found[url]):
            found[url] = text
    if not found:
        raise RuntimeError("nggak nemu satu pun link artikel (struktur halaman mungkin berubah atau akses diblokir)")
    return [{
        "url": url,
        "title": text if len(text) >= 4 else slug_title(url),
        "summary": "",
        "images": [],
        "videos": [],
        "published": None,
    } for url, text in found.items()]


def enrich(item: dict) -> None:
    """Buka halaman artikel: ambil deskripsi, gambar/video, dan potongan isi artikel."""
    try:
        resp = http_get(item["url"])
    except Exception as exc:  # noqa: BLE001
        log(f"   (gagal buka artikel buat detail: {exc})")
        return
    soup = BeautifulSoup(resp.text, "html.parser")

    def meta(*names):
        vals = []
        for n in names:
            for tag in soup.find_all("meta", attrs={"property": n}) + soup.find_all("meta", attrs={"name": n}):
                if tag.get("content"):
                    vals.append(urljoin(resp.url, tag["content"]) if n.endswith(("image", "video", "url", "player")) else tag["content"])
        return vals

    og_title = meta("og:title")
    if og_title and (not item["title"] or item["title"] == slug_title(item["url"])):
        item["title"] = html_to_text(og_title[0], 300)
    if not item["summary"]:
        desc = meta("og:description", "description", "twitter:description")
        if desc:
            item["summary"] = html_to_text(desc[0])
    item["images"] = clean_media(item["images"] + meta("og:image", "twitter:image"), 4)

    videos = meta("og:video", "og:video:url", "og:video:secure_url", "twitter:player")
    for v in soup.find_all(["video", "source"]):
        if v.get("src"):
            videos.append(urljoin(resp.url, v["src"]))
    for f in soup.find_all("iframe", src=True):
        if re.search(r"youtube|youtu\.be|vimeo|tiktok|instagram\.com/(p|reel)", f["src"], re.I):
            videos.append(urljoin(resp.url, f["src"]))
    item["videos"] = clean_media(videos, 3)

    scope = soup.find("article") or soup
    paras = [p.get_text(" ", strip=True) for p in scope.find_all("p")]
    body = " ".join(p for p in paras if len(p) > 40)
    item["body"] = re.sub(r"\s+", " ", body)[:3500]
    item["enriched"] = True


# ---------------------------------------------------------------- catatan (state)

def load_state() -> dict:
    if STATE_PATH.exists():
        state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    else:
        state = {}
    state.setdefault("items", {})
    state.setdefault("sources_initialized", [])
    state.setdefault("health", {})
    return state


def save_state(state: dict) -> None:
    cutoff = datetime.now(timezone.utc) - timedelta(days=KEEP_DAYS)
    state["items"] = {
        k: v for k, v in state["items"].items()
        if datetime.fromisoformat(v["t"]) >= cutoff
    }
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")


def mark(state: dict, item: dict, source: str, status: str, note: str = "") -> None:
    state["items"][item["url"]] = {
        "t": now_iso(), "s": source, "st": status,
        "title": item.get("title", "")[:160], **({"note": note[:200]} if note else {}),
    }


def health_ok(state: dict, name: str) -> None:
    state["health"].pop(name, None)


def health_fail(state: dict, name: str, error: str) -> None:
    h = state["health"].setdefault(name, {"fails": 0, "alerted": False})
    h["fails"] += 1
    h["last_error"] = error[:300]


# ---------------------------------------------------------------- Claude

class ClaudeFatal(Exception):
    """Masalah yang bikin semua panggilan Claude pasti gagal (API key salah, saldo habis)."""


class Claude:
    def __init__(self):
        import anthropic
        self.anthropic = anthropic
        key = os.environ.get("ANTHROPIC_API_KEY")
        if not key:
            raise ClaudeFatal("ANTHROPIC_API_KEY belum diisi di GitHub Secrets")
        self.client = anthropic.Anthropic(api_key=key, max_retries=3)
        self.usage: dict[str, list[int]] = {}

    def ask_json(self, model: str, system: str, user: str, max_tokens: int) -> dict:
        a = self.anthropic
        try:
            resp = self.client.messages.create(
                model=model, max_tokens=max_tokens, system=system,
                messages=[{"role": "user", "content": user}],
            )
        except (a.AuthenticationError, a.PermissionDeniedError) as exc:
            raise ClaudeFatal(f"API key ditolak: {exc}") from exc
        except a.BadRequestError as exc:
            if "credit" in str(exc).lower() or "billing" in str(exc).lower():
                raise ClaudeFatal(f"Saldo API Claude habis: {exc}") from exc
            raise
        u = self.usage.setdefault(model, [0, 0])
        u[0] += resp.usage.input_tokens
        u[1] += resp.usage.output_tokens
        text = "".join(getattr(b, "text", "") for b in resp.content if getattr(b, "type", "") == "text")
        return parse_json(text)

    def cost_usd(self) -> float:
        total = 0.0
        for model, (inp, out) in self.usage.items():
            pin, pout = PRICE.get(model, (2.0, 10.0))
            total += inp / 1e6 * pin + out / 1e6 * pout
        return total


def parse_json(text: str) -> dict:
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1:
        raise ValueError(f"jawaban Claude bukan JSON: {text[:200]}")
    return json.loads(text[start:end + 1])


def score_item(claude: Claude, cfg: dict, kriteria: str, item: dict, source: str) -> dict:
    topik = "\n".join(f"- {t}" for t in cfg.get("topik_prioritas", []))
    system = (
        "Kamu editor yang menyaring artikel media fashion/budaya jadi ide konten TikTok/Reels.\n"
        "Nilai secara tegas: lebih baik membuang artikel biasa daripada meloloskannya.\n\n"
        f"{kriteria}\n\n## Topik prioritas (radar tambahan, bukan syarat wajib)\n{topik}"
    )
    user = (
        f"Sumber: {source}\nJudul: {item['title']}\nRingkasan: {item['summary'] or '(tidak ada)'}\n"
        f"Link: {item['url']}\n\n"
        "Balas HANYA dengan JSON (tanpa teks lain) dengan format:\n"
        '{"lolos": true atau false, '
        '"kategori": "sinyal brand naik" | "kontradiksi" | "insight strategi" | "-", '
        '"brand": "nama brand utama, atau -", '
        '"alasan": "1-2 kalimat bahasa Indonesia santai: kenapa lolos atau kenapa dibuang"}'
    )
    out = claude.ask_json(cfg["model_penilai"], system, user, max_tokens=3000)
    out["lolos"] = bool(out.get("lolos"))
    return out


def write_angles(claude: Claude, cfg: dict, gaya: str, item: dict, source: str, verdict: dict) -> dict:
    system = (
        "Kamu partner editorial untuk kreator konten brand storytelling.\n"
        "Tugas: ubah satu artikel jadi 1-2 ide angle video Reels/TikTok sekitar 60 detik.\n"
        "Pakai HANYA fakta yang ada di artikel. Kalau perlu klaim yang tidak ada di artikel, "
        "tulis sebagai pertanyaan riset di 'cek_fakta', jangan dikarang.\n\n" + gaya
    )
    user = (
        f"Sumber: {source}\nJudul: {item['title']}\nLink: {item['url']}\n"
        f"Ringkasan: {item['summary']}\nIsi artikel (potongan): {item.get('body') or '(tidak tersedia)'}\n"
        f"Kenapa lolos saringan: [{verdict.get('kategori')}] {verdict.get('alasan')}\n\n"
        "Balas HANYA dengan JSON (tanpa teks lain), bahasa Indonesia santai:\n"
        '{"angles": [{"judul": "angle dalam 1 kalimat, pakai pola X -> tapi -> Y kalau ada", '
        '"hook": "kalimat pembuka video persis seperti diucapkan", '
        '"alur": "setup -> twist -> payoff, 2-3 kalimat singkat"}], '
        '"cek_fakta": "hal yang wajib diverifikasi dulu sebelum bikin konten"}'
    )
    return claude.ask_json(cfg["model_penulis_angle"], system, user, max_tokens=6000)


# ---------------------------------------------------------------- email

def send_email(to: str, subject: str, html_body: str, text_body: str) -> None:
    sender = os.environ.get("GMAIL_ADDRESS")
    password = os.environ.get("GMAIL_APP_PASSWORD")
    if not sender or not password:
        raise RuntimeError("GMAIL_ADDRESS / GMAIL_APP_PASSWORD belum diisi di GitHub Secrets")
    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = f"Radar Konten <{sender}>"
    msg["To"] = to
    msg.attach(MIMEText(text_body, "plain", "utf-8"))
    msg.attach(MIMEText(html_body, "html", "utf-8"))
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ssl.create_default_context(), timeout=30) as s:
        s.login(sender, password.replace(" ", ""))
        s.sendmail(sender, [to], msg.as_string())


def e(s) -> str:
    return html.escape(str(s or ""))


def build_email(ideas: list[dict], checked: int, problems: list[str]) -> tuple[str, str, str]:
    sources = sorted({re.sub(r" (Fashion|Footwear|Design|Editorial)$", "", i["source"]) for i in ideas})
    subject = f"Radar Konten: {len(ideas)} ide baru ({', '.join(sources)})"
    cards, texts = [], []
    for n, idea in enumerate(ideas, 1):
        it, v, ang = idea["item"], idea["verdict"], idea.get("angles") or {}
        angle_html, angle_txt = "", ""
        for k, a in enumerate(ang.get("angles", [])[:2], 1):
            angle_html += (
                f'<div style="margin:10px 0 0;padding:10px 12px;background:#f6f5f2;border-radius:8px">'
                f'<div style="font-weight:600">Angle {k}: {e(a.get("judul"))}</div>'
                f'<div style="margin-top:4px"><b>Hook:</b> “{e(a.get("hook"))}”</div>'
                f'<div style="margin-top:4px;color:#444"><b>Alur:</b> {e(a.get("alur"))}</div></div>'
            )
            angle_txt += f"\n  Angle {k}: {a.get('judul')}\n  Hook: {a.get('hook')}\n  Alur: {a.get('alur')}\n"
        if idea.get("angle_error"):
            angle_html = '<div style="color:#a33;margin-top:8px">Ide angle gagal dibuat kali ini.</div>'
            angle_txt = "\n  (ide angle gagal dibuat)\n"
        media_html, media_txt = "", ""
        if it["images"]:
            media_html += "<div style='margin-top:8px'><b>Gambar:</b> " + " · ".join(
                f'<a href="{e(u)}">gambar {i}</a>' for i, u in enumerate(it["images"], 1)) + "</div>"
            media_txt += "  Gambar: " + " ".join(it["images"]) + "\n"
        if it["videos"]:
            media_html += "<div style='margin-top:4px'><b>Video:</b> " + " · ".join(
                f'<a href="{e(u)}">video {i}</a>' for i, u in enumerate(it["videos"], 1)) + "</div>"
            media_txt += "  Video: " + " ".join(it["videos"]) + "\n"
        cek = ang.get("cek_fakta")
        cards.append(
            f'<div style="border:1px solid #e3e1dc;border-radius:12px;padding:16px;margin:0 0 16px">'
            f'<div style="font-size:12px;color:#777;text-transform:uppercase;letter-spacing:.04em">'
            f'{n}. {e(v.get("kategori"))} · {e(v.get("brand"))} · {e(idea["source"])}</div>'
            f'<div style="font-size:17px;font-weight:700;margin:6px 0"><a href="{e(it["url"])}" style="color:#111">{e(it["title"])}</a></div>'
            f'<div><b>Kenapa lolos:</b> {e(v.get("alasan"))}</div>'
            f'{angle_html}'
            + (f'<div style="margin-top:8px;color:#8a5a00"><b>Cek fakta dulu:</b> {e(cek)}</div>' if cek else "")
            + f'{media_html}</div>'
        )
        texts.append(
            f"{n}. {it['title']}\n  {it['url']}\n  Sumber: {idea['source']} | {v.get('kategori')} | {v.get('brand')}\n"
            f"  Kenapa lolos: {v.get('alasan')}\n{angle_txt}" + (f"  Cek fakta: {cek}\n" if cek else "") + media_txt
        )
    stamp = f"{datetime.now(WIB):%d %b %Y, %H:%M} WIB"
    footer = f"{checked} artikel baru dicek di jalan ini · {stamp}"
    if problems:
        footer += "<br>Sumber bermasalah: " + e("; ".join(problems))
    html_body = (
        '<div style="font-family:-apple-system,Segoe UI,Roboto,Arial,sans-serif;max-width:640px;margin:auto;color:#111;line-height:1.45">'
        f'<h2 style="margin:0 0 16px">{len(ideas)} ide konten baru</h2>{"".join(cards)}'
        f'<div style="font-size:12px;color:#888">{footer}</div></div>'
    )
    text_body = "\n".join(texts) + f"\n\n{checked} artikel baru dicek · {stamp}\n"
    return subject, html_body, text_body


def send_alerts(cfg: dict, state: dict, dry_run: bool) -> None:
    for name, h in state["health"].items():
        limit = ALERT_AFTER.get(name, ALERT_AFTER["_default"])
        if h["fails"] >= limit and not h.get("alerted"):
            what = "Claude API" if name == "claude" else f"sumber '{name}'"
            subject = f"Radar Konten: {what} bermasalah"
            body = (f"{what} gagal {h['fails']} kali berturut-turut.\n\nError terakhir:\n{h.get('last_error')}\n\n"
                    "Radar tetap jalan untuk sumber lain. Email ini cuma dikirim sekali sampai masalahnya beres.")
            log(f"! kirim peringatan: {subject}")
            if not dry_run:
                try:
                    send_email(cfg["email_to"], subject, f"<pre>{e(body)}</pre>", body)
                    h["alerted"] = True
                except Exception as exc:  # noqa: BLE001
                    log(f"! gagal kirim peringatan: {exc}")


# ---------------------------------------------------------------- alur utama

def is_duplicate(title: str, state: dict, others: list[str]) -> bool:
    cutoff = datetime.now(timezone.utc) - timedelta(days=DUP_WINDOW_DAYS)
    recent = [v["title"] for v in state["items"].values()
              if v["st"] == "terkirim" and datetime.fromisoformat(v["t"]) >= cutoff] + others
    t = title.lower()
    return any(difflib.SequenceMatcher(None, t, r.lower()).ratio() >= DUP_SIMILARITY for r in recent)


def run(dry_run: bool = False) -> int:
    cfg = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))
    kriteria = KRITERIA_PATH.read_text(encoding="utf-8")
    gaya = GAYA_PATH.read_text(encoding="utf-8")
    state = load_state()

    words = [w.lower() for w in cfg.get("kata_buang", [])]
    blacklist = [re.compile(r"\b" + re.escape(w) + r"\b" if re.fullmatch(r"[\w ]+", w) else re.escape(w), re.I)
                 for w in words]

    # 1. ambil semua sumber
    candidates, problems = [], []
    for src in cfg["sources"]:
        name = src["name"]
        try:
            items = fetch_rss(src) if src["type"] == "rss" else fetch_scrape(src)
            health_ok(state, name)
        except Exception as exc:  # noqa: BLE001
            log(f"x {name}: {exc}")
            health_fail(state, name, str(exc))
            problems.append(name)
            continue
        new = [it for it in items if it["url"] not in state["items"]]
        if name not in state["sources_initialized"]:
            keep = int(cfg.get("artikel_pertama_per_sumber", 3))
            for it in new[keep:]:
                mark(state, it, name, "awal-dilewati")
            new = new[:keep]
            state["sources_initialized"].append(name)
        log(f"- {name}: {len(items)} artikel, {len(new)} baru")
        for it in new:
            candidates.append((name, src, it))

    # 2. saringan kata buang
    to_score = []
    for name, src, it in candidates:
        hit = next((w for w, rx in zip(words, blacklist) if rx.search(it["title"])), None)
        if hit:
            mark(state, it, name, "dibuang-keyword", hit)
        else:
            to_score.append((name, src, it))
    limit = int(cfg.get("maks_penilaian_per_jalan", 40))
    if len(to_score) > limit:
        log(f"- {len(to_score) - limit} artikel ditunda ke jalan berikutnya (batas {limit}/jalan)")
        to_score = to_score[:limit]

    # 3. penilaian Claude
    ideas, claude = [], None
    if to_score:
        try:
            claude = Claude()
        except ClaudeFatal as exc:
            log(f"x Claude: {exc}")
            health_fail(state, "claude", str(exc))
            to_score = []
    for name, src, it in to_score:
        try:
            if src["type"] == "scrape" or not it["summary"]:
                enrich(it)
            verdict = score_item(claude, cfg, kriteria, it, name)
        except ClaudeFatal as exc:
            log(f"x Claude: {exc}")
            health_fail(state, "claude", str(exc))
            break
        except Exception as exc:  # noqa: BLE001  (dicoba lagi di jalan berikutnya)
            log(f"x gagal menilai '{it['title'][:60]}': {exc}")
            continue
        health_ok(state, "claude")
        if not verdict["lolos"]:
            log(f"  tolak  | {it['title'][:70]}")
            mark(state, it, name, "ditolak", verdict.get("alasan", ""))
            continue
        if is_duplicate(it["title"], state, [i["item"]["title"] for i in ideas]):
            log(f"  dobel  | {it['title'][:70]}")
            mark(state, it, name, "duplikat")
            continue
        log(f"  LOLOS  | {it['title'][:70]}")
        if not it.get("enriched"):
            enrich(it)
        idea = {"source": name, "item": it, "verdict": verdict}
        try:
            idea["angles"] = write_angles(claude, cfg, gaya, it, name, verdict)
        except ClaudeFatal as exc:
            health_fail(state, "claude", str(exc))
            idea["angle_error"] = str(exc)
        except Exception as exc:  # noqa: BLE001
            log(f"x gagal bikin angle: {exc}")
            idea["angle_error"] = str(exc)
        ideas.append(idea)

    # 4. kirim email
    if ideas:
        subject, html_body, text_body = build_email(ideas, len(to_score), problems)
        if dry_run:
            preview = ROOT / "data" / "preview.html"
            preview.write_text(html_body, encoding="utf-8")
            log(f"[dry-run] email TIDAK dikirim. Preview: {preview}")
            print(text_body)
        else:
            try:
                send_email(cfg["email_to"], subject, html_body, text_body)
                log(f"✓ email terkirim: {subject}")
                for idea in ideas:
                    mark(state, idea["item"], idea["source"], "terkirim", idea["verdict"].get("alasan", ""))
            except Exception as exc:  # noqa: BLE001  (ide nggak dicatat -> dicoba kirim lagi nanti)
                log(f"x gagal kirim email: {exc}")
                health_fail(state, "email", str(exc))
    else:
        log("- tidak ada ide baru yang lolos kali ini")

    send_alerts(cfg, state, dry_run)
    if claude:
        log(f"- perkiraan biaya Claude jalan ini: ${claude.cost_usd():.4f} ({claude.usage})")
    if not dry_run:
        save_state(state)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="jalan tanpa kirim email & tanpa nyimpen catatan")
    ap.add_argument("--test-email", action="store_true", help="kirim email tes aja")
    args = ap.parse_args()
    if args.test_email:
        cfg = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))
        send_email(cfg["email_to"], "Radar Konten: email tes berhasil",
                   "<p>Kalau email ini masuk, pengaturan Gmail lo udah bener. 👍</p>",
                   "Kalau email ini masuk, pengaturan Gmail lo udah bener.")
        log("✓ email tes terkirim")
        return 0
    started = time.time()
    code = run(dry_run=args.dry_run)
    log(f"selesai dalam {time.time() - started:.0f} detik")
    return code


if __name__ == "__main__":
    sys.exit(main())
