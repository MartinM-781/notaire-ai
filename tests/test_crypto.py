"""Tests du chiffrement par utilisateur (clé dérivée du mot de passe)."""
import pytest

from backend import crypto


USER_ID = 9901


@pytest.fixture(autouse=True)
def _cleanup():
    yield
    crypto.forget_user_key(USER_ID)


def test_roundtrip_chiffrement():
    salt = crypto.make_salt()
    crypto.register_user_key(USER_ID, "mon-mot-de-passe", salt)
    token = crypto.encrypt(USER_ID, "donnée confidentielle du client")
    assert token.startswith("gAAA")
    assert crypto.decrypt(USER_ID, token) == "donnée confidentielle du client"


def test_encrypt_sans_cle_leve_une_erreur():
    with pytest.raises(crypto.KeyMissingError):
        crypto.encrypt(USER_ID, "secret")


def test_decrypt_sans_cle_retourne_le_chiffre():
    salt = crypto.make_salt()
    crypto.register_user_key(USER_ID, "mon-mot-de-passe", salt)
    token = crypto.encrypt(USER_ID, "secret")
    crypto.forget_user_key(USER_ID)
    # Sans la clé (logout / restart serveur), impossible de lire : on récupère le chiffré
    assert crypto.decrypt(USER_ID, token) == token


def test_mauvais_mot_de_passe_ne_dechiffre_pas():
    salt = crypto.make_salt()
    crypto.register_user_key(USER_ID, "bon-mot-de-passe", salt)
    token = crypto.encrypt(USER_ID, "secret")
    crypto.register_user_key(USER_ID, "mauvais-mot-de-passe", salt)
    assert crypto.decrypt(USER_ID, token) == token  # InvalidToken → renvoyé tel quel


def test_decrypt_texte_clair_legacy_retourne_tel_quel():
    # Donnée antérieure au chiffrement : pas un token Fernet → passthrough
    assert crypto.decrypt(USER_ID, "texte en clair") == "texte en clair"


def test_vide():
    assert crypto.encrypt(USER_ID, "") == ""
    assert crypto.decrypt(USER_ID, "") == ""


def test_salts_uniques():
    assert crypto.make_salt() != crypto.make_salt()
