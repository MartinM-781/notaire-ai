"""Backend FastAPI - NotaireAI.

Lancement (depuis C:/dev/notaire-ai) :
    uvicorn backend.main:app --reload --port 8000

Le frontend statique est servi sur http://localhost:8000/
L'API est sous /api.
"""
from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional

# Charge automatiquement le .env du projet, s'il existe.
try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
except ImportError:
    pass

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import re

from fastapi import Depends, Request
from fastapi.responses import RedirectResponse
from starlette.middleware.sessions import SessionMiddleware

from . import auth, crypto, gmail, google_calendar, mail_imap, microsoft_graph, storage
from .llm import analyse_email, extract_slot_from_reply, extract_style_rules


# Extraction de numéro de téléphone français (fixe ou mobile)
_PHONE_RE = re.compile(
    r"(?:\+33[\s.\-]?[1-9]|0[1-9])(?:[\s.\-]?\d{2}){4}"
)


def _extract_phone(text: str) -> str | None:
    if not text:
        return None
    m = _PHONE_RE.search(text)
    if not m:
        return None
    raw = m.group(0)
    # Normalisation : enlève points et tirets, normalise les espaces
    cleaned = re.sub(r"[.\-]", " ", raw)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned
from .models import (
    CATEGORY_LABELS,
    Analysis,
    CalendarEvent,
    Email,
    ValidationAction,
)

ROOT = Path(__file__).resolve().parent.parent
EMAILS_PATH = ROOT / "data" / "emails.json"
FRONTEND_PATH = ROOT / "frontend"

# Cache mémoire des emails IMAP/Graph par utilisateur.
_imap_cache_by_user: dict[int, list[Email]] = {}
_imap_loaded_at_by_user: dict[int, datetime] = {}

app = FastAPI(title="NotaireAI", version="0.2.0")

# IMPORTANT : SessionMiddleware avant CORS, sinon les cookies ne sont pas signés.
app.add_middleware(
    SessionMiddleware,
    secret_key=auth.session_secret(),
    session_cookie="notaireai_session",
    max_age=60 * 60 * 24 * 14,  # 14 jours
    same_site="lax",
    https_only=False,  # passera à True en prod
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------------------------------------------------------------------------
# Auth dependency : injecte l'utilisateur courant ou renvoie 401
# ---------------------------------------------------------------------------


def get_current_user_optional(request: Request) -> dict | None:
    user_id = request.session.get("user_id") if hasattr(request, "session") else None
    if not user_id:
        return None
    user = storage.get_user_by_id(int(user_id))
    return user


def get_current_user(request: Request) -> dict:
    user = get_current_user_optional(request)
    if not user:
        raise HTTPException(status_code=401, detail="Non authentifié")
    # La clé de chiffrement du user doit être en mémoire. Si elle n'y est pas
    # (serveur redémarré, ou logout côté process), on force la re-connexion.
    if not crypto.has_key(user["id"]):
        request.session.clear()
        raise HTTPException(
            status_code=401,
            detail="Session expirée (clé de chiffrement perdue après redémarrage). Reconnecte-toi.",
        )
    return user


def _request_ip(request: Request) -> str:
    # X-Forwarded-For en prod derrière proxy (Clever Cloud)
    fwd = request.headers.get("X-Forwarded-For") or ""
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _audit(request: Request, user_id: Optional[int], action: str, details: Optional[str] = None) -> None:
    storage.log_audit(
        user_id,
        action,
        ip=_request_ip(request),
        user_agent=(request.headers.get("User-Agent") or "")[:200],
        details=details,
    )


# ---------------------------------------------------------------------------
# Rate limiting login (in-memory, sliding window)
# ---------------------------------------------------------------------------
# Tableau {ip: [timestamps des échecs récents]}. Sliding window de 15 min.
_LOGIN_FAILURES: dict[str, list[datetime]] = {}
_LOGIN_MAX_ATTEMPTS = 5
_LOGIN_WINDOW = timedelta(minutes=15)


def _login_rate_check(request: Request) -> None:
    ip = _request_ip(request)
    now = datetime.utcnow()
    cutoff = now - _LOGIN_WINDOW
    fails = [t for t in _LOGIN_FAILURES.get(ip, []) if t > cutoff]
    _LOGIN_FAILURES[ip] = fails
    if len(fails) >= _LOGIN_MAX_ATTEMPTS:
        oldest = min(fails)
        retry_after_sec = int((oldest + _LOGIN_WINDOW - now).total_seconds())
        _audit(request, None, "login_rate_limited", details=f"ip={ip} attempts={len(fails)}")
        raise HTTPException(
            status_code=429,
            detail=f"Trop d'essais. Réessaie dans {max(60, retry_after_sec)} secondes.",
            headers={"Retry-After": str(max(60, retry_after_sec))},
        )


def _login_rate_record_fail(request: Request) -> None:
    ip = _request_ip(request)
    _LOGIN_FAILURES.setdefault(ip, []).append(datetime.utcnow())


def _login_rate_reset(request: Request) -> None:
    _LOGIN_FAILURES.pop(_request_ip(request), None)


@app.on_event("startup")
def _startup() -> None:
    storage.init_db()


# ---------------------------------------------------------------------------
# Données mail simulées
# ---------------------------------------------------------------------------


def _load_emails(user_id: int, force_refresh: bool = False) -> list[Email]:
    """Charge les mails. Détecte automatiquement le backend connecté
    par l'utilisateur (Microsoft Outlook OU Gmail). Sinon, fallback IMAP
    ou data simulé.
    """
    # Priorité : Microsoft Graph s'il est connecté pour ce user
    if microsoft_graph.is_enabled() and microsoft_graph.status(user_id).get("connected"):
        cache = _imap_cache_by_user.get(user_id) or []
        if force_refresh or not cache:
            try:
                cache = microsoft_graph.fetch_inbox(user_id)
            except microsoft_graph.GraphError:
                return []
            _imap_cache_by_user[user_id] = cache
            _imap_loaded_at_by_user[user_id] = datetime.utcnow()
        return cache

    # Sinon : Gmail s'il est connecté pour ce user
    if gmail.is_enabled() and gmail.status(user_id).get("connected"):
        cache = _imap_cache_by_user.get(user_id) or []
        if force_refresh or not cache:
            try:
                cache = gmail.fetch_inbox(user_id)
                print(f"[main] _load_emails gmail user={user_id} got {len(cache)} mails")
            except gmail.GmailError as e:
                print(f"[main] _load_emails gmail user={user_id} FAILED : {e}")
                # En cas d'erreur on retourne vide, mais l'erreur est dans les logs serveur
                return []
            _imap_cache_by_user[user_id] = cache
            _imap_loaded_at_by_user[user_id] = datetime.utcnow()
        return cache

    # Aucun backend connecté côté user (mais Graph/Gmail peuvent être activés
    # — pas connecté juste) → liste vide pour afficher le CTA
    if microsoft_graph.is_enabled() or gmail.is_enabled():
        return []

    # Fallback : IMAP basic
    if mail_imap.is_enabled():
        cache = _imap_cache_by_user.get(user_id) or []
        if force_refresh or not cache:
            cache = mail_imap.fetch_inbox()
            _imap_cache_by_user[user_id] = cache
            _imap_loaded_at_by_user[user_id] = datetime.utcnow()
        return cache
    raw = json.loads(EMAILS_PATH.read_text(encoding="utf-8"))
    return [Email(**e) for e in raw]


def _current_mail_mode() -> str:
    if microsoft_graph.is_enabled():
        return "graph"
    if mail_imap.is_enabled():
        return "imap"
    return "simulated"


@app.get("/api/status")
def status(current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    mode = _current_mail_mode()
    uid = current_user["id"]
    base: dict[str, Any] = {
        "mail_mode": mode,
        "imap_loaded_at": (
            _imap_loaded_at_by_user[uid].isoformat()
            if uid in _imap_loaded_at_by_user else None
        ),
        "imap_count": len(_imap_cache_by_user.get(uid) or []),
        "google_calendar": google_calendar.status(uid),
        "microsoft": microsoft_graph.status(uid),
        "gmail": gmail.status(uid),
    }
    if mode == "imap":
        base["imap_user"] = mail_imap._imap_config()["user"]
    return base


@app.post("/api/refresh")
def refresh_inbox(current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    if _current_mail_mode() == "simulated":
        return {"status": "ignored", "reason": "Mode simulé, rien à rafraîchir"}
    uid = current_user["id"]
    # Si Gmail connecté, essaie via Gmail directement (pour récupérer l'erreur réelle)
    if gmail.is_enabled() and gmail.status(uid).get("connected"):
        try:
            cache = gmail.fetch_inbox(uid)
            _imap_cache_by_user[uid] = cache
            _imap_loaded_at_by_user[uid] = datetime.utcnow()
            return {"status": "ok", "count": len(cache)}
        except gmail.GmailError as e:
            raise HTTPException(502, f"Gmail : {e}")
    try:
        emails = _load_emails(uid, force_refresh=True)
        return {"status": "ok", "count": len(emails)}
    except mail_imap.MailError as e:
        raise HTTPException(502, f"IMAP : {e}")
    except microsoft_graph.GraphError as e:
        raise HTTPException(502, f"Microsoft Graph : {e}")


# ---------------------------------------------------------------------------
# Paramètres notaire (étude, nom, signature…)
# ---------------------------------------------------------------------------


class NotarySettings(BaseModel):
    study_name: str = ""
    notary_name: str = ""
    notary_title: str = ""
    address: str = ""
    phone: str = ""
    email: str = ""
    extra_signature_line: str = ""
    signature_image_data_url: str = ""


@app.get("/api/settings")
def get_settings(current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    return storage.get_settings(current_user["id"])


@app.put("/api/settings")
def update_settings(
    payload: NotarySettings,
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    try:
        return storage.save_settings(current_user["id"], payload.model_dump())
    except ValueError as e:
        raise HTTPException(400, str(e))


# ---------------------------------------------------------------------------
# Auth utilisateur (email + password)
# ---------------------------------------------------------------------------


class SignupPayload(BaseModel):
    email: str
    password: str
    display_name: str = ""


class LoginPayload(BaseModel):
    email: str
    password: str


@app.post("/auth/signup")
def auth_signup(payload: SignupPayload, request: Request) -> dict[str, Any]:
    try:
        user = auth.signup(payload.email, payload.password, payload.display_name)
    except auth.AuthError as e:
        _audit(request, None, "signup_failed", details=f"email={payload.email[:50]} reason={e}")
        raise HTTPException(400, str(e))
    request.session["user_id"] = user["id"]
    _audit(request, user["id"], "signup_success", details=f"email={user['email']}")
    return {"status": "ok", "user": auth.user_public(user)}


@app.post("/auth/login")
def auth_login(payload: LoginPayload, request: Request) -> dict[str, Any]:
    _login_rate_check(request)
    try:
        user = auth.login(payload.email, payload.password)
    except auth.AuthError as e:
        _login_rate_record_fail(request)
        _audit(request, None, "login_failed", details=f"email={payload.email[:50]}")
        raise HTTPException(401, str(e))
    request.session["user_id"] = user["id"]
    _login_rate_reset(request)
    _audit(request, user["id"], "login_success")
    return {"status": "ok", "user": auth.user_public(user)}


@app.post("/auth/logout")
def auth_logout(request: Request) -> dict[str, Any]:
    user = get_current_user_optional(request)
    if user:
        _audit(request, user["id"], "logout")
        crypto.forget_user_key(user["id"])
    request.session.clear()
    return {"status": "ok"}


@app.get("/auth/me")
def auth_me(request: Request) -> dict[str, Any]:
    user = get_current_user_optional(request)
    if not user:
        return {"authenticated": False}
    return {"authenticated": True, "user": auth.user_public(user)}


class DeleteAccountPayload(BaseModel):
    password: str
    confirm: str  # doit être "SUPPRIMER" (sécurité contre les fausses manips)


@app.delete("/auth/me")
def auth_delete_account(
    payload: DeleteAccountPayload,
    request: Request,
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    """RGPD - droit à l'effacement. Supprime intégralement le compte + ses données.

    Sécurité :
    - Confirmation par mot de passe (rejette si invalide)
    - Confirmation par texte exact 'SUPPRIMER' (anti-clic accidentel)
    - Audit log conservé (anonymisé)
    """
    if payload.confirm != "SUPPRIMER":
        raise HTTPException(400, "Confirmation invalide. Tape exactement 'SUPPRIMER'.")
    if not auth.verify_password(payload.password, current_user["password_hash"]):
        _audit(request, current_user["id"], "account_delete_failed_password")
        raise HTTPException(401, "Mot de passe incorrect.")

    _audit(request, current_user["id"], "account_delete_initiated",
           details=f"email={current_user['email']}")
    counts = storage.delete_user_and_data(current_user["id"])
    crypto.forget_user_key(current_user["id"])
    request.session.clear()
    # On loggue APRÈS suppression — l'audit est anonymisé donc pas de PII
    _audit(request, None, "account_deleted", details=f"counts={counts}")
    return {"status": "deleted", "counts": counts}


@app.get("/api/audit")
def get_audit_log(current_user: dict = Depends(get_current_user)) -> list[dict[str, Any]]:
    """Retourne le journal d'audit de l'utilisateur (ses dernières actions)."""
    return storage.fetch_audit_log(current_user["id"], limit=200)


# ---------------------------------------------------------------------------
# Préférences de style apprises (personnalisation de la voix IA par notaire)
# ---------------------------------------------------------------------------


@app.get("/api/style-rules")
def list_style_rules(current_user: dict = Depends(get_current_user)) -> list[dict[str, Any]]:
    return storage.get_style_rules(current_user["id"])


@app.delete("/api/style-rules/{rule_id}")
def delete_style_rule(
    rule_id: int,
    request: Request,
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    deleted = storage.delete_style_rule(current_user["id"], rule_id)
    if deleted == 0:
        raise HTTPException(404, "Règle introuvable.")
    _audit(request, current_user["id"], "style_rule_deleted", details=f"id={rule_id}")
    return {"status": "deleted"}


@app.delete("/api/style-rules")
def clear_all_style_rules(
    request: Request,
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    n = storage.clear_style_rules(current_user["id"])
    _audit(request, current_user["id"], "style_rules_cleared", details=f"count={n}")
    return {"status": "cleared", "count": n}


# ---------------------------------------------------------------------------
# OAuth Microsoft (Outlook + Calendrier via Graph API)
# ---------------------------------------------------------------------------


@app.get("/auth/microsoft")
def auth_microsoft(request: Request):
    # Cet endpoint exige un user connecté (sinon on ne peut pas attacher les tokens)
    user = get_current_user_optional(request)
    if not user:
        return RedirectResponse("/login")
    cfg = microsoft_graph.status(user["id"])
    if not cfg.get("enabled"):
        raise HTTPException(400, f"Microsoft désactivé : {cfg.get('reason')}")
    try:
        url = microsoft_graph.build_auth_url()
        return RedirectResponse(url)
    except microsoft_graph.GraphError as e:
        raise HTTPException(500, str(e))


@app.get("/auth/microsoft/callback")
def auth_microsoft_callback(request: Request):
    from fastapi.responses import HTMLResponse
    user = get_current_user_optional(request)
    if not user:
        return RedirectResponse("/login")
    uid = user["id"]
    code = request.query_params.get("code")
    err = request.query_params.get("error")
    if err:
        desc = request.query_params.get("error_description", "")
        return HTMLResponse(
            f"<html><body style='font-family:system-ui;padding:40px;max-width:700px;'>"
            f"<h2 style='color:#b91c1c;'>Connexion Microsoft refusée</h2>"
            f"<pre style='background:#fee;padding:12px;border-radius:6px;'>{err}\n\n{desc}</pre>"
            f"<p><a href='/auth/microsoft'>Réessayer</a> · <a href='/'>Retour à l'app</a></p>"
            f"</body></html>",
            status_code=400,
        )
    if not code:
        return HTMLResponse(
            "<pre>Pas de code d'autorisation reçu.</pre>", status_code=400
        )
    try:
        email = microsoft_graph.handle_oauth_callback(uid, code)
    except microsoft_graph.GraphError as e:
        return HTMLResponse(
            f"<html><body style='font-family:system-ui;padding:40px;max-width:700px;'>"
            f"<h2 style='color:#b91c1c;'>Échec de l'authentification</h2>"
            f"<pre style='background:#fee;padding:12px;border-radius:6px;white-space:pre-wrap;'>{e}</pre>"
            f"<p><a href='/auth/microsoft'>Réessayer</a></p>"
            f"</body></html>",
            status_code=500,
        )
    _imap_cache_by_user.pop(uid, None)
    _imap_loaded_at_by_user.pop(uid, None)
    return RedirectResponse("/?ms=connected&email=" + email)


@app.post("/auth/microsoft/disconnect")
def auth_microsoft_disconnect(current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    uid = current_user["id"]
    microsoft_graph.disconnect(uid)
    microsoft_graph._reset_per_user_data(uid)
    _imap_cache_by_user.pop(uid, None)
    _imap_loaded_at_by_user.pop(uid, None)
    return {"status": "disconnected"}


# ---------------------------------------------------------------------------
# OAuth Gmail (alternatif à Outlook)
# ---------------------------------------------------------------------------


@app.get("/auth/gmail")
def auth_gmail(request: Request):
    user = get_current_user_optional(request)
    if not user:
        return RedirectResponse("/login")
    cfg = gmail.status(user["id"])
    if not cfg.get("enabled"):
        raise HTTPException(400, f"Gmail désactivé : {cfg.get('reason')}")
    try:
        url = gmail.build_auth_url()
        return RedirectResponse(url)
    except gmail.GmailError as e:
        raise HTTPException(500, str(e))


@app.get("/auth/gmail/callback")
def auth_gmail_callback(request: Request):
    from fastapi.responses import HTMLResponse
    user = get_current_user_optional(request)
    if not user:
        return RedirectResponse("/login")
    uid = user["id"]
    full_url = str(request.url)
    try:
        email = gmail.handle_oauth_callback(uid, full_url)
    except gmail.GmailError as e:
        return HTMLResponse(
            f"<html><body style='font-family:system-ui;padding:40px;max-width:700px;'>"
            f"<h2 style='color:#b91c1c;'>Connexion Gmail échouée</h2>"
            f"<pre style='background:#fee;padding:12px;border-radius:6px;white-space:pre-wrap;'>{e}</pre>"
            f"<p><a href='/auth/gmail'>Réessayer</a></p></body></html>",
            status_code=500,
        )
    _imap_cache_by_user.pop(uid, None)
    _imap_loaded_at_by_user.pop(uid, None)
    return RedirectResponse("/?gmail=connected&email=" + email)


@app.post("/auth/gmail/disconnect")
def auth_gmail_disconnect(current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    uid = current_user["id"]
    gmail.disconnect(uid)
    gmail._reset_per_user_mail_data(uid)
    _imap_cache_by_user.pop(uid, None)
    _imap_loaded_at_by_user.pop(uid, None)
    return {"status": "disconnected"}


# ---------------------------------------------------------------------------
# OAuth Google Calendar
# ---------------------------------------------------------------------------


@app.get("/auth/google")
def auth_google(request: Request):
    if not get_current_user_optional(request):
        return RedirectResponse("/login")
    if not google_calendar.is_enabled():
        raise HTTPException(400, "Google Calendar non activé (.env + client_secret.json requis)")
    url = google_calendar.build_auth_url()
    return RedirectResponse(url)


@app.get("/auth/google/callback")
def auth_google_callback(request: Request):
    from fastapi.responses import HTMLResponse
    user = get_current_user_optional(request)
    if not user:
        return RedirectResponse("/login")
    full_url = str(request.url)
    try:
        email = google_calendar.handle_oauth_callback(user["id"], full_url)
    except google_calendar.GoogleCalendarError as e:
        # Affiche un message d'erreur lisible dans le navigateur au lieu d'un 500
        return HTMLResponse(
            f"""
            <html><body style='font-family: system-ui; padding: 40px; max-width: 700px;'>
            <h2 style='color: #b91c1c;'>Connexion Google Calendar : échec</h2>
            <p><b>Cause :</b></p>
            <pre style='background:#fee; padding: 12px; border-radius: 6px; white-space:pre-wrap;'>{e}</pre>
            <p><b>Que faire :</b></p>
            <ul>
              <li>Vérifie que <code>client_secret.json</code> est bien à la racine du projet.</li>
              <li>Dans Google Cloud Console → Clients → ton OAuth client : la <b>URI de redirection autorisée</b> doit être <b>exactement</b> <code>http://localhost:8765/auth/google/callback</code>.</li>
              <li>Vérifie que ton email est ajouté en "Test users" dans la page Audience.</li>
              <li>Réessaie sur <a href="/auth/google">/auth/google</a>.</li>
            </ul>
            </body></html>
            """,
            status_code=500,
        )
    except Exception as e:
        return HTMLResponse(
            f"<pre>Erreur inattendue : {type(e).__name__} — {e}</pre>",
            status_code=500,
        )
    return {"status": "connected", "email": email, "message": "Tu peux fermer cet onglet et revenir sur NotaireAI."}


@app.post("/api/google/test_write")
def test_google_write(current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    """Crée un event de diagnostic à l'instant T+10min, durée 30 min, pour vérifier
    que l'OAuth + l'écriture fonctionnent vraiment."""
    uid = current_user["id"]
    state = google_calendar.status(uid)
    if not state.get("enabled"):
        raise HTTPException(400, f"Google Calendar désactivé : {state.get('reason')}")
    if not state.get("connected"):
        raise HTTPException(400, "Google Calendar pas connecté. Va d'abord sur /auth/google.")
    try:
        start = datetime.now() + timedelta(minutes=10)
        start = start.replace(second=0, microsecond=0)
        end = start + timedelta(minutes=30)
        event = google_calendar.create_event(
            user_id=uid,
            title="[NotaireAI TEST] Diagnostic écriture",
            start=start,
            end=end,
            description="Event de test généré par NotaireAI pour vérifier l'écriture Google Calendar. Tu peux le supprimer.",
        )
        return {
            "status": "ok",
            "event_id": event["id"],
            "link": event["htmlLink"],
            "start": start.isoformat(),
            "end": end.isoformat(),
        }
    except google_calendar.GoogleCalendarError as e:
        raise HTTPException(500, f"Échec écriture : {e}")
    except Exception as e:
        # Exposer le détail de l'erreur API (souvent : scope manquant, refresh token expiré)
        raise HTTPException(500, f"Erreur Google API : {type(e).__name__} — {e}")


@app.get("/api/emails")
def list_emails(current_user: dict = Depends(get_current_user)) -> list[dict[str, Any]]:
    uid = current_user["id"]
    emails = _load_emails(uid)
    out: list[dict[str, Any]] = []
    for e in emails:
        analysis = storage.get_analysis(uid, e.id)
        out.append(
            {
                "id": e.id,
                "from_name": e.from_name,
                "from_email": e.from_email,
                "subject": e.subject,
                "received_at": e.received_at.isoformat(),
                "preview": e.body[:140] + ("…" if len(e.body) > 140 else ""),
                "category": (analysis or {}).get("category"),
                "category_label": CATEGORY_LABELS.get(
                    (analysis or {}).get("category", ""), None
                ),
                "processed": analysis is not None,
            }
        )
    return out


@app.get("/api/emails/{email_id}")
def get_email(email_id: str, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    uid = current_user["id"]
    email = next((e for e in _load_emails(uid) if e.id == email_id), None)
    if email is None:
        raise HTTPException(404, "Email inconnu")
    analysis = storage.get_analysis(uid, email_id)
    return {
        "email": email.model_dump(mode="json"),
        "analysis": analysis,
    }


# ---------------------------------------------------------------------------
# Traitement IA
# ---------------------------------------------------------------------------


@app.post("/api/emails/{email_id}/process")
def process_email(email_id: str, current_user: dict = Depends(get_current_user)) -> dict[str, Any]:
    uid = current_user["id"]
    email = next((e for e in _load_emails(uid) if e.id == email_id), None)
    if email is None:
        raise HTTPException(404, "Email inconnu")

    cached = storage.get_analysis(uid, email_id)
    category = (cached or {}).get("category", "autre")
    examples = storage.fetch_examples_for_category(uid, category, limit=3)

    busy_slots = None
    now = datetime.now()
    if microsoft_graph.status(uid).get("connected"):
        try:
            busy_slots = microsoft_graph.list_busy_slots(uid, now, now + timedelta(days=14))
        except microsoft_graph.GraphError as e:
            print(f"[microsoft_graph] freebusy failed : {e}")
    if busy_slots is None and google_calendar.status(uid).get("connected"):
        try:
            busy_slots = google_calendar.list_busy_slots(uid, now, now + timedelta(days=14))
        except google_calendar.GoogleCalendarError as e:
            print(f"[google_calendar] freebusy failed : {e}")

    thread = _build_thread_context(uid, email) if (microsoft_graph.is_enabled() or mail_imap.is_enabled()) else None
    settings = storage.get_settings(uid)
    rules_only = [r["rule"] for r in storage.get_style_rules(uid)]
    analysis = analyse_email(
        email, examples=examples, busy_slots=busy_slots, thread_messages=thread,
        settings=settings, style_rules=rules_only,
    )
    if analysis.category != category and not cached:
        better = storage.fetch_examples_for_category(uid, analysis.category, limit=3)
        if better:
            analysis = analyse_email(
                email, examples=better, busy_slots=busy_slots, thread_messages=thread,
                settings=settings, style_rules=rules_only,
            )

    storage.save_analysis(uid, email_id, analysis.model_dump(mode="json"))
    return analysis.model_dump(mode="json")


# ---------------------------------------------------------------------------
# Régénération avec consignes du notaire
# ---------------------------------------------------------------------------


class RegeneratePayload(BaseModel):
    notary_instructions: str


@app.post("/api/emails/{email_id}/regenerate")
def regenerate_with_instructions(
    email_id: str,
    payload: RegeneratePayload,
    request: Request,
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    uid = current_user["id"]
    """Régénère le brouillon en suivant des consignes données par le notaire.

    Ex de consigne : "Pas de RDV. Réponds aux 4 questions directement :
    - viager occupé recommandé à votre âge
    - rente calculée selon barèmes Daubry
    - garanties via privilège de vendeur
    - imposition sur la fraction représentative de rente"
    """
    email = next((e for e in _load_emails(uid) if e.id == email_id), None)
    if email is None:
        raise HTTPException(404, "Email inconnu")

    cached = storage.get_analysis(uid, email_id)
    category = (cached or {}).get("category", "autre")
    examples = storage.fetch_examples_for_category(uid, category, limit=3)

    busy_slots = None
    now = datetime.now()
    if microsoft_graph.status(uid).get("connected"):
        try:
            busy_slots = microsoft_graph.list_busy_slots(uid, now, now + timedelta(days=14))
        except microsoft_graph.GraphError:
            busy_slots = None
    if busy_slots is None and google_calendar.status(uid).get("connected"):
        try:
            busy_slots = google_calendar.list_busy_slots(uid, now, now + timedelta(days=14))
        except google_calendar.GoogleCalendarError:
            busy_slots = None

    thread = _build_thread_context(uid, email) if (microsoft_graph.is_enabled() or mail_imap.is_enabled()) else None

    rules_only = [r["rule"] for r in storage.get_style_rules(uid)]
    analysis = analyse_email(
        email,
        examples=examples,
        busy_slots=busy_slots,
        notary_instructions=payload.notary_instructions,
        thread_messages=thread,
        settings=storage.get_settings(uid),
        style_rules=rules_only,
    )
    storage.save_analysis(uid, email_id, analysis.model_dump(mode="json"))

    # Apprentissage : extraire les règles de style GÉNÉRALES de la consigne
    learned_rules: list[str] = []
    if payload.notary_instructions and payload.notary_instructions.strip():
        try:
            learned_rules = extract_style_rules(payload.notary_instructions)
            for rule in learned_rules:
                storage.add_style_rule(uid, rule, source_consigne=payload.notary_instructions)
        except Exception as e:
            print(f"[style_learning] extraction échouée : {e}")
        if learned_rules:
            _audit(request, uid, "style_rules_learned",
                   details=f"{len(learned_rules)} règle(s) ajoutée(s)")

    result = analysis.model_dump(mode="json")
    result["learned_rules"] = learned_rules  # affichage frontend
    return result


def _build_thread_context(user_id: int, email: Email) -> list[dict]:
    """Reconstitue le fil de discussion à partir du cache de cet utilisateur."""
    cache = _imap_cache_by_user.get(user_id) or []
    if not cache:
        return []
    target = next((e for e in cache if e.id == email.id), None)
    if target is None:
        return []
    target_thread = getattr(target, "thread_id", None)
    target_refs = set(getattr(target, "references", []) or [])
    target_msgid = getattr(target, "message_id", None)
    if target_msgid:
        target_refs.add(target_msgid)
    related: list[Email] = []
    for e in cache:
        if e.id == email.id:
            continue
        e_thread = getattr(e, "thread_id", None)
        e_msgid = getattr(e, "message_id", None)
        e_refs = set(getattr(e, "references", []) or [])
        same_thread = (
            (target_thread and e_thread and target_thread == e_thread)
            or (e_msgid and e_msgid in target_refs)
            or (target_msgid and target_msgid in e_refs)
        )
        if same_thread:
            related.append(e)
    related.sort(key=lambda x: x.received_at)
    return [
        {
            "from_client": True,  # tous les mails IMAP visibles sont des entrants pour l'instant
            "date": e.received_at.strftime("%d/%m/%Y %H:%M"),
            "subject": e.subject,
            "body": e.body,
        }
        for e in related
    ]


# ---------------------------------------------------------------------------
# Re-analyse de la version écrite par le notaire
# ---------------------------------------------------------------------------


class ReanalyzePayload(BaseModel):
    final_reply: str


@app.post("/api/emails/{email_id}/reanalyze")
def reanalyze_reply(
    email_id: str,
    payload: ReanalyzePayload,
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    """Relit le texte du notaire et extrait le créneau qu'il a effectivement
    retenu. Utilisé après que le notaire modifie le brouillon."""
    uid = current_user["id"]
    email = next((e for e in _load_emails(uid) if e.id == email_id), None)
    if email is None:
        raise HTTPException(404, "Email inconnu")
    analysis = storage.get_analysis(uid, email_id)
    matter_hint = ""
    if analysis and analysis.get("rdv"):
        matter_hint = analysis["rdv"].get("matter_type") or ""
    out = extract_slot_from_reply(
        reply_text=payload.final_reply,
        client_name=email.from_name,
        matter_hint=matter_hint,
    )
    return out


# ---------------------------------------------------------------------------
# Validation par le notaire (envoi / apprentissage)
# ---------------------------------------------------------------------------


@app.post("/api/emails/{email_id}/validate")
def validate_email(
    email_id: str,
    action: ValidationAction,
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    uid = current_user["id"]
    email = next((e for e in _load_emails(uid) if e.id == email_id), None)
    if email is None:
        raise HTTPException(404, "Email inconnu")
    analysis = storage.get_analysis(uid, email_id)
    if analysis is None:
        raise HTTPException(400, "Email pas encore analysé.")

    ai_draft: str = analysis.get("draft_reply", "")
    edited = False
    sent_text: str = ai_draft

    if action.action == "skip":
        return {"status": "skipped"}

    if action.action == "send_as_is":
        sent_text = ai_draft
        edited = False
    elif action.action == "send_modified":
        if not action.final_reply:
            raise HTTPException(400, "final_reply requis pour send_modified.")
        sent_text = action.final_reply
        edited = sent_text.strip() != ai_draft.strip()

    storage.save_correction(
        user_id=uid,
        email_id=email_id,
        email_subject=email.subject,
        email_body=email.body,
        category=analysis.get("category", "autre"),
        ai_draft=ai_draft,
        final_reply=sent_text,
        edited=edited,
    )

    # Création de l'événement calendrier si confirmé
    event_id = None
    slot_iso: str | None = action.calendar_slot
    slot_source = "user_selected"
    extracted_info: dict | None = None
    google_event_link: str | None = None

    # Si le notaire a modifié le brouillon, on relit son texte et on prend
    # le créneau qu'il y a mentionné, en priorité sur celui qu'il avait
    # éventuellement sélectionné en cliquant un créneau IA.
    if edited and action.action == "send_modified":
        extracted_info = extract_slot_from_reply(
            reply_text=sent_text,
            client_name=email.from_name,
            matter_hint=(analysis.get("rdv") or {}).get("matter_type", ""),
        )
        if extracted_info and extracted_info.get("confirmed_slot_iso"):
            slot_iso = extracted_info["confirmed_slot_iso"]
            slot_source = "extracted_from_edit"

    if action.calendar_event_confirmed and slot_iso:
        rdv = analysis.get("rdv") or {}
        title = (
            (extracted_info or {}).get("title")
            or rdv.get("suggested_title")
            or f"IA - RDV {email.from_name}"
        )
        if not title.lower().startswith("ia"):
            title = f"IA - {title}"
        try:
            start_dt = datetime.fromisoformat(slot_iso)
        except ValueError:
            raise HTTPException(400, f"slot ISO invalide : {slot_iso}")
        duration = int(
            (extracted_info or {}).get("duration_minutes")
            or rdv.get("duration_minutes")
            or 60
        )
        end_dt = start_dt + timedelta(minutes=duration)
        event_id = f"evt-{uuid.uuid4().hex[:8]}"
        google_event_link: str | None = None

        storage.save_event(
            uid,
            {
                "id": event_id,
                "title": title,
                "start": start_dt.isoformat(),
                "end": end_dt.isoformat(),
                "notes": f"Créé depuis le mail {email_id}. Source créneau : {slot_source}.",
                "client_email": email.from_email,
                "created_by_ai": True,
            },
        )

        if microsoft_graph.status(uid).get("connected"):
            phone = _extract_phone(email.body) or _extract_phone(email.subject)
            body_excerpt = email.body.strip()
            if len(body_excerpt) > 2000:
                body_excerpt = body_excerpt[:2000].rstrip() + "\n\n[…tronqué…]"
            description = (
                f"CLIENT\n"
                f"Nom : {email.from_name}\n"
                f"Email : {email.from_email}\n"
                f"Téléphone : {phone or 'non communiqué dans le mail'}\n\n"
                f"SUJET : {email.subject}\n"
                f"Reçu le : {email.received_at.strftime('%d/%m/%Y à %Hh%M')}\n\n"
                f"--- MAIL D'ORIGINE ---\n{body_excerpt}\n\n"
                f"--- INFO ---\nCréé par NotaireAI · Source créneau : {slot_source}"
            )
            try:
                ms_event = microsoft_graph.create_event(
                    user_id=uid,
                    title=title,
                    start=start_dt,
                    end=end_dt,
                    description=description,
                )
                google_event_link = ms_event.get("htmlLink") or google_event_link
            except microsoft_graph.GraphError as e:
                print(f"[microsoft_graph] erreur création event : {e}")

        gc_state = google_calendar.status(uid)
        if gc_state.get("connected"):
            # Extraction du téléphone depuis le corps du mail
            phone = _extract_phone(email.body) or _extract_phone(email.subject)

            # Cap le corps à ~2000 caractères pour ne pas saturer la description GCal
            body_excerpt = email.body.strip()
            if len(body_excerpt) > 2000:
                body_excerpt = body_excerpt[:2000].rstrip() + "\n\n[…tronqué…]"

            description = (
                f"CLIENT\n"
                f"Nom : {email.from_name}\n"
                f"Email : {email.from_email}\n"
                f"Téléphone : {phone or 'non communiqué dans le mail'}\n"
                f"\n"
                f"SUJET : {email.subject}\n"
                f"Reçu le : {email.received_at.strftime('%d/%m/%Y à %Hh%M')}\n"
                f"\n"
                f"--- MAIL D'ORIGINE ---\n"
                f"{body_excerpt}\n"
                f"\n"
                f"--- INFO ---\n"
                f"Créé par NotaireAI · Source créneau : {slot_source} · Mail id : {email_id}"
            )
            try:
                gc_event = google_calendar.create_event(
                    user_id=uid,
                    title=title,
                    start=start_dt,
                    end=end_dt,
                    description=description,
                    attendee_email=None,  # par sécurité on n'invite pas le client tant que test
                )
                google_event_link = gc_event.get("htmlLink")
            except google_calendar.GoogleCalendarError as e:
                google_event_link = None
                print(f"[google_calendar] erreur : {e}")

    # Envoi réel via SMTP si on est en mode IMAP. En simulé, on simule l'envoi.
    smtp_status = "simulated"
    smtp_error: str | None = None
    if microsoft_graph.status(uid).get("connected"):
        try:
            settings_for_send = storage.get_settings(uid)
            microsoft_graph.send_reply(
                user_id=uid,
                original_message_id=email.id,
                to_email=email.from_email,
                to_name=email.from_name,
                subject=email.subject,
                body=sent_text,
                signature_image_data_url=settings_for_send.get("signature_image_data_url") or None,
            )
            smtp_status = "sent"
        except microsoft_graph.GraphError as e:
            smtp_status = "error"
            smtp_error = str(e)
    elif gmail.status(uid).get("connected"):
        try:
            settings_for_send = storage.get_settings(uid)
            gmail.send_reply(
                user_id=uid,
                original_message_id=email.id,
                to_email=email.from_email,
                to_name=email.from_name,
                subject=email.subject,
                body=sent_text,
                signature_image_data_url=settings_for_send.get("signature_image_data_url") or None,
            )
            smtp_status = "sent"
        except gmail.GmailError as e:
            smtp_status = "error"
            smtp_error = str(e)
    elif mail_imap.is_enabled():
        try:
            settings_for_send = storage.get_settings(uid)
            mail_imap.send_reply(
                to_email=email.from_email,
                to_name=email.from_name,
                subject=email.subject,
                body=sent_text,
                in_reply_to_subject=email.subject,
                signature_image_data_url=settings_for_send.get("signature_image_data_url") or None,
            )
            smtp_status = "sent"
        except mail_imap.MailError as e:
            smtp_status = "error"
            smtp_error = str(e)

    return {
        "status": "sent",
        "edited": edited,
        "stored_for_learning": True,
        "calendar_event_id": event_id,
        "calendar_slot_used": slot_iso,
        "calendar_slot_source": slot_source if action.calendar_event_confirmed else None,
        "google_event_link": google_event_link,
        "extracted_info": extracted_info,
        "smtp_status": smtp_status,
        "smtp_error": smtp_error,
    }


# ---------------------------------------------------------------------------
# Calendrier
# ---------------------------------------------------------------------------


class EventCreate(BaseModel):
    title: str
    start: datetime
    end: datetime
    notes: str = ""
    client_email: str | None = None


@app.get("/api/calendar")
def get_calendar(current_user: dict = Depends(get_current_user)) -> list[dict[str, Any]]:
    return storage.list_events(current_user["id"])


@app.post("/api/calendar")
def create_event(
    payload: EventCreate,
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    event_id = f"evt-{uuid.uuid4().hex[:8]}"
    storage.save_event(
        current_user["id"],
        {
            "id": event_id,
            "title": payload.title,
            "start": payload.start.isoformat(),
            "end": payload.end.isoformat(),
            "notes": payload.notes,
            "client_email": payload.client_email,
            "created_by_ai": False,
        },
    )
    return {"id": event_id}


# ---------------------------------------------------------------------------
# Apprentissage : exposer les corrections stockées
# ---------------------------------------------------------------------------


@app.get("/api/learning")
def learning_dataset(current_user: dict = Depends(get_current_user)) -> list[dict[str, Any]]:
    return storage.all_corrections(current_user["id"])


# ---------------------------------------------------------------------------
# Frontend statique
# ---------------------------------------------------------------------------


@app.get("/")
def index(request: Request):
    user = get_current_user_optional(request)
    if not user:
        return RedirectResponse("/login")
    return FileResponse(FRONTEND_PATH / "index.html")


@app.get("/login")
def login_page() -> FileResponse:
    return FileResponse(FRONTEND_PATH / "login.html")


app.mount("/static", StaticFiles(directory=FRONTEND_PATH), name="static")
