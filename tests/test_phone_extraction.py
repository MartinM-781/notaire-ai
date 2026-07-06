"""Tests de l'extraction de numéros de téléphone français."""
import pytest

from backend.main import _extract_phone


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Appelez-moi au 06 12 34 56 78 svp", "06 12 34 56 78"),
        ("Tel : 06.12.34.56.78", "06 12 34 56 78"),
        ("Mon numéro : 06-12-34-56-78", "06 12 34 56 78"),
        ("Joignable au +33 6 12 34 56 78", "+33 6 12 34 56 78"),
        ("Fixe : 04 72 00 11 22", "04 72 00 11 22"),
        ("0612345678 en cas d'urgence", "0612345678"),
    ],
)
def test_extraction_formats_francais(text, expected):
    assert _extract_phone(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "",
        "Aucun numéro ici",
        "Le dossier 2026-123456 est ouvert",  # référence de dossier ≠ téléphone
    ],
)
def test_pas_de_faux_positif(text):
    assert _extract_phone(text) is None


def test_none():
    assert _extract_phone(None) is None
