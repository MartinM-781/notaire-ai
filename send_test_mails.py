"""Envoie les mails simulés vers une vraie boîte (test).

Deux modes d'envoi détectés automatiquement à partir de .env :

- **MAIL_MODE=graph** → envoie via Microsoft Graph, depuis le compte Microsoft
  actuellement connecté à NotaireAI. Tu peux cibler n'importe quel destinataire
  (ton outlook.com, ton outlook.fr, etc.) avec --to.

- **MAIL_MODE=imap** ou autre → envoie via SMTP avec IMAP_USER/SMTP_USER/PASSWORD
  configurés dans .env (Gmail typiquement). Par défaut destinataire = SMTP_USER
  (auto-envoi), sinon utilise --to.

Usage :
    python send_test_mails.py
    python send_test_mails.py --only 3
    python send_test_mails.py --data data/emails_extras.json
    python send_test_mails.py --to notaire-test-martin@outlook.fr
    python send_test_mails.py --dry-run
"""
from __future__ import annotations

import argparse
import json
import os
import smtplib
import sys
import time
from email.message import EmailMessage
from pathlib import Path

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent / ".env")
except ImportError:
    pass


def load_emails(path: Path) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Mode SMTP (Gmail, IMAP basic auth)
# ---------------------------------------------------------------------------


def send_via_smtp(scenarios: list[dict], dest: str, delay: float) -> int:
    smtp_host = os.environ.get("SMTP_HOST", "smtp-mail.outlook.com")
    smtp_port = int(os.environ.get("SMTP_PORT", "587"))
    smtp_user = os.environ.get("SMTP_USER")
    smtp_pass = os.environ.get("SMTP_PASSWORD")

    if not smtp_user or not smtp_pass:
        print("❌ SMTP_USER ou SMTP_PASSWORD manquant dans .env", file=sys.stderr)
        return 2

    print(f"📤 Envoi via SMTP {smtp_host}:{smtp_port} (de {smtp_user} → {dest})")
    print()
    sent = 0
    try:
        with smtplib.SMTP(smtp_host, smtp_port, timeout=20) as s:
            s.ehlo()
            s.starttls()
            s.login(smtp_user, smtp_pass)
            print("✓ SMTP login OK\n")
            for i, scenario in enumerate(scenarios, 1):
                msg = EmailMessage()
                msg["From"] = f"{scenario['from_name']} (test) <{smtp_user}>"
                msg["To"] = dest
                msg["Subject"] = f"[TEST] {scenario['subject']}"
                msg["X-Original-Sender"] = f"{scenario['from_name']} <{scenario['from_email']}>"
                msg["X-NotaireAI-Scenario"] = scenario["id"]
                msg.set_content(scenario["body"])
                try:
                    s.send_message(msg)
                    sent += 1
                    print(f"  [{i:2}/{len(scenarios)}] ✓ {scenario['id']} | {scenario['subject'][:60]}")
                except smtplib.SMTPException as e:
                    print(f"  [{i:2}/{len(scenarios)}] ✗ {scenario['id']} | ERREUR : {e}")
                if i < len(scenarios):
                    time.sleep(delay)
    except smtplib.SMTPAuthenticationError as e:
        print(f"❌ Auth SMTP refusée : {e}", file=sys.stderr)
        return 3
    except OSError as e:
        print(f"❌ Connexion SMTP impossible : {e}", file=sys.stderr)
        return 3
    print(f"\n📨 Terminé : {sent}/{len(scenarios)} mails envoyés vers {dest}")
    return 0


# ---------------------------------------------------------------------------
# Mode Microsoft Graph (envoi depuis l'utilisateur connecté à NotaireAI)
# ---------------------------------------------------------------------------


def send_via_graph(scenarios: list[dict], dest: str, delay: float) -> int:
    """Envoie via Microsoft Graph depuis le compte connecté à NotaireAI."""
    # On utilise le module microsoft_graph côté backend pour bénéficier du refresh token.
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from backend import microsoft_graph
    except ImportError as e:
        print(f"❌ Impossible d'importer microsoft_graph : {e}", file=sys.stderr)
        return 2

    # On prend le premier user connecté qui a un token MS (script CLI mono-utilisateur)
    from backend import storage
    try:
        with storage.connect() as conn:
            row = conn.execute(
                "SELECT user_id FROM microsoft_tokens ORDER BY updated_at DESC LIMIT 1"
            ).fetchone()
    except Exception:
        row = None
    user_id = row["user_id"] if row else None
    if not user_id:
        print(
            "❌ Aucun utilisateur connecté à Microsoft. Va sur http://localhost:8765, "
            "crée un compte, puis clique 'Connecter Outlook'. Relance ce script ensuite.",
            file=sys.stderr,
        )
        return 3
    tok = microsoft_graph._load_tokens(user_id)
    if not tok:
        print("❌ Token MS introuvable.", file=sys.stderr)
        return 3
    print(f"📤 Envoi via Microsoft Graph (user {user_id} / {tok.get('_email')} → {dest})")
    print()
    sent = 0
    for i, scenario in enumerate(scenarios, 1):
        body_with_signature = (
            f"{scenario['body']}\n\n"
            f"—\n"
            f"[Scénario de test NotaireAI : {scenario['id']} · "
            f"Expéditeur fictif : {scenario['from_name']} <{scenario['from_email']}>]"
        )
        try:
            microsoft_graph.send_reply(
                user_id=user_id,
                original_message_id=None,  # pas un reply, nouveau mail
                to_email=dest,
                to_name="",
                subject=f"[TEST] {scenario['subject']}",
                body=body_with_signature,
            )
            sent += 1
            print(f"  [{i:2}/{len(scenarios)}] ✓ {scenario['id']} | {scenario['subject'][:60]}")
        except microsoft_graph.GraphError as e:
            print(f"  [{i:2}/{len(scenarios)}] ✗ {scenario['id']} | ERREUR : {e}")
        if i < len(scenarios):
            time.sleep(delay)
    print(f"\n📨 Terminé : {sent}/{len(scenarios)} mails envoyés vers {dest}")
    return 0


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--only", type=int, default=0, help="N premiers seulement (0 = tous)")
    parser.add_argument("--delay", type=float, default=2.0, help="Secondes entre 2 envois")
    parser.add_argument(
        "--data",
        type=Path,
        default=Path(__file__).resolve().parent / "data" / "emails.json",
        help="Fichier JSON de scénarios",
    )
    parser.add_argument(
        "--to",
        type=str,
        default=None,
        help="Destinataire override (par défaut : SMTP_USER ou compte MS connecté)",
    )
    parser.add_argument("--dry-run", action="store_true", help="N'envoie rien, affiche juste")
    args = parser.parse_args()

    mode = os.environ.get("MAIL_MODE", "simulated").lower()

    # Détermine le destinataire
    dest = args.to
    if not dest:
        if mode == "graph":
            try:
                sys.path.insert(0, str(Path(__file__).resolve().parent))
                from backend import storage as _st
                with _st.connect() as _c:
                    row = _c.execute(
                        "SELECT email FROM microsoft_tokens ORDER BY updated_at DESC LIMIT 1"
                    ).fetchone()
                dest = row["email"] if row else None
            except Exception:
                dest = None
        else:
            dest = os.environ.get("IMAP_USER") or os.environ.get("SMTP_USER")
    if not dest:
        print(
            "❌ Destinataire inconnu. Utilise --to <email> pour cibler explicitement.",
            file=sys.stderr,
        )
        return 2

    scenarios = load_emails(args.data)
    if args.only > 0:
        scenarios = scenarios[: args.only]

    print(f"📬 Cible : {dest}")
    print(f"📨 {len(scenarios)} mail(s) · délai {args.delay}s · mode = {mode} · dry-run : {args.dry_run}")
    print()

    if args.dry_run:
        for s in scenarios:
            print(f"  [dry] {s['id']:14} | {s['from_name']:28} | {s['subject']}")
        return 0

    if mode == "graph":
        return send_via_graph(scenarios, dest, args.delay)
    return send_via_smtp(scenarios, dest, args.delay)


if __name__ == "__main__":
    raise SystemExit(main())
