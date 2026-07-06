"""Persistance SQLite : analyses, corrections (apprentissage), événements calendrier.

Les champs contenant des données personnelles ou des secrets (tokens OAuth,
corps de mails, brouillons, paramètres) sont **chiffrés au repos** via le
module `crypto` (Fernet/AES-128). Voir backend/crypto.py.
"""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Iterator, Optional

from . import crypto


_DEFAULT_DB = Path(__file__).resolve().parent.parent / "data" / "notaire_ai.db"
DB_PATH = Path(os.environ.get("NOTAIRE_AI_DB", str(_DEFAULT_DB)))

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    display_name TEXT,
    enc_salt TEXT NOT NULL,  -- base64, utilisé pour PBKDF2 → clé Fernet du user
    created_at TEXT NOT NULL,
    last_login_at TEXT
);

CREATE TABLE IF NOT EXISTS analyses (
    user_id INTEGER NOT NULL,
    email_id TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (user_id, email_id)
);

CREATE TABLE IF NOT EXISTS corrections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    email_id TEXT NOT NULL,
    email_subject TEXT NOT NULL,
    email_body TEXT NOT NULL,
    category TEXT NOT NULL,
    ai_draft TEXT NOT NULL,
    final_reply TEXT NOT NULL,
    edited INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_corrections_user ON corrections(user_id);
CREATE INDEX IF NOT EXISTS idx_corrections_user_cat ON corrections(user_id, category);

CREATE TABLE IF NOT EXISTS calendar_events (
    id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    title TEXT NOT NULL,
    start TEXT NOT NULL,
    end TEXT NOT NULL,
    notes TEXT,
    client_email TEXT,
    created_by_ai INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_calendar_user ON calendar_events(user_id);

CREATE TABLE IF NOT EXISTS notary_settings (
    user_id INTEGER PRIMARY KEY,
    payload TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS microsoft_tokens (
    user_id INTEGER PRIMARY KEY,
    payload TEXT NOT NULL,
    email TEXT,
    display_name TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS google_tokens (
    user_id INTEGER PRIMARY KEY,
    payload TEXT NOT NULL,
    email TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS gmail_tokens (
    user_id INTEGER PRIMARY KEY,
    payload TEXT NOT NULL,
    email TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS notary_style_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    rule TEXT NOT NULL,            -- chiffrée
    source_consigne TEXT,           -- chiffrée
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_style_rules_user ON notary_style_rules(user_id);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    user_id INTEGER,
    action TEXT NOT NULL,
    ip TEXT,
    user_agent TEXT,
    details TEXT
);
CREATE INDEX IF NOT EXISTS idx_audit_user ON audit_log(user_id, timestamp);
CREATE INDEX IF NOT EXISTS idx_audit_action ON audit_log(action, timestamp);
"""


def _migrate_legacy_tables(conn: sqlite3.Connection) -> None:
    """Drop les anciennes tables single-user si elles existent sans user_id."""
    for table in ("analyses", "corrections", "calendar_events",
                  "notary_settings", "microsoft_tokens", "google_tokens"):
        try:
            cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]
        except sqlite3.OperationalError:
            cols = []
        if cols and "user_id" not in cols:
            print(f"[storage] migration : drop ancienne table {table} (sans user_id)")
            conn.execute(f"DROP TABLE {table}")

DEFAULT_SETTINGS = {
    "study_name": "",        # ex: "Étude Dupont & Associés"
    "notary_name": "",       # ex: "Maître Sophie Dupont"
    "notary_title": "",      # ex: "Notaire associée"
    "address": "",           # ex: "12 rue des Lilas, 75001 Paris"
    "phone": "",             # ex: "01 23 45 67 89"
    "email": "",             # ex: "contact@etude-dupont.fr"
    "extra_signature_line": "",  # ligne libre, ex: "Membre de la Chambre des Notaires de Paris"
    "signature_image_data_url": "",  # data URL "data:image/png;base64,..." pour le logo
}

# Champs avec une taille potentiellement grande (pas tronqués comme les autres)
LARGE_SETTING_KEYS = {"signature_image_data_url"}
MAX_IMAGE_DATA_URL_LEN = 400_000  # ≈ 300 Ko base64 = ~225 Ko brut, largement assez pour un logo


def get_settings(user_id: int) -> dict:
    with connect() as conn:
        row = conn.execute(
            "SELECT payload FROM notary_settings WHERE user_id = ?",
            (user_id,),
        ).fetchone()
    if row:
        try:
            data = json.loads(crypto.decrypt(user_id, row["payload"]))
        except (ValueError, TypeError):
            data = {}
    else:
        data = {}
    return {**DEFAULT_SETTINGS, **data}


# --- Users (auth) -----------------------------------------------------------


def create_user(email: str, password_hash: str, enc_salt: str, display_name: Optional[str] = None) -> int:
    with connect() as conn:
        cur = conn.execute(
            "INSERT INTO users (email, password_hash, display_name, enc_salt, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (email.lower().strip(), password_hash, display_name, enc_salt, datetime.utcnow().isoformat()),
        )
        return int(cur.lastrowid)


def get_user_by_email(email: str) -> Optional[dict]:
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE email = ?",
            (email.lower().strip(),),
        ).fetchone()
    return dict(row) if row else None


def get_user_by_id(user_id: int) -> Optional[dict]:
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE id = ?",
            (user_id,),
        ).fetchone()
    return dict(row) if row else None


def update_last_login(user_id: int) -> None:
    with connect() as conn:
        conn.execute(
            "UPDATE users SET last_login_at = ? WHERE id = ?",
            (datetime.utcnow().isoformat(), user_id),
        )


def delete_user_and_data(user_id: int) -> dict:
    """RGPD : droit à l'effacement. Supprime TOUTES les données d'un utilisateur.
    Le log d'audit est conservé (légalement requis) mais anonymisé."""
    counts: dict = {}
    with connect() as conn:
        for table in ("analyses", "corrections", "calendar_events",
                      "notary_settings", "microsoft_tokens", "google_tokens",
                      "gmail_tokens", "notary_style_rules"):
            cur = conn.execute(f"DELETE FROM {table} WHERE user_id = ?", (user_id,))
            counts[table] = cur.rowcount
        # Anonymise le log d'audit (on garde pour conformité mais on retire l'identité)
        conn.execute(
            "UPDATE audit_log SET user_id = NULL, ip = NULL, user_agent = NULL "
            "WHERE user_id = ?",
            (user_id,),
        )
        cur = conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
        counts["users"] = cur.rowcount
    return counts


# --- Audit log --------------------------------------------------------------


def log_audit(
    user_id: Optional[int],
    action: str,
    *,
    ip: Optional[str] = None,
    user_agent: Optional[str] = None,
    details: Optional[str] = None,
) -> None:
    """Append-only. NE JAMAIS faire de DELETE/UPDATE sur cette table."""
    try:
        with connect() as conn:
            conn.execute(
                "INSERT INTO audit_log (timestamp, user_id, action, ip, user_agent, details) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (datetime.utcnow().isoformat(), user_id, action, ip, user_agent, details),
            )
    except Exception as e:
        # On ne fait JAMAIS planter une requête pour un log raté. On affiche.
        print(f"[audit_log] erreur (non bloquante) : {e}")


# --- Style rules (apprentissage de la voix du notaire) ----------------------

MAX_STYLE_RULES_PER_USER = 20


def add_style_rule(user_id: int, rule: str, source_consigne: str = "") -> Optional[int]:
    rule_clean = (rule or "").strip()
    if not rule_clean:
        return None
    # Dédoublonnage : ne pas ajouter si la règle existe déjà (texte clair identique)
    existing = get_style_rules(user_id)
    if any(r["rule"].strip().lower() == rule_clean.lower() for r in existing):
        return None
    # Cap à MAX_STYLE_RULES_PER_USER — supprime la plus ancienne si dépassement
    if len(existing) >= MAX_STYLE_RULES_PER_USER:
        oldest_id = min(r["id"] for r in existing)
        delete_style_rule(user_id, oldest_id)
    with connect() as conn:
        cur = conn.execute(
            "INSERT INTO notary_style_rules (user_id, rule, source_consigne, created_at) "
            "VALUES (?, ?, ?, ?)",
            (
                user_id,
                crypto.encrypt(user_id, rule_clean),
                crypto.encrypt(user_id, source_consigne or ""),
                datetime.utcnow().isoformat(),
            ),
        )
        return int(cur.lastrowid)


def get_style_rules(user_id: int) -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT id, rule, source_consigne, created_at FROM notary_style_rules "
            "WHERE user_id = ? ORDER BY created_at ASC",
            (user_id,),
        ).fetchall()
    out: list[dict] = []
    for r in rows:
        d = dict(r)
        d["rule"] = crypto.decrypt(user_id, d["rule"])
        d["source_consigne"] = crypto.decrypt(user_id, d.get("source_consigne") or "")
        out.append(d)
    return out


def delete_style_rule(user_id: int, rule_id: int) -> int:
    with connect() as conn:
        cur = conn.execute(
            "DELETE FROM notary_style_rules WHERE user_id = ? AND id = ?",
            (user_id, rule_id),
        )
        return cur.rowcount


def clear_style_rules(user_id: int) -> int:
    with connect() as conn:
        cur = conn.execute(
            "DELETE FROM notary_style_rules WHERE user_id = ?", (user_id,)
        )
        return cur.rowcount


def fetch_audit_log(user_id: int, limit: int = 200) -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT id, timestamp, action, ip, details FROM audit_log "
            "WHERE user_id = ? ORDER BY timestamp DESC LIMIT ?",
            (user_id, limit),
        ).fetchall()
    return [dict(r) for r in rows]


def save_settings(user_id: int, payload: dict) -> dict:
    cleaned = {}
    for k in DEFAULT_SETTINGS:
        val = (payload.get(k) or "")
        if k not in LARGE_SETTING_KEYS:
            val = val.strip()
        cleaned[k] = val

    # Garde-fou taille image
    img = cleaned.get("signature_image_data_url", "")
    if img and len(img) > MAX_IMAGE_DATA_URL_LEN:
        raise ValueError(
            f"Image de signature trop volumineuse ({len(img)} caractères). "
            f"Limite : {MAX_IMAGE_DATA_URL_LEN}. Réduis la résolution / compresse le PNG."
        )
    if img and not img.startswith("data:image/"):
        raise ValueError("signature_image_data_url doit être un data URL image valide (data:image/...).")

    with connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO notary_settings (user_id, payload, updated_at) VALUES (?, ?, ?)",
            (
                user_id,
                crypto.encrypt(user_id, json.dumps(cleaned, ensure_ascii=False)),
                datetime.utcnow().isoformat(),
            ),
        )
    return cleaned


@contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db() -> None:
    with connect() as conn:
        _migrate_legacy_tables(conn)
        conn.executescript(SCHEMA)


# --- Analyses ---------------------------------------------------------------


def save_analysis(user_id: int, email_id: str, payload: dict) -> None:
    encrypted = crypto.encrypt(user_id, json.dumps(payload, default=str))
    with connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO analyses (user_id, email_id, payload, created_at) "
            "VALUES (?, ?, ?, ?)",
            (user_id, email_id, encrypted, datetime.utcnow().isoformat()),
        )


def get_analysis(user_id: int, email_id: str) -> Optional[dict]:
    with connect() as conn:
        row = conn.execute(
            "SELECT payload FROM analyses WHERE user_id = ? AND email_id = ?",
            (user_id, email_id),
        ).fetchone()
    if not row:
        return None
    try:
        return json.loads(crypto.decrypt(user_id, row["payload"]))
    except (ValueError, TypeError):
        return None


# --- Corrections (apprentissage) -------------------------------------------


def save_correction(
    *,
    user_id: int,
    email_id: str,
    email_subject: str,
    email_body: str,
    category: str,
    ai_draft: str,
    final_reply: str,
    edited: bool,
) -> None:
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO corrections
                (user_id, email_id, email_subject, email_body, category, ai_draft, final_reply, edited, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                user_id,
                email_id,
                crypto.encrypt(user_id, email_subject),
                crypto.encrypt(user_id, email_body),
                category,  # catégorie NON chiffrée (besoin de filtrer dessus)
                crypto.encrypt(user_id, ai_draft),
                crypto.encrypt(user_id, final_reply),
                1 if edited else 0,
                datetime.utcnow().isoformat(),
            ),
        )


def _decrypt_correction(user_id: int, row: sqlite3.Row) -> dict:
    d = dict(row)
    for k in ("email_subject", "email_body", "ai_draft", "final_reply"):
        if k in d and d[k]:
            d[k] = crypto.decrypt(user_id, d[k])
    return d


def fetch_examples_for_category(user_id: int, category: str, limit: int = 3) -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT email_subject, email_body, ai_draft, final_reply
            FROM corrections
            WHERE user_id = ? AND category = ? AND edited = 1
            ORDER BY created_at DESC
            LIMIT ?
            """,
            (user_id, category, limit),
        ).fetchall()
    return [_decrypt_correction(user_id, r) for r in rows]


def all_corrections(user_id: int) -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM corrections WHERE user_id = ? ORDER BY created_at DESC",
            (user_id,),
        ).fetchall()
    return [_decrypt_correction(user_id, r) for r in rows]


# --- Calendrier -------------------------------------------------------------


def save_event(user_id: int, event: dict) -> None:
    with connect() as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO calendar_events
                (id, user_id, title, start, end, notes, client_email, created_by_ai, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event["id"],
                user_id,
                event["title"],
                str(event["start"]),
                str(event["end"]),
                event.get("notes", ""),
                event.get("client_email"),
                1 if event.get("created_by_ai") else 0,
                datetime.utcnow().isoformat(),
            ),
        )


def list_events(user_id: int) -> list[dict]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM calendar_events WHERE user_id = ? ORDER BY start ASC",
            (user_id,),
        ).fetchall()
    return [dict(r) for r in rows]
