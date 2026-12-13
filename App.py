from __future__ import annotations

import argparse
import asyncio
import csv
import html
import io
import json
import logging
import os
import random
import re
import signal
import sqlite3
import subprocess
import sys
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Iterator

import httpx
import uvicorn
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from fastapi import FastAPI, Form, Query, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from jinja2 import Environment, FileSystemLoader, select_autoescape

try:
    import qrcode
except ImportError:
    qrcode = None  # type: ignore[assignment]

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

GEOGRAPHICAL_PRIORITY: list[str] = [
    "Upplands Väsby",
    "Sollentuna",
    "Täby",
    "Vallentuna",
    "Stockholm",
    "Solna",
    "Sundbyberg",
]

PRIORITY_CATEGORIES: list[str] = [
    "Restaurant",
    "Pizzeria",
    "Café",
    "Barbershop",
    "Hair salon",
    "Beauty salon",
    "Nail salon",
    "Car workshop",
    "Automotive",
    "Local shop",
]


@dataclass(slots=True)
class Settings:
    google_places_api_key: str = field(
        default_factory=lambda: os.getenv("GOOGLE_PLACES_API_KEY", "").strip()
    )
    overpass_url: str = field(
        default_factory=lambda: os.getenv("OVERPASS_API_URL", "https://overpass-api.de/api/interpreter").strip()
    )
    db_path: Path = field(
        default_factory=lambda: Path(os.getenv("DB_PATH", str(BASE_DIR / "businesses.db")))
    )
    output_dir: Path = field(
        default_factory=lambda: Path(os.getenv("OUTPUT_DIR", str(BASE_DIR / "generated_sites")))
    )
    logs_dir: Path = field(default_factory=lambda: BASE_DIR / "logs")
    templates_dir: Path = field(default_factory=lambda: BASE_DIR / "templates")
    hourly_discovery_limit: int = field(
        default_factory=lambda: max(1, int(os.getenv("HOURLY_DISCOVERY_LIMIT", "20")))
    )
    hourly_generation_limit: int = field(
        default_factory=lambda: max(1, int(os.getenv("HOURLY_GENERATION_LIMIT", "15")))
    )
    enable_hourly_scheduler: bool = field(
        default_factory=lambda: os.getenv("ENABLE_HOURLY_SCHEDULER", "true").lower()
        in {"1", "true", "yes", "on"}
    )
    scheduler_interval_minutes: int = field(
        default_factory=lambda: max(1, int(os.getenv("SCHEDULER_INTERVAL_MINUTES", "60")))
    )
    dashboard_host: str = field(
        default_factory=lambda: os.getenv("DASHBOARD_HOST", "127.0.0.1")
    )
    dashboard_port: int = field(
        default_factory=lambda: int(os.getenv("DASHBOARD_PORT", "8000"))
    )
    request_timeout_seconds: float = 18.0
    max_retries: int = 3
    retry_base_delay_seconds: float = 1.0
    rate_limit_delay_seconds: float = 0.6

    @property
    def has_places_api_key(self) -> bool:
        return bool(self.google_places_api_key)

    def ensure_directories(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        for folder in ("premium", "basic", "qr"):
            tdir = self.templates_dir / folder
            tdir.mkdir(parents=True, exist_ok=True)
            idx = tdir / "index.html"
            css = tdir / "styles.css"
            js = tdir / "script.js"
            if not idx.exists():
                idx.write_text(
                    """<!doctype html>
<html lang="sv">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{{ business.business_name }} — {{ business.city }}</title>
  <meta name="description" content="{{ business.business_name }} i {{ business.city }}. {{ business.address or '' }}">
  <meta property="og:title" content="{{ business.business_name }}">
  <link rel="stylesheet" href="styles.css">
</head>
<body>
  <a class="skip-link" href="#main-content">Hoppa till innehåll</a>
  <header class="site-header">
    <nav aria-label="Huvudnavigation">
      <strong>{{ business.business_name }}</strong>
      <ul>
        <li><a href="#info">Information</a></li>
        <li><a href="#hours">Öppettider</a></li>
        <li><a href="#contact">Kontakt</a></li>
      </ul>
    </nav>
  </header>
  <main id="main-content">
    <section class="hero">
      <p class="eyebrow">{{ business.business_category }} · {{ business.city }}</p>
      <h1>{{ business.business_name }}</h1>
      {% if business.address %}<p class="addr">{{ business.address }}{% if business.postal_code %}, {{ business.postal_code }}{% endif %}</p>{% endif %}
      {% if business.phone_number %}<p><a class="cta" href="tel:{{ business.phone_number }}">Ring {{ business.phone_number }}</a></p>{% endif %}
    </section>
    <section id="info" class="panel">
      <h2>Tjänster &amp; Uppgifter</h2>
      {% if services_list %}
      <ul>
        {% for item in services_list %}
        <li><strong>{{ item.name }}</strong>{% if item.price %} — {{ item.price }}{% endif %}{% if item.description %}: {{ item.description }}{% endif %}</li>
        {% endfor %}
      </ul>
      {% else %}
      <p>Uppgifter uppdateras löpande baserat på verifierad information.</p>
      {% endif %}
      {% if has_qr_image %}
      <p><img src="qr/menu-qr.png" alt="QR-kod för meny till {{ business.business_name }}" width="160" height="160"></p>
      {% endif %}
    </section>
    <section id="hours" class="panel">
      <h2>Öppettider</h2>
      {% if hours_lines %}
      <ul>{% for line in hours_lines %}<li>{{ line }}</li>{% endfor %}</ul>
      {% else %}
      <p>Öppettider ej angivna i verifierad källa.</p>
      {% endif %}
    </section>
    <section id="contact" class="panel">
      <h2>Kontakt</h2>
      {% if business.phone_number %}<p>Telefon: <a href="tel:{{ business.phone_number }}">{{ business.phone_number }}</a></p>{% endif %}
      {% if business.email %}<p>E-post: <a href="mailto:{{ business.email }}">{{ business.email }}</a></p>{% endif %}
    </section>
  </main>
  <script src="script.js"></script>
</body>
</html>
""",
                    encoding="utf-8",
                )
            if not css.exists():
                css.write_text(
                    """html, body {
  margin: 0;
  padding: 0;
  overflow-x: hidden;
  font-family: system-ui, -apple-system, sans-serif;
  line-height: 1.5;
}
.skip-link { position: absolute; left: -9999px; }
.skip-link:focus { position: static; }
nav { display: flex; justify-content: space-between; align-items: center; padding: 1rem 1.5rem; flex-wrap: wrap; gap: 0.75rem; }
nav ul { display: flex; list-style: none; gap: 1rem; margin: 0; padding: 0; }
nav a, .cta { display: inline-flex; align-items: center; min-height: 44px; padding: 0.5rem 1rem; }
main { max-width: 960px; margin: 0 auto; padding: 1.5rem; }
.panel { margin-top: 2rem; }
@media (prefers-reduced-motion: reduce) { * { scroll-behavior: auto !important; } }
""",
                    encoding="utf-8",
                )
            if not js.exists():
                js.write_text(
                    """document.addEventListener("DOMContentLoaded", function () {
  var body = document.body;
  if (body) {
    body.setAttribute("data-site-ready", "true");
  }
});
""",
                    encoding="utf-8",
                )


settings = Settings()


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def slugify(text: str | None, fallback: str = "unknown") -> str:
    if not text:
        return fallback
    normalized = unicodedata.normalize("NFKD", str(text))
    ascii_only = normalized.encode("ascii", "ignore").decode("ascii").lower()
    cleaned = re.sub(r"[^a-z0-9]+", "-", ascii_only).strip("-")
    return cleaned or fallback


def normalize_phone(phone: str | None) -> str | None:
    if not phone:
        return None
    digits = re.sub(r"[^0-9+]", "", phone)
    if not digits:
        return None
    if digits.startswith("00"):
        digits = "+" + digits[2:]
    if digits.startswith("0") and not digits.startswith("+"):
        digits = "+46" + digits[1:]
    return digits


def normalize_domain(website_url: str | None) -> str | None:
    if not website_url:
        return None
    cleaned = website_url.strip().lower()
    cleaned = re.sub(r"^https?://", "", cleaned)
    cleaned = re.sub(r"^www\.", "", cleaned)
    domain = cleaned.split("/", 1)[0].split("?", 1)[0].strip()
    return domain or None


SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS businesses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    business_uid TEXT NOT NULL UNIQUE,
    business_name TEXT NOT NULL,
    business_category TEXT NOT NULL DEFAULT 'Unknown',
    address TEXT,
    postal_code TEXT,
    city TEXT NOT NULL DEFAULT 'Unknown',
    phone_number TEXT,
    normalized_phone TEXT,
    website_url TEXT,
    normalized_domain TEXT,
    email TEXT,
    opening_hours_json TEXT,
    menu_or_services_json TEXT,
    prices_json TEXT,
    rating REAL,
    review_count INTEGER,
    discovery_source TEXT NOT NULL DEFAULT 'unknown',
    source_urls_json TEXT NOT NULL DEFAULT '[]',
    field_sources_json TEXT NOT NULL DEFAULT '{}',
    date_discovered TEXT NOT NULL,
    last_verification_date TEXT,
    website_quality_assessment TEXT NOT NULL DEFAULT 'unverified',
    website_generation_status TEXT NOT NULL DEFAULT 'pending',
    website_type TEXT,
    generated_website_path TEXT,
    last_generation_timestamp TEXT,
    opportunity_score INTEGER NOT NULL DEFAULT 0,
    opportunity_reasons_json TEXT NOT NULL DEFAULT '[]',
    excluded INTEGER NOT NULL DEFAULT 0,
    notes TEXT NOT NULL DEFAULT '',
    contact_status TEXT NOT NULL DEFAULT 'not_contacted',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_businesses_city ON businesses(city);
CREATE INDEX IF NOT EXISTS idx_businesses_norm_phone ON businesses(normalized_phone);
CREATE INDEX IF NOT EXISTS idx_businesses_norm_domain ON businesses(normalized_domain);
CREATE INDEX IF NOT EXISTS idx_businesses_gen_status ON businesses(website_generation_status);
CREATE INDEX IF NOT EXISTS idx_businesses_opp_score ON businesses(opportunity_score DESC);
CREATE INDEX IF NOT EXISTS idx_businesses_excluded ON businesses(excluded);

CREATE TABLE IF NOT EXISTS business_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    business_id INTEGER NOT NULL,
    field_name TEXT NOT NULL,
    old_value TEXT,
    new_value TEXT,
    source TEXT NOT NULL,
    changed_at TEXT NOT NULL,
    FOREIGN KEY (business_id) REFERENCES businesses(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_history_business_id ON business_history(business_id);

CREATE TABLE IF NOT EXISTS generation_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_type TEXT NOT NULL,
    status TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    discovered_count INTEGER NOT NULL DEFAULT 0,
    duplicates_skipped INTEGER NOT NULL DEFAULT 0,
    generated_count INTEGER NOT NULL DEFAULT 0,
    failed_count INTEGER NOT NULL DEFAULT 0,
    error_message TEXT
);

CREATE TABLE IF NOT EXISTS system_errors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    module_name TEXT NOT NULL,
    severity TEXT NOT NULL DEFAULT 'ERROR',
    message TEXT NOT NULL,
    context_json TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS scheduler_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


class DatabaseManager:
    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.initialize()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def initialize(self) -> None:
        with self.connect() as conn:
            conn.executescript(SCHEMA_SQL)

    def set_state(self, key: str, value: str) -> None:
        now = utc_now_iso()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO scheduler_state (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (key, value, now),
            )

    def get_state(self, key: str, default: str | None = None) -> str | None:
        with self.connect() as conn:
            row = conn.execute("SELECT value FROM scheduler_state WHERE key = ?", (key,)).fetchone()
            return row["value"] if row else default

    def log_error(
        self,
        module_name: str,
        message: str,
        severity: str = "ERROR",
        context: dict[str, Any] | None = None,
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO system_errors (module_name, severity, message, context_json, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (module_name, severity, message, json.dumps(context or {}, ensure_ascii=False), utc_now_iso()),
            )

    def start_run(self, run_type: str) -> int:
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO generation_runs (run_type, status, started_at)
                VALUES (?, 'running', ?)
                """,
                (run_type, utc_now_iso()),
            )
            return int(cur.lastrowid)

    def finish_run(
        self,
        run_id: int,
        status: str,
        discovered_count: int = 0,
        duplicates_skipped: int = 0,
        generated_count: int = 0,
        failed_count: int = 0,
        error_message: str | None = None,
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE generation_runs
                SET status = ?,
                    finished_at = ?,
                    discovered_count = ?,
                    duplicates_skipped = ?,
                    generated_count = ?,
                    failed_count = ?,
                    error_message = ?
                WHERE id = ?
                """,
                (
                    status,
                    utc_now_iso(),
                    discovered_count,
                    duplicates_skipped,
                    generated_count,
                    failed_count,
                    error_message,
                    run_id,
                ),
            )

    def recover_interrupted_runs(self) -> int:
        with self.connect() as conn:
            cur = conn.execute(
                """
                UPDATE generation_runs
                SET status = 'interrupted',
                    finished_at = ?,
                    error_message = COALESCE(error_message, 'Recovered interrupted run on startup')
                WHERE status = 'running'
                """,
                (utc_now_iso(),),
            )
            return cur.rowcount

    def find_duplicate(
        self,
        business_uid: str | None = None,
        normalized_phone: str | None = None,
        normalized_domain: str | None = None,
        business_name: str | None = None,
        city: str | None = None,
    ) -> sqlite3.Row | None:
        with self.connect() as conn:
            if business_uid:
                row = conn.execute("SELECT * FROM businesses WHERE business_uid = ?", (business_uid,)).fetchone()
                if row:
                    return row
            if normalized_phone:
                row = conn.execute("SELECT * FROM businesses WHERE normalized_phone = ?", (normalized_phone,)).fetchone()
                if row:
                    return row
            if normalized_domain:
                row = conn.execute("SELECT * FROM businesses WHERE normalized_domain = ?", (normalized_domain,)).fetchone()
                if row:
                    return row
            if business_name and city:
                row = conn.execute(
                    "SELECT * FROM businesses WHERE lower(business_name) = lower(?) AND lower(city) = lower(?)",
                    (business_name.strip(), city.strip()),
                ).fetchone()
                if row:
                    return row
        return None

    def upsert_business(self, record: dict[str, Any], source: str = "discovery") -> tuple[int, bool]:
        now = utc_now_iso()
        business_name = (record.get("business_name") or "").strip()
        if not business_name:
            raise ValueError("business_name is required")
        city = (record.get("city") or "Unknown").strip() or "Unknown"
        norm_phone = normalize_phone(record.get("phone_number"))
        norm_domain = normalize_domain(record.get("website_url"))
        uid = record.get("business_uid") or f"{slugify(business_name)}-{slugify(city)}"

        existing = self.find_duplicate(
            business_uid=uid,
            normalized_phone=norm_phone,
            normalized_domain=norm_domain,
            business_name=business_name,
            city=city,
        )

        source_urls = record.get("source_urls") or []
        if isinstance(source_urls, str):
            source_urls = json.loads(source_urls)
        field_sources = record.get("field_sources") or {}
        if isinstance(field_sources, str):
            field_sources = json.loads(field_sources)

        if existing is None:
            with self.connect() as conn:
                cur = conn.execute(
                    """
                    INSERT INTO businesses (
                        business_uid, business_name, business_category, address, postal_code, city,
                        phone_number, normalized_phone, website_url, normalized_domain, email,
                        opening_hours_json, menu_or_services_json, prices_json, rating, review_count,
                        discovery_source, source_urls_json, field_sources_json,
                        date_discovered, last_verification_date, website_quality_assessment,
                        website_generation_status, website_type, generated_website_path,
                        last_generation_timestamp, opportunity_score, opportunity_reasons_json,
                        excluded, notes, contact_status, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        uid,
                        business_name,
                        record.get("business_category") or "Unknown",
                        record.get("address"),
                        record.get("postal_code"),
                        city,
                        record.get("phone_number"),
                        norm_phone,
                        record.get("website_url"),
                        norm_domain,
                        record.get("email"),
                        json.dumps(record.get("opening_hours"), ensure_ascii=False)
                        if record.get("opening_hours") is not None
                        else None,
                        json.dumps(record.get("menu_or_services"), ensure_ascii=False)
                        if record.get("menu_or_services") is not None
                        else None,
                        json.dumps(record.get("prices"), ensure_ascii=False)
                        if record.get("prices") is not None
                        else None,
                        record.get("rating"),
                        record.get("review_count"),
                        record.get("discovery_source") or source,
                        json.dumps(source_urls, ensure_ascii=False),
                        json.dumps(field_sources, ensure_ascii=False),
                        record.get("date_discovered") or now,
                        record.get("last_verification_date"),
                        record.get("website_quality_assessment") or "unverified",
                        record.get("website_generation_status") or "pending",
                        record.get("website_type"),
                        record.get("generated_website_path"),
                        record.get("last_generation_timestamp"),
                        int(record.get("opportunity_score") or 0),
                        json.dumps(record.get("opportunity_reasons") or [], ensure_ascii=False),
                        int(bool(record.get("excluded", False))),
                        record.get("notes") or "",
                        record.get("contact_status") or "not_contacted",
                        now,
                        now,
                    ),
                )
                return int(cur.lastrowid), True

        business_id = int(existing["id"])
        updatable_cols: dict[str, Any] = {
            "business_category": record.get("business_category"),
            "address": record.get("address"),
            "postal_code": record.get("postal_code"),
            "city": record.get("city"),
            "phone_number": record.get("phone_number"),
            "normalized_phone": norm_phone,
            "website_url": record.get("website_url"),
            "normalized_domain": norm_domain,
            "email": record.get("email"),
            "rating": record.get("rating"),
            "review_count": record.get("review_count"),
            "last_verification_date": record.get("last_verification_date"),
            "website_quality_assessment": record.get("website_quality_assessment"),
            "website_generation_status": record.get("website_generation_status"),
            "website_type": record.get("website_type"),
            "generated_website_path": record.get("generated_website_path"),
            "last_generation_timestamp": record.get("last_generation_timestamp"),
            "opportunity_score": record.get("opportunity_score"),
            "excluded": int(bool(record["excluded"]))
            if "excluded" in record and record["excluded"] is not None
            else None,
            "notes": record.get("notes"),
            "contact_status": record.get("contact_status"),
        }
        if record.get("opening_hours") is not None:
            updatable_cols["opening_hours_json"] = json.dumps(record["opening_hours"], ensure_ascii=False)
        if record.get("menu_or_services") is not None:
            updatable_cols["menu_or_services_json"] = json.dumps(record["menu_or_services"], ensure_ascii=False)
        if record.get("prices") is not None:
            updatable_cols["prices_json"] = json.dumps(record["prices"], ensure_ascii=False)
        if record.get("opportunity_reasons") is not None:
            updatable_cols["opportunity_reasons_json"] = json.dumps(record["opportunity_reasons"], ensure_ascii=False)

        existing_sources = json.loads(existing["source_urls_json"] or "[]")
        merged_sources = list(dict.fromkeys([*existing_sources, *source_urls]))
        if merged_sources != existing_sources:
            updatable_cols["source_urls_json"] = json.dumps(merged_sources, ensure_ascii=False)

        existing_fsrc = json.loads(existing["field_sources_json"] or "{}")
        merged_fsrc = {**existing_fsrc, **field_sources}
        if merged_fsrc != existing_fsrc:
            updatable_cols["field_sources_json"] = json.dumps(merged_fsrc, ensure_ascii=False)

        changes: list[tuple[str, str | None, str | None]] = []
        set_clauses: list[str] = []
        params: list[Any] = []
        for col, new_val in updatable_cols.items():
            if new_val is None:
                continue
            old_val = existing[col]
            old_str = None if old_val is None else str(old_val)
            new_str = str(new_val)
            if old_str != new_str:
                changes.append((col, old_str, new_str))
                set_clauses.append(f"{col} = ?")
                params.append(new_val)

        if changes:
            set_clauses.append("updated_at = ?")
            params.append(now)
            params.append(business_id)
            with self.connect() as conn:
                conn.execute(f"UPDATE businesses SET {', '.join(set_clauses)} WHERE id = ?", params)
                for field_name, old_v, new_v in changes:
                    conn.execute(
                        """
                        INSERT INTO business_history
                            (business_id, field_name, old_value, new_value, source, changed_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (business_id, field_name, old_v, new_v, source, now),
                    )
        return business_id, False

    def get_business(self, business_id: int) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM businesses WHERE id = ?", (business_id,)).fetchone()
            return self._row_to_dict(row) if row else None

    def list_businesses(
        self,
        search: str | None = None,
        include_excluded: bool = True,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        query = "SELECT * FROM businesses WHERE 1=1"
        params: list[Any] = []
        if not include_excluded:
            query += " AND excluded = 0"
        if search:
            like = f"%{search.strip()}%"
            query += """
                AND (
                    business_name LIKE ?
                    OR city LIKE ?
                    OR business_category LIKE ?
                    OR address LIKE ?
                )
            """
            params.extend([like, like, like, like])
        query += " ORDER BY opportunity_score DESC, id ASC LIMIT ?"
        params.append(limit)
        with self.connect() as conn:
            rows = conn.execute(query, params).fetchall()
            return [self._row_to_dict(r) for r in rows]

    def get_eligible_for_generation(self, limit: int = 15) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM businesses
                WHERE excluded = 0
                  AND website_generation_status IN ('pending', 'failed', 'needs_update')
                ORDER BY opportunity_score DESC, id ASC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [self._row_to_dict(r) for r in rows]

    def get_history(self, business_id: int) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM business_history WHERE business_id = ? ORDER BY id DESC",
                (business_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_recent_runs(self, limit: int = 15) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM generation_runs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            return [dict(r) for r in rows]

    def get_recent_errors(self, limit: int = 20) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM system_errors ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            return [dict(r) for r in rows]

    def get_dashboard_stats(self) -> dict[str, Any]:
        with self.connect() as conn:
            total = conn.execute("SELECT COUNT(*) FROM businesses WHERE excluded = 0").fetchone()[0]
            no_website = conn.execute(
                """
                SELECT COUNT(*) FROM businesses
                WHERE excluded = 0
                  AND (website_url IS NULL OR trim(website_url) = '')
                  AND website_quality_assessment != 'verified_has_website'
                """
            ).fetchone()[0]
            premium_cnt = conn.execute(
                "SELECT COUNT(*) FROM businesses WHERE excluded = 0 AND website_type = 'PREMIUM'"
            ).fetchone()[0]
            basic_cnt = conn.execute(
                "SELECT COUNT(*) FROM businesses WHERE excluded = 0 AND website_type = 'BASIC'"
            ).fetchone()[0]
            qr_cnt = conn.execute(
                "SELECT COUNT(*) FROM businesses WHERE excluded = 0 AND website_type = 'QR_MENU'"
            ).fetchone()[0]
            success_cnt = conn.execute(
                "SELECT COUNT(*) FROM businesses WHERE excluded = 0 AND website_generation_status = 'generated'"
            ).fetchone()[0]
            failed_cnt = conn.execute(
                "SELECT COUNT(*) FROM businesses WHERE excluded = 0 AND website_generation_status = 'failed'"
            ).fetchone()[0]
            awaiting_cnt = conn.execute(
                """
                SELECT COUNT(*) FROM businesses
                WHERE excluded = 0
                  AND website_generation_status IN ('pending', 'failed', 'needs_update')
                """
            ).fetchone()[0]
            last_disc = conn.execute(
                """
                SELECT finished_at, started_at FROM generation_runs
                WHERE run_type IN ('discovery', 'hourly_cycle', 'manual_full')
                ORDER BY id DESC LIMIT 1
                """
            ).fetchone()
        last_discovery_run = (last_disc["finished_at"] or last_disc["started_at"]) if last_disc else "Aldrig"
        next_scheduled_run = self.get_state("next_scheduled_run", "Ej schemalagd")
        automation_running = self.get_state("automation_running", "false") == "true"
        return {
            "total_businesses": total,
            "no_website": no_website,
            "premium_websites": premium_cnt,
            "basic_websites": basic_cnt,
            "qr_menus": qr_cnt,
            "successful_generations": success_cnt,
            "failed_generations": failed_cnt,
            "last_discovery_run": last_discovery_run,
            "next_scheduled_run": next_scheduled_run,
            "awaiting_generation": awaiting_cnt,
            "automation_running": automation_running,
        }

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        for json_col, out_key in [
            ("opening_hours_json", "opening_hours"),
            ("menu_or_services_json", "menu_or_services"),
            ("prices_json", "prices"),
            ("source_urls_json", "source_urls"),
            ("field_sources_json", "field_sources"),
            ("opportunity_reasons_json", "opportunity_reasons"),
        ]:
            raw = d.get(json_col)
            if raw:
                try:
                    d[out_key] = json.loads(raw)
                except json.JSONDecodeError:
                    d[out_key] = raw
            else:
                d[out_key] = [] if out_key in {"source_urls", "opportunity_reasons"} else None
        return d


def classify_website_type(category: str | None, menu_or_services: Any = None) -> str:
    cat = (category or "").strip().lower()
    qr_keywords = [
        "restaurant", "restaurang", "pizzeria", "pizza", "café", "cafe",
        "kafé", "kafe", "bageri", "bakery", "takeaway", "sushi", "burger",
        "kebab", "matställe", "fast_food",
    ]
    premium_keywords = [
        "barbershop", "barber", "frisör", "hair salon", "hair", "beauty salon",
        "beauty", "skönhet", "nail salon", "nail", "naglar", "spa", "hudvård",
        "klinik", "hairdresser",
    ]
    if any(k in cat for k in qr_keywords):
        return "QR_MENU"
    if any(k in cat for k in premium_keywords):
        return "PREMIUM"
    return "BASIC"


def score_business_opportunity(business: dict[str, Any]) -> tuple[int, list[str]]:
    score = 0
    reasons: list[str] = []
    website_url = (business.get("website_url") or "").strip()
    quality = (business.get("website_quality_assessment") or "unverified").strip().lower()

    if not website_url and quality == "confirmed_no_website":
        score += 35
        reasons.append("Bekräftat utan egen hemsida (+35)")
    elif not website_url:
        score += 20
        reasons.append("Ingen hemsida listad (+20)")
    elif quality in {"outdated", "no_mobile", "weak"}:
        score += 25
        reasons.append(f"Hemsida bedömd som {quality} (+25)")
    else:
        reasons.append("Aktiv hemsida finns (+0)")

    if not business.get("menu_or_services"):
        score += 15
        reasons.append("Saknar verifierad meny eller tjänstelista (+15)")
    if not business.get("prices"):
        score += 10
        reasons.append("Saknar verifierade priser (+10)")
    if not (business.get("phone_number") or "").strip() or not (business.get("address") or "").strip():
        score += 10
        reasons.append("Ofullständiga kontakt- eller adressuppgifter (+10)")
    if not business.get("opening_hours"):
        score += 10
        reasons.append("Saknar verifierade öppettider (+10)")

    verified_count = sum(
        1
        for val in [
            business.get("business_name"),
            business.get("address"),
            business.get("city"),
            business.get("phone_number"),
            business.get("opening_hours"),
        ]
        if val
    )
    if verified_count >= 3:
        score += 15
        reasons.append("Bra verifierat faktaunderlag för sidbygge (+15)")

    return min(score, 100), reasons


logger = logging.getLogger(__name__)


class RateLimiter:
    def __init__(self, min_interval_seconds: float = 0.6) -> None:
        self.min_interval_seconds = min_interval_seconds
        self._last_call = 0.0

    async def wait(self) -> None:
        loop = asyncio.get_running_loop()
        now = loop.time()
        elapsed = now - self._last_call
        if elapsed < self.min_interval_seconds:
            await asyncio.sleep(self.min_interval_seconds - elapsed + random.uniform(0.05, 0.25))
        self._last_call = asyncio.get_running_loop().time()


OVERPASS_CATEGORY_FILTERS: dict[str, list[str]] = {
    "Restaurant": ['["amenity"="restaurant"]'],
    "Pizzeria": ['["amenity"="restaurant"]["cuisine"~"pizza",i]', '["amenity"="fast_food"]["cuisine"~"pizza",i]'],
    "Café": ['["amenity"="cafe"]'],
    "Barbershop": ['["shop"="hairdresser"]'],
    "Hair salon": ['["shop"="hairdresser"]'],
    "Beauty salon": ['["shop"="beauty"]', '["leisure"="spa"]'],
    "Nail salon": ['["shop"="beauty"]'],
    "Car workshop": ['["shop"="car_repair"]'],
    "Automotive": ['["shop"="car"]', '["shop"="car_repair"]'],
    "Local shop": ['["shop"~"convenience|bakery|supermarket|clothes|florist|kiosk",i]'],
}


class BusinessDiscovery:
    PLACES_SEARCH_URL = "https://places.googleapis.com/v1/places:searchText"

    def __init__(self, db: DatabaseManager, api_key: str | None = None) -> None:
        self.db = db
        self.api_key = (api_key if api_key is not None else settings.google_places_api_key).strip()
        self.rate_limiter = RateLimiter(settings.rate_limit_delay_seconds)

    def _next_search_pair(self) -> tuple[str, str]:
        city_idx = int(self.db.get_state("discovery_city_idx", "0") or "0") % len(GEOGRAPHICAL_PRIORITY)
        cat_idx = int(self.db.get_state("discovery_cat_idx", "0") or "0") % len(PRIORITY_CATEGORIES)
        city = GEOGRAPHICAL_PRIORITY[city_idx]
        category = PRIORITY_CATEGORIES[cat_idx]
        next_cat_idx = (cat_idx + 1) % len(PRIORITY_CATEGORIES)
        next_city_idx = (city_idx + 1) % len(GEOGRAPHICAL_PRIORITY) if next_cat_idx == 0 else city_idx
        self.db.set_state("discovery_city_idx", str(next_city_idx))
        self.db.set_state("discovery_cat_idx", str(next_cat_idx))
        return category, city

    async def _request_places(self, query: str, max_results: int) -> list[dict[str, Any]]:
        headers = {
            "Content-Type": "application/json",
            "X-Goog-Api-Key": self.api_key,
            "X-Goog-FieldMask": (
                "places.id,places.displayName,places.formattedAddress,"
                "places.nationalPhoneNumber,places.internationalPhoneNumber,"
                "places.websiteUri,places.rating,places.userRatingCount,"
                "places.regularOpeningHours,places.primaryTypeDisplayName"
            ),
        }
        payload = {
            "textQuery": query,
            "languageCode": "sv",
            "regionCode": "SE",
            "pageSize": min(max_results, 20),
        }
        last_err: Exception | None = None
        for attempt in range(settings.max_retries):
            await self.rate_limiter.wait()
            try:
                async with httpx.AsyncClient(timeout=settings.request_timeout_seconds) as client:
                    resp = await client.post(self.PLACES_SEARCH_URL, headers=headers, json=payload)
                    if resp.status_code == 429 or resp.status_code >= 500:
                        raise httpx.HTTPStatusError(
                            f"Transient API status {resp.status_code}",
                            request=resp.request,
                            response=resp,
                        )
                    resp.raise_for_status()
                    data = resp.json()
                    return data.get("places") or []
            except Exception as exc:
                last_err = exc
                backoff = settings.retry_base_delay_seconds * (2**attempt) + random.uniform(0.1, 0.4)
                await asyncio.sleep(backoff)
        raise RuntimeError(f"Google Places discovery failed after retries: {last_err}")

    async def _request_overpass(self, category: str, city: str, max_results: int) -> list[dict[str, Any]]:
        filters = OVERPASS_CATEGORY_FILTERS.get(category, ['["shop"]'])
        escaped_city = city.replace('"', '\\"')
        area_block = f'area["name"="{escaped_city}"]["admin_level"~"6|7|8|9|10"]->.searchArea;'
        selectors = "\n  ".join(
            f"{flt}(area.searchArea);" for flt in filters
        )
        ql = f"""
[out:json][timeout:20];
{area_block}
(
  {selectors}
);
out center {min(max_results * 2, 40)};
"""
        last_err: Exception | None = None
        for attempt in range(settings.max_retries):
            await self.rate_limiter.wait()
            try:
                async with httpx.AsyncClient(
                    timeout=settings.request_timeout_seconds,
                    headers={"User-Agent": "SvenskForetagsByggare/1.0"},
                ) as client:
                    resp = await client.post(settings.overpass_url, data={"data": ql})
                    if resp.status_code == 429 or resp.status_code >= 500:
                        raise httpx.HTTPStatusError(
                            f"Overpass status {resp.status_code}",
                            request=resp.request,
                            response=resp,
                        )
                    resp.raise_for_status()
                    data = resp.json()
                    return data.get("elements") or []
            except Exception as exc:
                last_err = exc
                backoff = settings.retry_base_delay_seconds * (2**attempt) + random.uniform(0.2, 0.6)
                await asyncio.sleep(backoff)
        raise RuntimeError(f"Overpass discovery failed after retries: {last_err}")

    @staticmethod
    def _parse_overpass_element(el: dict[str, Any], fallback_category: str, fallback_city: str) -> dict[str, Any] | None:
        tags = el.get("tags") or {}
        name = (tags.get("name") or "").strip()
        if not name:
            return None
        street = (tags.get("addr:street") or "").strip()
        housenumber = (tags.get("addr:housenumber") or "").strip()
        address = f"{street} {housenumber}".strip() or None
        postal_code = (tags.get("addr:postcode") or "").strip() or None
        city = (tags.get("addr:city") or fallback_city).strip() or fallback_city
        phone = (tags.get("phone") or tags.get("contact:phone") or "").strip() or None
        website_url = (tags.get("website") or tags.get("contact:website") or "").strip() or None
        email = (tags.get("email") or tags.get("contact:email") or "").strip() or None
        opening_raw = (tags.get("opening_hours") or "").strip()
        opening_hours = {"raw_osm": opening_raw} if opening_raw else None
        osm_type = el.get("type") or "node"
        osm_id = el.get("id") or f"{slugify(name)}-{slugify(city)}"
        now = utc_now_iso()
        field_sources: dict[str, str] = {"business_name": "openstreetmap_overpass"}
        if address:
            field_sources["address"] = "openstreetmap_overpass"
        if phone:
            field_sources["phone_number"] = "openstreetmap_overpass"
        if website_url:
            field_sources["website_url"] = "openstreetmap_overpass"
        if opening_hours:
            field_sources["opening_hours"] = "openstreetmap_overpass"
        return {
            "business_uid": f"osm-{osm_type}-{osm_id}",
            "business_name": name,
            "business_category": fallback_category,
            "address": address,
            "postal_code": postal_code,
            "city": city,
            "phone_number": phone,
            "normalized_phone": normalize_phone(phone),
            "website_url": website_url,
            "normalized_domain": normalize_domain(website_url),
            "email": email,
            "opening_hours": opening_hours,
            "discovery_source": "openstreetmap_overpass",
            "source_urls": [f"https://www.openstreetmap.org/{osm_type}/{osm_id}"] if el.get("id") else [],
            "field_sources": field_sources,
            "date_discovered": now,
            "last_verification_date": now,
            "website_quality_assessment": "has_website_url" if website_url else "no_website_listed",
            "website_generation_status": "pending",
        }

    @staticmethod
    def _parse_place(place: dict[str, Any], fallback_category: str, fallback_city: str) -> dict[str, Any]:
        display_name = ((place.get("displayName") or {}).get("text") or "").strip()
        primary_type = ((place.get("primaryTypeDisplayName") or {}).get("text") or "").strip()
        category = primary_type or fallback_category
        formatted_address = place.get("formattedAddress")
        postal_code = None
        city = fallback_city
        if formatted_address:
            m = re.search(r"\b(\d{3}\s?\d{2})\s+([A-Za-zÅÄÖåäöéÉ\-\s]+)", formatted_address)
            if m:
                postal_code = m.group(1).strip()
                city = m.group(2).strip()
        phone = place.get("nationalPhoneNumber") or place.get("internationalPhoneNumber")
        website_url = place.get("websiteUri")
        hours_obj = place.get("regularOpeningHours") or {}
        weekday_descriptions = hours_obj.get("weekdayDescriptions")
        opening_hours = {"weekday_descriptions": weekday_descriptions} if weekday_descriptions else None
        place_id = place.get("id") or f"{slugify(display_name)}-{slugify(city)}"
        now = utc_now_iso()
        field_sources: dict[str, str] = {}
        if display_name:
            field_sources["business_name"] = "google_places_api"
        if formatted_address:
            field_sources["address"] = "google_places_api"
        if phone:
            field_sources["phone_number"] = "google_places_api"
        if website_url:
            field_sources["website_url"] = "google_places_api"
        if opening_hours:
            field_sources["opening_hours"] = "google_places_api"
        if place.get("rating") is not None:
            field_sources["rating"] = "google_places_api"
        return {
            "business_uid": f"gplace-{place_id}",
            "business_name": display_name,
            "business_category": category,
            "address": formatted_address,
            "postal_code": postal_code,
            "city": city,
            "phone_number": phone,
            "normalized_phone": normalize_phone(phone),
            "website_url": website_url,
            "normalized_domain": normalize_domain(website_url),
            "opening_hours": opening_hours,
            "rating": place.get("rating"),
            "review_count": place.get("userRatingCount"),
            "discovery_source": "google_places_api",
            "source_urls": [f"https://www.google.com/maps/place/?q=place_id:{place_id}"] if place.get("id") else [],
            "field_sources": field_sources,
            "date_discovered": now,
            "last_verification_date": now,
            "website_quality_assessment": "has_website_url" if website_url else "unverified",
            "website_generation_status": "pending",
        }

    async def discover_batch(self, limit: int | None = None) -> dict[str, Any]:
        max_items = limit or settings.hourly_discovery_limit
        category, city = self._next_search_pair()
        discovered = 0
        duplicates = 0

        if self.api_key:
            self.db.set_state("setup_mode_notice", "")
            query = f"{category} i {city}, Sverige"
            try:
                raw_places = await self._request_places(query=query, max_results=max_items)
            except Exception as exc:
                self.db.log_error("discovery.places", str(exc), context={"query": query})
                raise
            for place in raw_places[:max_items]:
                parsed = self._parse_place(place, category, city)
                if not parsed["business_name"]:
                    continue
                _, is_new = self.db.upsert_business(parsed, source="google_places_api")
                if is_new:
                    discovered += 1
                else:
                    duplicates += 1
            return {
                "discovered": discovered,
                "duplicates_skipped": duplicates,
                "setup_mode": False,
                "source": "google_places_api",
                "query": query,
            }

        # Gratis läge utan API-nyckel: OpenStreetMap Overpass API
        notice = (
            "Gratis kartläge aktivt (OpenStreetMap / Overpass) — ingen API-nyckel eller kostnad krävs. "
            "Vill du använda Google Places API i stället kan du lägga till GOOGLE_PLACES_API_KEY i .env."
        )
        self.db.set_state("setup_mode_notice", notice)
        query_label = f"{category} i {city} (OSM)"
        try:
            elements = await self._request_overpass(category=category, city=city, max_results=max_items)
        except Exception as exc:
            self.db.log_error("discovery.overpass", str(exc), context={"query": query_label})
            raise
        for el in elements:
            if discovered + duplicates >= max_items:
                break
            parsed = self._parse_overpass_element(el, category, city)
            if not parsed:
                continue
            _, is_new = self.db.upsert_business(parsed, source="openstreetmap_overpass")
            if is_new:
                discovered += 1
            else:
                duplicates += 1
        return {
            "discovered": discovered,
            "duplicates_skipped": duplicates,
            "setup_mode": False,
            "source": "openstreetmap_overpass",
            "query": query_label,
        }


EMAIL_REGEX = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


class BusinessVerifier:
    def __init__(self, db: DatabaseManager) -> None:
        self.db = db

    async def verify_website(self, url: str) -> dict[str, Any]:
        target = url.strip()
        if not target.startswith(("http://", "https://")):
            target = "https://" + target
        try:
            async with httpx.AsyncClient(
                timeout=settings.request_timeout_seconds,
                follow_redirects=True,
                headers={"User-Agent": "ForetagsVerifierare/1.0"},
            ) as client:
                resp = await client.get(target)
                html_text = resp.text or ""
                soup = BeautifulSoup(html_text, "html.parser")
                viewport = soup.find("meta", attrs={"name": re.compile("viewport", re.I)})
                has_viewport = bool(viewport and viewport.get("content"))
                text_len = len(soup.get_text(" ", strip=True))
                emails = sorted(
                    {
                        m.group(0)
                        for m in EMAIL_REGEX.finditer(html_text)
                        if not m.group(0).lower().endswith((".png", ".jpg", ".jpeg", ".webp", ".svg"))
                    }
                )
                if resp.status_code >= 400 or text_len < 120:
                    quality = "weak"
                elif not has_viewport:
                    quality = "no_mobile"
                else:
                    quality = "active"
                return {
                    "reachable": resp.status_code < 400,
                    "status_code": resp.status_code,
                    "quality": quality,
                    "discovered_email": emails[0] if emails else None,
                }
        except Exception:
            return {"reachable": False, "status_code": None, "quality": "weak", "discovered_email": None}

    async def verify_business(self, business: dict[str, Any]) -> dict[str, Any]:
        now = utc_now_iso()
        updates: dict[str, Any] = {"last_verification_date": now}
        field_sources = dict(business.get("field_sources") or {})
        website_url = (business.get("website_url") or "").strip()
        if website_url:
            check = await self.verify_website(website_url)
            updates["website_quality_assessment"] = check["quality"]
            field_sources["website_quality_assessment"] = f"http_check:{website_url}"
            if not business.get("email") and check.get("discovered_email"):
                updates["email"] = check["discovered_email"]
                field_sources["email"] = f"website_scrape:{website_url}"
        elif business.get("website_quality_assessment") in {None, "unverified"}:
            updates["website_quality_assessment"] = "no_website_listed"
        updates["field_sources"] = field_sources
        self.db.upsert_business({**business, **updates}, source="business_verification")
        return self.db.get_business(int(business["id"])) or {**business, **updates}

    async def verify_due_businesses(self, limit: int = 10) -> int:
        rows = self.db.list_businesses(include_excluded=False, limit=limit * 3)
        checked = 0
        for biz in rows:
            if checked >= limit:
                break
            if biz.get("last_verification_date") is None:
                await self.verify_business(biz)
                checked += 1
                await asyncio.sleep(0.2)
        return checked


class _StrictHTMLChecker(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.errors: list[str] = []
        self.void_tags = {
            "area", "base", "br", "col", "embed", "hr", "img", "input",
            "link", "meta", "param", "source", "track", "wbr",
        }
        self.open_tags: list[str] = []
        self.has_html = False
        self.has_head = False
        self.has_body = False
        self.has_title = False
        self.has_viewport = False
        self.has_meta_description = False
        self.has_og_title = False
        self.has_main = False
        self.has_nav = False
        self.imgs: list[dict[str, str]] = []
        self.links: list[str] = []
        self.stylesheets: list[str] = []
        self.scripts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if tag == "html":
            self.has_html = True
        elif tag == "head":
            self.has_head = True
        elif tag == "body":
            self.has_body = True
        elif tag == "title":
            self.has_title = True
        elif tag == "main":
            self.has_main = True
        elif tag == "nav":
            self.has_nav = True
        elif tag == "meta":
            name = attr_map.get("name", "").lower()
            prop = attr_map.get("property", "").lower()
            if name == "viewport" and attr_map.get("content"):
                self.has_viewport = True
            if name == "description" and attr_map.get("content"):
                self.has_meta_description = True
            if prop == "og:title" and attr_map.get("content"):
                self.has_og_title = True
        elif tag == "img":
            self.imgs.append({"src": attr_map.get("src", ""), "alt": attr_map.get("alt", "")})
        elif tag == "a":
            href = attr_map.get("href", "")
            if href:
                self.links.append(href)
        elif tag == "link":
            rel = attr_map.get("rel", "").lower()
            if "stylesheet" in rel and attr_map.get("href"):
                self.stylesheets.append(attr_map["href"])
        elif tag == "script":
            src = attr_map.get("src", "")
            if src:
                self.scripts.append(src)
        if tag not in self.void_tags:
            self.open_tags.append(tag)

    def handle_endtag(self, tag: str) -> None:
        if tag in self.void_tags:
            return
        if tag in self.open_tags:
            idx = len(self.open_tags) - 1 - self.open_tags[::-1].index(tag)
            del self.open_tags[idx:]
        else:
            self.errors.append(f"Unexpected closing tag </{tag}>")


def validate_css_syntax(css_text: str) -> list[str]:
    issues: list[str] = []
    if not css_text.strip():
        return ["CSS file is empty"]
    if css_text.count("{") != css_text.count("}"):
        issues.append("Unbalanced curly braces in CSS")
    if "overflow-x" not in css_text:
        issues.append("Missing overflow-x safeguard in CSS")
    return issues


def validate_js_syntax(js_text: str) -> list[str]:
    issues: list[str] = []
    if not js_text.strip():
        return ["JavaScript file is empty"]
    if js_text.count("(") != js_text.count(")"):
        issues.append("Unbalanced parentheses in JavaScript")
    if js_text.count("{") != js_text.count("}"):
        issues.append("Unbalanced braces in JavaScript")
    return issues


def validate_generated_site(site_dir: Path, business: dict[str, Any]) -> tuple[bool, list[str]]:
    issues: list[str] = []
    index_path = site_dir / "index.html"
    if not index_path.exists():
        return False, ["Missing index.html"]
    html_text = index_path.read_text(encoding="utf-8")
    checker = _StrictHTMLChecker()
    checker.feed(html_text)
    checker.close()
    issues.extend(checker.errors)
    if checker.open_tags:
        issues.append(f"Unclosed HTML tags: {', '.join(checker.open_tags)}")
    if not (checker.has_html and checker.has_head and checker.has_body):
        issues.append("Missing required html/head/body elements")
    if not checker.has_title:
        issues.append("Missing <title> tag")
    if not checker.has_viewport:
        issues.append("Missing responsive viewport meta tag")
    if not checker.has_meta_description:
        issues.append("Missing SEO meta description")
    if not checker.has_og_title:
        issues.append("Missing Open Graph og:title metadata")
    if not checker.has_main:
        issues.append("Missing semantic <main> landmark")
    biz_name = (business.get("business_name") or "").strip()
    if biz_name and html.escape(biz_name) not in html_text and biz_name not in html_text:
        issues.append("Business name missing from generated HTML")
    for phrase in ("lorem ipsum", "08-501 201 10", "08-501 202 20", "08-501 203 30", "fake review", "platshållarbild"):
        if phrase in html_text.lower():
            issues.append(f"Forbidden/placeholder phrase found in HTML: {phrase}")
    for rel_css in checker.stylesheets:
        if rel_css.startswith(("http://", "https://")):
            continue
        css_file = site_dir / rel_css
        if not css_file.exists():
            issues.append(f"Missing stylesheet asset: {rel_css}")
        else:
            issues.extend(validate_css_syntax(css_file.read_text(encoding="utf-8")))
    for rel_js in checker.scripts:
        if rel_js.startswith(("http://", "https://")):
            continue
        js_file = site_dir / rel_js
        if not js_file.exists():
            issues.append(f"Missing script asset: {rel_js}")
        else:
            issues.extend(validate_js_syntax(js_file.read_text(encoding="utf-8")))
    for img in checker.imgs:
        src = img["src"]
        if not img["alt"].strip():
            issues.append(f"Image missing alt text: {src or '(no src)'}")
        if src and not src.startswith(("http://", "https://", "data:")) and not (site_dir / src).exists():
            issues.append(f"Missing image file: {src}")
    for href in checker.links:
        if href.startswith("tel:"):
            digits = re.sub(r"[^0-9+]", "", href[4:])
            if len(digits) < 6:
                issues.append(f"Invalid telephone link: {href}")
        elif href.startswith("#") or href.startswith(("http://", "https://", "mailto:")):
            continue
        else:
            clean_target = href.split("#", 1)[0].split("?", 1)[0]
            if clean_target and not (site_dir / clean_target).exists():
                issues.append(f"Broken relative link: {href}")
    return len(issues) == 0, issues


class WebsiteGenerator:
    def __init__(self, db: DatabaseManager, output_dir: Path | None = None) -> None:
        settings.ensure_directories()
        self.db = db
        self.output_dir = Path(output_dir or settings.output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.verifier = BusinessVerifier(db)
        self.env = Environment(
            loader=FileSystemLoader(str(settings.templates_dir)),
            autoescape=select_autoescape(["html", "xml"]),
        )

    def build_site_directory(self, business: dict[str, Any]) -> Path:
        city_slug = slugify(business.get("city"), "sweden")
        name_slug = slugify(business.get("business_name"), f"business-{business.get('id', 'item')}")
        site_dir = self.output_dir / city_slug / name_slug
        (site_dir / "assets").mkdir(parents=True, exist_ok=True)
        (site_dir / "qr").mkdir(parents=True, exist_ok=True)
        return site_dir

    @staticmethod
    def _extract_hours_lines(business: dict[str, Any]) -> list[str]:
        hours = business.get("opening_hours")
        if isinstance(hours, dict):
            if isinstance(hours.get("weekday_descriptions"), list):
                return [str(x) for x in hours["weekday_descriptions"] if x]
            if hours.get("raw_osm"):
                return [str(hours["raw_osm"])]
        if isinstance(hours, list):
            return [str(x) for x in hours if x]
        return []

    @staticmethod
    def _extract_items(business: dict[str, Any]) -> list[dict[str, str]]:
        raw = business.get("menu_or_services")
        prices = business.get("prices") if isinstance(business.get("prices"), dict) else {}
        items: list[dict[str, str]] = []
        if isinstance(raw, list):
            for entry in raw:
                if isinstance(entry, dict):
                    name = str(entry.get("name") or entry.get("title") or "").strip()
                    if name:
                        items.append({
                            "name": name,
                            "description": str(entry.get("description") or entry.get("note") or "").strip(),
                            "price": str(entry.get("price") or prices.get(name) or "").strip(),
                        })
                elif isinstance(entry, str) and entry.strip():
                    name = entry.strip()
                    items.append({"name": name, "description": "", "price": str(prices.get(name) or "")})
        return items

    def _generate_qr_image(self, site_dir: Path, target_url_or_text: str) -> bool:
        if qrcode is None:
            return False
        try:
            qr_path = site_dir / "qr" / "menu-qr.png"
            img = qrcode.make(target_url_or_text)
            img.save(qr_path)
            return qr_path.exists()
        except Exception:
            return False

    async def generate_for_business(self, business: dict[str, Any], verify_first: bool = True) -> dict[str, Any]:
        biz = dict(business)
        if verify_first:
            biz = await self.verifier.verify_business(biz)
        website_type = classify_website_type(biz.get("business_category"), biz.get("menu_or_services"))
        opp_score, opp_reasons = score_business_opportunity(biz)
        tpl_folder = {"PREMIUM": "premium", "BASIC": "basic", "QR_MENU": "qr"}[website_type]
        site_dir = self.build_site_directory(biz)
        template_dir = settings.templates_dir / tpl_folder
        html_tpl = self.env.get_template(f"{tpl_folder}/index.html")
        css_src = (template_dir / "styles.css").read_text(encoding="utf-8")
        js_src = (template_dir / "script.js").read_text(encoding="utf-8")
        has_qr_image = False
        if website_type == "QR_MENU":
            qr_target = (biz.get("website_url") or f"https://example.local/{site_dir.name}").strip()
            has_qr_image = self._generate_qr_image(site_dir, qr_target)
        hours_lines = self._extract_hours_lines(biz)
        items_list = self._extract_items(biz)
        rendered_html = html_tpl.render(
            business=biz,
            hours_lines=hours_lines,
            services_list=items_list,
            menu_items=items_list,
            has_qr_image=has_qr_image,
        )
        (site_dir / "index.html").write_text(rendered_html, encoding="utf-8")
        (site_dir / "styles.css").write_text(css_src, encoding="utf-8")
        (site_dir / "script.js").write_text(js_src, encoding="utf-8")
        (site_dir / "site-data.json").write_text(
            json.dumps(
                {
                    "business_uid": biz.get("business_uid"),
                    "business_name": biz.get("business_name"),
                    "business_category": biz.get("business_category"),
                    "address": biz.get("address"),
                    "postal_code": biz.get("postal_code"),
                    "city": biz.get("city"),
                    "phone_number": biz.get("phone_number"),
                    "email": biz.get("email"),
                    "opening_hours": hours_lines,
                    "items": items_list,
                    "website_type": website_type,
                    "opportunity_score": opp_score,
                    "opportunity_reasons": opp_reasons,
                    "source_urls": biz.get("source_urls") or [],
                    "last_verification_date": biz.get("last_verification_date"),
                },
                indent=2,
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        passed, qc_issues = validate_generated_site(site_dir, biz)
        now = utc_now_iso()
        status = "generated" if passed else "failed"
        self.db.upsert_business(
            {
                **biz,
                "website_type": website_type,
                "website_generation_status": status,
                "generated_website_path": str(site_dir),
                "last_generation_timestamp": now,
                "opportunity_score": opp_score,
                "opportunity_reasons": opp_reasons,
            },
            source="generator" if passed else "quality_control",
        )
        if not passed:
            self.db.log_error(
                "quality_control",
                f"Kvalitetskontroll misslyckades för {biz.get('business_name')}: {'; '.join(qc_issues)}",
                context={"business_id": biz.get("id"), "issues": qc_issues},
            )
        return {"success": passed, "website_type": website_type, "path": str(site_dir), "issues": qc_issues}

    async def generate_batch(self, limit: int | None = None, verify_first: bool = True) -> dict[str, int]:
        eligible = self.db.get_eligible_for_generation(limit=limit or settings.hourly_generation_limit)
        generated = 0
        failed = 0
        for biz in eligible:
            res = await self.generate_for_business(biz, verify_first=verify_first)
            if res["success"]:
                generated += 1
            else:
                failed += 1
        return {"generated": generated, "failed": failed}


def export_businesses_csv(db: DatabaseManager, csv_path: Path | None = None) -> str:
    rows = db.list_businesses(include_excluded=True, limit=5000)
    fieldnames = [
        "id", "business_uid", "business_name", "business_category", "address",
        "postal_code", "city", "phone_number", "website_url", "email",
        "website_quality_assessment", "website_generation_status", "website_type",
        "generated_website_path", "opportunity_score", "contact_status",
        "excluded", "last_verification_date", "last_generation_timestamp",
    ]
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fieldnames, extrasaction="ignore")
    writer.writeheader()
    for r in rows:
        flat = dict(r)
        for k, v in list(flat.items()):
            if isinstance(v, (list, dict)):
                flat[k] = json.dumps(v, ensure_ascii=False)
        writer.writerow(flat)
    content = buf.getvalue()
    if csv_path is not None:
        csv_path.parent.mkdir(parents=True, exist_ok=True)
        csv_path.write_text(content, encoding="utf-8-sig")
    return content


class AutomationEngine:
    def __init__(self, db: DatabaseManager) -> None:
        self.db = db
        self.discovery = BusinessDiscovery(db)
        self.verifier = BusinessVerifier(db)
        self.generator = WebsiteGenerator(db)
        self._lock = asyncio.Lock()
        self._scheduler: AsyncIOScheduler | None = None

    def recover_on_startup(self) -> int:
        return self.db.recover_interrupted_runs()

    async def run_discovery_only(self, limit: int | None = None) -> dict[str, Any]:
        async with self._lock:
            run_id = self.db.start_run("discovery")
            try:
                res = await self.discovery.discover_batch(limit=limit)
                await self.verifier.verify_due_businesses(limit=limit or settings.hourly_discovery_limit)
                self.db.finish_run(
                    run_id=run_id,
                    status="completed",
                    discovered_count=int(res.get("discovered", 0)),
                    duplicates_skipped=int(res.get("duplicates_skipped", 0)),
                )
                return res
            except Exception as exc:
                self.db.finish_run(run_id=run_id, status="failed", error_message=str(exc))
                self.db.log_error("scheduler.discovery", str(exc))
                raise

    async def run_generation_only(self, limit: int | None = None) -> dict[str, Any]:
        async with self._lock:
            run_id = self.db.start_run("generation")
            try:
                res = await self.generator.generate_batch(limit=limit, verify_first=False)
                self.db.finish_run(
                    run_id=run_id,
                    status="completed",
                    generated_count=int(res.get("generated", 0)),
                    failed_count=int(res.get("failed", 0)),
                )
                return res
            except Exception as exc:
                self.db.finish_run(run_id=run_id, status="failed", error_message=str(exc))
                self.db.log_error("scheduler.generation", str(exc))
                raise

    async def run_hourly_cycle(self, run_type: str = "hourly_cycle") -> dict[str, Any]:
        if self._lock.locked():
            return {"skipped_overlap": True}
        async with self._lock:
            run_id = self.db.start_run(run_type)
            discovered_cnt = dups_cnt = generated_cnt = failed_cnt = 0
            try:
                disc = await self.discovery.discover_batch(limit=settings.hourly_discovery_limit)
                discovered_cnt = int(disc.get("discovered", 0))
                dups_cnt = int(disc.get("duplicates_skipped", 0))
                await self.verifier.verify_due_businesses(limit=settings.hourly_discovery_limit)
                gen = await self.generator.generate_batch(limit=settings.hourly_generation_limit, verify_first=False)
                generated_cnt = int(gen.get("generated", 0))
                failed_cnt = int(gen.get("failed", 0))
                self.db.finish_run(
                    run_id=run_id,
                    status="completed",
                    discovered_count=discovered_cnt,
                    duplicates_skipped=dups_cnt,
                    generated_count=generated_cnt,
                    failed_count=failed_cnt,
                )
                return {
                    "discovered": discovered_cnt,
                    "duplicates_skipped": dups_cnt,
                    "generated": generated_cnt,
                    "failed": failed_cnt,
                    "setup_mode": bool(disc.get("setup_mode", False)),
                }
            except Exception as exc:
                self.db.finish_run(
                    run_id=run_id,
                    status="failed",
                    discovered_count=discovered_cnt,
                    duplicates_skipped=dups_cnt,
                    generated_count=generated_cnt,
                    failed_count=failed_cnt,
                    error_message=str(exc),
                )
                self.db.log_error("scheduler.cycle", str(exc))
                raise

    def start_scheduler(self) -> None:
        if self._scheduler is not None and self._scheduler.running:
            self.db.set_state("automation_running", "true")
            return
        scheduler = AsyncIOScheduler()
        scheduler.add_job(
            self.run_hourly_cycle,
            trigger=IntervalTrigger(minutes=settings.scheduler_interval_minutes),
            id="hourly_business_cycle",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
        scheduler.start()
        self._scheduler = scheduler
        self.db.set_state("automation_running", "true")
        self.db.set_state(
            "next_scheduled_run",
            (datetime.now(timezone.utc) + timedelta(minutes=settings.scheduler_interval_minutes)).isoformat(),
        )

    def stop_scheduler(self) -> None:
        if self._scheduler is not None:
            if self._scheduler.running:
                self._scheduler.shutdown(wait=False)
            self._scheduler = None
        self.db.set_state("automation_running", "false")
        self.db.set_state("next_scheduled_run", "Pausad")


def create_app(db: DatabaseManager, engine: AutomationEngine) -> FastAPI:
    app = FastAPI(title="Svenska Lokala Företag — Hemsideautomation")

    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request, q: str | None = Query(default=None)) -> HTMLResponse:
        stats = db.get_dashboard_stats()
        businesses = db.list_businesses(search=q, include_excluded=True, limit=100)
        runs = db.get_recent_runs(limit=10)
        errors = db.get_recent_errors(limit=10)
        setup_notice = html.escape(db.get_state("setup_mode_notice", "") or "")
        rows_html = []
        for b in businesses:
            badge_excl = " (EXKLUDERAD)" if b.get("excluded") else ""
            b_name = html.escape(str(b["business_name"]))
            b_addr = html.escape(str(b.get("address") or "Ingen adress"))
            b_city = html.escape(str(b["city"]))
            b_cat = html.escape(str(b["business_category"]))
            b_type = html.escape(str(b.get("website_type") or "-"))
            b_status = html.escape(str(b.get("website_generation_status")))
            rows_html.append(
                f"<tr><td>{b['id']}</td>"
                f"<td><strong>{b_name}</strong>{badge_excl}<br><small>{b_addr}</small></td>"
                f"<td>{b_city}</td><td>{b_cat}</td>"
                f"<td>{b_type}</td><td>{b_status}</td>"
                f"<td>{b.get('opportunity_score', 0)}</td>"
                f"<td><form method='post' action='/businesses/{b['id']}/regenerate' style='display:inline'><button type='submit'>Bygg om</button></form> "
                f"<form method='post' action='/businesses/{b['id']}/toggle-exclude' style='display:inline'><button type='submit'>{'Ta tillbaka' if b.get('excluded') else 'Exkludera'}</button></form> "
                f"<a href='/businesses/{b['id']}'>Ändra / Historik</a></td></tr>"
            )
        q_escaped = html.escape(q or "")
        html_out = f"""<!doctype html>
<html lang="sv"><head><meta charset="utf-8"><title>Dashboard</title>
<style>body{{font-family:system-ui,sans-serif;margin:24px;background:#f5f5f3;color:#1b1b18}}.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:12px;margin-bottom:20px}}.kpi{{background:#fff;border:1px solid #dcdcd4;border-radius:8px;padding:12px}}.kpi strong{{display:block;font-size:1.4rem;margin-top:4px}}.controls{{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:16px}}button,.btn-link{{padding:8px 12px;border-radius:6px;border:1px solid #222;background:#222;color:#fff;cursor:pointer;text-decoration:none;font-size:.9rem}}.notice{{background:#fff4db;border-left:4px solid #b45309;padding:12px;margin-bottom:16px}}table{{width:100%;border-collapse:collapse;background:#fff}}th,td{{border:1px solid #e2e2da;padding:8px 10px;text-align:left;font-size:.9rem}}</style>
</head><body>
  <h1>Svenska Lokala Företag — Hemsideautomation</h1>
  {f"<div class='notice'>{setup_notice}</div>" if setup_notice else ""}
  <div class="grid">
    <div class="kpi"><span>Hittade</span><strong>{stats['total_businesses']}</strong></div>
    <div class="kpi"><span>Utan hemsida</span><strong>{stats['no_website']}</strong></div>
    <div class="kpi"><span>Premium</span><strong>{stats['premium_websites']}</strong></div>
    <div class="kpi"><span>Basic</span><strong>{stats['basic_websites']}</strong></div>
    <div class="kpi"><span>QR-menyer</span><strong>{stats['qr_menus']}</strong></div>
    <div class="kpi"><span>Byggda</span><strong>{stats['successful_generations']}</strong></div>
    <div class="kpi"><span>Misslyckade</span><strong>{stats['failed_generations']}</strong></div>
    <div class="kpi"><span>Väntar</span><strong>{stats['awaiting_generation']}</strong></div>
    <div class="kpi"><span>Senaste sökning</span><strong>{html.escape(str(stats['last_discovery_run']))}</strong></div>
    <div class="kpi"><span>Nästa körning</span><strong>{html.escape(str(stats['next_scheduled_run']))}</strong></div>
  </div>
  <div class="controls">
    <form method="post" action="/automation/start"><button type="submit">Starta automatik</button></form>
    <form method="post" action="/automation/stop"><button type="submit">Pausa automatik</button></form>
    <form method="post" action="/actions/discover"><button type="submit">Sök företag nu</button></form>
    <form method="post" action="/actions/generate"><button type="submit">Bygg hemsidor nu</button></form>
    <form method="post" action="/actions/open-folder"><button type="submit">Öppna sidmappen</button></form>
    <a class="btn-link" href="/export.csv">Exportera CSV</a>
  </div>
  <form method="get" action="/" style="margin-bottom:16px">
    <input type="text" name="q" value="{q_escaped}" placeholder="Sök namn, stad, kategori, adress">
    <button type="submit">Sök</button>
  </form>
  <table><thead><tr><th>ID</th><th>Företag</th><th>Stad</th><th>Kategori</th><th>Typ</th><th>Status</th><th>Poäng</th><th>Åtgärder</th></tr></thead>
  <tbody>{''.join(rows_html) or '<tr><td colspan="8">Inga företag sparade ännu.</td></tr>'}</tbody></table>
  <h2>Senaste körningar ({len(runs)}) &amp; Fel ({len(errors)})</h2>
  <pre>{html.escape(str(runs[:5]))}</pre><pre>{html.escape(str(errors[:5]))}</pre>
</body></html>"""
        return HTMLResponse(content=html_out)

    @app.post("/automation/start")
    async def start_auto() -> RedirectResponse:
        engine.start_scheduler()
        return RedirectResponse(url="/", status_code=303)

    @app.post("/automation/stop")
    async def stop_auto() -> RedirectResponse:
        engine.stop_scheduler()
        return RedirectResponse(url="/", status_code=303)

    @app.post("/actions/discover")
    async def action_discover() -> RedirectResponse:
        try:
            await engine.run_discovery_only()
        except Exception:
            pass
        return RedirectResponse(url="/", status_code=303)

    @app.post("/actions/generate")
    async def action_generate() -> RedirectResponse:
        try:
            await engine.run_generation_only()
        except Exception:
            pass
        return RedirectResponse(url="/", status_code=303)

    @app.post("/actions/open-folder")
    async def action_open_folder() -> RedirectResponse:
        folder = str(settings.output_dir)
        try:
            if sys.platform.startswith("win"):
                os.startfile(folder)  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", folder])
            else:
                subprocess.Popen(["xdg-open", folder])
        except Exception as exc:
            db.log_error("dashboard.open_folder", str(exc))
        return RedirectResponse(url="/", status_code=303)

    @app.get("/businesses/{business_id}", response_class=HTMLResponse)
    async def business_detail(business_id: int) -> HTMLResponse:
        biz = db.get_business(business_id)
        if not biz:
            return HTMLResponse("<h1>Företaget hittades inte</h1>", status_code=404)
        hist = db.get_history(business_id)
        return HTMLResponse(
            f"""<!doctype html><html lang="sv"><body><p><a href="/">Tillbaka</a></p><h1>{html.escape(str(biz['business_name']))}</h1>
            <form method="post" action="/businesses/{business_id}/update">
              <p><label>Kategori: <input name="business_category" value="{html.escape(str(biz.get('business_category') or ''))}"></label></p>
              <p><label>Adress: <input name="address" value="{html.escape(str(biz.get('address') or ''))}"></label></p>
              <p><label>Stad: <input name="city" value="{html.escape(str(biz.get('city') or ''))}"></label></p>
              <p><label>Telefon: <input name="phone_number" value="{html.escape(str(biz.get('phone_number') or ''))}"></label></p>
              <p><label>Hemsida URL: <input name="website_url" value="{html.escape(str(biz.get('website_url') or ''))}"></label></p>
              <p><label>Kontaktstatus: <input name="contact_status" value="{html.escape(str(biz.get('contact_status') or 'not_contacted'))}"></label></p>
              <p><label>Anteckningar: <input name="notes" value="{html.escape(str(biz.get('notes') or ''))}"></label></p>
              <button type="submit">Spara &amp; Räkna om poäng</button>
            </form><h2>Historik</h2><pre>{html.escape(str(hist))}</pre></body></html>"""
        )

    @app.post("/businesses/{business_id}/update")
    async def update_business(
        business_id: int,
        business_category: str = Form(""),
        address: str = Form(""),
        city: str = Form(""),
        phone_number: str = Form(""),
        website_url: str = Form(""),
        contact_status: str = Form("not_contacted"),
        notes: str = Form(""),
    ) -> RedirectResponse:
        biz = db.get_business(business_id)
        if biz:
            merged = {
                **biz,
                "business_category": business_category.strip() or biz["business_category"],
                "address": address.strip() or None,
                "city": city.strip() or biz["city"],
                "phone_number": phone_number.strip() or None,
                "website_url": website_url.strip() or None,
                "contact_status": contact_status.strip() or "not_contacted",
                "notes": notes,
            }
            score, reasons = score_business_opportunity(merged)
            merged["opportunity_score"] = score
            merged["opportunity_reasons"] = reasons
            merged["website_type"] = classify_website_type(merged["business_category"])
            db.upsert_business(merged, source="dashboard_edit")
        return RedirectResponse(url=f"/businesses/{business_id}", status_code=303)

    @app.post("/businesses/{business_id}/regenerate")
    async def regenerate_business(business_id: int) -> RedirectResponse:
        biz = db.get_business(business_id)
        if biz:
            await engine.generator.generate_for_business(biz, verify_first=False)
        return RedirectResponse(url="/", status_code=303)

    @app.post("/businesses/{business_id}/toggle-exclude")
    async def toggle_exclude(business_id: int) -> RedirectResponse:
        biz = db.get_business(business_id)
        if biz:
            db.upsert_business({**biz, "excluded": 0 if biz.get("excluded") else 1}, source="dashboard_exclude")
        return RedirectResponse(url="/", status_code=303)

    @app.get("/export.csv")
    async def export_csv() -> PlainTextResponse:
        csv_text = export_businesses_csv(db, settings.logs_dir / "businesses_export.csv")
        return PlainTextResponse(
            content=csv_text,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": "attachment; filename=businesses_export.csv"},
        )

    return app


logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger(__name__)


async def run_once(mode: str = "full") -> dict[str, Any]:
    settings.ensure_directories()
    db = DatabaseManager(settings.db_path)
    engine = AutomationEngine(db)
    engine.recover_on_startup()
    if mode == "discover":
        return await engine.run_discovery_only()
    if mode == "generate":
        return await engine.run_generation_only()
    return await engine.run_hourly_cycle(run_type="manual_full")


async def run_daemon(with_dashboard: bool = True) -> None:
    settings.ensure_directories()
    db = DatabaseManager(settings.db_path)
    engine = AutomationEngine(db)
    engine.recover_on_startup()
    stop_event = asyncio.Event()

    def _handle_signal() -> None:
        logger.info("Avslutningssignal mottagen; stänger ned snyggt...")
        stop_event.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _handle_signal)
        except NotImplementedError:
            pass

    if settings.enable_hourly_scheduler:
        engine.start_scheduler()

    try:
        if with_dashboard:
            app = create_app(db, engine)
            server = uvicorn.Server(
                uvicorn.Config(app, host=settings.dashboard_host, port=settings.dashboard_port, log_level="info")
            )
            server_task = asyncio.create_task(server.serve())
            stop_task = asyncio.create_task(stop_event.wait())
            _, pending = await asyncio.wait([server_task, stop_task], return_when=asyncio.FIRST_COMPLETED)
            for p in pending:
                p.cancel()
            server.should_exit = True
            await asyncio.gather(server_task, return_exceptions=True)
        else:
            await stop_event.wait()
    finally:
        engine.stop_scheduler()


def main() -> None:
    parser = argparse.ArgumentParser(description="Svenska Lokala Företag — Hemsideautomation")
    parser.add_argument("--once", choices=["full", "discover", "generate"], help="Kör en omgång manuellt och avsluta")
    parser.add_argument("--no-dashboard", action="store_true", help="Kör schemaläggaren utan webbdashboard")
    args = parser.parse_args()
    if args.once:
        print(asyncio.run(run_once(mode=args.once)))
    else:
        asyncio.run(run_daemon(with_dashboard=not args.no_dashboard))


if __name__ == "__main__":
    main()
