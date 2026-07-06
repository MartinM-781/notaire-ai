"""Authentification utilisateur : signup/login/logout par email + mot de passe.

- Mot de passe hashé avec bcrypt (résistant aux fuites de base).
- Session via cookies signés par Starlette SessionMiddleware (clé en .env).
- Compatible avec le flux OAuth Microsoft existant : une fois connecté par
  email/password, l'utilisateur clique « Connecter Outlook » pour lier son
  compte Microsoft. Les tokens MS sont stockés contre son user_id.
"""
from __future__ import annotations

import os
import re
from typing import Optional

import bcrypt

from . import crypto, storage


EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
MIN_PASSWORD_LEN = 8


class AuthError(RuntimeError):
    """Erreur de validation auth (mauvais format email, mot de passe trop court, etc.)."""


def session_secret() -> str:
    """Clé secrète pour signer les cookies de session. À mettre en .env en prod."""
    return os.environ.get(
        "SESSION_SECRET",
        # Valeur par défaut pour dev local. CHANGER absolument en prod.
        "dev-session-secret-change-me-in-production-please-min-32-chars",
    )


# ---------------------------------------------------------------------------
# Mot de passe
# ---------------------------------------------------------------------------


def hash_password(plain: str) -> str:
    return bcrypt.hashpw(plain.encode("utf-8"), bcrypt.gensalt(rounds=12)).decode("utf-8")


def verify_password(plain: str, hashed: str) -> bool:
    try:
        return bcrypt.checkpw(plain.encode("utf-8"), hashed.encode("utf-8"))
    except (ValueError, TypeError):
        return False


def _validate_email(email: str) -> str:
    email = (email or "").strip().lower()
    if not EMAIL_RE.match(email):
        raise AuthError("Adresse email invalide.")
    return email


def _validate_password(password: str) -> None:
    if not password or len(password) < MIN_PASSWORD_LEN:
        raise AuthError(f"Mot de passe trop court ({MIN_PASSWORD_LEN} caractères minimum).")
    if len(password) > 200:
        raise AuthError("Mot de passe trop long (max 200 caractères).")


# ---------------------------------------------------------------------------
# Signup / Login
# ---------------------------------------------------------------------------


def signup(email: str, password: str, display_name: Optional[str] = None) -> dict:
    """Crée un compte. Retourne le user créé. Lève AuthError si invalide ou existant.

    Génère aussi un salt cryptographique et enregistre la clé de chiffrement
    en mémoire (dérivée du mot de passe + salt) pour cet utilisateur.
    """
    email = _validate_email(email)
    _validate_password(password)

    if storage.get_user_by_email(email) is not None:
        raise AuthError("Un compte existe déjà pour cette adresse email.")

    salt = crypto.make_salt()
    user_id = storage.create_user(
        email=email,
        password_hash=hash_password(password),
        enc_salt=salt,
        display_name=(display_name or "").strip() or None,
    )
    storage.update_last_login(user_id)
    # Clé de chiffrement disponible immédiatement pour les opérations qui suivent
    crypto.register_user_key(user_id, password, salt)
    user = storage.get_user_by_id(user_id)
    return user  # type: ignore[return-value]


def login(email: str, password: str) -> dict:
    """Authentifie un user. Retourne le user. Lève AuthError sur échec.

    Re-dérive la clé de chiffrement du user à partir de son mot de passe et
    la stocke en mémoire (dict module-level dans crypto.py).
    """
    email = _validate_email(email)
    user = storage.get_user_by_email(email)
    if user is None or not verify_password(password, user["password_hash"]):
        # Message volontairement vague (ne révèle pas si l'email existe)
        raise AuthError("Email ou mot de passe incorrect.")
    storage.update_last_login(user["id"])
    crypto.register_user_key(user["id"], password, user["enc_salt"])
    return user


def user_public(user: dict) -> dict:
    """Retourne une version safe du user (sans password_hash) pour exposer côté API."""
    return {
        "id": user["id"],
        "email": user["email"],
        "display_name": user.get("display_name"),
        "created_at": user.get("created_at"),
        "last_login_at": user.get("last_login_at"),
    }
