"""Intégration Microsoft Graph (lecture mails, envoi, calendrier) via OAuth2 utilisateur.

Pourquoi Graph plutôt qu'IMAP/SMTP : Microsoft a désactivé l'auth basique sur
les Outlook business depuis 2022. Graph (avec OAuth2 + Azure AD) est la voie
officielle pour intégrer Outlook personnel ET pro.

Setup côté Azure (à faire une fois par l'éditeur du produit) :
    1. portal.azure.com → Microsoft Entra ID → App registrations → New
    2. Multi-tenant + comptes personnels
    3. Redirect URI : http://localhost:8765/auth/microsoft/callback
    4. Client secret (Certificates & secrets)
    5. Permissions (Microsoft Graph, déléguées) :
       - Mail.Read, Mail.Send, Calendars.ReadWrite,
         offline_access, User.Read
    6. Grant admin consent

.env (côté instance):
    MICROSOFT_CLIENT_ID=...
    MICROSOFT_CLIENT_SECRET=...
    MICROSOFT_TENANT_ID=common      # multi-tenant + perso
    MICROSOFT_REDIRECT_URI=http://localhost:8765/auth/microsoft/callback
    MAIL_MODE=graph
"""
from __future__ import annotations

import base64
import json
import os
from datetime import datetime, timedelta, timezone
from typing import Optional

from .models import Email

SCOPES = [
    "User.Read",
    "Mail.Read",
    "Mail.Send",
    "Calendars.ReadWrite",
    "offline_access",
]

GRAPH_BASE = "https://graph.microsoft.com/v1.0"


def is_enabled() -> bool:
    return (
        os.environ.get("MAIL_MODE", "simulated").lower() == "graph"
        and bool(os.environ.get("MICROSOFT_CLIENT_ID"))
        and bool(os.environ.get("MICROSOFT_CLIENT_SECRET"))
    )


def _config() -> dict:
    return {
        "client_id": os.environ.get("MICROSOFT_CLIENT_ID", ""),
        "client_secret": os.environ.get("MICROSOFT_CLIENT_SECRET", ""),
        "tenant_id": os.environ.get("MICROSOFT_TENANT_ID", "common"),
        "redirect_uri": os.environ.get(
            "MICROSOFT_REDIRECT_URI",
            "http://localhost:8765/auth/microsoft/callback",
        ),
        "max_messages": int(os.environ.get("MICROSOFT_MAX_MESSAGES", "30")),
    }


class GraphError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# Stockage des tokens (réutilise SQLite)
# ---------------------------------------------------------------------------


def _save_tokens(user_id: int, payload: dict, email: Optional[str] = None,
                 display_name: Optional[str] = None) -> None:
    from . import crypto, storage
    with storage.connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO microsoft_tokens "
            "(user_id, payload, email, display_name, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                user_id,
                crypto.encrypt(user_id, json.dumps(payload)),
                email,
                display_name,
                datetime.utcnow().isoformat(),
            ),
        )


def _load_tokens(user_id: int) -> Optional[dict]:
    from . import crypto, storage
    with storage.connect() as conn:
        row = conn.execute(
            "SELECT payload, email, display_name FROM microsoft_tokens WHERE user_id = ?",
            (user_id,),
        ).fetchone()
    if not row:
        return None
    try:
        data = json.loads(crypto.decrypt(user_id, row["payload"]))
    except (ValueError, TypeError):
        return None
    data["_email"] = row["email"]
    data["_display_name"] = row["display_name"]
    return data


def status(user_id: Optional[int] = None) -> dict:
    cfg = _config()
    if not cfg["client_id"] or not cfg["client_secret"]:
        return {
            "enabled": False,
            "reason": "MICROSOFT_CLIENT_ID / MICROSOFT_CLIENT_SECRET manquant",
        }
    if os.environ.get("MAIL_MODE", "simulated").lower() != "graph":
        return {"enabled": False, "reason": "MAIL_MODE != graph"}
    tok = _load_tokens(user_id) if user_id else None
    return {
        "enabled": True,
        "connected": tok is not None,
        "account": (tok or {}).get("_email"),
        "display_name": (tok or {}).get("_display_name"),
    }


# ---------------------------------------------------------------------------
# OAuth
# ---------------------------------------------------------------------------


def _build_msal_app():
    try:
        import msal
    except ImportError as e:
        raise GraphError(
            "msal manquant. Ajoute 'msal' dans requirements.txt et pip install."
        ) from e

    cfg = _config()
    authority = f"https://login.microsoftonline.com/{cfg['tenant_id']}"
    return msal.ConfidentialClientApplication(
        client_id=cfg["client_id"],
        client_credential=cfg["client_secret"],
        authority=authority,
    )


def build_auth_url(state: Optional[str] = None) -> str:
    """Construit l'URL de consentement Microsoft à laquelle rediriger l'utilisateur."""
    app = _build_msal_app()
    cfg = _config()
    url = app.get_authorization_request_url(
        scopes=[s for s in SCOPES if s != "offline_access"],  # offline_access géré par MSAL
        redirect_uri=cfg["redirect_uri"],
        state=state or "",
        prompt="select_account",
    )
    return url


def handle_oauth_callback(user_id: int, auth_code: str) -> str:
    """Échange le code contre des tokens, les stocke pour l'utilisateur, retourne son email."""
    app = _build_msal_app()
    cfg = _config()
    result = app.acquire_token_by_authorization_code(
        code=auth_code,
        scopes=[s for s in SCOPES if s != "offline_access"],
        redirect_uri=cfg["redirect_uri"],
    )
    if "error" in result:
        raise GraphError(
            f"Échec OAuth Microsoft : {result.get('error')} — "
            f"{result.get('error_description', '')}"
        )

    access_token = result.get("access_token")
    if not access_token:
        raise GraphError("Pas de access_token reçu de Microsoft.")

    # Récupère l'identité (email + nom) via /me
    me = _graph_get("/me", access_token)
    email = me.get("mail") or me.get("userPrincipalName") or "(inconnu)"
    display_name = me.get("displayName") or email

    # Détecte un changement de compte Microsoft (le user reste le même, mais
    # il a switché de boîte mail). On reset SES données mails locales.
    previous = _load_tokens(user_id) or {}
    previous_email = previous.get("_email")
    account_changed = previous_email and previous_email.lower() != (email or "").lower()
    if account_changed:
        _reset_per_user_data(user_id)

    cache_payload = {
        "access_token": access_token,
        "expires_at": (
            datetime.utcnow() + timedelta(seconds=int(result.get("expires_in", 3600)))
        ).isoformat(),
        "id_token_claims": result.get("id_token_claims", {}),
        "refresh_token": result.get("refresh_token", ""),
        "scope": result.get("scope", ""),
    }
    _save_tokens(user_id, cache_payload, email=email, display_name=display_name)
    _sync_settings_email(user_id, email, display_name)
    return email


def _reset_per_user_data(user_id: int) -> None:
    """Vide les données mail/analyses/events de l'utilisateur (sur changement de boîte)."""
    from . import storage
    try:
        with storage.connect() as conn:
            conn.execute("DELETE FROM calendar_events WHERE user_id = ?", (user_id,))
            conn.execute("DELETE FROM analyses WHERE user_id = ?", (user_id,))
            conn.execute("DELETE FROM corrections WHERE user_id = ?", (user_id,))
        print(f"[microsoft_graph] reset données locales pour user {user_id}")
    except Exception as e:
        print(f"[microsoft_graph] reset données échec : {e}")


def _sync_settings_email(user_id: int, email: str, display_name: Optional[str]) -> None:
    """Met à jour settings.email du user avec le compte MS connecté."""
    if not email:
        return
    from . import storage
    try:
        current = storage.get_settings(user_id)
        new = dict(current)
        if current.get("email", "").lower() != email.lower():
            new["email"] = email
        if not current.get("notary_name") and display_name:
            new["notary_name"] = display_name
        if new != current:
            storage.save_settings(user_id, new)
            print(f"[microsoft_graph] settings.email user {user_id} → {email}")
    except Exception as e:
        print(f"[microsoft_graph] sync settings échec : {e}")


def disconnect(user_id: int) -> None:
    """Supprime les tokens stockés pour cet utilisateur."""
    from . import storage
    with storage.connect() as conn:
        conn.execute("DELETE FROM microsoft_tokens WHERE user_id = ?", (user_id,))


def _current_access_token(user_id: int) -> str:
    """Retourne un access_token valide pour cet utilisateur, refresh si besoin."""
    tok = _load_tokens(user_id)
    if not tok:
        raise GraphError("Non connecté à Microsoft. Va sur /auth/microsoft.")

    # Si encore valide pour au moins 2 min, on le réutilise
    expires_at = tok.get("expires_at")
    try:
        dt = datetime.fromisoformat(expires_at)
        if dt > datetime.utcnow() + timedelta(minutes=2):
            return tok["access_token"]
    except (TypeError, ValueError):
        pass

    refresh = tok.get("refresh_token")
    if not refresh:
        raise GraphError(
            "Access token expiré et pas de refresh token disponible. Reconnecte-toi sur /auth/microsoft."
        )

    app = _build_msal_app()
    result = app.acquire_token_by_refresh_token(
        refresh_token=refresh,
        scopes=[s for s in SCOPES if s != "offline_access"],
    )
    if "error" in result:
        raise GraphError(
            f"Échec du refresh token : {result.get('error_description', result.get('error'))}"
        )

    new_payload = {
        "access_token": result["access_token"],
        "expires_at": (
            datetime.utcnow() + timedelta(seconds=int(result.get("expires_in", 3600)))
        ).isoformat(),
        "id_token_claims": result.get("id_token_claims", tok.get("id_token_claims", {})),
        "refresh_token": result.get("refresh_token", refresh),
        "scope": result.get("scope", tok.get("scope", "")),
    }
    _save_tokens(
        user_id,
        new_payload,
        email=tok.get("_email"),
        display_name=tok.get("_display_name"),
    )
    return new_payload["access_token"]


# ---------------------------------------------------------------------------
# Appels HTTP Microsoft Graph
# ---------------------------------------------------------------------------


def _graph_get(path: str, access_token: str, params: Optional[dict] = None) -> dict:
    import urllib.parse
    import urllib.request

    url = GRAPH_BASE + path
    if params:
        url += "?" + urllib.parse.urlencode(params, safe="$,'")
    req = urllib.request.Request(url)
    req.add_header("Authorization", f"Bearer {access_token}")
    req.add_header("Accept", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        raise GraphError(f"Graph GET {path} → HTTP {e.code} : {body[:400]}") from e


def _graph_post(path: str, access_token: str, body: dict) -> Optional[dict]:
    import urllib.request

    url = GRAPH_BASE + path
    req = urllib.request.Request(
        url, data=json.dumps(body).encode("utf-8"), method="POST"
    )
    req.add_header("Authorization", f"Bearer {access_token}")
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = resp.read()
            if not data:
                return None
            return json.loads(data.decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        raise GraphError(f"Graph POST {path} → HTTP {e.code} : {body[:400]}") from e


# ---------------------------------------------------------------------------
# API publique : mails, envoi, calendrier
# ---------------------------------------------------------------------------


def _html_to_text(html: str) -> str:
    """Conversion HTML → texte basique pour les mails au format HTML."""
    import re
    import html as _html
    cleaned = re.sub(r"<(script|style).*?>.*?</\1>", "", html, flags=re.DOTALL | re.IGNORECASE)
    cleaned = re.sub(r"<br\s*/?>", "\n", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"</p\s*>", "\n\n", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"<[^>]+>", "", cleaned)
    cleaned = _html.unescape(cleaned)
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


def fetch_inbox(user_id: int) -> list[Email]:
    """Récupère les N derniers mails de la boîte de réception (plus récent en premier)."""
    access = _current_access_token(user_id)
    cfg = _config()
    data = _graph_get(
        "/me/mailFolders/Inbox/messages",
        access,
        params={
            "$top": str(cfg["max_messages"]),
            "$orderby": "receivedDateTime desc",
            "$select": (
                "id,subject,sender,from,body,bodyPreview,receivedDateTime,"
                "internetMessageId,conversationId"
            ),
        },
    )
    out: list[Email] = []
    for m in data.get("value", []):
        sender = m.get("from") or m.get("sender") or {}
        addr = (sender.get("emailAddress") or {})
        from_name = addr.get("name") or addr.get("address", "").split("@")[0] or "(inconnu)"
        from_email = addr.get("address") or ""
        subject = m.get("subject") or "(sans objet)"
        body_obj = m.get("body") or {}
        if body_obj.get("contentType", "").lower() == "html":
            body = _html_to_text(body_obj.get("content") or "")
        else:
            body = (body_obj.get("content") or m.get("bodyPreview") or "").strip()
        try:
            received = datetime.fromisoformat(
                (m.get("receivedDateTime") or "").replace("Z", "+00:00")
            )
        except ValueError:
            received = datetime.utcnow()

        out.append(
            Email(
                id=f"graph-{m['id']}",
                from_name=from_name,
                from_email=from_email,
                subject=subject,
                received_at=received,
                body=body,
                message_id=(m.get("internetMessageId") or "").strip("<>") or None,
                references=[],
                in_reply_to=None,
                thread_id=m.get("conversationId"),  # Graph fournit nativement le thread !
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
    """Envoie une réponse. Si original_message_id est fourni, on utilise /me/messages/{id}/reply
    pour préserver le thread Outlook. Sinon, /me/sendMail nouveau message."""
    access = _current_access_token(user_id)
    final_subject = subject if subject.lower().startswith("re:") else f"Re: {subject}"

    # Construction du body HTML + attachments inline si signature image
    attachments: list[dict] = []
    html_body = (
        "<div style=\"font-family: Georgia, serif; font-size: 14px; color: #1c1f24; "
        "line-height: 1.55;\">"
    )
    # On échappe le texte et garde les sauts de ligne
    import html as _html
    html_body += _html.escape(body).replace("\n", "<br>")
    if signature_image_data_url and signature_image_data_url.startswith("data:image/"):
        import re
        m = re.match(r"data:(image/[\w+.\-]+);base64,(.+)$", signature_image_data_url, re.DOTALL)
        if m:
            mime = m.group(1)
            b64 = m.group(2)
            cid = "notaireai-signature"
            html_body += (
                f"<br><br><img src=\"cid:{cid}\" alt=\"Signature\" "
                f"style=\"max-width: 320px; height: auto;\"/>"
            )
            attachments.append({
                "@odata.type": "#microsoft.graph.fileAttachment",
                "name": f"signature.{mime.split('/')[1]}",
                "contentType": mime,
                "contentBytes": b64,
                "contentId": cid,
                "isInline": True,
            })
    html_body += "</div>"

    message = {
        "subject": final_subject,
        "body": {"contentType": "HTML", "content": html_body},
        "toRecipients": [
            {"emailAddress": {"address": to_email, "name": to_name or to_email}}
        ],
    }
    if attachments:
        message["attachments"] = attachments

    if original_message_id and original_message_id.startswith("graph-"):
        # Reply qui préserve le thread
        msg_id = original_message_id[len("graph-"):]
        _graph_post(
            f"/me/messages/{msg_id}/reply",
            access,
            {"message": message, "comment": ""},
        )
    else:
        _graph_post(
            "/me/sendMail",
            access,
            {"message": message, "saveToSentItems": True},
        )

    return {"to": to_email, "subject": final_subject}


def list_busy_slots(
    user_id: int, start: datetime, end: datetime
) -> list[tuple[datetime, datetime]]:
    """Récupère les créneaux occupés via /me/calendar/getSchedule."""
    access = _current_access_token(user_id)
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    if end.tzinfo is None:
        end = end.replace(tzinfo=timezone.utc)

    tok = _load_tokens(user_id)
    user_email = (tok or {}).get("_email")
    if not user_email:
        return []

    body = {
        "schedules": [user_email],
        "startTime": {"dateTime": start.isoformat(), "timeZone": "Europe/Paris"},
        "endTime": {"dateTime": end.isoformat(), "timeZone": "Europe/Paris"},
        "availabilityViewInterval": 30,
    }
    data = _graph_post("/me/calendar/getSchedule", access, body)
    if not data or not data.get("value"):
        return []
    schedule = data["value"][0]
    busy: list[tuple[datetime, datetime]] = []
    for item in schedule.get("scheduleItems", []):
        if item.get("status") in ("free", "workingElsewhere"):
            continue
        try:
            s = datetime.fromisoformat(item["start"]["dateTime"])
            e = datetime.fromisoformat(item["end"]["dateTime"])
            busy.append((s, e))
        except (KeyError, ValueError):
            continue
    return busy


def create_event(
    *,
    user_id: int,
    title: str,
    start: datetime,
    end: datetime,
    description: str = "",
    attendee_email: Optional[str] = None,
) -> dict:
    """Crée un événement dans le calendrier Outlook de l'utilisateur."""
    access = _current_access_token(user_id)
    event = {
        "subject": title,
        "body": {"contentType": "Text", "content": description},
        "start": {"dateTime": start.isoformat(), "timeZone": "Europe/Paris"},
        "end": {"dateTime": end.isoformat(), "timeZone": "Europe/Paris"},
    }
    if attendee_email:
        event["attendees"] = [
            {
                "emailAddress": {"address": attendee_email, "name": attendee_email},
                "type": "required",
            }
        ]
    data = _graph_post("/me/events", access, event)
    return {
        "id": (data or {}).get("id", ""),
        "htmlLink": (data or {}).get("webLink", ""),
    }
