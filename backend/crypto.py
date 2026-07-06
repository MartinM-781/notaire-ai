"""Chiffrement application-level avec clé DÉRIVÉE DU MOT DE PASSE de l'utilisateur.

Le but : que MÊME l'administrateur du serveur (qui a SSH, accès DB, accès env vars)
ne puisse PAS lire les données utilisateurs sans connaître leur mot de passe.

Comment :
1. Au signup, on génère un salt aléatoire par user (stocké en clair dans users.enc_salt).
2. Au login (ou signup), on dérive une clé Fernet via PBKDF2(mot_de_passe + salt).
3. La clé est gardée en MÉMOIRE du process (dict module-level), keyed par user_id.
4. Au logout / restart serveur : la clé disparaît, plus moyen de déchiffrer les
   données de cet utilisateur jusqu'à sa prochaine connexion.

Limites assumées :
- Si un admin dump la RAM du process Python pendant qu'un user est connecté,
  il peut extraire sa clé. Mais ça demande root + capacités forensics, c'est
  bien au-dessus du "casual admin curieux".
- Si le user oublie son mot de passe : pas de récupération, données perdues.
  C'est le PRIX du vrai secret professionnel.

Aucune ENCRYPTION_KEY en env var. Aucune clé persistée. Aucune backdoor.
"""
from __future__ import annotations

import base64
import os
from typing import Optional


# Clés Fernet par user, en RAM uniquement. {user_id: bytes}
_user_keys: dict[int, bytes] = {}

# Paramètres PBKDF2 : 250k itérations, SHA-256, sortie 32 octets (= Fernet key).
_PBKDF2_ITERATIONS = 250_000


def _pbkdf2(password: str, salt: bytes) -> bytes:
    """Dérive une clé Fernet (base64 urlsafe de 32 octets) à partir du mot de passe."""
    try:
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
    except ImportError as e:
        raise RuntimeError(
            "Module 'cryptography' manquant. Ajoute-le dans requirements.txt et pip install."
        ) from e
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        iterations=_PBKDF2_ITERATIONS,
    )
    raw_key = kdf.derive(password.encode("utf-8"))
    return base64.urlsafe_b64encode(raw_key)


def make_salt() -> str:
    """Génère un salt 32 octets et le retourne en base64 ASCII (à stocker dans users.enc_salt)."""
    return base64.b64encode(os.urandom(32)).decode("ascii")


def register_user_key(user_id: int, password: str, salt_b64: str) -> None:
    """À appeler après login/signup OK. Dérive la clé et la garde en mémoire."""
    if not password or not salt_b64:
        return
    try:
        salt = base64.b64decode(salt_b64)
    except Exception:
        return
    _user_keys[user_id] = _pbkdf2(password, salt)


def forget_user_key(user_id: int) -> None:
    """À appeler au logout / suppression de compte. Efface la clé de la RAM."""
    _user_keys.pop(user_id, None)


def has_key(user_id: int) -> bool:
    return user_id in _user_keys


class KeyMissingError(RuntimeError):
    """Levée si on tente de déchiffrer sans la clé du user (besoin de re-login)."""


def encrypt(user_id: int, plaintext: Optional[str]) -> str:
    """Chiffre une chaîne pour cet utilisateur. Vide → vide."""
    if not plaintext:
        return ""
    key = _user_keys.get(user_id)
    if not key:
        raise KeyMissingError(
            f"Clé de chiffrement absente pour user {user_id}. Re-login nécessaire."
        )
    from cryptography.fernet import Fernet
    return Fernet(key).encrypt(plaintext.encode("utf-8")).decode("ascii")


def decrypt(user_id: int, ciphertext: Optional[str]) -> str:
    """Déchiffre. Si pas de clé → retourne tel quel (le caller décide quoi faire).
    Si le contenu n'est pas un token Fernet (ex : ancienne donnée en clair), retourne tel quel."""
    if not ciphertext:
        return ""
    if not ciphertext.startswith("gAAA"):
        return ciphertext
    key = _user_keys.get(user_id)
    if not key:
        return ciphertext  # pas de clé → caller verra du chiffré
    from cryptography.fernet import Fernet, InvalidToken
    try:
        return Fernet(key).decrypt(ciphertext.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError):
        return ciphertext
