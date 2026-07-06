"""Tests API en mode simulé (15 mails de démo, LLM stub, aucun appel réseau)."""
import os
import sqlite3


def test_status_mode_simule(auth_client):
    r = auth_client.get("/api/status")
    assert r.status_code == 200
    body = r.json()
    assert body["mail_mode"] == "simulated"
    assert body["microsoft"]["enabled"] is False
    assert body["gmail"]["enabled"] is False


def test_liste_des_emails(auth_client):
    r = auth_client.get("/api/emails")
    assert r.status_code == 200
    emails = r.json()
    assert len(emails) == 15
    first = emails[0]
    for field in ("id", "from_name", "from_email", "subject", "preview", "processed"):
        assert field in first
    assert first["processed"] is False


def test_detail_email_inconnu(auth_client):
    assert auth_client.get("/api/emails/mail-inexistant").status_code == 404


def test_process_demande_rdv(auth_client):
    r = auth_client.post("/api/emails/mail-001/process")
    assert r.status_code == 200
    analysis = r.json()
    # mail-001 = demande de RDV pour une donation-partage
    assert analysis["category"] == "demande_rdv"
    assert analysis["draft_reply"].strip()
    assert analysis["rdv"] is not None
    assert len(analysis["rdv"]["proposed_slots"]) >= 2
    assert len(analysis["rdv"]["proposed_slots"]) == len(analysis["rdv"]["proposed_slots_iso"])

    # L'analyse est persistée et visible dans la liste
    emails = auth_client.get("/api/emails").json()
    processed = next(e for e in emails if e["id"] == "mail-001")
    assert processed["processed"] is True
    assert processed["category"] == "demande_rdv"


def test_process_spam(auth_client):
    r = auth_client.post("/api/emails/mail-006/process")
    assert r.status_code == 200
    analysis = r.json()
    assert analysis["category"] == "spam"
    assert analysis["requires_response"] is False


def test_validate_sans_analyse_prealable(auth_client):
    r = auth_client.post(
        "/api/emails/mail-002/validate",
        json={"email_id": "mail-002", "action": "send_as_is"},
    )
    assert r.status_code == 400


def test_validate_modifie_alimente_l_apprentissage(auth_client):
    auth_client.post("/api/emails/mail-001/process")
    final = "Bonjour,\n\nVersion entièrement réécrite par le notaire.\n\nMaître Test"
    r = auth_client.post(
        "/api/emails/mail-001/validate",
        json={
            "email_id": "mail-001",
            "action": "send_modified",
            "final_reply": final,
            "calendar_event_confirmed": False,
        },
    )
    assert r.status_code == 200
    body = r.json()
    assert body["edited"] is True
    assert body["smtp_status"] == "simulated"  # aucun envoi réel en mode démo

    learning = auth_client.get("/api/learning").json()
    assert len(learning) == 1
    assert learning[0]["final_reply"] == final
    assert learning[0]["edited"] == 1


def test_validate_avec_rdv_cree_un_evenement(auth_client):
    analysis = auth_client.post("/api/emails/mail-001/process").json()
    slot_iso = analysis["rdv"]["proposed_slots_iso"][0]
    r = auth_client.post(
        "/api/emails/mail-001/validate",
        json={
            "email_id": "mail-001",
            "action": "send_as_is",
            "calendar_event_confirmed": True,
            "calendar_slot": slot_iso,
        },
    )
    assert r.status_code == 200
    body = r.json()
    assert body["calendar_event_id"]
    assert body["calendar_slot_used"] == slot_iso

    events = auth_client.get("/api/calendar").json()
    assert len(events) == 1
    assert events[0]["title"].startswith("IA")
    assert events[0]["created_by_ai"] == 1


def test_creation_evenement_manuel(auth_client):
    r = auth_client.post(
        "/api/calendar",
        json={
            "title": "Signature acte Dupont",
            "start": "2026-09-01T10:00:00",
            "end": "2026-09-01T11:30:00",
            "notes": "Salle 2",
        },
    )
    assert r.status_code == 200
    events = auth_client.get("/api/calendar").json()
    assert any(e["title"] == "Signature acte Dupont" for e in events)


def test_settings_roundtrip_et_chiffrement_au_repos(auth_client):
    settings = {
        "study_name": "Étude Fictive & Associés",
        "notary_name": "Maître Fictif",
        "notary_title": "Notaire",
        "address": "1 rue du Test, 75000 Paris",
        "phone": "01 00 00 00 00",
        "email": "contact@etude-fictive.fr",
        "extra_signature_line": "",
        "signature_image_data_url": "",
    }
    r = auth_client.put("/api/settings", json=settings)
    assert r.status_code == 200
    assert auth_client.get("/api/settings").json()["study_name"] == "Étude Fictive & Associés"

    # Vérifie le chiffrement au repos : le payload SQLite ne contient PAS le texte en clair
    con = sqlite3.connect(os.environ["NOTAIRE_AI_DB"])
    payloads = [row[0] for row in con.execute("SELECT payload FROM notary_settings")]
    con.close()
    assert payloads
    for payload in payloads:
        assert "Étude Fictive" not in payload
        assert payload.startswith("gAAA")  # token Fernet


def test_isolation_entre_utilisateurs(auth_client, client):
    # user A traite un mail et crée un événement
    auth_client.post("/api/emails/mail-001/process")
    auth_client.post(
        "/api/calendar",
        json={"title": "RDV privé A", "start": "2026-09-02T10:00:00", "end": "2026-09-02T11:00:00"},
    )
    # user B (nouveau compte) ne voit rien de tout ça
    r = client.post(
        "/auth/signup",
        json={"email": "isole@etude-test.fr", "password": "mot-de-passe-de-test"},
    )
    assert r.status_code == 200
    assert client.get("/api/calendar").json() == []
    emails = client.get("/api/emails").json()
    assert all(e["processed"] is False for e in emails)


def test_audit_log_trace_les_actions(auth_client):
    entries = auth_client.get("/api/audit").json()
    actions = [e["action"] for e in entries]
    assert "signup_success" in actions
