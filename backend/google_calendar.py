"""Intégration Google Calendar API via OAuth2 utilisateur.

Setup (côté Google Cloud Console, fait une fois) :
    1. https://console.cloud.google.com → nouveau projet "NotaireAI"
    2. APIs & Services → Library → "Google Calendar API" → Enable
    3. APIs & Services → OAuth consent screen → External → fill in app name + ton email
    4. APIs & Services → Credentials → Create credentials → OAuth client ID
       - Application type : Web application
       - Authorized redirect URIs : http://localhost:8765/auth/google/callback
    5. Download JSON, rename it `client_secret.json`, mets-le dans C:/dev/notaire-ai/
    6. Dans .env, ajoute : GOOGLE_CALENDAR_ENABLED=true

Flux runtime :
    - L'utilisateur clique "Connecter Google Calendar" dans l'UI
    - Le backend le redirige vers Google OAuth → consentement → callback
    - Le refresh token est stocké chiffré dans SQLite (table google_tokens)
    - À chaque validation de RDV, on appelle create_event() qui utilise ce token
"""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

# OAuth en local utilise http://localhost — oauthlib refuse par défaut.
# Ce flag est sûr pour du dev local (ne JAMAIS l'activer en production).
os.environ.setdefault("OAUTHLIB_INSECURE_TRANSPORT", "1")
# Permet aussi des scopes légèrement différents (Google ajoute parfois "openid" automatiquement).
os.environ.setdefault("OAUTHLIB_RELAX_TOKEN_SCOPE", "1")

ROOT = Path(__file__).resolve().parent.parent
CLIENT_SECRET_PATH = ROOT / "client_secret.json"
SCOPES = [
    "https://www.googleapis.com/auth/calendar.events",
    "https://www.googleapis.com/auth/calendar.readonly",
]
REDIRECT_URI = os.environ.get(
    "GOOGLE_REDIRECT_URI", "http://localhost:8765/auth/google/callback"
)


def is_enabled() -> bool:
    enabled_flag = os.environ.get("GOOGLE_CALENDAR_ENABLED", "").lower() == "true"
    has_creds = (
        CLIENT_SECRET_PATH.exists()
        or (bool(os.environ.get("GOOGLE_CLIENT_ID"))
            and bool(os.environ.get("GOOGLE_CLIENT_SECRET")))
    )
    return enabled_flag and has_creds


class GoogleCalendarError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# Stockage du token (réutilise la base SQLite)
# ---------------------------------------------------------------------------


def _save_token(user_id: int, token_payload: dict, email: Optional[str] = None) -> None:
    from . import crypto, storage
    with storage.connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO google_tokens (user_id, payload, email, updated_at) "
            "VALUES (?, ?, ?, ?)",
            (user_id, crypto.encrypt(user_id, json.dumps(token_payload)), email, datetime.utcnow().isoformat()),
        )


def _load_token(user_id: int) -> Optional[dict]:
    from . import crypto, storage
    with storage.connect() as conn:
        row = conn.execute(
            "SELECT payload, email FROM google_tokens WHERE user_id = ?",
            (user_id,),
        ).fetchone()
    if not row:
        return None
    try:
        data = json.loads(crypto.decrypt(user_id, row["payload"]))
    except (ValueError, TypeError):
        return None
    data["_email"] = row["email"]
    return data


def status(user_id: Optional[int] = None) -> dict:
    if not is_enabled():
        return {"enabled": False, "reason": "GOOGLE_CALENDAR_ENABLED non actif ou client_secret.json manquant"}
    tok = _load_token(user_id) if user_id else None
    return {
        "enabled": True,
        "connected": tok is not None,
        "account": tok.get("_email") if tok else None,
    }


# ---------------------------------------------------------------------------
# Flux OAuth
# ---------------------------------------------------------------------------


def _flow():
    try:
        from google_auth_oauthlib.flow import Flow
    except ImportError as e:
        raise GoogleCalendarError(
            "google-auth-oauthlib non installé. Ajoute-le dans requirements.txt et pip install."
        ) from e
    # Préférence : env vars (GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET) ;
    # fallback : client_secret.json.
    client_id = os.environ.get("GOOGLE_CLIENT_ID", "").strip()
    client_secret = os.environ.get("GOOGLE_CLIENT_SECRET", "").strip()
    if client_id and client_secret:
        client_config = {
            "web": {
                "client_id": client_id,
                "client_secret": client_secret,
                "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                "token_uri": "https://oauth2.googleapis.com/token",
                "redirect_uris": [REDIRECT_URI],
            }
        }
        return Flow.from_client_config(client_config, scopes=SCOPES, redirect_uri=REDIRECT_URI)
    if CLIENT_SECRET_PATH.exists():
        return Flow.from_client_secrets_file(
            str(CLIENT_SECRET_PATH), scopes=SCOPES, redirect_uri=REDIRECT_URI,
        )
    raise GoogleCalendarError("Aucune configuration OAuth Google disponible (env ou client_secret.json).")


# Persistance du code_verifier PKCE entre /auth/google et le callback.
# Google génère un challenge à la première étape, on doit envoyer le verifier
# correspondant à la seconde. Si on recrée un Flow vierge, le verifier est
# perdu → erreur "Missing code verifier".
_pending_pkce: dict[str, str] = {}


def build_auth_url() -> str:
    flow = _flow()
    url, state = flow.authorization_url(
        access_type="offline",
        include_granted_scopes="true",
        prompt="consent",  # force refresh_token
    )
    # Mémorise le verifier — keyed par state pour qu'on retrouve le bon au callback
    if flow.code_verifier:
        _pending_pkce[state] = flow.code_verifier
        # garde aussi sous "latest" comme fallback
        _pending_pkce["__latest__"] = flow.code_verifier
    return url


def handle_oauth_callback(user_id: int, authorization_response_url: str) -> str:
    """Échange le code contre des tokens et les stocke. Retourne l'email connecté."""
    try:
        # Récupère le state passé en query string pour retrouver le verifier
        from urllib.parse import urlparse, parse_qs
        qs = parse_qs(urlparse(authorization_response_url).query)
        cb_state = (qs.get("state") or [""])[0]
        verifier = _pending_pkce.get(cb_state) or _pending_pkce.get("__latest__")

        flow = _flow()
        if verifier:
            flow.code_verifier = verifier
        flow.fetch_token(authorization_response=authorization_response_url)
        # Nettoyage
        _pending_pkce.pop(cb_state, None)
    except Exception as e:
        # Remonte l'erreur exacte (InsecureTransport, scope mismatch, etc.)
        raise GoogleCalendarError(
            f"Échec OAuth ({type(e).__name__}) : {e}"
        ) from e

    creds = flow.credentials
    if not creds.refresh_token:
        raise GoogleCalendarError(
            "Pas de refresh_token reçu. Cause : Google ne le redonne qu'à la première "
            "autorisation. Va sur https://myaccount.google.com/permissions, retire "
            "l'accès de 'NotaireAI', puis recommence /auth/google."
        )

    # Récupère l'email via userinfo (échec silencieux acceptable)
    email = None
    try:
        from googleapiclient.discovery import build
        service = build("oauth2", "v2", credentials=creds, cache_discovery=False)
        info = service.userinfo().get().execute()
        email = info.get("email")
    except Exception as e:
        print(f"[google_calendar] userinfo échec (non bloquant) : {e}")

    _save_token(
        user_id,
        {
            "token": creds.token,
            "refresh_token": creds.refresh_token,
            "token_uri": creds.token_uri,
            "client_id": creds.client_id,
            "client_secret": creds.client_secret,
            "scopes": creds.scopes,
        },
        email=email,
    )
    return email or "(connecté)"


def _credentials(user_id: int):
    from google.oauth2.credentials import Credentials
    tok = _load_token(user_id)
    if not tok:
        raise GoogleCalendarError("Pas connecté. Va sur /auth/google.")
    tok.pop("_email", None)
    return Credentials(**tok)


# ---------------------------------------------------------------------------
# API : create_event, list_events, freebusy
# ---------------------------------------------------------------------------


def create_event(
    *,
    user_id: int,
    title: str,
    start: datetime,
    end: datetime,
    description: str = "",
    attendee_email: Optional[str] = None,
    color_id: str = "5",  # banana / jaune pour les events IA
) -> dict:
    """Crée un event Google Calendar et retourne {id, htmlLink}."""
    from googleapiclient.discovery import build

    creds = _credentials(user_id)
    service = build("calendar", "v3", credentials=creds, cache_discovery=False)
    body: dict = {
        "summary": title,
        "description": description,
        "start": {"dateTime": start.isoformat(), "timeZone": "Europe/Paris"},
        "end": {"dateTime": end.isoformat(), "timeZone": "Europe/Paris"},
        "colorId": color_id,
    }
    if attendee_email:
        body["attendees"] = [{"email": attendee_email}]
    event = (
        service.events()
        .insert(calendarId="primary", body=body, sendUpdates="none")
        .execute()
    )
    return {"id": event["id"], "htmlLink": event.get("htmlLink", "")}


def list_busy_slots(user_id: int, start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
    """Renvoie les plages occupées entre start et end."""
    from googleapiclient.discovery import build

    creds = _credentials(user_id)
    service = build("calendar", "v3", credentials=creds, cache_discovery=False)
    body = {
        "timeMin": start.isoformat() + "Z" if start.tzinfo is None else start.isoformat(),
        "timeMax": end.isoformat() + "Z" if end.tzinfo is None else end.isoformat(),
        "timeZone": "Europe/Paris",
        "items": [{"id": "primary"}],
    }
    resp = service.freebusy().query(body=body).execute()
    busy = resp["calendars"]["primary"].get("busy", [])
    out = []
    for b in busy:
        try:
            out.append((datetime.fromisoformat(b["start"].replace("Z", "+00:00")),
                        datetime.fromisoformat(b["end"].replace("Z", "+00:00"))))
        except Exception:
            continue
    return out
