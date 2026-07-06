"""Intégration Gmail (lecture mails + envoi) via OAuth Google + Gmail API.

Setup côté Google Cloud Console :
- Tu peux RÉUTILISER le même OAuth client que Google Calendar.
- Il faut juste ajouter les scopes Gmail :
  - https://www.googleapis.com/auth/gmail.readonly
  - https://www.googleapis.com/auth/gmail.send
- Et ajouter ton/les utilisateurs en "Test users" tant que l'app n'est pas
  validée par Google (Gmail scopes sont "sensitive").

Configuration .env (réutilise les variables Google Calendar) :
    GOOGLE_CLIENT_ID=...
    GOOGLE_CLIENT_SECRET=...
    (Ou client_secret.json à la racine — fallback)

Tokens stockés chiffrés dans la table gmail_tokens (clé dérivée du mot de
passe utilisateur, voir crypto.py).
"""
from __future__ import annotations

import base64
import json
import os
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import parseaddr
from pathlib import Path
from typing import Optional

from .models import Email


ROOT = Path(__file__).resolve().parent.parent
CLIENT_SECRET_PATH = ROOT / "client_secret.json"
SCOPES = [
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/userinfo.profile",
    "openid",
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.send",
    # Calendar : on demande tout d'un coup pour l'utilisateur Gmail
    "https://www.googleapis.com/auth/calendar.events",
    "https://www.googleapis.com/auth/calendar.readonly",
]
REDIRECT_URI = os.environ.get(
    "GMAIL_REDIRECT_URI", "http://localhost:8765/auth/gmail/callback"
)


def is_enabled() -> bool:
    """Activé si on a un client_id/secret OU un client_secret.json."""
    has_env_creds = bool(os.environ.get("GOOGLE_CLIENT_ID")) and bool(
        os.environ.get("GOOGLE_CLIENT_SECRET")
    )
    return has_env_creds or CLIENT_SECRET_PATH.exists()


class GmailError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# Stockage tokens (chiffré, comme microsoft_tokens)
# ---------------------------------------------------------------------------


def _save_tokens(user_id: int, payload: dict, email: Optional[str] = None) -> None:
    from . import crypto, storage
    with storage.connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO gmail_tokens (user_id, payload, email, updated_at) "
            "VALUES (?, ?, ?, ?)",
            (user_id, crypto.encrypt(user_id, json.dumps(payload)), email,
             datetime.utcnow().isoformat()),
        )


def _load_tokens(user_id: int) -> Optional[dict]:
    from . import crypto, storage
    with storage.connect() as conn:
        row = conn.execute(
            "SELECT payload, email FROM gmail_tokens WHERE user_id = ?",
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
        return {"enabled": False, "reason": "GOOGLE_CLIENT_ID/SECRET ou client_secret.json manquant"}
    tok = _load_tokens(user_id) if user_id else None
    return {
        "enabled": True,
        "connected": tok is not None,
        "account": (tok or {}).get("_email"),
    }


def disconnect(user_id: int) -> None:
    from . import storage
    with storage.connect() as conn:
        conn.execute("DELETE FROM gmail_tokens WHERE user_id = ?", (user_id,))


# ---------------------------------------------------------------------------
# OAuth
# ---------------------------------------------------------------------------


# Mêmes mécanismes PKCE que google_calendar
_pending_pkce: dict[str, str] = {}


def _flow():
    try:
        from google_auth_oauthlib.flow import Flow
    except ImportError as e:
        raise GmailError("google-auth-oauthlib manquant.") from e

    # Préférence : .env (multi-tenant friendly). Fallback : client_secret.json.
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
            str(CLIENT_SECRET_PATH), scopes=SCOPES, redirect_uri=REDIRECT_URI
        )
    raise GmailError("Aucune configuration OAuth Google disponible.")


def build_auth_url() -> str:
    # InsecureTransport ON pour localhost
    os.environ.setdefault("OAUTHLIB_INSECURE_TRANSPORT", "1")
    os.environ.setdefault("OAUTHLIB_RELAX_TOKEN_SCOPE", "1")
    flow = _flow()
    url, state = flow.authorization_url(
        access_type="offline", include_granted_scopes="true", prompt="consent",
    )
    if flow.code_verifier:
        _pending_pkce[state] = flow.code_verifier
        _pending_pkce["__latest__"] = flow.code_verifier
    return url


def handle_oauth_callback(user_id: int, authorization_response_url: str) -> str:
    os.environ.setdefault("OAUTHLIB_INSECURE_TRANSPORT", "1")
    os.environ.setdefault("OAUTHLIB_RELAX_TOKEN_SCOPE", "1")
    try:
        from urllib.parse import urlparse, parse_qs
        qs = parse_qs(urlparse(authorization_response_url).query)
        cb_state = (qs.get("state") or [""])[0]
        verifier = _pending_pkce.get(cb_state) or _pending_pkce.get("__latest__")

        flow = _flow()
        if verifier:
            flow.code_verifier = verifier
        flow.fetch_token(authorization_response=authorization_response_url)
        _pending_pkce.pop(cb_state, None)
    except Exception as e:
        raise GmailError(f"Échec OAuth ({type(e).__name__}) : {e}") from e

    creds = flow.credentials
    if not creds.refresh_token:
        raise GmailError(
            "Pas de refresh_token reçu. Cause : Google ne le redonne qu'à la première "
            "autorisation. Va sur https://myaccount.google.com/permissions, retire "
            "l'accès de l'app, puis recommence."
        )

    # Récupère l'email
    email = None
    try:
        from googleapiclient.discovery import build
        service = build("oauth2", "v2", credentials=creds, cache_discovery=False)
        info = service.userinfo().get().execute()
        email = info.get("email")
    except Exception:
        pass

    # Reset des données mail locales si changement de compte
    previous = _load_tokens(user_id) or {}
    if previous.get("_email") and previous["_email"].lower() != (email or "").lower():
        _reset_per_user_mail_data(user_id)

    token_payload = {
        "token": creds.token,
        "refresh_token": creds.refresh_token,
        "token_uri": creds.token_uri,
        "client_id": creds.client_id,
        "client_secret": creds.client_secret,
        "scopes": creds.scopes,
    }
    _save_tokens(user_id, token_payload, email=email)

    # Comme on a aussi demandé les scopes Calendar, on stocke les mêmes tokens
    # dans google_tokens pour que google_calendar.py puisse les utiliser.
    try:
        from . import google_calendar
        google_calendar._save_token(user_id, token_payload, email=email)
        print(f"[gmail] tokens dupliqués dans google_tokens pour Calendar")
    except Exception as e:
        print(f"[gmail] copie vers google_tokens échouée (non bloquant) : {e}")

    _sync_settings_email(user_id, email)
    return email or "(connecté)"


def _reset_per_user_mail_data(user_id: int) -> None:
    from . import storage
    try:
        with storage.connect() as conn:
            conn.execute("DELETE FROM analyses WHERE user_id = ?", (user_id,))
            conn.execute("DELETE FROM corrections WHERE user_id = ?", (user_id,))
            conn.execute("DELETE FROM calendar_events WHERE user_id = ?", (user_id,))
    except Exception as e:
        print(f"[gmail] reset échec : {e}")


def _sync_settings_email(user_id: int, email: Optional[str]) -> None:
    if not email:
        return
    from . import storage
    try:
        current = storage.get_settings(user_id)
        new = dict(current)
        if current.get("email", "").lower() != email.lower():
            new["email"] = email
        if new != current:
            storage.save_settings(user_id, new)
    except Exception as e:
        print(f"[gmail] sync settings échec : {e}")


def _credentials(user_id: int):
    from google.oauth2.credentials import Credentials
    tok = _load_tokens(user_id)
    if not tok:
        raise GmailError("Pas connecté à Gmail. Va sur /auth/gmail.")
    tok.pop("_email", None)
    return Credentials(**tok)


# ---------------------------------------------------------------------------
# API Gmail
# ---------------------------------------------------------------------------


def _decode_header(value: Optional[str]) -> str:
    if not value:
        return ""
    try:
        from email.header import decode_header, make_header
        return str(make_header(decode_header(value)))
    except Exception:
        return value


def _extract_body(payload: dict) -> str:
    """Extrait le texte d'une payload Gmail (multipart)."""
    if not payload:
        return ""

    def walk(part: dict) -> str:
        mime = part.get("mimeType", "")
        body_data = (part.get("body") or {}).get("data")
        if mime == "text/plain" and body_data:
            try:
                return base64.urlsafe_b64decode(body_data + "===").decode("utf-8", errors="replace")
            except Exception:
                return ""
        if mime.startswith("multipart/"):
            for sub in part.get("parts") or []:
                txt = walk(sub)
                if txt:
                    return txt
        if mime == "text/html" and body_data:
            try:
                html = base64.urlsafe_b64decode(body_data + "===").decode("utf-8", errors="replace")
                import re, html as html_mod
                cleaned = re.sub(r"<(script|style).*?>.*?</\1>", "", html, flags=re.DOTALL | re.IGNORECASE)
                cleaned = re.sub(r"<br\s*/?>", "\n", cleaned, flags=re.IGNORECASE)
                cleaned = re.sub(r"</p\s*>", "\n\n", cleaned, flags=re.IGNORECASE)
                cleaned = re.sub(r"<[^>]+>", "", cleaned)
                cleaned = html_mod.unescape(cleaned)
                return re.sub(r"\n{3,}", "\n\n", cleaned).strip()
            except Exception:
                return ""
        return ""

    return walk(payload).strip()


def fetch_inbox(user_id: int) -> list[Email]:
    """Récupère les ~30 derniers mails de la boîte Gmail."""
    try:
        from googleapiclient.discovery import build
        from googleapiclient.errors import HttpError
    except ImportError as e:
        raise GmailError(f"googleapiclient manquant : {e}") from e

    try:
        creds = _credentials(user_id)
    except GmailError:
        raise
    except Exception as e:
        raise GmailError(f"Credentials invalides : {e}") from e

    try:
        service = build("gmail", "v1", credentials=creds, cache_discovery=False)
        max_messages = int(os.environ.get("GMAIL_MAX_MESSAGES", "30"))

        # 1) Liste les IDs de messages dans la boîte
        print(f"[gmail] fetch_inbox user={user_id} - calling messages.list")
        listing = (
            service.users().messages()
            .list(userId="me", labelIds=["INBOX"], maxResults=max_messages)
            .execute()
        )
        ids = [m["id"] for m in (listing.get("messages") or [])]
        print(f"[gmail] fetch_inbox user={user_id} - got {len(ids)} message IDs")
    except HttpError as e:
        # Erreurs HTTP Google (403 scope manquant, 401 token expiré, etc.)
        raise GmailError(
            f"Gmail API HTTP {e.resp.status} : {e._get_reason() if hasattr(e, '_get_reason') else str(e)}"
        ) from e
    except Exception as e:
        raise GmailError(f"Gmail API erreur inattendue : {type(e).__name__}: {e}") from e

    out: list[Email] = []
    for mid in ids:
        msg = (
            service.users().messages()
            .get(userId="me", id=mid, format="full")
            .execute()
        )
        headers = {h["name"].lower(): h["value"] for h in (msg.get("payload") or {}).get("headers", [])}
        from_raw = _decode_header(headers.get("from"))
        from_name, from_email = parseaddr(from_raw)
        from_name = from_name or (from_email.split("@")[0] if from_email else "(inconnu)")
        subject = _decode_header(headers.get("subject")) or "(sans objet)"

        # internalDate en ms
        try:
            received = datetime.fromtimestamp(int(msg.get("internalDate", 0)) / 1000)
        except Exception:
            received = datetime.utcnow()

        body = _extract_body(msg.get("payload") or {})
        out.append(
            Email(
                id=f"gmail-{mid}",
                from_name=from_name,
                from_email=from_email,
                subject=subject,
                received_at=received,
                body=body,
                message_id=(headers.get("message-id") or "").strip("<>") or None,
                references=[r.strip().strip("<>") for r in (headers.get("references") or "").split() if r.strip()],
                in_reply_to=(headers.get("in-reply-to") or "").strip().strip("<>") or None,
                thread_id=msg.get("threadId"),
            )
        )
    return out


def send_reply(
    *,
    user_id: int,
    original_message_id: Optional[str],
    to_email: str,
    to_name: str,
    subject: str,
    body: str,
    signature_image_data_url: Optional[str] = None,
) -> dict:
    from googleapiclient.discovery import build
    creds = _credentials(user_id)
    service = build("gmail", "v1", credentials=creds, cache_discovery=False)

    final_subject = subject if subject.lower().startswith("re:") else f"Re: {subject}"

    msg = EmailMessage()
    msg["To"] = f"{to_name} <{to_email}>" if to_name else to_email
    msg["Subject"] = final_subject
    msg.set_content(body)

    # Image signature inline (HTML alternative)
    if signature_image_data_url and signature_image_data_url.startswith("data:image/"):
        try:
            import html as _html
            import re as _re
            m = _re.match(r"data:(image/[\w+.\-]+);base64,(.+)$", signature_image_data_url, _re.DOTALL)
            if m:
                mime = m.group(1)
                b64 = m.group(2)
                img_bytes = base64.b64decode(b64)
                body_html = _html.escape(body).replace("\n", "<br>")
                html_body = (
                    "<div style=\"font-family: Georgia, serif; font-size: 14px; line-height: 1.55;\">"
                    f"{body_html}<br><br>"
                    "<img src=\"cid:signature\" style=\"max-width:320px;height:auto;\"/></div>"
                )
                msg.add_alternative(html_body, subtype="html")
                html_part = msg.get_payload()[-1]
                maintype, subtype = mime.split("/", 1)
                html_part.add_related(img_bytes, maintype=maintype, subtype=subtype, cid="signature")
        except Exception as e:
            print(f"[gmail] erreur signature image (envoi sans) : {e}")

    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
    body_send = {"raw": raw}

    # Thread : si on a un thread_id de Gmail, on l'attache pour préserver la conversation
    if original_message_id and original_message_id.startswith("gmail-"):
        # Récupère le threadId du message d'origine
        try:
            orig = (
                service.users().messages()
                .get(userId="me", id=original_message_id[len("gmail-"):], format="metadata")
                .execute()
            )
            if orig.get("threadId"):
                body_send["threadId"] = orig["threadId"]
        except Exception:
            pass

    service.users().messages().send(userId="me", body=body_send).execute()
    return {"to": to_email, "subject": final_subject}
