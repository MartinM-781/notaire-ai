"""Tests de l'analyse heuristique (mode stub, sans clé API)."""
from datetime import datetime

from backend.llm import _default_slots, _stub_analysis
from backend.models import Email


def _email(subject: str, body: str) -> Email:
    return Email(
        id="test-1",
        from_name="Jean Test",
        from_email="jean@test.fr",
        subject=subject,
        received_at=datetime(2026, 6, 1, 9, 0),
        body=body,
    )


def test_stub_detecte_demande_rdv():
    a = _stub_analysis(_email("Demande de rendez-vous", "Pouvez-vous me proposer un créneau ?"))
    assert a.category == "demande_rdv"
    assert a.rdv is not None
    assert len(a.rdv.proposed_slots) == 3
    assert a.draft_reply.strip()
    assert a.requires_response is True


def test_stub_detecte_spam():
    a = _stub_analysis(_email("Vous avez gagné !!!", "Cliquez ici pour votre tirage au sort"))
    assert a.category == "spam"
    assert a.requires_response is False
    assert a.draft_reply == ""


def test_stub_detecte_question_juridique():
    a = _stub_analysis(_email("Question", "Quel est le montant des frais de notaire ?"))
    assert a.category == "question_juridique"


def test_stub_detecte_transmission_pieces():
    a = _stub_analysis(_email("Documents", "Veuillez trouver ci-joint les statuts."))
    assert a.category == "transmission_pieces"


def test_default_slots_coherents():
    labels, isos = _default_slots()
    assert len(labels) == 3
    assert len(isos) == 3
    for iso in isos:
        d = datetime.fromisoformat(iso)
        assert d.weekday() < 5  # jamais le week-end
        assert 9 <= d.hour <= 17  # horaires de bureau
        assert d > datetime.now()  # toujours dans le futur


def test_signature_stub_utilise_les_parametres():
    a = _stub_analysis(
        _email("Demande de rendez-vous", "un créneau svp"),
        settings={"study_name": "Étude Test", "notary_name": "Maître Test", "notary_title": ""},
    )
    assert "Étude Test" in a.draft_reply
    assert "Maître Test" in a.draft_reply
