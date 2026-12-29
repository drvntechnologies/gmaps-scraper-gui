#!/usr/bin/env python3
"""Google Maps results scraper -> CSV.

Reads search queries from config.yaml (or a queries file) and collects business
listings from Google Maps using Playwright + Chromium.
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import datetime as dt
import json
import logging
import os
import random
import re
import sys
import urllib.parse
from pathlib import Path

try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None

from playwright.async_api import async_playwright, TimeoutError as PWTimeout

HERE = Path(__file__).resolve().parent

ALL_FIELDS = [
    "query", "name", "category", "rating", "review_count", "address", "phone",
    "website", "hours", "price_level", "plus_code", "latitude", "longitude",
    "place_id", "cid", "sponsored", "google_maps_url", "scraped_at",
]

DEFAULTS = {
    "queries": [],
    "queries_file": "queries.txt",
    "max_results": 20,
    "fields": ALL_FIELDS,
    "output": "output/gmaps_{timestamp}.csv",
    "output_mode": "new",          # new | append
    "dedupe": True,
    "resume": False,
    "details": False,              # False = fast: full details from the search page JSON + cards, no listing tabs
                                   # True = also open a listing tab, only for places still missing details
    "skip_sponsored": False,
    "delay_min": 1.5,              # seconds between actions
    "delay_max": 3.5,
    "query_delay_min": 5.0,        # seconds between queries
    "query_delay_max": 12.0,
    "concurrency": 1,
    "hl": "en",
    "gl": "us",
    "proxies": [],
    "proxy_file": None,
    "retries": 3,
    "captcha_backoff": 60,         # seconds to wait after a captcha when no proxy is available
    "stop_on_captcha": False,
    "block_resources": True,       # don't download images/fonts/media (faster, less traffic)
    "block_map_tiles": True,       # also skip map tiles + tracking pings (the result list doesn't need them)
    "detail_concurrency": 3,       # listing tabs opened at the same time (only when details: true)
    "headless": True,
    "timeout": 45,                 # page load timeout, seconds
    "log_file": "logs/scraper.log",
}

log = logging.getLogger("gmaps")


class CaptchaDetected(Exception):
    pass


# --------------------------------------------------------------------------- config
def load_config(path: Path | None) -> dict:
    cfg = dict(DEFAULTS)
    if path and path.exists():
        if yaml is None:
            sys.exit("PyYAML is not installed. Run ./setup.sh first.")
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        cfg.update({k: v for k, v in data.items() if v is not None})
        cfg["_config_dir"] = str(path.resolve().parent)
    else:
        cfg["_config_dir"] = str(HERE)
    return cfg


def resolve(cfg: dict, p: str | None) -> Path | None:
    if not p:
        return None
    pp = Path(os.path.expanduser(str(p)))
    return pp if pp.is_absolute() else Path(cfg["_config_dir"]) / pp


def load_queries(cfg: dict) -> list[str]:
    qs = list(cfg.get("queries") or [])
    qf = resolve(cfg, cfg.get("queries_file"))
    if qf and qf.exists():
        for line in qf.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                qs.append(line)
    seen, out = set(), []
    for q in qs:
        q = str(q).strip()
        if q and q.lower() not in seen:
            seen.add(q.lower())
            out.append(q)
    return out


def parse_proxy(s: str) -> dict:
    """Accepts http://host:port, http://user:pass@host:port, socks5://..., host:port,
    host:port:user:pass."""
    s = s.strip()
    if "://" not in s:
        parts = s.split(":")
        if len(parts) == 4:
            s = f"http://{urllib.parse.quote(parts[2])}:{urllib.parse.quote(parts[3])}@{parts[0]}:{parts[1]}"
        else:
            s = "http://" + s
    u = urllib.parse.urlsplit(s)
    proxy = {"server": f"{u.scheme}://{u.hostname}:{u.port}" if u.port else f"{u.scheme}://{u.hostname}"}
    if u.username:
        proxy["username"] = urllib.parse.unquote(u.username)
    if u.password:
        proxy["password"] = urllib.parse.unquote(u.password)
    return proxy


def load_proxies(cfg: dict) -> list[dict]:
    raw = list(cfg.get("proxies") or [])
    pf = resolve(cfg, cfg.get("proxy_file"))
    if pf and pf.exists():
        raw += [l.strip() for l in pf.read_text().splitlines() if l.strip() and not l.startswith("#")]
    return [parse_proxy(p) for p in raw]


def proxy_label(p: dict | None) -> str:
    return p["server"] if p else "direct"


# --------------------------------------------------------------------------- output
class CsvWriter:
    def __init__(self, path: Path, fields: list[str], mode: str, dedupe: bool):
        self.path = path
        self.fields = fields
        self.seen: set[str] = set()
        path.parent.mkdir(parents=True, exist_ok=True)
        exists = path.exists() and path.stat().st_size > 0
        if mode == "append" and exists:
            with path.open(newline="", encoding="utf-8-sig") as f:
                for row in csv.DictReader(f):
                    k = dedupe_key(row)
                    if k:
                        self.seen.add(k)
            self.f = path.open("a", newline="", encoding="utf-8")
            self.w = csv.DictWriter(self.f, fieldnames=fields, extrasaction="ignore")
            log.info("Appending to %s (%d existing places loaded for dedupe)", path, len(self.seen))
        else:
            self.f = path.open("w", newline="", encoding="utf-8-sig")  # BOM so Excel shows accents
            self.w = csv.DictWriter(self.f, fieldnames=fields, extrasaction="ignore")
            self.w.writeheader()
        self.dedupe = dedupe
        self.f.flush()
        self.count = 0
        self.dupes = 0

    def is_seen(self, row: dict) -> bool:
        """True if this place is already in the CSV / written earlier (and dedupe is on)."""
        if not self.dedupe:
            return False
        k = dedupe_key(row)
        return bool(k) and k in self.seen

    def write(self, row: dict) -> bool:
        k = dedupe_key(row)
        if self.dedupe and k and k in self.seen:
            self.dupes += 1
            return False
        if k:
            self.seen.add(k)
        self.w.writerow({f: row.get(f, "") for f in self.fields})
        self.f.flush()
        os.fsync(self.f.fileno())
        self.count += 1
        return True

    def close(self):
        self.f.close()


def dedupe_key(row: dict) -> str:
    for k in ("place_id", "cid"):
        if row.get(k):
            return f"{k}:{row[k]}"
    url = row.get("google_maps_url") or ""
    if url:
        return "url:" + url.split("?")[0]
    return "name:" + (row.get("name") or "") + "|" + (row.get("address") or "")


class Progress:
    """Tracks finished queries so a crashed/stopped run can resume with --resume."""

    def __init__(self, path: Path, enabled: bool):
        self.path = path
        self.enabled = enabled
        self.done: set[str] = set()
        if enabled and path.exists():
            try:
                self.done = set(json.loads(path.read_text()).get("done", []))
            except Exception:
                self.done = set()

    def mark(self, q: str):
        if not self.enabled:
            return
        self.done.add(q)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps({"done": sorted(self.done)}, indent=1))

    def clear(self):
        if self.path.exists():
            self.path.unlink()


# --------------------------------------------------------------------------- parsing helpers
PHONE_RE = re.compile(r"^\+?[\d\s().\-]{7,}\d$")
PRICE_RE = re.compile(r"^[\$€£¥₹]{1,4}$|^[\$€£¥₹]{1,4}\s*[–-]\s*[\$€£¥₹]{1,4}$|^\d[\d,.]*\s*[–-]\s*\d[\d,.]*\s*[A-Z]{0,3}$")
ICON_RE = re.compile(r"[\ue000-\uf8ff]")


def clean(s: str | None) -> str:
    if not s:
        return ""
    s = ICON_RE.sub("", s).replace("\u202f", " ").replace("\xa0", " ")
    return re.sub(r"\s+", " ", s).strip()


def parse_ids(url: str) -> dict:
    out = {"latitude": "", "longitude": "", "cid": "", "place_id": ""}
    u = urllib.parse.unquote(url or "")
    m = re.search(r"!3d(-?\d+\.\d+)!4d(-?\d+\.\d+)", u)
    if m:
        out["latitude"], out["longitude"] = m.group(1), m.group(2)
    else:
        m = re.search(r"@(-?\d+\.\d+),(-?\d+\.\d+)", u)
        if m:
            out["latitude"], out["longitude"] = m.group(1), m.group(2)
    m = re.search(r"!1s0x[0-9a-fA-F]+:0x([0-9a-fA-F]+)", u)
    if m:
        try:
            out["cid"] = str(int(m.group(1), 16))
        except ValueError:
            pass
    m = re.search(r"!19s(ChIJ[\w\-]+)", u) or re.search(r"[?&](?:query_)?place_id=(ChIJ[\w\-]+)", u)
    if m:
        out["place_id"] = m.group(1)
    if not out["cid"]:
        m = re.search(r"[?&]cid=(\d+)", u)
        if m:
            out["cid"] = m.group(1)
    return out


def canonical_url(ids: dict, fallback: str) -> str:
    if ids.get("cid"):
        return f"https://www.google.com/maps?cid={ids['cid']}"
    if ids.get("place_id"):
        return f"https://www.google.com/maps/place/?q=place_id:{ids['place_id']}"
    return (fallback or "").split("&rclk")[0]


def parse_number(s: str) -> str:
    s = clean(s)
    mult = 1
    if s.lower().endswith("k"):
        mult, s = 1000, s[:-1]
    elif s.lower().endswith("m"):
        mult, s = 1_000_000, s[:-1]
    s = s.replace(",", "").replace(" ", "")
    if mult != 1:
        s = s.replace(",", ".")
    try:
        v = float(s) * mult
        return str(int(v)) if v.is_integer() else str(v)
    except ValueError:
        return ""


# JS run inside each result card to pull the fields the card shows.
CARD_JS = r"""
(article) => {
  const a = article.querySelector('a[href*="/maps/place/"], a.hfpxzc');
  const href = a ? a.href : '';
  const name = a ? (a.getAttribute('aria-label') || '') : '';
  const ratingEl = article.querySelector('span[role="img"][aria-label*="star"]');
  const ratingLabel = ratingEl ? ratingEl.getAttribute('aria-label') : '';
  const ratingNum = article.querySelector('.MW4etd') ? article.querySelector('.MW4etd').textContent : '';
  const web = article.querySelector('a[data-value="Website"]');
  const website = web ? web.href : '';
  const sponsored = !!article.querySelector('[aria-label="Sponsored"]') ||
                    /\bSponsored\b/.test((article.innerText || '').split('\n').slice(0,3).join(' '));
  // info lines: the rows under the name (category/address, hours/phone)
  const lines = [];
  article.querySelectorAll('div.W4Efsd > div.W4Efsd').forEach(d => {
    const parts = [];
    d.querySelectorAll(':scope > span').forEach(s => {
      const t = (s.innerText || '').replace(/\s+/g, ' ').trim();
      if (t) parts.push(t);
    });
    if (parts.length) lines.push(parts);
  });
  const phoneEl = article.querySelector('span.UsdlK');
  return {href, name, ratingLabel, ratingNum, website, sponsored, lines,
          phone: phoneEl ? phoneEl.textContent.trim() : '', text: article.innerText || ''};
}
"""

DETAIL_JS = r"""
(main) => {
  const q = (sel) => main.querySelector(sel);
  const txt = (el) => el ? (el.innerText || '').replace(/\s+/g, ' ').trim() : '';
  const h1 = q('h1');
  const name = txt(h1);
  let rating = '', reviews = '';
  const rEl = q('span[role="img"][aria-label*="star"]');
  if (rEl) rating = rEl.getAttribute('aria-label') || '';
  const rv = q('span[role="img"][aria-label*="review"]');
  if (rv) reviews = rv.getAttribute('aria-label') || '';
  let category = '';
  const cat = q('button.DkEaL, button[jsaction*="category"]');
  if (cat) category = txt(cat);
  const addr = q('[data-item-id="address"]');
  const address = addr ? (addr.getAttribute('aria-label') || txt(addr)).replace(/^[^:]{1,20}:\s*/, '') : '';
  const ph = q('[data-item-id^="phone:tel:"]');
  let phone = '';
  if (ph) {
    const id = ph.getAttribute('data-item-id') || '';
    phone = id.replace('phone:tel:', '') || (ph.getAttribute('aria-label') || '').replace(/^[^:]{1,20}:\s*/, '');
  }
  const web = q('a[data-item-id="authority"]');
  const website = web ? web.href : '';
  const pc = q('[data-item-id="oloc"]');
  const plus_code = pc ? (pc.getAttribute('aria-label') || txt(pc)).replace(/^[^:]{1,20}:\s*/, '') : '';
  const oh = q('[data-item-id="oh"]');
  const hoursSummary = oh ? (oh.getAttribute('aria-label') || txt(oh)) : '';
  // weekly hours table(s)
  const hours = [];
  main.querySelectorAll('table tr').forEach(tr => {
    const tds = tr.querySelectorAll('td');
    if (tds.length < 2) return;
    const day = txt(tds[0]);
    if (!day || /^\d$/.test(day)) return; // skip review histogram
    let h = (tds[1].getAttribute('aria-label') || txt(tds[1]));
    hours.push(day + ': ' + h.replace(/\s+/g, ' ').trim());
  });
  // price level
  let price = '';
  const hdr = h1 ? h1.parentElement.parentElement : null;
  const scope = hdr ? hdr.parentElement || hdr : main;
  const cand = [];
  scope.querySelectorAll('span, button').forEach(e => {
    const t = (e.innerText || '').trim();
    const al = e.getAttribute('aria-label') || '';
    if (/^[\$€£¥₹]{1,4}$/.test(t) || /^Price/i.test(al) || /per person/i.test(al)) cand.push(t || al);
  });
  if (cand.length) price = cand[0];
  return {name, rating, reviews, category, address, phone, website, plus_code, hoursSummary, hours,
          price, text: main.innerText || ''};
}
"""


HOURS_JS = r"""
() => {
  const out = [];
  document.querySelectorAll('div[role="main"] table tr, [role="dialog"] table tr').forEach(tr => {
    const tds = tr.querySelectorAll('td');
    if (tds.length < 2) return;
    const day = (tds[0].innerText || '').replace(/\s+/g, ' ').trim();
    if (!day || /^\d$/.test(day)) return;
    const h = (tds[1].getAttribute('aria-label') || tds[1].innerText || '').replace(/\s+/g, ' ').trim();
    out.push(day + ': ' + h);
  });
  return out;
}
"""


def parse_card(d: dict, query: str) -> dict:
    row = {f: "" for f in ALL_FIELDS}
    row["query"] = query
    row["name"] = clean(d.get("name"))
    rl = d.get("ratingLabel") or ""
    m = re.search(r"(\d(?:[.,]\d)?)", rl)
    row["rating"] = (d.get("ratingNum") or (m.group(1) if m else "")).replace(",", ".")
    m = re.search(r"([\d.,]+\s?[KkMm]?)\s+reviews?", rl)
    if m:
        row["review_count"] = parse_number(m.group(1))
    else:
        m = re.search(r"\(([\d.,]+\s?[KkMm]?)\)", d.get("text") or "")
        if m:
            row["review_count"] = parse_number(m.group(1))
    row["phone"] = clean(d.get("phone"))
    row["website"] = d.get("website") or ""
    if AD_CLICK_RE.search(row["website"]):
        row["website"] = ""  # sponsored card: this is a Google ad click link, not the business site
        row["_ad_link"] = True
    row["sponsored"] = "yes" if d.get("sponsored") else ""

    hours_bits = []
    for parts in d.get("lines") or []:
        toks = []
        for p in parts:
            toks += [t.strip() for t in re.split(r"\s*·\s*", p) if t.strip()]
        is_hours = any(re.search(r"\b(open|close[sd]?|opens|closes|hours)\b", t, re.I) for t in toks)
        for t in toks:
            t = clean(t)
            if not t:
                continue
            if PHONE_RE.match(t) and sum(c.isdigit() for c in t) >= 7:
                row["phone"] = row["phone"] or t
            elif PRICE_RE.match(t):
                row["price_level"] = row["price_level"] or t
            elif is_hours:
                hours_bits.append(t)
            elif not row["category"]:
                row["category"] = t
            elif not row["address"] and t != row["category"]:
                row["address"] = t
    row["hours"] = " · ".join(hours_bits)
    if not row["phone"]:
        m = re.search(r"(\+?\(?\d[\d\s().\-]{6,}\d)", d.get("text") or "")
        if m and sum(c.isdigit() for c in m.group(1)) >= 7:
            row["phone"] = clean(m.group(1))

    href = d.get("href") or ""
    ids = parse_ids(href)
    row.update(ids)
    row["google_maps_url"] = canonical_url(ids, href)
    row["_href"] = href
    return row


def merge_detail(row: dict, d: dict, url_after: str):
    if d.get("name") and clean(d["name"]).lower() not in ("hours", "results"):
        row["name"] = clean(d["name"])
    m = re.search(r"(\d(?:[.,]\d)?)", d.get("rating") or "")
    if m:
        row["rating"] = m.group(1).replace(",", ".")
    m = re.search(r"([\d.,]+\s?[KkMm]?)", d.get("reviews") or "")
    if m and "review" in (d.get("reviews") or "").lower():
        row["review_count"] = parse_number(m.group(1))
    if d.get("category"):
        row["category"] = clean(d["category"])
    if d.get("address"):
        row["address"] = clean(d["address"])
    if d.get("phone"):
        row["phone"] = clean(d["phone"])
    if d.get("website"):
        row["website"] = d["website"]
    if d.get("plus_code"):
        row["plus_code"] = clean(d["plus_code"])
    if d.get("price") and not row.get("price_level"):
        row["price_level"] = clean(d["price"])
    if d.get("hours"):
        seen, hs = set(), []
        for h in d["hours"]:
            h = clean(h)
            if h not in seen:
                seen.add(h)
                hs.append(h)
        row["hours"] = "; ".join(hs)
    elif d.get("hoursSummary"):
        s = clean(re.sub(r"·?\s*See more hours.*$", "", d["hoursSummary"], flags=re.I))
        if s:
            row["hours"] = s
    ids = parse_ids(url_after)
    for k in ("latitude", "longitude", "cid", "place_id"):
        if ids.get(k) and not row.get(k):
            row[k] = ids[k]
    if ids.get("cid") or ids.get("place_id"):
        row["google_maps_url"] = canonical_url({k: row.get(k) for k in ("cid", "place_id")}, url_after)


# --------------------------------------------------------------------------- background JSON (search payload) capture
# Google Maps loads its result list as JSON from /search?tbm=map (the first page is
# fetched as the app starts, later pages when the list is scrolled). Each result is a
# nested array; the positions below were verified against live responses (Dec 2026):
#   [11] name, [13][0] category, [4][7] rating, [4][8] review count, [39] full address,
#   [7][0] website, [178][0] phone ([0]=local, [3]=international), [203][0] weekly hours,
#   [9][2]/[9][3] lat/lng, [10] feature id "0x..:0x.." (cid = second part), [78] place id
#   (ads: [227][0][4]), [183][1] address parts [city, zip, state].
# Sponsored places sit inside ad entries at entry[5][15]. Plus code and price level are
# not in this payload (plus code is computed from the coordinates instead).
FID_RE = re.compile(r"^0x[0-9a-fA-F]+:0x[0-9a-fA-F]+$")
PID_RE = re.compile(r"^ChIJ[\w\-]{10,}$")
SEARCH_PAYLOAD_RE = re.compile(r"google\.[^/]+/(?:search\?[^ ]*tbm=map|maps/preview/search|maps/rpc/)")


def _at(o, *idx):
    for i in idx:
        if isinstance(o, list) and -len(o) <= i < len(o):
            o = o[i]
        else:
            return None
    return o


def _is_place(o) -> bool:
    return (isinstance(o, list) and len(o) > 11 and isinstance(o[10], str) and isinstance(o[11], str)
            and bool(FID_RE.match(o[10])))


def _find_places(o, out: list, depth: int = 0):
    if depth > 10 or not isinstance(o, list):
        return
    if _is_place(o):
        out.append(o)
        return
    for v in o:
        if isinstance(v, list):
            _find_places(v, out, depth + 1)


def parse_search_payload(text: str) -> list[tuple[list, bool]]:
    """Returns [(place_array, sponsored)] from one /search?tbm=map response."""
    if not text:
        return []
    t = text.lstrip()
    if t.startswith(")]}'"):
        t = t[4:]
    try:
        data = json.loads(t)
    except Exception:
        # some responses wrap the JSON as a string inside another JSON document
        try:
            outer = json.loads(t)
            data = None
            if isinstance(outer, dict):
                for v in outer.values():
                    if isinstance(v, str) and "0x" in v:
                        vv = v.lstrip()
                        if vv.startswith(")]}'"):
                            vv = vv[4:]
                        data = json.loads(vv)
                        break
            if data is None:
                return []
        except Exception:
            return []
    if isinstance(data, dict) and isinstance(data.get("d"), str):
        try:
            dd = data["d"].lstrip()
            data = json.loads(dd[4:] if dd.startswith(")]}'") else dd)
        except Exception:
            return []
    results = _at(data, 64)
    out: list[tuple[list, bool]] = []
    if isinstance(results, list):
        for entry in results:
            if not isinstance(entry, list):
                continue
            if _is_place(_at(entry, 1)):
                out.append((entry[1], False))
            elif entry and entry[0] is None and _at(entry, 5) is not None and not _is_place(entry):
                found: list = []
                _find_places(entry, found)
                for p in found:
                    out.append((p, True))
    if not out:  # layout changed: fall back to scanning the whole document
        found = []
        _find_places(data, found)
        out = [(p, False) for p in found]
    return out


def _plus_code(lat: float, lng: float) -> str:
    """Short (6 digit) Open Location Code, e.g. '93WF+F3'."""
    alpha = "23456789CFGHJMPQRVWX"
    lat = min(90.0, max(-90.0, lat))
    while lng < -180:
        lng += 360
    while lng >= 180:
        lng -= 360
    lat += 90.0
    lng += 180.0
    code, la, ln = "", 20.0, 20.0
    for _ in range(5):
        i, j = min(int(lat / la), 19), min(int(lng / ln), 19)
        code += alpha[i] + alpha[j]
        lat -= i * la
        lng -= j * ln
        la /= 20.0
        ln /= 20.0
    return code[4:8] + "+" + code[8:]


def _norm_hours(s: str) -> str:
    s = clean(s).replace("\u2009", " ").replace("\u200a", " ")
    s = re.sub(r"\s*[\u2013\u2014]\s*", " to ", s)
    return re.sub(r"\s+", " ", s).strip()


def _hours_from_place(p: list) -> str:
    days = _at(p, 203, 0)
    if not isinstance(days, list):
        days = _at(p, 118, 0, 3, 0)
    if not isinstance(days, list):
        return ""
    out, seen = [], set()
    for d in days:
        if not isinstance(d, list) or not d or not isinstance(d[0], str):
            continue
        day = clean(d[0])
        vals = []
        hv = _at(d, 3)
        if isinstance(hv, list):
            for h in hv:
                v = h[0] if isinstance(h, list) and h else (h if isinstance(h, str) else None)
                if isinstance(v, str) and v.strip():
                    vals.append(_norm_hours(v))
        if not vals or day in seen:
            continue
        seen.add(day)
        out.append(f"{day}: " + ", ".join(vals))
    return "; ".join(out)


def _find_pid(p: list) -> str:
    v = _at(p, 78)
    if isinstance(v, str) and PID_RE.match(v):
        return v
    v = _at(p, 227, 0, 4)
    if isinstance(v, str) and PID_RE.match(v):
        return v
    stack = [p]
    while stack:
        o = stack.pop()
        if isinstance(o, str) and PID_RE.match(o):
            return o
        if isinstance(o, list):
            stack.extend(reversed(o))
    return ""


def place_to_fields(p: list, sponsored: bool = False) -> dict:
    f: dict = {}
    name = _at(p, 11)
    if isinstance(name, str):
        f["name"] = clean(name)
    cat = _at(p, 13, 0)
    if isinstance(cat, str):
        f["category"] = clean(cat)
    r = _at(p, 4, 7)
    if isinstance(r, (int, float)):
        f["rating"] = str(r)
    rc = _at(p, 4, 8)
    if isinstance(rc, (int, float)):
        f["review_count"] = str(int(rc))
    addr = _at(p, 39)
    if not (isinstance(addr, str) and addr.strip()):
        parts = _at(p, 2)
        if isinstance(parts, list):
            addr = ", ".join(x for x in parts if isinstance(x, str) and x.strip())
    if isinstance(addr, str) and addr.strip():
        nm = f.get("name") or ""
        a = clean(addr)
        if nm and a.startswith(nm + ", "):
            a = a[len(nm) + 2:]
        f["address"] = a
    web = _at(p, 7, 0)
    if isinstance(web, str) and web.startswith("http"):
        f["website"] = web
    ph = _at(p, 178, 0, 3)
    if not (isinstance(ph, str) and ph.strip()):
        ph = _at(p, 178, 0, 0)
    if isinstance(ph, str) and ph.strip():
        ph = clean(ph).replace("tel:", "")
        if ph.startswith("+") or ph.startswith("("):
            ph = re.sub(r"[\s\-().]", "", ph)
        f["phone"] = ph
    hrs = _hours_from_place(p)
    if hrs:
        f["hours"] = hrs
    lat, lng = _at(p, 9, 2), _at(p, 9, 3)
    if isinstance(lat, (int, float)) and isinstance(lng, (int, float)):
        f["latitude"], f["longitude"] = repr(float(lat)) if isinstance(lat, float) else str(lat), \
            repr(float(lng)) if isinstance(lng, float) else str(lng)
        # match the precision Google prints in URLs (7 decimals is plenty)
        f["latitude"] = f"{lat:.7f}".rstrip("0").rstrip(".")
        f["longitude"] = f"{lng:.7f}".rstrip("0").rstrip(".")
    fid = _at(p, 10)
    if isinstance(fid, str) and FID_RE.match(fid):
        try:
            f["cid"] = str(int(fid.split(":")[1], 16))
        except ValueError:
            pass
    pid = _find_pid(p)
    if pid:
        f["place_id"] = pid
    # plus code (not in the payload): compute from coordinates, add "City, State"
    if f.get("latitude") and f.get("longitude"):
        try:
            pc = _plus_code(float(f["latitude"]), float(f["longitude"]))
            city, state = _at(p, 183, 1, 3), _at(p, 183, 1, 5)
            loc = ", ".join(x for x in (city, state) if isinstance(x, str) and x.strip())
            f["plus_code"] = f"{pc} {loc}".strip()
        except Exception:
            pass
    if sponsored:
        f["sponsored"] = "yes"
    return f


def norm_name(s: str) -> str:
    return re.sub(r"[^\w]+", "", (s or "").lower())


class SearchCapture:
    """Collects places from Google Maps search JSON responses on one page."""

    def __init__(self):
        self.places: list[dict] = []
        self.payloads = 0
        self.tasks: list = []
        self.by_pid: dict[str, dict] = {}
        self.by_cid: dict[str, dict] = {}
        self.by_name: dict[str, list[dict]] = {}

    def attach(self, page):
        page.on("response", self._on_response)

    def _on_response(self, resp):
        try:
            url = resp.url or ""
            if not SEARCH_PAYLOAD_RE.search(url):
                return
            if "tbm=map" not in url and "/maps/rpc/" not in url and "/maps/preview/search" not in url:
                return
            self.tasks.append(asyncio.ensure_future(self._read(resp)))
        except Exception:
            pass

    async def _read(self, resp):
        try:
            text = await resp.text()
        except Exception:
            return
        try:
            found = parse_search_payload(text)
        except Exception as e:  # never let parsing break a run
            log.debug("search payload parse failed: %s", e)
            return
        if found:
            self.payloads += 1
        for p, spons in found:
            try:
                f = place_to_fields(p, spons)
            except Exception as e:
                log.debug("place parse failed: %s", e)
                continue
            if f.get("name"):
                self._add(f)

    def _add(self, f: dict):
        key_p, key_c = f.get("place_id"), f.get("cid")
        old = (self.by_pid.get(key_p) if key_p else None) or (self.by_cid.get(key_c) if key_c else None)
        if old is not None:
            # merge: keep existing values, fill gaps; organic data beats ad data
            if old.get("sponsored") and not f.get("sponsored"):
                for k, v in f.items():
                    if v:
                        old[k] = v
                old["sponsored"] = ""
            else:
                for k, v in f.items():
                    if v and not old.get(k):
                        old[k] = v
            f = old
        else:
            f.setdefault("sponsored", "")
            self.places.append(f)
        if f.get("place_id"):
            self.by_pid[f["place_id"]] = f
        if f.get("cid"):
            self.by_cid[f["cid"]] = f
        n = norm_name(f.get("name"))
        if n:
            lst = self.by_name.setdefault(n, [])
            if f not in lst:
                lst.append(f)

    async def finish(self):
        if self.tasks:
            await asyncio.gather(*self.tasks, return_exceptions=True)
            self.tasks = []

    def match(self, row: dict) -> dict | None:
        if row.get("place_id") and row["place_id"] in self.by_pid:
            return self.by_pid[row["place_id"]]
        if row.get("cid") and row["cid"] in self.by_cid:
            return self.by_cid[row["cid"]]
        cands = self.by_name.get(norm_name(row.get("name"))) or []
        if len(cands) == 1:
            return cands[0]
        if row.get("latitude") and row.get("longitude"):
            try:
                la, ln = float(row["latitude"]), float(row["longitude"])
            except ValueError:
                return None
            best = None
            for c in (cands or self.places):
                try:
                    d = abs(float(c.get("latitude")) - la) + abs(float(c.get("longitude")) - ln)
                except (TypeError, ValueError):
                    continue
                if d < 0.0005 and (best is None or d < best[0]):
                    best = (d, c)
            if best and (cands or norm_name(best[1].get("name")) == norm_name(row.get("name"))):
                return best[1]
        return None


AD_CLICK_RE = re.compile(r"google\.[^/]+/(?:aclk|url\?)|/aclk")


XHR_PREFERRED = ("address", "phone", "website", "hours", "plus_code", "category", "rating",
                 "review_count", "place_id", "cid", "latitude", "longitude")


def merge_xhr(row: dict, x: dict) -> bool:
    """Enrich a DOM card row with data from the search JSON. Returns True if matched."""
    for k in XHR_PREFERRED:
        v = x.get(k)
        if not v:
            continue
        if k == "address":
            # card address is partial ("Austin, TX" or street only); JSON has the full one
            if len(v) >= len(row.get("address") or ""):
                row["address"] = v
        elif k == "phone":
            row["phone"] = v
        elif k in ("hours",):
            row["hours"] = v
        elif k in ("plus_code", "website"):
            row[k] = row.get(k) or v if k == "website" else v
        else:
            row[k] = row.get(k) or v
    if x.get("sponsored") and not row.get("sponsored"):
        row["sponsored"] = "yes"
    if row.get("cid") or row.get("place_id"):
        row["google_maps_url"] = canonical_url({"cid": row.get("cid"), "place_id": row.get("place_id")},
                                               row.get("google_maps_url", ""))
    row["_xhr"] = True
    return True


# --------------------------------------------------------------------------- browser helpers
async def sleep_rand(a: float, b: float):
    await asyncio.sleep(random.uniform(min(a, b), max(a, b)))


async def is_blocked(page) -> bool:
    url = page.url or ""
    if "/sorry/" in url or "google.com/sorry" in url:
        return True
    try:
        if await page.locator('iframe[src*="recaptcha"], form#captcha-form, #recaptcha').count():
            return True
        body = (await page.locator("body").inner_text(timeout=5000)).lower()
    except Exception:
        return False
    return any(s in body for s in (
        "unusual traffic", "not a robot", "tráfico inusual", "tráfico poco habitual"))


async def handle_consent(page) -> bool:
    """Google consent interstitial (common in the EU). Clicks 'Reject all' if present, else 'Accept all'."""
    if "consent." not in (page.url or "") and not await page.locator('form[action*="consent"]').count():
        return False
    log.info("Consent page detected, handling it")
    for label in ["Reject all", "Rechazar todo", "Accept all", "Aceptar todo", "Alle ablehnen",
                  "Alle akzeptieren", "Tout refuser", "Tout accepter", "I agree"]:
        btn = page.get_by_role("button", name=label)
        try:
            if await btn.count():
                await btn.first.click(timeout=5000)
                await page.wait_for_load_state("domcontentloaded")
                await page.wait_for_timeout(2000)
                log.info("Consent: clicked '%s'", label)
                return True
        except Exception:
            continue
    # fallback: submit buttons inside consent forms
    try:
        btns = page.locator('form[action*="consent"] button')
        if await btns.count():
            await btns.first.click(timeout=5000)
            await page.wait_for_timeout(2000)
            return True
    except Exception:
        pass
    log.warning("Consent page found but no button could be clicked")
    return False


async def dismiss_popups(page):
    for name in ["Dismiss", "No thanks", "Not now", "Got it"]:
        try:
            b = page.get_by_role("button", name=name, exact=True)
            if await b.count() and await b.first.is_visible():
                await b.first.click(timeout=3000)
                await page.wait_for_timeout(800)
        except Exception:
            pass


# Extra requests that the result list does not need: map tiles (raster + vector) and
# usage/telemetry pings. Verified live: results, scrolling and the search JSON still load.
TILE_OR_LOG_RE = re.compile(
    r"google\.[^/]+/maps/vt[/?]|/maps/vt/stream|/gen_204|/generate_204|/maps/preview/log204|"
    r"play\.google\.com/log|google-analytics\.com|doubleclick\.net|/maps/preview/pegman|"
    r"streetviewpixels|ggpht\.com|googleusercontent\.com|gstatic\.com/.*\.(?:png|jpg|webp)")
BLOCK_TILES = True


async def block_route(route):
    req = route.request
    if req.resource_type in ("image", "media", "font"):
        await route.abort()
    elif BLOCK_TILES and TILE_OR_LOG_RE.search(req.url or ""):
        await route.abort()
    else:
        await route.continue_()


# --------------------------------------------------------------------------- scraper
class Scraper:
    def __init__(self, cfg: dict, writer: CsvWriter, progress: Progress):
        self.cfg = cfg
        self.writer = writer
        self.progress = progress
        self.proxies = load_proxies(cfg)
        self.proxy_idx = 0
        self.write_lock = asyncio.Lock()
        self.stats = {"queries_ok": 0, "queries_failed": 0, "captchas": 0, "rows": 0,
                      "detail_tabs": 0, "xhr_enriched": 0, "listings": 0, "prededupe_skipped": 0}
        global BLOCK_TILES
        BLOCK_TILES = bool(cfg.get("block_map_tiles", True))
        self.pw = None
        self.browser = None
        self.ua = None

    def next_proxy(self) -> dict | None:
        if not self.proxies:
            return None
        p = self.proxies[self.proxy_idx % len(self.proxies)]
        self.proxy_idx += 1
        return p

    async def start(self):
        self.pw = await async_playwright().start()
        # Proxies are set per browser context, so one browser serves all.
        self.browser = await self.pw.chromium.launch(headless=self.cfg["headless"])
        tmp = await self.browser.new_page()
        ua = await tmp.evaluate("navigator.userAgent")
        await tmp.close()
        # Headless Chromium advertises "HeadlessChrome", and Google then serves a
        # "limited view" without review counts and full hours. Use a normal UA.
        self.ua = ua.replace("HeadlessChrome", "Chrome")

    async def stop(self):
        try:
            if self.browser:
                await self.browser.close()
        finally:
            if self.pw:
                await self.pw.stop()

    async def new_context(self, proxy: dict | None):
        kw = dict(locale=self.cfg["hl"] if "-" in str(self.cfg["hl"]) else f"{self.cfg['hl']}-US",
                  user_agent=self.ua, viewport={"width": 1400, "height": 900})
        if proxy:
            kw["proxy"] = proxy
        ctx = await self.browser.new_context(**kw)
        if self.cfg.get("block_resources"):
            await ctx.route("**/*", block_route)
        ctx.set_default_timeout(self.cfg["timeout"] * 1000)
        return ctx

    async def goto(self, page, url: str):
        await page.goto(url, wait_until="domcontentloaded", timeout=self.cfg["timeout"] * 1000)
        if await handle_consent(page):
            await page.wait_for_timeout(2000)
        if await is_blocked(page):
            raise CaptchaDetected(page.url)

    # ---- one query
    async def collect_list(self, page, query: str) -> list[dict]:
        cfg = self.cfg
        max_results = int(cfg["max_results"])
        url = ("https://www.google.com/maps/search/" + urllib.parse.quote_plus(query)
               + f"?hl={urllib.parse.quote(str(cfg['hl']))}&gl={urllib.parse.quote(str(cfg['gl']))}")
        cap = SearchCapture()
        cap.attach(page)
        self.capture = cap
        await self.goto(page, url)
        await sleep_rand(cfg["delay_min"], cfg["delay_max"])
        await dismiss_popups(page)

        feed = page.locator('div[role="feed"]')
        articles = page.locator('div[role="feed"] div[role="article"]')
        try:
            await page.wait_for_selector('div[role="feed"], div[role="main"] h1', timeout=20000)
        except PWTimeout:
            if await is_blocked(page):
                raise CaptchaDetected(page.url)
            log.warning("[%s] No results panel appeared", query)

        if not await feed.count():
            # Either a single place opened directly, or nothing found.
            main = page.locator('div[role="main"]').first
            if await page.locator('div[role="main"] h1').count() and "/maps/place/" in page.url:
                log.info("[%s] Search opened a single place directly", query)
                d = await main.evaluate(DETAIL_JS)
                row = {f: "" for f in ALL_FIELDS}
                row["query"] = query
                merge_detail(row, d, page.url)
                row["_href"] = page.url
                row["_detailed"] = True
                return [row] if row.get("name") else []
            body = ""
            try:
                body = await page.locator("body").inner_text()
            except Exception:
                pass
            if re.search(r"can't find|no results|cannot find", body, re.I):
                log.warning("[%s] Google says no results found", query)
            else:
                log.warning("[%s] No result list found (layout change or block?)", query)
            return []

        stagnant = 0
        last = -1
        while True:
            n = await articles.count()
            if n >= max_results:
                break
            txt = await feed.inner_text()
            if "reached the end of the list" in txt:
                log.info("[%s] Reached end of list at %d results", query, n)
                break
            await dismiss_popups(page)
            btn = feed.locator('button[aria-label="See more"]')
            if await btn.count():
                try:
                    await btn.first.click(timeout=4000)
                except Exception:
                    try:
                        await btn.first.evaluate("el => el.click()")
                    except Exception:
                        pass
                await sleep_rand(cfg["delay_min"], cfg["delay_max"])
            await feed.evaluate("el => el.scrollTo(0, el.scrollHeight)")
            await sleep_rand(cfg["delay_min"], cfg["delay_max"])
            n2 = await articles.count()
            if n2 <= last:
                stagnant += 1
                if stagnant >= 4:
                    log.info("[%s] No more results loading after %d", query, n2)
                    break
            else:
                stagnant = 0
            last = n2
            if await is_blocked(page):
                raise CaptchaDetected(page.url)

        rows, seen = [], set()
        count = await articles.count()
        for i in range(count):
            if len(rows) >= max_results:
                break
            try:
                d = await articles.nth(i).evaluate(CARD_JS)
            except Exception as e:
                log.debug("card %d failed: %s", i, e)
                continue
            if not d.get("href"):
                continue
            row = parse_card(d, query)
            if cfg.get("skip_sponsored") and row["sponsored"]:
                continue
            k = dedupe_key(row)
            if k in seen:
                continue
            seen.add(k)
            rows.append(row)
        log.info("[%s] %d results in list, taking %d", query, count, len(rows))

        # Enrich from the search JSON that Maps loaded in the background.
        await asyncio.sleep(0.3)
        await cap.finish()
        enriched = 0
        for row in rows:
            x = cap.match(row)
            if x and merge_xhr(row, x):
                enriched += 1
        self.stats["xhr_enriched"] += enriched
        self.stats["listings"] += len(rows)
        log.info("[%s] search JSON: %d payload(s), %d places captured; %d/%d listings enriched from it",
                 query, cap.payloads, len(cap.places), enriched, len(rows))
        return rows

    @staticmethod
    def needs_detail(row: dict) -> bool:
        """A listing tab is only worth opening if key details are still missing."""
        if not row.get("_xhr"):
            # not found in the search JSON: the card only has a partial address, today's
            # hours and no plus code, so open the listing tab to get the full details.
            return True
        if row.get("_ad_link") and not row.get("website"):
            return True  # sponsored listing whose card only had an ad click link
        # matched in the JSON: only fill real gaps. Service-area businesses have no street
        # address or plus code on Google either, so a missing address alone is not a gap
        # when the JSON gave us the place.
        return not row.get("hours") and not row.get("phone") and not row.get("website")

    async def fetch_detail(self, ctx, row: dict):
        href = row.get("_href") or ""
        if not href:
            return
        page = await ctx.new_page()
        try:
            sep = "&" if "?" in href else "?"
            await self.goto(page, href + f"{sep}hl={self.cfg['hl']}")
            # The place panel is the role=main that holds the place heading. Its
            # aria-label disappears once the hours table is expanded, so don't key on it.
            main = page.locator('div[role="main"]').filter(has=page.locator("h1")).last
            try:
                await page.wait_for_selector('[data-item-id="address"], [data-item-id^="phone"], h1',
                                             timeout=15000)
            except PWTimeout:
                pass
            await sleep_rand(self.cfg["delay_min"] / 2, self.cfg["delay_max"] / 2)
            await dismiss_popups(page)
            d = await main.evaluate(DETAIL_JS)
            if "limited view" in (d.get("text") or "") and not d.get("reviews"):
                log.debug("Limited view on detail page for %s", row.get("name"))
            # Expand weekly hours if collapsed. On some listings this swaps the panel
            # for a separate "Hours" view, so read the place details first and only
            # take the hours table afterwards.
            if not d.get("hours"):
                try:
                    oh = main.locator('[data-item-id="oh"]')
                    if await oh.count():
                        await oh.first.click(timeout=4000)
                        try:
                            await page.locator('div[role="main"] table tr td ul').first.wait_for(timeout=4000)
                        except PWTimeout:
                            pass
                        await page.wait_for_timeout(500)
                        hours = await page.evaluate(HOURS_JS)
                        if hours:
                            d["hours"] = hours
                except Exception as e:
                    log.debug("hours expand failed: %s", e)
            merge_detail(row, d, page.url)
        finally:
            await page.close()

    async def run_query(self, query: str) -> bool:
        cfg = self.cfg
        attempts = int(cfg["retries"]) + 1
        for attempt in range(1, attempts + 1):
            proxy = self.next_proxy()
            ctx = await self.new_context(proxy)
            page = await ctx.new_page()
            try:
                log.info("[%s] attempt %d/%d via %s", query, attempt, attempts, proxy_label(proxy))
                rows = await self.collect_list(page, query)
                written = 0
                # 1) pre-detail dedupe: places already in the CSV never need a listing tab
                todo = []
                dup_before = 0
                for row in rows:
                    if cfg["dedupe"]:
                        async with self.write_lock:
                            dup = self.writer.is_seen(row)
                        if dup:
                            dup_before += 1
                            continue
                    todo.append(row)
                if dup_before:
                    self.stats["prededupe_skipped"] += dup_before
                    self.writer.dupes += dup_before
                    log.info("[%s] %d listing(s) already collected earlier, skipped", query, dup_before)

                # 2) detail tabs only when details: true AND the search JSON/card left gaps
                tabs = 0
                if cfg["details"]:
                    need = [r for r in todo if not r.get("_detailed") and self.needs_detail(r)]
                    if need:
                        dsem = asyncio.Semaphore(max(1, int(cfg.get("detail_concurrency", 3))))

                        async def one(r):
                            async with dsem:
                                for dtry in range(2):
                                    try:
                                        await self.fetch_detail(ctx, r)
                                        return
                                    except CaptchaDetected:
                                        raise
                                    except Exception as e:
                                        log.warning("[%s] detail failed for '%s' (%s)%s", query, r.get("name"),
                                                    str(e).splitlines()[0][:120],
                                                    ", retrying" if dtry == 0 else "")
                                        await sleep_rand(2, 4)
                                await sleep_rand(cfg["delay_min"] / 2, cfg["delay_max"] / 2)

                        tabs = len(need)
                        await asyncio.gather(*(one(r) for r in need))
                self.stats["detail_tabs"] += tabs
                log.info("[%s] detail tabs opened: %d (details=%s)", query, tabs, bool(cfg["details"]))

                for row in todo:
                    row["scraped_at"] = dt.datetime.now().isoformat(timespec="seconds")
                    async with self.write_lock:
                        if self.writer.write(row):
                            written += 1
                log.info("[%s] wrote %d rows (%d duplicates skipped)", query, written, len(rows) - written)
                self.stats["rows"] += written
                self.stats["queries_ok"] += 1
                self.progress.mark(query)
                return True
            except CaptchaDetected as e:
                self.stats["captchas"] += 1
                log.error("[%s] CAPTCHA / 'unusual traffic' detected (via %s)", query, proxy_label(proxy))
                if cfg.get("stop_on_captcha"):
                    raise
                if self.proxies:
                    log.warning("Rotating to next proxy and retrying")
                    await sleep_rand(3, 6)
                else:
                    wait = float(cfg["captcha_backoff"]) * attempt
                    log.warning("No proxies configured; backing off %.0fs before retry", wait)
                    await asyncio.sleep(wait)
            except Exception as e:
                log.warning("[%s] error on attempt %d: %s", query, attempt, str(e).splitlines()[0][:200])
                await sleep_rand(5 * attempt, 10 * attempt)
            finally:
                await ctx.close()
        log.error("[%s] giving up after %d attempts", query, attempts)
        self.stats["queries_failed"] += 1
        return False

    async def run(self, queries: list[str]):
        sem = asyncio.Semaphore(max(1, int(self.cfg["concurrency"])))
        first = True

        async def worker(q):
            nonlocal first
            async with sem:
                if not first:
                    await sleep_rand(self.cfg["query_delay_min"], self.cfg["query_delay_max"])
                first = False
                await self.run_query(q)

        await asyncio.gather(*(worker(q) for q in queries))


# --------------------------------------------------------------------------- main
def setup_logging(log_file: Path | None, verbose: bool):
    log.setLevel(logging.DEBUG if verbose else logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    log.addHandler(sh)
    if log_file:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        fh = logging.FileHandler(log_file, encoding="utf-8")
        fh.setFormatter(fmt)
        log.addHandler(fh)


def build_parser():
    p = argparse.ArgumentParser(description="Scrape Google Maps search results into a CSV.")
    p.add_argument("-c", "--config", default="config.yaml", help="config file (default: config.yaml)")
    p.add_argument("-q", "--query", action="append", help="search query (repeatable); replaces config queries")
    p.add_argument("--queries-file", help="text file with one query per line; replaces config queries")
    p.add_argument("-n", "--max-results", type=int, help="max results per query")
    p.add_argument("-o", "--output", help="output CSV path ({timestamp} is replaced)")
    p.add_argument("--append", action="store_true", help="append to the output file instead of a new file")
    p.add_argument("--fields", help="comma-separated list of fields to write. Available: " + ",".join(ALL_FIELDS))
    p.add_argument("--details", dest="details", action="store_true", default=None,
                   help="also open a listing tab for places still missing details (slower)")
    p.add_argument("--no-details", dest="details", action="store_false", help="fast mode (default): full details from the search page, no listing tabs")
    p.add_argument("--delay-min", type=float, help="min seconds between actions")
    p.add_argument("--delay-max", type=float, help="max seconds between actions")
    p.add_argument("--concurrency", type=int, help="queries scraped in parallel (default 1)")
    p.add_argument("--hl", help="language, e.g. en, es")
    p.add_argument("--gl", help="region/country, e.g. us, pe")
    p.add_argument("--proxy", action="append", help="proxy (repeatable), e.g. http://user:pass@host:port")
    p.add_argument("--proxy-file", help="file with one proxy per line")
    p.add_argument("--skip-sponsored", action="store_true", help="skip ads marked Sponsored")
    p.add_argument("--resume", action="store_true", help="skip queries already finished in a previous run")
    p.add_argument("--reset-progress", action="store_true", help="forget saved resume progress and exit")
    p.add_argument("--headed", action="store_true", help="show the browser window (debugging)")
    p.add_argument("-v", "--verbose", action="store_true")
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    cfg_path = Path(args.config)
    if not cfg_path.is_absolute() and not cfg_path.exists() and (HERE / cfg_path).exists():
        cfg_path = HERE / cfg_path
    cfg = load_config(cfg_path if cfg_path.exists() else None)
    if not cfg_path.exists() and args.config != "config.yaml":
        sys.exit(f"Config file not found: {args.config}")

    if args.query or args.queries_file:
        cfg["queries"] = list(args.query or [])
        cfg["queries_file"] = args.queries_file
    for k in ("max_results", "output", "delay_min", "delay_max", "concurrency", "hl", "gl", "proxy_file"):
        v = getattr(args, k)
        if v is not None:
            cfg[k] = v
    if args.fields:
        cfg["fields"] = [f.strip() for f in args.fields.split(",") if f.strip()]
    if args.details is not None:
        cfg["details"] = args.details
    if args.append:
        cfg["output_mode"] = "append"
    if args.proxy:
        cfg["proxies"] = args.proxy
        cfg["proxy_file"] = None
    if args.skip_sponsored:
        cfg["skip_sponsored"] = True
    if args.resume:
        cfg["resume"] = True
    if args.headed:
        cfg["headless"] = False

    setup_logging(resolve(cfg, cfg.get("log_file")), args.verbose)
    progress_path = resolve(cfg, "output/.progress.json")
    if args.reset_progress:
        if progress_path.exists():
            progress_path.unlink()
        print("Progress reset.")
        return 0

    fields = [f for f in cfg["fields"] if f in ALL_FIELDS]
    bad = [f for f in cfg["fields"] if f not in ALL_FIELDS]
    if bad:
        log.warning("Ignoring unknown fields: %s", ", ".join(bad))
    if not fields:
        fields = ALL_FIELDS

    queries = load_queries(cfg)
    if not queries:
        log.error("No queries. Add them to config.yaml / queries.txt or pass -q \"...\".")
        return 2

    out = str(cfg["output"]).replace("{timestamp}", dt.datetime.now().strftime("%Y%m%d_%H%M%S"))
    out_path = resolve(cfg, out)
    progress = Progress(progress_path, bool(cfg["resume"]))
    if cfg["resume"]:
        before = len(queries)
        queries = [q for q in queries if q not in progress.done]
        if before != len(queries):
            log.info("Resume: skipping %d queries already done", before - len(queries))
        if cfg["output_mode"] != "append" and progress.done:
            # keep earlier results: find newest CSV if output uses a timestamp
            if "{timestamp}" in str(cfg["output"]):
                existing = sorted(out_path.parent.glob("gmaps_*.csv"), key=lambda p: p.stat().st_mtime)
                if existing:
                    out_path = existing[-1]
            cfg["output_mode"] = "append"
        if not queries:
            log.info("Nothing to do: all queries already finished. Use --reset-progress to start over.")
            return 0

    log.info("Starting: %d queries, max %s results each, details=%s, headless=%s, concurrency=%s",
             len(queries), cfg["max_results"], cfg["details"], cfg["headless"], cfg["concurrency"])
    writer = CsvWriter(out_path, fields, cfg["output_mode"], bool(cfg["dedupe"]))
    scraper = Scraper(cfg, writer, progress)

    async def go():
        await scraper.start()
        try:
            await scraper.run(queries)
        finally:
            await scraper.stop()

    rc = 0
    try:
        asyncio.run(go())
    except CaptchaDetected:
        log.error("Stopped because of a captcha (stop_on_captcha=true). Re-run later with --resume.")
        rc = 3
    except KeyboardInterrupt:
        log.warning("Interrupted. Data written so far is saved in %s", out_path)
        rc = 130
    finally:
        writer.close()
    s = scraper.stats
    log.info("Done. %d rows written to %s | queries ok: %d, failed: %d, captchas: %d, duplicates skipped: %d",
             writer.count, out_path, s["queries_ok"], s["queries_failed"], s["captchas"], writer.dupes)
    log.info("Listings seen: %d | enriched from search JSON: %d | detail tabs opened: %d | already-collected listings skipped before details: %d",
             s["listings"], s["xhr_enriched"], s["detail_tabs"], s["prededupe_skipped"])
    print(f"OUTPUT_CSV={out_path}")
    return rc or (1 if s["queries_failed"] else 0)


if __name__ == "__main__":
    sys.exit(main())
