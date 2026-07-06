"""Connecteur IMAP (lecture) + SMTP (envoi) — pour Outlook, Gmail, etc.

Configuration via variables d'environnement (mises dans .env) :

    MAIL_MODE=imap          (active ce connecteur, sinon emails.json)
    IMAP_HOST=imap-mail.outlook.com
    IMAP_PORT=993
    IMAP_USER=tonadresse@outlook.fr
    IMAP_PASSWORD=...        (mot de passe d'application Outlook)
    IMAP_FOLDER=INBOX
    IMAP_MAX=30              (nb max d'emails à charger)

    SMTP_HOST=smtp-mail.outlook.com
    SMTP_PORT=587
    SMTP_USER=tonadresse@outlook.fr
    SMTP_PASSWORD=...        (souvent identique à IMAP_PASSWORD)
    SMTP_FROM_NAME=Cabinet Notarial   (facultatif)

Pour Outlook personnel :
    IMAP_HOST=imap-mail.outlook.com  (ou outlook.office365.com)
    SMTP_HOST=smtp-mail.outlook.com  (port 587, STARTTLS)
"""
from __future__ import annotations

import email as email_lib
import imaplib
import os
import smtplib
from datetime import datetime
from email.header import decode_header, make_header
from email.message import EmailMessage
from email.utils import parseaddr, parsedate_to_datetime
from typing import Iterator, Optional

from .models import Email


# ---------------------------------------------------------------------------
# Configuration helpers
# ---------------------------------------------------------------------------


def is_enabled() -> bool:
    return os.environ.get("MAIL_MODE", "simulated").lower() == "imap"


def _imap_config() -> dict:
    return {
        "host": os.environ.get("IMAP_HOST", "imap-mail.outlook.com"),
        "port": int(os.environ.get("IMAP_PORT", "993")),
        "user": os.environ.get("IMAP_USER", ""),
        "password": os.environ.get("IMAP_PASSWORD", ""),
        "folder": os.environ.get("IMAP_FOLDER", "INBOX"),
        "max": int(os.environ.get("IMAP_MAX", "30")),
    }


def _smtp_config() -> dict:
    return {
        "host": os.environ.get("SMTP_HOST", "smtp-mail.outlook.com"),
        "port": int(os.environ.get("SMTP_PORT", "587")),
        "user": os.environ.get("SMTP_USER", os.environ.get("IMAP_USER", "")),
        "password": os.environ.get("SMTP_PASSWORD", os.environ.get("IMAP_PASSWORD", "")),
        "from_name": os.environ.get("SMTP_FROM_NAME", "Cabinet Notarial"),
    }


class MailError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# Lecture IMAP
# ---------------------------------------------------------------------------


def _decode(value: Optional[str]) -> str:
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value)))
    except Exception:
        return value


def _extract_body(msg: email_lib.message.Message) -> str:
    """Récupère le corps texte du mail (ignore HTML si une partie texte existe)."""
    if msg.is_multipart():
        # Cherche d'abord text/plain
        for part in msg.walk():
            ctype = part.get_content_type()
            disp = str(part.get("Content-Disposition") or "")
            if ctype == "text/plain" and "attachment" not in disp:
                try:
                    payload = part.get_payload(decode=True) or b""
                    charset = part.get_content_charset() or "utf-8"
                    return payload.decode(charset, errors="replace")
                except Exception:
                    continue
        # Sinon fallback HTML, on retire les balises grossièrement
        for part in msg.walk():
            if part.get_content_type() == "text/html":
                try:
                    payload = part.get_payload(decode=True) or b""
                    charset = part.get_content_charset() or "utf-8"
                    html = payload.decode(charset, errors="replace")
                    return _strip_html(html)
                except Exception:
                    continue
    else:
        payload = msg.get_payload(decode=True) or b""
        charset = msg.get_content_charset() or "utf-8"
        try:
            text = payload.decode(charset, errors="replace")
        except Exception:
            text = payload.decode("utf-8", errors="replace")
        if msg.get_content_type() == "text/html":
            return _strip_html(text)
        return text
    return ""


def _strip_html(html: str) -> str:
    import re
    # supprime scripts / styles, puis les balises
    cleaned = re.sub(r"<(script|style).*?>.*?</\1>", "", html, flags=re.DOTALL | re.IGNORECASE)
    cleaned = re.sub(r"<br\s*/?>", "\n", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"</p\s*>", "\n\n", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"<[^>]+>", "", cleaned)
    # décodage des entités courantes
    import html as html_mod
    cleaned = html_mod.unescape(cleaned)
    # condense les sauts de ligne
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned


def _parse_date(value: Optional[str]) -> datetime:
    if not value:
        return datetime.utcnow()
    try:
        return parsedate_to_datetime(value)
    except Exception:
        return datetime.utcnow()


def fetch_inbox() -> list[Email]:
    """Lit les N derniers mails de la boîte (les plus récents en premier)."""
    cfg = _imap_config()
    if not cfg["user"] or not cfg["password"]:
        raise MailError("IMAP_USER ou IMAP_PASSWORD manquant dans .env")

    try:
        conn = imaplib.IMAP4_SSL(cfg["host"], cfg["port"])
        conn.login(cfg["user"], cfg["password"])
    except imaplib.IMAP4.error as e:
        raise MailError(
            f"Échec de connexion IMAP à {cfg['host']}:{cfg['port']} pour {cfg['user']} : {e}"
        ) from e

    try:
        status, _ = conn.select(cfg["folder"], readonly=True)
        if status != "OK":
            raise MailError(f"Impossible de sélectionner le dossier {cfg['folder']}")
        status, data = conn.search(None, "ALL")
        if status != "OK":
            return []
        ids = data[0].split()
        # On prend les N plus récents
        ids = ids[-cfg["max"]:]
        ids.reverse()  # plus récent en premier

        # Détecte si on est sur Gmail (qui expose X-GM-THRID)
        is_gmail = "gmail" in cfg["host"].lower() or "google" in cfg["host"].lower()

        out: list[Email] = []
        for uid in ids:
            fetch_items = "(RFC822 X-GM-THRID)" if is_gmail else "(RFC822)"
            status, msg_data = conn.fetch(uid, fetch_items)
            if status != "OK" or not msg_data or not msg_data[0]:
                continue
            # Pour Gmail, le X-GM-THRID est dans le premier tuple en bytes
            thread_id: Optional[str] = None
            raw = None
            for item in msg_data:
                if isinstance(item, tuple) and len(item) >= 2:
                    raw = item[1]
                    header_part = item[0]
                    if isinstance(header_part, bytes) and b"X-GM-THRID" in header_part:
                        try:
                            import re as _re
                            m = _re.search(rb"X-GM-THRID\s+(\d+)", header_part)
                            if m:
                                thread_id = m.group(1).decode()
                        except Exception:
                            pass
                    break
            if raw is None:
                continue

            msg = email_lib.message_from_bytes(raw)
            from_raw = _decode(msg.get("From"))
            from_name, from_email = parseaddr(from_raw)
            from_name = from_name or from_email.split("@")[0]
            subject = _decode(msg.get("Subject")) or "(sans objet)"
            received = _parse_date(msg.get("Date"))
            body = _extract_body(msg).strip()
            email_id = f"imap-{uid.decode() if isinstance(uid, bytes) else uid}"

            # Headers de threading
            message_id = (msg.get("Message-ID") or "").strip().strip("<>") or None
            in_reply_to = (msg.get("In-Reply-To") or "").strip().strip("<>") or None
            refs_raw = msg.get("References") or ""
            references = [r.strip().strip("<>") for r in refs_raw.split() if r.strip()]

            out.append(
                Email(
                    id=email_id,
                    from_name=from_name,
                    from_email=from_email,
                    subject=subject,
                    received_at=received,
                    body=body,
                    message_id=message_id,
                    references=references,
                    in_reply_to=in_reply_to,
                    thread_id=thread_id,
                )
            )
        return out
    finally:
        try:
            conn.close()
        except Exception:
            pass
        try:
            conn.logout()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Envoi SMTP
# ---------------------------------------------------------------------------


def send_reply(
    *,
    to_email: str,
    to_name: str,
    subject: str,
    body: str,
    in_reply_to_subject: Optional[str] = None,
    signature_image_data_url: Optional[str] = None,
) -> dict:
    cfg = _smtp_config()
    if not cfg["user"] or not cfg["password"]:
        raise MailError("SMTP_USER / SMTP_PASSWORD manquant.")

    msg = EmailMessage()
    msg["From"] = f"{cfg['from_name']} <{cfg['user']}>"
    msg["To"] = f"{to_name} <{to_email}>" if to_name else to_email
    final_subject = subject
    if in_reply_to_subject and not subject.lower().startswith("re:"):
        final_subject = f"Re: {in_reply_to_subject}"
    msg["Subject"] = final_subject

    # Texte brut (toujours présent — fallback pour les clients qui ne lisent pas le HTML)
    msg.set_content(body)

    # Si on a un logo, on construit en plus une version HTML avec l'image inline
    if signature_image_data_url and signature_image_data_url.startswith("data:image/"):
        try:
            import base64
            import re as _re
            from email.utils import make_msgid

            m = _re.match(r"data:(image/[\w+.\-]+);base64,(.+)$", signature_image_data_url, _re.DOTALL)
            if m:
                mime = m.group(1)  # image/png, image/jpeg…
                b64 = m.group(2)
                img_bytes = base64.b64decode(b64)
                cid = make_msgid(domain="notaireai.local")
                cid_no_brackets = cid.strip("<>")
                # HTML : on échappe et on garde les sauts de ligne du brouillon
                import html as _html
                body_html_escaped = _html.escape(body).replace("\n", "<br>")
                html_body = (
                    "<div style=\"font-family: Georgia, 'Cambria', serif; font-size: 14px; color: #1c1f24; line-height: 1.55;\">"
                    f"{body_html_escaped}"
                    f"<br><br><img src=\"cid:{cid_no_brackets}\" alt=\"Signature\" style=\"max-width: 320px; height: auto;\"/>"
                    "</div>"
                )
                msg.add_alternative(html_body, subtype="html")
                # Attache l'image en inline (related) au payload HTML
                # Récupère la partie HTML qu'on vient d'ajouter
                html_part = msg.get_payload()[-1]
                maintype, subtype = mime.split("/", 1)
                html_part.add_related(
                    img_bytes,
                    maintype=maintype,
                    subtype=subtype,
                    cid=cid,
                    filename=f"signature.{subtype}",
                )
        except Exception as e:
            # Si quelque chose foire avec l'image, on envoie quand même le texte brut.
            print(f"[smtp] attache image signature échouée (envoi en texte seul) : {e}")

    try:
        with smtplib.SMTP(cfg["host"], cfg["port"], timeout=20) as s:
            s.starttls()
            s.login(cfg["user"], cfg["password"])
            s.send_message(msg)
    except smtplib.SMTPAuthenticationError as e:
        raise MailError(
            f"Authentification SMTP refusée. Vérifie SMTP_USER/PASSWORD et le mot de passe d'application. ({e})"
        ) from e
    except smtplib.SMTPException as e:
        raise MailError(f"Erreur SMTP : {e}") from e

    return {"to": to_email, "subject": final_subject}
