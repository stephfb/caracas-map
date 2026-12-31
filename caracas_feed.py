#!/usr/bin/env python3
"""Caracas property feed: your own database of listings from agency websites.

  python3 caracas_feed.py              collect, then write the map page and CSV
  python3 caracas_feed.py --minutes 60 stop after about an hour (safe to resume)
  python3 caracas_feed.py --export     only rebuild the viewer and CSV
  python3 caracas_feed.py --check      test whether both sites answer from here
  --data DIR / --web DIR               keep data and the map page elsewhere (server)

Needs only Python 3.9+. Stop with Ctrl+C at any time; the next run continues.
It obeys each site's robots.txt and crawl delay, identifies itself honestly, and
stops using a site that answers 401, 403 or 429. No agent contact data is stored.
"""
import argparse, base64, csv, datetime as dt, gzip, html, json, os, re, sqlite3, ssl, statistics
import sys, threading, time, traceback, unicodedata, urllib.error, urllib.request, urllib.robotparser, webbrowser
from pathlib import Path

HERE = Path(__file__).resolve().parent
DB, CSV_OUT, HTML_OUT = HERE/"caracas.db", HERE/"caracas_listings.csv", HERE/"caracas_listings.html"
AGENT = "CaracasFeed"
UA = AGENT + "/2.0 (personal property search; low rate)"
RAH, C21, RMX = "https://rentahouse.com.ve", "https://www.century21.com.ve", "https://www.remax.com.ve"
WASI = {"MLS Caracas": "https://mlscaracas.com", "Inmuebles.com.ve": "https://inmuebles.com.ve"}  # same website system
MCI = "https://micasa.com.ve"
STOP, LOCK = threading.Event(), threading.RLock()
CCS = dt.timezone(dt.timedelta(hours=-4))  # Caracas time
TODAY = dt.datetime.now(CCS).date()


class Blocked(Exception): pass
class TimeUp(Exception): pass
class Quota(Exception): pass


class Site:
    """Polite fetcher for one website."""
    count = None  # called before each page, for sites with a daily limit
    def __init__(self, base, min_delay, deadline):
        self.base, self.deadline, self.last = base, deadline, 0.0
        self.delay, self.robots = min_delay, None
        cafile = "/etc/ssl/cert.pem" if os.path.exists("/etc/ssl/cert.pem") else None
        self.ctx = ssl.create_default_context(cafile=cafile)
        rp = urllib.robotparser.RobotFileParser()
        rp.parse(self._get(base + "/robots.txt").splitlines())
        self.robots = rp
        self.delay = max(min_delay, float(rp.crawl_delay(AGENT) or 0))

    def _get(self, url):
        if STOP.wait(max(0, self.last + self.delay - time.time())) or (self.deadline and time.time() > self.deadline):
            raise TimeUp()
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "es"})
        try:
            with urllib.request.urlopen(req, timeout=60, context=self.ctx) as r:
                return r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            if e.code in (401, 403, 429):
                raise Blocked(f"{self.base} answered {e.code}; leaving this site alone")
            raise
        finally:
            self.last = time.time()

    def get(self, url):
        if not self.robots.can_fetch(AGENT, url):
            raise Blocked(f"robots.txt does not allow {url}")
        if self.count: self.count()
        return self._get(url)


# ---------- parsing ----------
def text(s):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s or ""))).strip()

def num(s):
    """'USD 1.250.000' -> 1250000, '223,5 m²' -> 223.5"""
    m = re.search(r"\d[\d.]*(?:,\d+)?", (s or "").replace("\xa0", " "))
    if not m: return None
    v = float(m[0].rstrip(".").replace(".", "").replace(",", "."))
    return v if v > 0 else None

def place(lat, lon):
    """Coordinates, only if they fall inside greater Caracas."""
    try: lat, lon = float(lat), float(lon)
    except (TypeError, ValueError): return {}
    return dict(lat=lat, lon=lon) if 10.3 < lat < 10.62 and -67.15 < lon < -66.68 else {}

def rah_sitemap(xml):
    out = {}
    for url in re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", xml):
        m = re.search(r"/([^/]+?)_en_(venta|alquiler)_en_caracas_en_(.+)_rah-([\d-]+)\.html$", url)
        if m:
            out[m[4]] = dict(url=url, type=m[1].replace("-", " ").capitalize(), op=m[2],
                             zone=m[3].replace("-", " ").title())
    return out

def rah_detail(page):
    f = {}
    for k, v in re.findall(r'<span class="float-left">(.*?)</span>\s*<span class="float-right"[^>]*>(.*?)</span>', page, re.S):
        f.setdefault(text(k).rstrip(": ").lower(), text(v))
    if "código rah" not in f:
        return None
    m = re.search(r'<div class="price"[^>]*>(.*?)</div>', page[page.find("DescripcionGeneral"):], re.S)
    # Photo file names start with their upload time. The median ignores odd ones
    # (such as an agent portrait), and dates the listing approximately.
    days = []
    for s in set(re.findall(r"/ven/(?:\d+x\d+/true/)?(20\d{6})\d{6}", page)):
        try: days.append(dt.datetime.strptime(s, "%Y%m%d").date().toordinal())
        except ValueError: pass
    listed = dt.date.fromordinal(int(statistics.median_low(days))) if days else None
    if listed and listed > TODAY: listed = TODAY
    d = dict(price=num(text(m[1])) if m else None, area=num(f.get("área privada")),
             land=num(f.get("terreno")), beds=num(f.get("dormitorios")),
             baths=num(f.get("total baños") or f.get("baños completos")),
             parking=num(f.get("puestos de estacionamiento")),
             listed=listed.isoformat() if listed else None,
             basis="photo date (estimate)" if listed else None)
    if f.get("urbanización"): d["zone"] = f["urbanización"]
    g = re.search(r'data-latitude="([-\d.]+)"\s+data-longitude="([-\d.]+)"', page)
    if g: d.update(place(g[1], g[2]))
    return d

def rah_cards(page):
    """A neighbourhood page: its newest listings, up to 12, each with the main facts."""
    out = {}
    for part in re.split(r'<div class="card[^"]*property-list[^"]*">', page)[1:]:
        code = re.search(r"_rah-([\d-]+)\.html", part)
        if not code: continue
        price = re.search(r'<div class="price"[^>]*>(.*?)</div>', part, re.S)
        cell = lambda k: num(text((re.search(r'<td class="%s"[^>]*>(.*?)</td>' % k, part, re.S) or ["", ""])[1]))
        d = dict(price=num(text(price[1])) if price else None, area=cell("superficie"), beds=cell("dormitorio"), baths=cell("baño"), parking=cell("puesto"))
        age = re.search(r"(\d+)\s*(hora|d[ií]a)s?\s+en el mercado", text(part), re.I)
        shot = re.search(r"/ven/(?:\d+x\d+/true/)?(20\d\d)(\d\d)(\d\d)\d{6}", part)
        if age:
            back = int(age[1]) if age[2].lower().startswith("d") else int(age[1])//24
            d.update(listed=(TODAY-dt.timedelta(days=back)).isoformat(), basis="reported by site")
        elif shot:
            try: d.update(listed=min(dt.date(*map(int, shot.groups())), TODAY).isoformat(), basis="photo date (estimate)")
            except ValueError: pass
        out[code[1]] = d
    return out

def c21_date(s):
    """Date shown in the results list: a stand-in until the listing's own page is read."""
    try: d = min(dt.date.fromisoformat(s), TODAY)
    except (TypeError, ValueError): return {}
    return dict(listed=d.isoformat(), basis="list date (estimate)")

def c21_page(page):
    m = re.search(r'"totalHits"\s*:\s*"?([\d.]+)', page)
    total = int(m[1].replace(".", "")) if m else 0
    ids, rows = set(), {}
    for part in re.split(r'"urlCorrectaPropiedad"\s*:', page)[1:]:
        def v(k):
            q = re.search(r'"%s"\s*:\s*("(?:[^"\\]|\\.)*"|[^,\n}\]]*)' % k, part)
            try: return json.loads(q[1].strip()) if q else None
            except ValueError: return None
        def n(k):
            try: return float(v(k)) or None
            except (TypeError, ValueError): return None
        path = re.match(r'\s*("(?:[^"\\]|\\.)*")', part)
        code = v("id")
        if not path or not code: continue
        ids.add(str(code))
        if (v("municipio") or "").strip().lower() != "caracas": continue
        if (v("colonia") or "").strip().lower() == "salias": continue  # San Antonio de los Altos
        rows[str(code)] = dict(url=C21 + json.loads(path[1]), op=v("tipoOperacion"),
            type=(v("tipoPropiedadTrans") or v("tipoPropiedad") or "").replace("-", " ").capitalize(),
            zone=v("colonia"),
            price=None if v("ocultarPrecioInternet") or v("moneda") != "USD" else n("precio"),
            area=n("m2C"), land=n("m2T"), beds=n("recamaras"), baths=n("banos"),
            parking=n("estacionamientos"),
            **c21_date(v("fechaAlta")),
            **({} if v("ocultarCalleInternet") else place(v("lat"), v("lon"))))
    return total, ids, rows

def c21_detail(page):
    d, m = {}, re.search(r'"dias"\s*:\s*"?(\d+)', page)
    if m: d = dict(listed=(TODAY-dt.timedelta(days=int(m[1]))).isoformat(), basis="reported by site")
    z = re.search(r'"colonia2"\s*:\s*("(?:[^"\\]|\\.)*")', page)  # neighbourhood; "colonia" is the municipality
    if z and json.loads(z[1]).strip(): d["zone"] = json.loads(z[1]).strip()
    return d


# These sites show no dates, but number their listings in order. Known points
# (number, date), read from photo dates, turn a listing's number into an approximate date.
POINTS = {
    "RE/MAX": [(299452, "2025-09-22"), (312020, "2026-01-02"), (344185, "2026-09-21"), (355255, "2026-12-24")],
    "Wasi": [(1627946, "2019-10-23"), (2346281, "2020-03-02"), (2751774, "2020-08-10"), (4131763, "2021-07-01"),
             (5173316, "2022-05-21"), (6554847, "2023-05-02"), (7298058, "2024-02-23"), (8245549, "2024-11-09"),
             (8414377, "2025-01-21"), (9286472, "2025-07-02"), (9734321, "2026-01-22"), (9942363, "2026-04-22"),
             (10167921, "2026-07-15"), (10377167, "2026-09-06"), (10491010, "2026-10-14"), (10624324, "2026-12-01"),
             (10663443, "2026-12-22")]}

def number_date(code, series, newest=0):
    """newest: highest number on the site today, which keeps the estimate true as time passes."""
    code = int(code)
    if code < 10000: return {}
    pts = [(n, dt.date.fromisoformat(d).toordinal()) for n, d in POINTS[series]]
    if code < pts[0][0]:
        first = dt.date.fromordinal(pts[0][1])
        return dict(listed=first.isoformat(), basis=f"first listed before {first:%b %Y} (minimum)")
    if newest > pts[-1][0] and TODAY.toordinal() > pts[-1][1]: pts.append((newest, TODAY.toordinal()))
    for (a, x), (b, y) in zip(pts, pts[1:]):
        if code <= b: break
    day = min(round(x + (code-a)*(y-x)/(b-a)), TODAY.toordinal())
    return dict(listed=dt.date.fromordinal(day).isoformat(), basis="listing number (estimate)")

def redate(db, src, series, newest):
    """After a scan, refine the dates of listings newer than the last known point."""
    for r in db.execute("SELECT code, first_seen FROM listing WHERE source=? AND CAST(code AS INTEGER)>?", (src, POINTS[series][-1][0])).fetchall():
        day = min(number_date(r["code"], series, newest)["listed"], r["first_seen"])
        db.execute("UPDATE listing SET listed=? WHERE source=? AND code=?", (day, src, r["code"]))
    db.commit()

def in_caracas(lat, lon):
    """RE/MAX results are nationwide. Leaves out La Guaira, San Antonio, Los Teques and Guarenas."""
    try: lat, lon = float(lat), float(lon)
    except (TypeError, ValueError): return False
    return (10.405 < lat < 10.56 and -67.12 < lon < -66.70) or (10.34 < lat <= 10.405 and -66.90 < lon < -66.72)

def remax_page(page):
    t = html.unescape(page)
    m = re.search(r'"totalCount"\s*:\s*"?([\d.]+)', t)
    total = int(m[1].replace(".", "")) if m else 0
    items = []
    for m in re.finditer(r'"inmuebles"\s*:\s*(?=\[)', t):
        try: items = json.JSONDecoder().raw_decode(t, m.end())[0]
        except ValueError: continue
        if items: break
    ids, rows = set(), {}
    def n(x):
        try: return float(x) or None
        except (TypeError, ValueError): return None
    for i in items:
        code = str(i.get("codigoInmueblePublico") or i.get("id") or "")
        if not code.isdigit() or not i.get("url"): continue
        ids.add(code)
        if not in_caracas(i.get("latitud"), i.get("longitud")): continue
        rows[code] = dict(url=RMX + i["url"], op=(i.get("operacion") or "").lower(), type=i.get("tipoInmueble"),
            zone=(i.get("urbanizacion") or "").strip() or None, price=n(i.get("precio")), area=n(i.get("areaConstruccion")),
            land=n(i.get("areaTerreno")), beds=n(i.get("nroHabitaciones")), baths=n(i.get("nroBanios")),
            parking=n(i.get("nroEstacionamientos")), lat=float(i["latitud"]), lon=float(i["longitud"]), **number_date(code, "RE/MAX"))
    return total, ids, rows


def wasi_page(page, base):
    ids, rows = set(), {}
    for part in re.split(r'<div class="item">', page)[1:]:
        m = re.search(r'<h2[^>]*>\s*<a href="([^"]*/(\d{5,}))"', part)
        if not m: continue
        code = m[2]; ids.add(code)
        where = re.search(r'class="location">(.*?)</span>', part, re.S)
        if not where or not re.match(r"(En:\s*)?Caracas\b", text(where[1])): continue
        path = re.sub(r"^https?://[^/]+", "", html.unescape(m[1]))
        tags = [text(t) for t in re.findall(r'<span class="tag\d">(.*?)</span>', part, re.S)]
        op = "alquiler" if "alquiler" in " ".join(tags[1:]).lower() and "venta" not in " ".join(tags[1:]).lower() else "venta"
        inf = {}
        for v, k in re.findall(r'<span class="cant">\s*([\d.,]+)\s*</span>(.*?)</div>', part, re.S):
            try: inf[norm(text(k))[:4]] = float(v.replace(",", "")) or None
            except ValueError: pass
        price = None
        for p in re.findall(r'<p class="price">(.*?)</p>', part, re.S):
            q = re.search(r"US\$\s*([\d,]+(?:\.\d+)?)", text(p))
            if q and (price is None or op in text(p).lower()): price = float(q[1].replace(",", "")) or None
        z = re.search(r"-(?:venta|alquiler|permuta)[a-z-]*?-(.+)-caracas/\d+$", path)
        rows[code] = dict(url=base + path, op=op, type=tags[0] if tags else None, zone=z[1].replace("-", " ").title() if z else None,
                          price=price, area=inf.get("area"), beds=inf.get("habi"), baths=inf.get("bano"), **number_date(code, "Wasi"))
    return ids, rows

def wasi_detail(page):
    f = {text(k).rstrip(": ").lower(): text(v) for k, v in re.findall(r"<li[^>]*>\s*<strong>(.*?)</strong>(.*?)</li>", page, re.S)}
    if "código" not in f: return None
    def n(k):
        m = re.search(r"[\d,]+(?:\.\d+)?", f.get(k, ""))
        return float(m[0].replace(",", "") or 0) or None if m and m[0].strip(",") else None
    d = dict(zone=f.get("urbanización") or None, area=n("área construida"), land=n("área terreno"), parking=n("estacionamientos"))
    g = [re.search(r"var %s\s*=\s*'([-\d.]+)'" % k, page) for k in ("latitude", "longitude")]
    if all(g): d.update(place(g[0][1], g[1][1]))
    return d


def micasa_links(xml):
    return sorted(set(re.findall(r"<loc>\s*(https://micasa\.com\.ve/property/[^<\s]+)", xml)))

def micasa_detail(page):
    meta = {}
    at = page.find('class="property-meta clearfix"')
    for k, v in re.findall(r'<span class="property-meta-([\w-]+)"[^>]*>(.*?)</span>', page[at:at+20000] if at >= 0 else "", re.S):
        meta.setdefault(k, text(v))
    price = re.search(r'<span class="price-and-type\s*">(.*?)</span>', page, re.S)
    status = re.search(r'<span class="status-label\s*[^"]*">(.*?)</span>', page, re.S)
    title = re.search(r"<title>(.*?)</title>", page, re.S)
    if not meta.get("id") or not price or not status: return None
    crumbs = re.search(r'class="[^"]*breadcrumb[^"]*"(.*?)</(?:nav|ul|div)>', page, re.S)
    if crumbs and "Gran Caracas" not in text(crumbs[1]): return None
    def n(k):  # here the dot is a decimal point: "138.6 mt2"; "3+1S Hab" is 3
        m = re.match(r"\d+(?:\.\d+)?", meta.get(k, ""))
        return float(m[0]) or None if m else None
    label = text(price[1]); parts = re.split(r"\s[–-]\s", text(title[1])) if title else []
    # Photo names start with their upload time in hexadecimal; use this listing's own gallery only.
    days, g = [], re.search(r'id="property-detail-flexslider".*?</ul>|id="property-featured-image".*?</div>', page, re.S)
    for h in re.findall(r"micasa-crm/([0-9a-f]{8})[0-9a-f]{5}", g[0] if g else ""):
        d = dt.date.fromtimestamp(int(h, 16))
        if dt.date(2010, 1, 1) <= d <= TODAY: days.append(d.isoformat())
    return meta["id"], dict(op="alquiler" if "alquiler" in text(status[1]).lower() else "venta", type=label.split(" - ")[-1].strip() if " - " in label else None,
        zone=parts[-2] if len(parts) >= 3 else None, price=num(label.split(" - ")[0]), area=n("size"), land=n("lot-size"), beds=n("bedrooms"),
        baths=n("bath"), parking=n("garage"), **(dict(listed=min(days), basis="photo date (estimate)") if days else {}))


# ---------- storage ----------
COLS = "url type op zone price area land beds baths parking listed basis lat lon".split()

def connect(path=DB):
    db = sqlite3.connect(path, timeout=60); db.row_factory = sqlite3.Row
    db.executescript("""
    CREATE TABLE IF NOT EXISTS listing(source TEXT, code TEXT, url TEXT, type TEXT, op TEXT, zone TEXT,
      price REAL, area REAL, land REAL, beds REAL, baths REAL, parking REAL, listed TEXT, basis TEXT,
      first_seen TEXT, last_seen TEXT, removed TEXT, missed INTEGER DEFAULT 0, checked TEXT,
      PRIMARY KEY(source, code));
    CREATE TABLE IF NOT EXISTS quota(source TEXT, day TEXT, n INTEGER, PRIMARY KEY(source, day));
    CREATE TABLE IF NOT EXISTS status(source TEXT PRIMARY KEY, at TEXT, message TEXT);
    CREATE TABLE IF NOT EXISTS price(source TEXT, code TEXT, day TEXT, price REAL, PRIMARY KEY(source, code, day));
    """)
    have = {x[1] for x in db.execute("PRAGMA table_info(listing)")}
    if "ver" not in have:  # new database, or one made by version 1.0
        db.execute("ALTER TABLE listing ADD COLUMN lat REAL"); db.execute("ALTER TABLE listing ADD COLUMN lon REAL")
        db.execute("ALTER TABLE listing ADD COLUMN ver INTEGER DEFAULT 1")
        db.execute("DELETE FROM listing WHERE source='Century 21' AND zone='Salias'"); db.commit()
    if "tries" not in have:
        db.execute("ALTER TABLE listing ADD COLUMN tries INTEGER DEFAULT 0")
        # Earlier versions marked a page as read even when reading it failed.
        db.execute("UPDATE listing SET checked=NULL WHERE source='Rent-A-House' AND price IS NULL AND area IS NULL"); db.commit()
    return db

def save(db, source, code, d, seen=True):
    day = TODAY.isoformat()
    old = db.execute("SELECT price FROM listing WHERE source=? AND code=?", (source, code)).fetchone()
    if not old:
        db.execute("INSERT INTO listing(source,code,first_seen,last_seen) VALUES(?,?,?,?)", (source, code, day, day))
    d = {k: v for k, v in d.items() if k in COLS and v is not None}
    if d:
        db.execute("UPDATE listing SET %s WHERE source=? AND code=?" % ",".join(k+"=?" for k in d),
                   (*d.values(), source, code))
    if seen:
        db.execute("UPDATE listing SET last_seen=?, removed=NULL, missed=0 WHERE source=? AND code=?", (day, source, code))
    if d.get("price") and (not old or old["price"] != d["price"]):
        db.execute("INSERT OR REPLACE INTO price VALUES(?,?,?,?)", (source, code, day, d["price"]))

PAUSE = 30  # seconds to wait after a failure, longer each time

def note(db, source, message):
    """Latest state of a source, shown on the page."""
    db.execute("INSERT OR REPLACE INTO status VALUES(?,?,?)", (source, dt.datetime.now(CCS).strftime("%Y-%m-%d %H:%M"), message)); db.commit()
    if message.startswith("Problem"): print(f"  {source}: {message}", flush=True)

def finish_scan(db, source, seen):
    """After a complete scan, a listing absent twice running counts as removed."""
    active = [r[0] for r in db.execute("SELECT code FROM listing WHERE source=? AND removed IS NULL", (source,))]
    if len(seen) < 0.5 * len(active):
        print(f"  {source}: scan looks incomplete, not marking anything as removed"); return
    for code in set(active) - set(seen):
        db.execute("UPDATE listing SET missed=missed+1 WHERE source=? AND code=?", (source, code))
    db.execute("UPDATE listing SET removed=? WHERE source=? AND removed IS NULL AND missed>=2", (TODAY.isoformat(), source))


# ---------- collectors ----------
def details(db, site, source, todo, handle, limit=5):
    if todo: print(f"  {source}: {len(todo)} detail pages, about {len(todo)*site.delay/60:.0f} min")
    todo = sorted(todo, key=lambda r: r["tries"] or 0)  # pages that failed before go last, so one bad page cannot hold up the rest
    fails = bad = 0
    for i, r in enumerate(todo, 1):
        d, why, gone = None, "no listing data on the page", False
        try: d = handle(site.get(r["url"])); fails = 0
        except (Blocked, TimeUp, Quota): raise
        except Exception as e:
            gone = getattr(e, "code", None) in (404, 410); why = f"{type(e).__name__}: {e}"
            if not gone: fails += 1
        key = (source, r["code"])
        if d: save(db, source, r["code"], d, seen=False)
        if d or gone or (r["tries"] or 0) >= 4:
            db.execute("UPDATE listing SET checked=?, ver=2, tries=0 WHERE source=? AND code=?", (dt.datetime.now().isoformat(timespec="seconds"), *key))
        else:  # leave it unread so that the next run tries again
            db.execute("UPDATE listing SET tries=COALESCE(tries,0)+1 WHERE source=? AND code=?", key)
            bad += 1
            if bad <= 10: print(f"  {source} {r['code']}: {why}", flush=True)
        db.commit()
        if fails >= limit:
            note(db, source, f"Problem: stopped after {limit} failures in a row ({why})"); return
        if fails: STOP.wait(PAUSE * fails)
        if i % 25 == 0: print(f"  {source}: {i}/{len(todo)}", flush=True)
        if i % 50 == 0: note(db, source, f"Reading details: {i} of {len(todo)} this run"); export(db, quiet=True)
    note(db, source, "Up to date" + (f", {bad} pages could not be read and will be retried" if bad else ""))

def collect_c21(db, deadline):
    src = "Century 21"; print(src); site = Site(C21, 3, deadline); seen, complete = set(), True
    known = {r["code"]: r["basis"] for r in db.execute("SELECT code, basis FROM listing WHERE source=?", (src,))}
    def fresh(code, d):  # never overwrite better details with the list's rougher ones
        drop = (["zone"] if code in known else []) + (["listed", "basis"] if known.get(code) == "reported by site" else [])
        return {k: x for k, x in d.items() if k not in drop}
    for op in ("venta", "alquiler"):
        page, got, total = 1, set(), 1
        while len(got) < total and page <= 80:
            total, ids, rows = c21_page(site.get(f"{C21}/v/resultados/operacion_{op}" + (f"/pagina_{page}" if page > 1 else "")))
            if not ids - got: break
            got |= ids; seen |= set(rows)
            for code, d in rows.items(): save(db, src, code, fresh(code, d))
            db.commit(); print(f"  {op} page {page}: {len(got)} of {total}, {len(seen)} in Caracas so far", flush=True); page += 1
        if not got or len(got) < 0.97 * total: complete = False
    if complete: finish_scan(db, src, seen)
    else: print("  Century 21: scan was partial, not marking anything as removed")
    db.commit(); export(db, quiet=True); show()
    todo = db.execute("SELECT * FROM listing WHERE source=? AND removed IS NULL AND (checked IS NULL OR ver<2)", (src,)).fetchall()
    details(db, site, src, todo, c21_detail)

def collect_rah(db, deadline, pages):
    """Rent-A-House stops answering heavy visitors. So: a daily page limit that also holds across
    restarts, 20 seconds between pages, and neighbourhood pages (12 listings each) before single ones."""
    src = "Rent-A-House"; print(src); site = Site(RAH, 20, deadline); day = TODAY.isoformat()
    used = db.execute("SELECT n FROM quota WHERE source=? AND day=?", (src, day)).fetchone()
    left = [pages - (used[0] if used else 0)]
    def count():
        if left[0] <= 0: raise Quota()
        left[0] -= 1
        db.execute("INSERT OR REPLACE INTO quota VALUES(?,?,?)", (src, day, pages - left[0])); db.commit()
    rows = rah_sitemap(site.get(RAH + "/sitemap-rentahouse.com.ve-property-details.xml"))
    print(f"  {src}: {len(rows)} Caracas listings, {max(left[0], 0)} pages left to read today")
    known = {r[0] for r in db.execute("SELECT code FROM listing WHERE source=?", (src,))}
    for code, d in rows.items(): save(db, src, code, {k: v for k, v in d.items() if k != "zone" or code not in known})
    finish_scan(db, src, rows); db.commit(); export(db, quiet=True)
    site.count = count
    order = lambda code: [int(x) for x in code.split("-") if x]
    groups = {}
    for code, d in rows.items(): groups.setdefault(re.sub(r"_rah-[\d-]+\.html$", ".html", d["url"]), []).append(code)
    for g in groups: groups[g] = sorted(groups[g], key=order, reverse=True)[:12]  # the ones its page shows
    state = lambda: {r["code"]: r for r in db.execute("SELECT * FROM listing WHERE source=? AND removed IS NULL", (src,))}
    waiting = lambda now: [r for c, r in now.items() if c in rows and (r["checked"] is None or r["ver"] < 2)]
    fails = 0
    def read(url, codes):
        """Read one neighbourhood page; False means the site has stopped answering."""
        nonlocal fails
        try: cards = rah_cards(site.get(url)); fails = 0
        except (Blocked, TimeUp, Quota): raise
        except Exception as e:
            cards = {}
            if getattr(e, "code", None) not in (404, 410):
                fails += 1; print(f"  {src}: {type(e).__name__}: {e}", flush=True); STOP.wait(PAUSE)
                return fails < 2
        now, stamp = state(), dt.datetime.now().isoformat(timespec="seconds")
        for code, d in cards.items():
            old = now.get(code)
            if not old or not d["price"]: continue
            keep = {k: v for k, v in d.items() if k == "price" or old[k] is None or (k in ("listed", "basis") and d.get("basis") == "reported by site")}
            save(db, src, code, keep)
            db.execute("UPDATE listing SET checked=?, ver=2, tries=0 WHERE source=? AND code=?", (stamp, src, code))
        for code in codes:  # expected here but missing: its own page is read instead
            if code not in cards: db.execute("UPDATE listing SET tries=COALESCE(tries,0)+1 WHERE source=? AND code=? AND (checked IS NULL OR ver<2)", (src, code))
        db.commit(); export(db, quiet=True)
        return True
    try:
        now = state(); need = {r["code"] for r in waiting(now) if not r["tries"]}
        gain = {g: len(need & set(codes)) for g, codes in groups.items()}
        for g in sorted((g for g in groups if gain[g] >= 2), key=lambda g: -gain[g]):
            if not read(g, groups[g]): break
        if fails < 2:
            todo = sorted(waiting(state()), key=lambda r: order(r["code"]), reverse=True)
            details(db, site, src, todo, rah_detail, limit=2)
            stuck = db.execute("SELECT message FROM status WHERE source=?", (src,)).fetchone()
            if stuck and stuck[0].startswith("Problem"): return
            now = state()  # nothing waiting any more: re-read the neighbourhoods seen longest ago, for price changes
            age = {g: min((now[c]["checked"] or "" for c in codes if c in now), default="9") for g, codes in groups.items()}
            for g in sorted((g for g in groups if age[g] < day), key=age.get):
                if not read(g, groups[g]): break
        if fails >= 2: note(db, src, f"Problem: the site stopped answering; {len(waiting(state()))} listings still waiting. It will try again next run")
        else: note(db, src, "Up to date")
    except Quota:
        n = len(waiting(state()))
        note(db, src, f"Today's limit of {pages} pages reached" + (f"; {n} listings still waiting for details" if n else "; up to date"))


def collect_remax(db, deadline):
    src = "RE/MAX"; print(src); site = Site(RMX, 2, deadline); seen, complete, newest = set(), True, 0
    for op in ("venta", "alquiler"):
        page, got, total = 1, set(), 1
        while len(got) < total and page <= 700:
            total, ids, rows = remax_page(site.get(f"{RMX}/inmuebles/{op}?ubi=Caracas&page={page}"))
            if not ids: break
            got |= ids; seen |= set(rows); newest = max([newest] + [int(x) for x in ids])
            for code, d in rows.items(): save(db, src, code, d)
            db.commit()
            if page % 25 == 0:
                print(f"  RE/MAX {op}: {len(got)} of {total} read nationwide, {len(seen)} in Caracas so far", flush=True)
                export(db, quiet=True); show()
            page += 1
        if not got or len(got) < 0.95 * total: complete = False
    redate(db, src, "RE/MAX", newest)
    if complete: finish_scan(db, src, seen)
    else: print("  RE/MAX: scan was partial, not marking anything as removed")
    db.execute("UPDATE listing SET checked=?, ver=2 WHERE source=?", (TODAY.isoformat(), src)); db.commit()
    print(f"  RE/MAX: finished, {len(seen)} in Caracas"); note(db, src, "Up to date" if complete else "Problem: the list could only be read in part"); export(db, quiet=True)


def collect_wasi(db, deadline):
    sites = {}
    for src, base in WASI.items():
        try:
            print(src); site = sites[src] = Site(base, 3, deadline); seen, got, page, newest = set(), set(), 1, 0
            known = {r[0] for r in db.execute("SELECT code FROM listing WHERE source=?", (src,))}
            others = {r[0] for r in db.execute("SELECT code FROM listing WHERE source<>? AND source IN (%s) AND removed IS NULL" % ",".join("?"*len(WASI)), (src, *WASI))}
            while page <= 900:
                ids, rows = wasi_page(site.get(f"{base}/search?order_by=created_at&order=desc&page={page}&for_sale=0&for_rent=0&for_temporary_rent=0&for_transfer=0&lax_business_type=1"), base)
                if not ids - got: break
                got |= ids; newest = max([newest] + [int(x) for x in ids])
                for code, d in rows.items():
                    if code in others: continue  # the very same listing, already taken from the sister site
                    seen.add(code); save(db, src, code, {k: v for k, v in d.items() if k not in ("zone", "area") or code not in known})
                db.commit()
                if page % 25 == 0: print(f"  {src}: {page} pages read, {len(seen)} in Caracas so far", flush=True); export(db, quiet=True)
                page += 1
            redate(db, src, "Wasi", newest); finish_scan(db, src, seen); db.commit(); export(db, quiet=True)
            print(f"  {src}: list finished, {len(seen)} in Caracas")
        except (Blocked, urllib.error.URLError, TimeoutError, ConnectionError) as e:
            db.commit(); sites.pop(src, None); note(db, src, f"Problem: {e}")
    for src, site in sites.items():
        todo = db.execute("SELECT * FROM listing WHERE source=? AND removed IS NULL AND checked IS NULL ORDER BY CAST(code AS INTEGER) DESC", (src,)).fetchall()
        details(db, site, src, todo, wasi_detail)


def collect_micasa(db, deadline):
    src = "Mi Casa Internacional"; print(src); site = Site(MCI, 3, deadline); seen, complete = set(), True
    for url in micasa_links(site.get(MCI + "/wp-sitemap-posts-property-1.xml")):  # few enough to re-read them all each night
        try: d = micasa_detail(site.get(url))
        except urllib.error.HTTPError as e:
            if e.code not in (404, 410): complete = False
            continue
        if d: seen.add(d[0]); save(db, src, d[0], dict(d[1], url=url)); db.commit()
    db.execute("UPDATE listing SET checked=?, ver=2 WHERE source=?", (TODAY.isoformat(), src))
    if complete and seen: finish_scan(db, src, seen)
    db.commit(); print(f"  {src}: finished, {len(seen)} in Caracas"); note(db, src, "Up to date" if complete else "Problem: some pages could not be read"); export(db, quiet=True)


# ---------- output ----------
def kind(t):
    """One set of type names across agencies."""
    n = norm(t)
    if n == "ph": return "Apartamento"
    for keys, name in ((("galp",), "Galpón"), (("apart", "penthouse"), "Apartamento"), (("casa", "townhouse", "quinta"), "Casa"), (("oficina",), "Oficina"),
                       (("terreno", "parcela", "lote"), "Terreno"), (("local", "comercial"), "Comercial"), (("negocio", "fondo"), "Negocio"), (("anexo",), "Anexo")):
        if any(k in n for k in keys): return name
    return t

def norm(s):
    return "".join(c for c in unicodedata.normalize("NFD", s or "") if c.isalnum()).lower()

def rows_for_export(db):
    spots = {}
    for r in db.execute("SELECT zone, lat, lon FROM listing WHERE lat IS NOT NULL"): spots.setdefault(norm(r["zone"]), []).append((r["lat"], r["lon"]))
    centre = {z: tuple(round(statistics.median(x), 5) for x in zip(*p)) for z, p in spots.items() if z}
    hist = {}
    for r in db.execute("SELECT * FROM price ORDER BY day"): hist.setdefault((r["source"], r["code"]), []).append(r["price"])
    out, groups = [], {}
    for r in db.execute("SELECT * FROM listing"):
        start = r["listed"] or r["first_seen"]
        end = dt.date.fromisoformat(r["removed"]) if r["removed"] else TODAY
        size = r["land"] if kind(r["type"]) == "Terreno" and r["land"] else r["area"] or r["land"]
        h = hist.get((r["source"], r["code"]), [])
        o = dict(source=r["source"], code=r["code"], op="Sale" if r["op"] == "venta" else "Rent", type=kind(r["type"]), zone=r["zone"],
                 price=r["price"], area=size, ppm=round(r["price"]/size, 1) if r["price"] and size else None,
                 beds=r["beds"], baths=r["baths"], parking=r["parking"],
                 days=max(0, (end-dt.date.fromisoformat(start)).days),
                 basis=r["basis"] or "first seen by this feed (minimum)", first_seen=r["first_seen"],
                 change=round(100*(h[-1]/h[0]-1), 1) if len(h) > 1 and h[0] else None,
                 status="Removed" if r["removed"] else "Active", dup=None, repeat=None, url=r["url"])
        lat, lon = (r["lat"], r["lon"]) if r["lat"] is not None else centre.get(norm(r["zone"]), (None, None))
        o.update(lat=lat, lon=lon, position=None if lat is None else "listing" if r["lat"] is not None else "zone centre (approximate)")
        out.append(o)
        if o["price"] and size and not r["removed"]:
            groups.setdefault((o["op"], o["type"], o["price"], round(size)), []).append(o)
    n = 0
    for g in groups.values():
        if len(g) > 1:
            n += 1
            for o in g: o["dup"] = n
            for o in sorted(g, key=lambda o: -o["days"])[1:]: o["repeat"] = 1  # keep the one listed longest
    return out

opened = True  # main() turns this off so the page opens once per run

def show():
    global opened
    with LOCK:
        if opened or not HTML_OUT.exists(): return
        opened = True
        print(f"  Opening the map: {HTML_OUT}\n  Reload that page now and then to see new listings.", flush=True)
        webbrowser.open(HTML_OUT.as_uri())

def export(db, quiet=False):
    with LOCK: _export(db, quiet)

last_export = 0.0

def _export(db, quiet):
    global last_export
    if quiet and time.time() - last_export < 60: return  # several sites report progress at once
    last_export = time.time()
    rows = rows_for_export(db)
    if not rows: print("Nothing collected yet."); return
    with open(CSV_OUT, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, rows[0].keys()); w.writeheader(); w.writerows(rows)
    keys = list(rows[0])  # sent as a compressed table: about a tenth of the size of plain text
    sources = []
    notes = {n["source"]: n for n in db.execute("SELECT * FROM status")}
    for name in sorted({r["source"] for r in rows} | set(notes)):
        mine = [r for r in rows if r["source"] == name and r["status"] == "Active"]
        sources.append([name, len(mine), sum(bool(r["price"]) for r in mine), *((notes[name]["message"], notes[name]["at"]) if name in notes else ("", ""))])
    data = json.dumps(dict(s=sources, k=keys, r=[[o[k] for k in keys] for o in rows]), ensure_ascii=False, separators=(",", ":"))
    data = base64.b64encode(gzip.compress(data.encode(), 9)).decode()
    tmp = HTML_OUT.with_name(HTML_OUT.name + ".tmp")  # swap in one step, so a visitor never gets half a page
    tmp.write_text(VIEW.replace("__DATE__", dt.datetime.now(CCS).strftime("%Y-%m-%d %H:%M")).replace("__DATA__", data), encoding="utf-8")
    os.replace(tmp, HTML_OUT)
    if not quiet:
        print(f"{sum(r['status']=='Active' for r in rows)} active listings, {sum(bool(r['price']) for r in rows)} with prices.\nOpen {HTML_OUT}")

VIEW = r"""<!DOCTYPE html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Caracas listings</title>
<style>
:root{--b:#fff;--t:#1c2326;--m:#5d686d;--l:#d9dfe1;--h:#f2f5f5;--a:#006a5b;color-scheme:light dark}
@media(prefers-color-scheme:dark){:root{--b:#14191b;--t:#e6ebec;--m:#9aa6aa;--l:#313a3d;--h:#1e2527;--a:#5cc9b5}}
*{box-sizing:border-box}body{margin:0;padding:20px;background:var(--b);color:var(--t);font:14px system-ui,sans-serif}
h1{font-size:22px;margin:0 0 4px}p{color:var(--m);margin:0 0 14px}
.f{display:flex;flex-wrap:wrap;gap:10px;margin-bottom:12px;align-items:end}.f label{font-size:12px;color:var(--m);display:grid;gap:3px}
.f label.k{display:flex;align-items:center;gap:6px;padding:8px 0;font-size:14px;color:var(--t)}
input,select,button{font:inherit;color:var(--t);background:var(--b);border:1px solid var(--l);border-radius:5px;padding:6px 8px}
input[type=number]{width:105px}#w{overflow:auto;max-height:75vh;border:1px solid var(--l)}
#map{height:62vh;min-height:380px;border:1px solid var(--l);margin-bottom:8px;background:var(--h)}
#lg{display:flex;flex-wrap:wrap;gap:4px 16px;color:var(--m);margin-bottom:16px;font-size:13px}#lg i{display:inline-block;width:11px;height:11px;border-radius:50%;margin-right:5px}
.maplibregl-popup-content{color:#1c2326;max-height:300px;overflow:auto;font:13px system-ui,sans-serif;padding:12px 26px 12px 14px}
.maplibregl-popup-content div+div{border-top:1px solid #d9dfe1;margin-top:8px;padding-top:8px}.maplibregl-popup-content a{color:#006a5b}.maplibregl-popup-content b{font-size:15px}
table{border-collapse:collapse;width:100%}th,td{padding:7px 10px;text-align:left;white-space:nowrap;border-bottom:1px solid var(--l)}
th{position:sticky;top:0;background:var(--h);padding:0}th button{border:0;background:none;font-weight:600;width:100%;text-align:inherit;cursor:pointer;padding:8px 10px}
.n{text-align:right;font-variant-numeric:tabular-nums}a{color:var(--a)}#p{margin-top:12px;display:flex;gap:10px;align-items:center}
#sl{margin:0 0 14px;padding-left:20px;line-height:1.6}#sl .bad{color:#c4302b;font-weight:600}@media(prefers-color-scheme:dark){#sl .bad{color:#ff8f86}}summary{cursor:pointer;margin-bottom:10px;font-weight:600}.ph{display:none!important}
@media(max-width:720px){body{padding:12px}input,select,button{font-size:16px;min-height:42px}.f label{flex:1 1 42%}.f input,.f select{width:100%}.f .k input{width:20px;min-height:20px}.f label.k{flex:1 1 100%}
#map{height:58vh;min-height:300px;margin-left:-12px;margin-right:-12px;border-width:1px 0}.ph{display:grid!important}button.ph{display:block!important}
#w{border:0;max-height:none;overflow:visible}thead{display:none}table,tbody{display:block}tr{display:grid;grid-template-columns:1fr 1fr;gap:4px 12px;border-bottom:1px solid var(--l);padding:12px 0}
td{padding:0;border:0;white-space:normal;text-align:left!important}td::before{content:attr(data-l)" ";color:var(--m);font-size:12px}td.e{display:none}td[data-k=price]{grid-column:1/-1;order:-1;font-size:18px;font-weight:600}td[data-k=price]::before{content:"$"!important;font-size:18px;color:inherit}td[data-k=zone]{grid-column:1/-1;order:-1}td[data-k=code] a{display:inline-block;padding:6px 0}}
</style><h1>Caracas listings</h1><p>Updated __DATE__. <b id="c">Loading listings…</b><noscript><b>This browser is blocking the page's script. In Brave, click the lion icon and allow scripts for this address.</b></noscript> Days marked ~ are estimates from photos, list dates or listing numbers; ≥ means the feed only knows when it first saw the listing.</p>
<details id="so"><summary>Sources</summary><ul id="sl"></ul></details><details id="fd" open><summary>Filters</summary><div id="f" class="f"></div></details><div class="f"><label>Color map by<select id="by"><option value="ppm">USD / m²</option><option value="days">Days on market</option><option value="price">Price</option></select></label><label class="ph">Sort list by<select id="sb"></select></label><button id="sd" class="ph">Reverse order</button><label class="k"><input type="checkbox" id="in"> Table shows only the map area</label><label class="k"><input type="checkbox" id="nd"> Hide possible duplicates</label><button id="z">Fit map to results</button></div>
<div id="map"></div><div id="lg"></div>
<div id="w"><table><thead><tr id="h"></tr></thead><tbody id="b"></tbody></table></div>
<div id="p"><button id="prev">Previous</button><span id="pg"></span><button id="next">Next</button></div>
<script type="application/octet-stream" id="data">__DATA__</script>
<script>window.onerror=m=>{document.getElementById("c").textContent="Something went wrong: "+m};window.onunhandledrejection=e=>window.onerror(e.reason&&e.reason.message||e.reason)</script>
<script type="module">
const $=i=>document.getElementById(i);
const raw=Uint8Array.from(atob($("data").textContent),x=>x.charCodeAt(0));
if(!window.DecompressionStream)throw new Error("this browser is too old; please update it.");
const T0=await new Response(new Blob([raw]).stream().pipeThrough(new DecompressionStream("gzip"))).json(),D=T0.r.map(v=>Object.fromEntries(T0.k.map((k,i)=>[k,v[i]])));
const C=[["days","Days on market",1],["op","Sale / rent"],["type","Type"],["zone","Zone"],["price","Price USD",1],["area","Area m²",1],["ppm","USD / m²",1],["beds","Beds",1],["baths","Baths",1],["parking","Parking",1],["change","Price change %",1],["dup","Possible duplicate",1],["source","Source"],["code","Listing"]];
let S="days",A=1,P=0,map=null,ready=false,pop=null;const N=200,F={},RAMP=["#2c7bb6","#5ab4ac","#e3c04b","#ee8a3c","#c4302b"],GREY="#8b9599";
const num=x=>x==null?"–":x.toLocaleString("en"),dayText=r=>("pl".includes(r.basis[0])?"~":r.basis[0]=="f"?"≥":"")+num(r.days),safe=u=>/^https:/.test(u)?u:"#";
const el=(t,x)=>{const e=document.createElement(t);if(x!=null)e.textContent=x;return e};
function add(k,l,o){const e=el("label",l);let i;if(o){i=el("select");["All",...o].forEach(x=>i.add(new Option(x)))}else{i=el("input");i.type=k=="zone"?"search":"number"}i.oninput=()=>{P=0;draw()};e.append(i);$("f").append(e);F[k]=i}
const U=k=>[...new Set(D.map(r=>r[k]).filter(Boolean))].sort();
add("op","Sale / rent",["Sale","Rent"]);F.op.value="Sale";add("type","Type",U("type"));add("zone","Zone contains");add("pmin","Min price");add("pmax","Max price");add("amin","Min m²");add("amax","Max m²");add("dmin","Min days");add("dmax","Max days");add("beds","Min beds");add("source","Source",U("source"));add("status","Status",["Active","Removed"]);F.status.value="Active";
C.forEach(([k,l,n])=>{const t=el("th"),b=el("button");if(n)t.className="n";b.onclick=()=>{A=S==k?-A:1;S=k;P=0;table()};t.append(b);t.k=k;t.l=l;$("h").append(t)});
const norm=s=>(s||"").normalize("NFD").replace(/[\u0300-\u036f]/g,"").toLowerCase();
let R=[];
function draw(){const v=k=>F[k].value,lo=(k,x)=>v(k)===""||(x!=null&&x>=+v(k)),hi=(k,x)=>v(k)===""||(x!=null&&x<=+v(k)),z=norm(v("zone"));
R=D.filter(r=>["op","type","source","status"].every(k=>v(k)=="All"||r[k]==v(k))&&norm(r.zone).includes(z)&&!(r.repeat&&$("nd").checked)&&lo("pmin",r.price)&&hi("pmax",r.price)&&lo("amin",r.area)&&hi("amax",r.area)&&lo("dmin",r.days)&&hi("dmax",r.days)&&lo("beds",r.beds));
points();table()}
function table(){let T=R;if($("in").checked&&map){const b=map.getBounds();T=R.filter(r=>r.lat!=null&&b.contains([r.lon,r.lat]))}
T=[...T].sort((a,b)=>{const x=a[S],y=b[S];if(x==null)return y==null?0:1;if(y==null)return -1;return A*(typeof x=="number"?x-y:x.localeCompare(y,"es"))});
const M=Math.max(1,Math.ceil(T.length/N));P=Math.min(P,M-1);$("c").textContent=`${num(R.length)} listings match, ${num(R.filter(r=>r.lat!=null).length)} on the map.`;$("pg").textContent=`${num(T.length)} in table · page ${P+1} of ${M}`;$("prev").disabled=!P;$("next").disabled=P>=M-1;
$("sb").value=S;for(const t of $("h").children){t.firstChild.textContent=t.l+(t.k==S?(A>0?" ▲":" ▼"):"");t.ariaSort=t.k==S?(A>0?"ascending":"descending"):"none"}
$("b").replaceChildren(...T.slice(P*N,P*N+N).map(r=>{const t=el("tr");C.forEach(([k,l,n])=>{const d=t.insertCell(),x=r[k];d.className=(n?"n":"")+(x==null?" e":"");d.dataset.k=k;d.dataset.l=l;if(k=="code")d.append(link(r,x));else if(k=="days"){d.textContent=dayText(r);d.title=r.basis}else d.textContent=typeof x=="number"?num(x):x??"–"});return t}))}
function link(r,x){const a=el("a",x);a.href=safe(r.url);a.target="_blank";a.rel="noopener";return a}
function points(){const k=$("by").value,vals=R.filter(r=>r.lat!=null&&r[k]!=null).map(r=>r[k]).sort((a,b)=>a-b);
const cuts=[...new Set([.2,.4,.6,.8].map(q=>vals[Math.floor(q*vals.length)]).filter(x=>x!=null&&x>vals[0]))],cols=cuts.length==4?RAMP:RAMP.slice(0,cuts.length+1);
const colour=x=>x==null?GREY:cols[cuts.filter(c=>x>=c).length];
const u=k=="days"?" days":"",pre=k=="days"?"":"$",items=!vals.length?[]:cols.map((c,i)=>[c,!cuts.length?"All values":i==0?`Under ${pre}${num(cuts[0])}${u}`:i==cuts.length?`${pre}${num(cuts[i-1])}${u} or more`:`${pre}${num(cuts[i-1])} to ${num(cuts[i])}${u}`]);
$("lg").replaceChildren(...[...items,[GREY,"Not known yet"]].map(([c,l])=>{const s=el("span"),i=el("i");i.style.background=c;s.append(i,l);return s}),el("span","Faded = approximate, placed at the zone's center"));
if(!ready)return;if(pop)pop.remove();
map.getSource("s").setData({type:"FeatureCollection",features:R.flatMap(r=>r.lat==null?[]:[{type:"Feature",geometry:{type:"Point",coordinates:[r.lon,r.lat]},properties:{i:r.i,c:colour(r[k]),o:r.position=="listing"?.95:.45}}])})}
function show(at,ids){if(pop)pop.remove();const box=el("section"),L=[...new Set(ids)].map(i=>D[i]).sort((a,b)=>(a.price??1e15)-(b.price??1e15));
if(L.length>1)box.append(el("div",`${num(L.length)} listings at this point`+(L.length>50?", first 50 shown":"")));
L.slice(0,50).forEach(r=>{const d=el("div");d.append(el("b",r.price?"$"+num(r.price)+(r.op=="Rent"?" / month":""):"Price not known yet"),el("br"),`${r.type} · ${r.zone??""}`,el("br"),[r.area&&num(r.area)+" m²",r.ppm&&"$"+num(r.ppm)+"/m²",r.beds&&r.beds+" bed",r.baths&&r.baths+" bath"].filter(Boolean).join(" · "),el("br"),dayText(r)+" days on market",r.change!=null?` · price ${r.change>0?"+":""}${r.change}%`:"",el("br"),link(r,`${r.source} ${r.code}`));if(r.position!="listing")d.append(el("br"),"Approximate location");else{const g=el("a","Open in Google Maps");g.href=`https://www.google.com/maps/search/?api=1&query=${r.lat},${r.lon}`;g.target="_blank";g.rel="noopener";d.append(" · ",g)}box.append(d)});
pop=new maplibregl.Popup({maxWidth:"300px"}).setLngLat(at).setDOMContent(box).addTo(map)}
function fit(){const p=R.filter(r=>r.lat!=null);if(!map||!p.length)return;const b=new maplibregl.LngLatBounds();p.forEach(r=>b.extend([r.lon,r.lat]));map.fitBounds(b,{padding:45,maxZoom:15,duration:500})}
T0.s.forEach(([n,a,p,m,t])=>{const li=el("li",`${n}: ${num(a)} listings, ${num(p)} with prices. ${m}${t?" ("+t+")":""}`);if(m.startsWith("Problem"))li.className="bad";$("sl").append(li)});
{const n=T0.s.filter(x=>x[3].startsWith("Problem")).length;if(n){$("so").open=true;$("so").firstElementChild.textContent=`Sources (${n} with a problem)`}}
D.forEach((r,i)=>r.i=i);C.forEach(([k,l])=>$("sb").add(new Option(l,k)));if(matchMedia("(max-width:720px)").matches)$("fd").open=false;
$("sb").onchange=()=>{S=$("sb").value;A=1;P=0;table()};$("sd").onclick=()=>{A=-A;P=0;table()};
function noMap(){map=null;$("map").style.cssText="height:auto;min-height:0;padding:14px";$("map").textContent="The map could not load: it needs internet access and WebGL, and a content blocker can stop it. The table below still works."}
function startMap(){try{
map=new maplibregl.Map({container:"map",style:window.TEST_STYLE||"https://tiles.openfreemap.org/styles/liberty",center:[-66.87,10.47],zoom:11});
map.addControl(new maplibregl.NavigationControl({showCompass:false}));map.addControl(new maplibregl.ScaleControl());
map.on("load",()=>{map.addSource("s",{type:"geojson",data:{type:"FeatureCollection",features:[]},cluster:true,clusterRadius:42,clusterMaxZoom:22});
map.addLayer({id:"cl",type:"circle",source:"s",filter:["has","point_count"],paint:{"circle-color":"#34494f","circle-opacity":.88,"circle-stroke-color":"#fff","circle-stroke-width":1.5,"circle-radius":["step",["get","point_count"],14,20,18,100,23,500,29]}});
map.addLayer({id:"pt",type:"circle",source:"s",filter:["!",["has","point_count"]],paint:{"circle-color":["get","c"],"circle-opacity":["get","o"],"circle-radius":7,"circle-stroke-color":"#fff","circle-stroke-width":1.5}});
map.addLayer({id:"ct",type:"symbol",source:"s",filter:["has","point_count"],layout:{"text-field":["get","point_count_abbreviated"],"text-font":["Noto Sans Bold"],"text-size":12,"text-allow-overlap":true},paint:{"text-color":"#fff"}});
map.on("click","pt",e=>show(e.features[0].geometry.coordinates,[e.features[0].properties.i]));
map.on("click","cl",async e=>{const f=e.features[0],s=map.getSource("s"),L=await s.getClusterLeaves(f.properties.cluster_id,f.properties.point_count,0),at=L[0].geometry.coordinates;
const near=L.every(x=>Math.hypot(x.geometry.coordinates[0]-at[0],x.geometry.coordinates[1]-at[1])<.0002);
if(near||map.getZoom()>=18)show(f.geometry.coordinates,L.map(x=>x.properties.i));else{const b=new maplibregl.LngLatBounds();L.forEach(x=>b.extend(x.geometry.coordinates));map.fitBounds(b,{padding:70,maxZoom:18})}});
for(const l of ["pt","cl"]){map.on("mouseenter",l,()=>map.getCanvas().style.cursor="pointer");map.on("mouseleave",l,()=>map.getCanvas().style.cursor="")}
ready=true;points();fit()});
map.on("moveend",()=>{if($("in").checked){P=0;table()}});
}catch(e){noMap()}}
$("by").onchange=points;$("in").onchange=()=>{P=0;table()};$("nd").onchange=()=>{P=0;draw()};$("z").onclick=fit;$("prev").onclick=()=>{P--;table()};$("next").onclick=()=>{P++;table()};draw();
Object.defineProperties(window,{R:{get:()=>R},map:{get:()=>map}});
const base="https://cdn.jsdelivr.net/npm/maplibre-gl@5.24.2/dist/maplibre-gl",css=el("link"),js=el("script");
css.rel="stylesheet";css.href=base+".css";js.src=base+".js";js.onload=startMap;js.onerror=noMap;document.head.append(css,js);
</script></html>"""


def check():
    """0 if every site answers, 1 if only some do, 2 if none does."""
    bad = tried = 0
    for name, base, path, count in (
            ("Century 21", C21, "/v/resultados/operacion_venta", lambda p: len(c21_page(p)[2])),
            ("Rent-A-House", RAH, "/sitemap-rentahouse.com.ve-property-details.xml", lambda p: len(rah_sitemap(p))),
            ("RE/MAX", RMX, "/inmuebles/apartamento/venta?ubi=Caracas&latitud=10.4828&longitud=-66.9465", lambda p: len(remax_page(p)[2])),
            *((n, u, "/s/apartamento/ventas", lambda p: len(wasi_page(p, "")[1])) for n, u in WASI.items()),
            ("Mi Casa Internacional", MCI, "/wp-sitemap-posts-property-1.xml", lambda p: len(micasa_links(p)))):
        tried += 1
        try:
            n = count(Site(base, 3, None).get(base + path))
            print(f"{name}: {'OK' if n else 'answered, but no Caracas listings found'} ({n} in the test page)"); bad += not n
        except (Blocked, urllib.error.URLError, TimeoutError, ConnectionError) as e:
            print(f"{name}: NOT AVAILABLE from here ({e})"); bad += 1
    return 2 if bad == tried else int(bad > 0)

def backup(db, folder):
    """One copy per weekday, so a week of history can be recovered."""
    folder.mkdir(exist_ok=True)
    copy = sqlite3.connect(folder / f"caracas-{TODAY.isoweekday()}.db"); db.backup(copy); copy.close()

def main():
    ap = argparse.ArgumentParser(description="Collect Caracas property listings.")
    ap.add_argument("--export", action="store_true", help="only rebuild the viewer and CSV")
    ap.add_argument("--minutes", type=float, help="stop after this many minutes")
    ap.add_argument("--rah-pages", type=int, default=250, help="most Rent-A-House pages to read per day")
    ap.add_argument("--no-open", action="store_true", help="do not open the map in the browser")
    ap.add_argument("--check", action="store_true", help="test whether both sites answer from this computer")
    ap.add_argument("--data", type=Path, help="folder for the database and CSV")
    ap.add_argument("--web", type=Path, help="folder for the map page, written as index.html")
    a = ap.parse_args()
    if a.check: sys.exit(check())
    global opened, DB, CSV_OUT, HTML_OUT
    if a.data: DB, CSV_OUT, HTML_OUT = a.data/DB.name, a.data/CSV_OUT.name, a.data/HTML_OUT.name
    if a.web: HTML_OUT = a.web/"index.html"
    opened = a.no_open or bool(a.web)
    db = connect(DB)
    if a.data and not a.export: backup(db, a.data/"backup")
    deadline = time.time() + a.minutes*60 if a.minutes else None
    failed = []
    def work(name, job):  # one thread and one database connection per site
        own = connect(DB)
        try: job(own)
        except Blocked as e: note(own, name, f"Problem: {e}")
        except TimeUp: pass
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e: note(own, name, f"Problem: could not reach the site ({e})")
        except Exception as e: failed.append(name); traceback.print_exc(); own.rollback(); note(own, name, f"Problem: {type(e).__name__}: {e}")
        finally: own.commit(); own.close()
    if not a.export:
        jobs = {"RE/MAX": lambda d: collect_remax(d, deadline), "Century 21": lambda d: collect_c21(d, deadline),
                "Rent-A-House": lambda d: collect_rah(d, deadline, a.rah_pages), "MLS Caracas": lambda d: collect_wasi(d, deadline), "Mi Casa Internacional": lambda d: collect_micasa(d, deadline)}
        threads = [threading.Thread(target=work, args=j) for j in jobs.items()]
        try:
            for t in threads: t.start()
            for t in threads:
                while t.is_alive(): t.join(0.5)
        except KeyboardInterrupt:
            print("\nStopping..."); STOP.set()
            for t in threads:
                if t.ident: t.join()
            print("Stopped; run again to continue.")
        if deadline and time.time() > deadline: print("Time limit reached; run again to continue.")
    db.commit(); export(db); show()
    if failed: sys.exit(1)

if __name__ == "__main__":
    main()
