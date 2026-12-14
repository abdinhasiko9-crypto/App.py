import argparse
import asyncio
import json
import logging
import os
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote_plus, urlparse

import httpx
import qrcode
from bs4 import BeautifulSoup
from jinja2 import Environment, FileSystemLoader, select_autoescape

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "businesses.db"
TEMPLATES_DIR = BASE_DIR / "templates"
GENERATED_DIR = BASE_DIR / "generated_sites"

GENERATED_DIR.mkdir(parents=True, exist_ok=True)
TEMPLATES_DIR.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s]: %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("gen")

DISCOVERY_LIMIT = max(1, int(os.getenv("HOURLY_DISCOVERY_LIMIT", "5")))
GENERATION_LIMIT = max(1, int(os.getenv("HOURLY_GENERATION_LIMIT", "5")))

CITIES = ["Upplands Väsby", "Sollentuna", "Täby", "Vallentuna", "Stockholm", "Solna", "Sundbyberg"]
CATEGORIES = [
    {"label": "Barbershop", "osm_key": "shop", "osm_val": "hairdresser"},
    {"label": "Frisörsalong", "osm_key": "shop", "osm_val": "hairdresser"},
    {"label": "Skönhetssalong", "osm_key": "shop", "osm_val": "beauty"},
    {"label": "Nagelsalong", "osm_key": "shop", "osm_val": "beauty"},
    {"label": "Pizzeria", "osm_key": "amenity", "osm_val": "restaurant"},
    {"label": "Restaurang", "osm_key": "amenity", "osm_val": "restaurant"},
    {"label": "Café", "osm_key": "amenity", "osm_val": "cafe"},
    {"label": "Bilverkstad", "osm_key": "shop", "osm_val": "car_repair"},
    {"label": "Lokal butik", "osm_key": "shop", "osm_val": "convenience"},
]
OVERPASS_URLS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
]


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def slugify(text: str) -> str:
    s = text.lower().strip()
    for a, b in (("å", "a"), ("ä", "a"), ("ö", "o"), ("é", "e"), ("ü", "u")):
        s = s.replace(a, b)
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-") or "foretag"


def norm_phone(phone: Optional[str]) -> str:
    if not phone or phone.lower() == "unknown":
        return ""
    digits = re.sub(r"\D+", "", phone)
    if digits.startswith("0046"):
        digits = "46" + digits[4:]
    elif digits.startswith("0") and len(digits) >= 8:
        digits = "46" + digits[1:]
    return digits


def tel_href(phone: Optional[str]) -> str:
    d = norm_phone(phone)
    return f"+{d}" if d else ""


def norm_domain(url: Optional[str]) -> str:
    if not url or url.lower() == "unknown":
        return ""
    raw = url.strip()
    if not raw.startswith(("http://", "https://")):
        raw = "https://" + raw
    try:
        host = urlparse(raw).netloc.lower().strip()
        return host[4:] if host.startswith("www.") else host
    except Exception:
        return ""


def clean(val: Optional[str], default: str = "unknown") -> str:
    if val is None:
        return default
    s = str(val).strip()
    return s if s else default


def pick_type(category: str, name: str = "") -> str:
    t = f"{category} {name}".lower()
    if any(k in t for k in ("restaurang", "restaurant", "pizzeria", "pizza", "café", "cafe", "sushi", "kebab", "takeaway", "grill")):
        return "QR"
    if any(k in t for k in ("barber", "frisör", "hair", "skönhet", "beauty", "nagel", "nail", "spa", "salong")):
        return "PREMIUM"
    return "BASIC"


class DB:
    def __init__(self, path: Path = DB_PATH) -> None:
        self.path = path
        with sqlite3.connect(self.path) as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS businesses (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    external_id TEXT,
                    business_name TEXT NOT NULL,
                    category TEXT NOT NULL,
                    address TEXT NOT NULL DEFAULT 'unknown',
                    postal_code TEXT NOT NULL DEFAULT 'unknown',
                    city TEXT NOT NULL DEFAULT 'unknown',
                    phone_number TEXT NOT NULL DEFAULT 'unknown',
                    norm_phone TEXT NOT NULL DEFAULT '',
                    website_url TEXT NOT NULL DEFAULT 'unknown',
                    norm_domain TEXT NOT NULL DEFAULT '',
                    opening_hours TEXT NOT NULL DEFAULT 'unknown',
                    website_quality TEXT NOT NULL DEFAULT 'unverified',
                    website_type TEXT NOT NULL DEFAULT 'BASIC',
                    generation_status TEXT NOT NULL DEFAULT 'pending',
                    generated_site_path TEXT NOT NULL DEFAULT '',
                    date_discovered TEXT NOT NULL,
                    last_verified_date TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS state (
                    k TEXT PRIMARY KEY,
                    v TEXT NOT NULL
                );
                """
            )

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        return conn

    def get_state(self, k: str, default: str = "0") -> str:
        with self.connect() as conn:
            row = conn.execute("SELECT v FROM state WHERE k = ?", (k,)).fetchone()
            return row["v"] if row else default

    def set_state(self, k: str, v: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO state (k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v",
                (k, v),
            )

    def add_if_new(self, item: Dict[str, Any]) -> bool:
        name = clean(item.get("business_name"), "")
        if not name:
            return False
        ext_id = clean(item.get("external_id"), "")
        city = clean(item.get("city"), "unknown")
        phone = clean(item.get("phone_number"), "unknown")
        site = clean(item.get("website_url"), "unknown")
        np = norm_phone(phone)
        nd = norm_domain(site)
        ts = now_iso()

        with self.connect() as conn:
            for sql, params in [
                ("SELECT id FROM businesses WHERE external_id = ? AND external_id != ''", (ext_id,)),
                ("SELECT id FROM businesses WHERE norm_phone = ? AND norm_phone != ''", (np,)),
                ("SELECT id FROM businesses WHERE norm_domain = ? AND norm_domain != ''", (nd,)),
                ("SELECT id FROM businesses WHERE LOWER(business_name) = LOWER(?) AND LOWER(city) = LOWER(?)", (name, city)),
            ]:
                if conn.execute(sql, params).fetchone():
                    return False

            conn.execute(
                """
                INSERT INTO businesses (
                    external_id, business_name, category, address, postal_code, city,
                    phone_number, norm_phone, website_url, norm_domain, opening_hours,
                    website_type, date_discovered, last_verified_date
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ext_id,
                    name,
                    clean(item.get("category"), "Lokal butik"),
                    clean(item.get("address")),
                    clean(item.get("postal_code")),
                    city,
                    phone,
                    np,
                    site,
                    nd,
                    clean(item.get("opening_hours")),
                    pick_type(clean(item.get("category"), "Lokal butik"), name),
                    ts,
                    ts,
                ),
            )
            return True


def ensure_templates() -> None:
    files = {
        "premium": {
            "index.html": """<!DOCTYPE html>
<html lang="sv">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{{ business_name }} | {{ category }} i {{ city }}</title>
  <meta name="description" content="{{ business_name }} – {{ category }} i {{ city }}." />
  <link rel="stylesheet" href="styles.css" />
</head>
<body>
  <header class="hdr"><div class="wrap"><strong>{{ business_name }}</strong> · {{ city }}</div></header>
  <main class="wrap">
    <section class="hero">
      <p class="tag">{{ category }} · {{ city }}</p>
      <h1>{{ business_name }}</h1>
      <p>Kontakt, öppettider och vägbeskrivning för {{ business_name }} i {{ city }}.</p>
      <div class="btns">
        {% if tel_href %}<a class="btn main" href="tel:{{ tel_href }}">Ring {{ phone_number }}</a>{% endif %}
        <a class="btn alt" href="{{ maps_url }}" target="_blank" rel="noopener noreferrer">Google Maps</a>
      </div>
    </section>
    <section class="box">
      <h2>Bildplats – Salong &amp; Behandlingar</h2>
      <p>Lägg in riktiga foton från verksamheten här.</p>
    </section>
    <section class="box">
      <h2>Öppettider &amp; Kontakt</h2>
      <p><strong>Adress:</strong> {{ address_display }}</p>
      <p><strong>Öppettider:</strong> {{ opening_hours if has_hours else "Ej bekräftade ännu – kontakta oss direkt." }}</p>
      <p><strong>Telefon:</strong> {{ phone_number if has_phone else "Ej angivet" }}</p>
    </section>
  </main>
  <script src="script.js" defer></script>
</body>
</html>""",
            "styles.css": """body{margin:0;font-family:system-ui,sans-serif;background:#faf6f0;color:#1e1b18;line-height:1.6}
.wrap{width:min(900px,92%);margin:0 auto}
.hdr{border-bottom:1px solid #dfd5c7;padding:1rem 0;background:#fff}
.hero{padding:2.5rem 0}
.tag{color:#7a1c24;font-weight:700;text-transform:uppercase;font-size:.85rem}
.btns{display:flex;gap:.75rem;flex-wrap:wrap;margin-top:1rem}
.btn{display:inline-flex;align-items:center;min-height:44px;padding:.7rem 1.2rem;border-radius:8px;text-decoration:none;font-weight:700}
.main{background:#7a1c24;color:#fff}.alt{background:#fff;color:#1e1b18;border:1px solid #dfd5c7}
.box{background:#fff;border:1px solid #dfd5c7;border-radius:10px;padding:1.25rem;margin-bottom:1rem}""",
            "script.js": """document.addEventListener("DOMContentLoaded", () => {});""",
        },
        "basic": {
            "index.html": """<!DOCTYPE html>
<html lang="sv">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{{ business_name }} – {{ category }} i {{ city }}</title>
  <meta name="description" content="{{ business_name }} i {{ city }} – {{ category }}." />
  <link rel="stylesheet" href="styles.css" />
</head>
<body>
  <header class="hdr"><div class="wrap"><strong>{{ business_name }}</strong></div></header>
  <main class="wrap">
    <section class="hero">
      <p class="tag">{{ category }} · {{ city }}</p>
      <h1>{{ business_name }}</h1>
      <div class="btns">
        {% if tel_href %}<a class="btn main" href="tel:{{ tel_href }}">Ring {{ phone_number }}</a>{% endif %}
        <a class="btn alt" href="{{ maps_url }}" target="_blank" rel="noopener noreferrer">Visa karta</a>
      </div>
    </section>
    <section class="box">
      <h2>Kontakt &amp; Öppettider</h2>
      <p><strong>Adress:</strong> {{ address_display }}</p>
      <p><strong>Öppettider:</strong> {{ opening_hours if has_hours else "Kontakta oss för aktuella öppettider." }}</p>
      <p><strong>Telefon:</strong> {{ phone_number if has_phone else "Ej angivet" }}</p>
    </section>
  </main>
  <script src="script.js" defer></script>
</body>
</html>""",
            "styles.css": """body{margin:0;font-family:system-ui,sans-serif;background:#fff;color:#111827;line-height:1.6}
.wrap{width:min(900px,92%);margin:0 auto}
.hdr{border-bottom:1px solid #d1d5db;padding:1rem 0}
.hero{padding:2.5rem 0;background:#f4f6f8;margin:1rem 0;border-radius:8px;padding-inline:1.5rem}
.tag{color:#0f4c81;font-weight:700;font-size:.85rem}
.btns{display:flex;gap:.75rem;flex-wrap:wrap;margin-top:1rem}
.btn{display:inline-flex;align-items:center;min-height:44px;padding:.7rem 1.2rem;border-radius:6px;text-decoration:none;font-weight:700}
.main{background:#0f4c81;color:#fff}.alt{background:#fff;color:#111827;border:1px solid #d1d5db}
.box{border:1px solid #d1d5db;border-radius:8px;padding:1.25rem;margin-bottom:1rem}""",
            "script.js": """document.addEventListener("DOMContentLoaded", () => {});""",
        },
        "qr": {
            "index.html": """<!DOCTYPE html>
<html lang="sv">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{{ business_name }} – Meny | {{ city }}</title>
  <meta name="description" content="Meny och kontakt för {{ business_name }} i {{ city }}." />
  <link rel="stylesheet" href="styles.css" />
</head>
<body>
  <header class="hdr"><div class="wrap"><h1>{{ business_name }}</h1><p>{{ category }} · {{ city }}</p></div></header>
  <main class="wrap">
    <section class="box">
      <h2>Meny (redigerbar struktur)</h2>
      <p>Fyll i verifierade rätter och priser från {{ business_name }}.</p>
      <p><strong>Öppettider:</strong> {{ opening_hours if has_hours else "Ej bekräftade ännu." }}</p>
      <p><strong>Adress:</strong> {{ address_display }}</p>
      {% if tel_href %}<p><a class="btn" href="tel:{{ tel_href }}">Ring {{ phone_number }}</a></p>{% endif %}
    </section>
    <section class="box center">
      <h2>QR-kod</h2>
      <img src="qr/menu-qr.png" alt="QR-kod för {{ business_name }}" width="160" height="160" />
      <p><a href="qr/print-qr.html">Utskriftsvänlig QR-skylt</a></p>
    </section>
  </main>
  <script src="script.js" defer></script>
</body>
</html>""",
            "styles.css": """body{margin:0;font-family:system-ui,sans-serif;background:#fffdf9;color:#1c1917;line-height:1.55}
.wrap{width:min(820px,92%);margin:0 auto}
.hdr{background:#fef3c7;border-bottom:1px solid #e7e5e4;padding:1.5rem 0;margin-bottom:1.25rem}
.box{background:#fff;border:1px solid #e7e5e4;border-radius:10px;padding:1.25rem;margin-bottom:1rem}
.center{text-align:center}
.btn{display:inline-flex;align-items:center;min-height:44px;padding:.65rem 1.1rem;background:#b45309;color:#fff;border-radius:8px;text-decoration:none;font-weight:700}""",
            "script.js": """document.addEventListener("DOMContentLoaded", () => {});""",
        },
    }
    for kind, pages in files.items():
        d = TEMPLATES_DIR / kind
        d.mkdir(parents=True, exist_ok=True)
        for fname, content in pages.items():
            p = d / fname
            if not p.exists():
                p.write_text(content, encoding="utf-8")


async def discover(db: DB, limit: int) -> int:
    idx = int(db.get_state("cursor", "0"))
    city = CITIES[idx % len(CITIES)]
    cat = CATEGORIES[(idx // len(CITIES)) % len(CATEGORIES)]
    db.set_state("cursor", str(idx + 1))

    query = f"""
    [out:json][timeout:18];
    area["name"="{city}"]["admin_level"~"6|7|8|9|10"]->.a;
    (
      node["{cat['osm_key']}"="{cat['osm_val']}"](area.a);
      way["{cat['osm_key']}"="{cat['osm_val']}"](area.a);
    );
    out center tags 30;
    """
    elements: List[Dict[str, Any]] = []
    async with httpx.AsyncClient(timeout=20.0) as client:
        for url in OVERPASS_URLS:
            try:
                r = await client.post(url, data={"data": query})
                if r.status_code == 200:
                    elements = r.json().get("elements", [])
                    break
            except Exception as e:
                logger.warning("Overpass %s: %s", url, e)

    added = 0
    for el in elements:
        if added >= limit:
            break
        tags = el.get("tags", {})
        name = clean(tags.get("name"), "")
        if not name:
            continue
        street = clean(tags.get("addr:street"), "")
        num = clean(tags.get("addr:housenumber"), "")
        addr = f"{street} {num}".strip() if street else "unknown"
        ok = db.add_if_new(
            {
                "external_id": f"osm:{el.get('type','node')}:{el.get('id','')}",
                "business_name": name,
                "category": cat["label"],
                "address": addr,
                "postal_code": clean(tags.get("addr:postcode")),
                "city": clean(tags.get("addr:city"), city),
                "phone_number": tags.get("phone") or tags.get("contact:phone") or "unknown",
                "website_url": tags.get("website") or tags.get("contact:website") or "unknown",
                "opening_hours": tags.get("opening_hours") or "unknown",
            }
        )
        if ok:
            added += 1
    logger.info("Hittade %s nya företag i %s (%s).", added, city, cat["label"])
    return added


async def verify_and_generate(db: DB, limit: int) -> int:
    ensure_templates()
    env = Environment(loader=FileSystemLoader(str(TEMPLATES_DIR)), autoescape=True)
    generated = 0

    with db.connect() as conn:
        rows = conn.execute(
            "SELECT * FROM businesses WHERE generation_status = 'pending' ORDER BY id ASC LIMIT ?",
            (limit,),
        ).fetchall()

    async with httpx.AsyncClient(timeout=12.0, follow_redirects=True) as client:
        for biz in rows:
            site = biz["website_url"]
            quality = "no_website"
            if site and site != "unknown":
                target = site if site.startswith(("http://", "https://")) else f"https://{site}"
                try:
                    resp = await client.get(target)
                    if resp.status_code >= 400:
                        quality = "unreachable_website"
                    else:
                        soup = BeautifulSoup(resp.text, "html.parser")
                        has_vp = soup.find("meta", attrs={"name": re.compile("viewport", re.I)}) is not None
                        quality = "strong_website" if has_vp and len(soup.get_text(" ", strip=True)) > 200 else "weak_website"
                except Exception:
                    quality = "unreachable_website"

            with db.connect() as conn:
                conn.execute(
                    "UPDATE businesses SET website_quality = ?, last_verified_date = ? WHERE id = ?",
                    (quality, now_iso(), biz["id"]),
                )

            if quality == "strong_website":
                continue

            w_type = biz["website_type"] if biz["website_type"] in ("PREMIUM", "BASIC", "QR") else "BASIC"
            out_dir = GENERATED_DIR / slugify(biz["city"]) / slugify(biz["business_name"])
            (out_dir / "qr").mkdir(parents=True, exist_ok=True)

            addr_parts = [p for p in (biz["address"], biz["postal_code"], biz["city"]) if p and p != "unknown"]
            addr_display = ", ".join(addr_parts) if addr_parts else biz["city"]
            maps_url = f"https://www.google.com/maps/search/?api=1&query={quote_plus(biz['business_name'] + ' ' + addr_display)}"
            thref = tel_href(biz["phone_number"])

            ctx = {
                "business_name": biz["business_name"],
                "category": biz["category"],
                "city": biz["city"],
                "address_display": addr_display,
                "phone_number": biz["phone_number"],
                "has_phone": bool(thref),
                "tel_href": thref,
                "opening_hours": biz["opening_hours"],
                "has_hours": biz["opening_hours"] not in ("", "unknown", None),
                "maps_url": maps_url,
            }

            html_out = env.get_template(f"{w_type.lower()}/index.html").render(**ctx)
            (out_dir / "index.html").write_text(html_out, encoding="utf-8")
            (out_dir / "styles.css").write_text((TEMPLATES_DIR / w_type.lower() / "styles.css").read_text(encoding="utf-8"), encoding="utf-8")
            (out_dir / "script.js").write_text((TEMPLATES_DIR / w_type.lower() / "script.js").read_text(encoding="utf-8"), encoding="utf-8")
            (out_dir / "site-data.json").write_text(
                json.dumps({"name": biz["business_name"], "city": biz["city"], "type": w_type}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

            if w_type == "QR":
                qr = qrcode.QRCode(version=1, box_size=8, border=2)
                qr.add_data(f"https://example.invalid/{slugify(biz['business_name'])}")
                qr.make(fit=True)
                qr.make_image(fill_color="black", back_color="white").save(out_dir / "qr" / "menu-qr.png")
                (out_dir / "qr" / "print-qr.html").write_text(
                    f"<h1>{biz['business_name']}</h1><img src='menu-qr.png' alt='QR' width='200' height='200' />",
                    encoding="utf-8",
                )

            rel = str(out_dir.relative_to(BASE_DIR))
            with db.connect() as conn:
                conn.execute(
                    "UPDATE businesses SET generation_status = 'generated', generated_site_path = ? WHERE id = ?",
                    (rel, biz["id"]),
                )
            generated += 1
            logger.info("Skapade %s-sida: %s", w_type, rel)

    return generated


async def run_once(mode: str) -> None:
    db = DB()
    if mode in ("full", "discover"):
        await discover(db, DISCOVERY_LIMIT)
    if mode in ("full", "generate", "verify"):
        await verify_and_generate(db, GENERATION_LIMIT)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", choices=["full", "discover", "verify", "generate"], default="full")
    args = parser.parse_args()
    asyncio.run(run_once(args.once))


if __name__ == "__main__":
    main()
