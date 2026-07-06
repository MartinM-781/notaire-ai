"""Configuration pytest.

Les variables d'environnement sont posées AVANT l'import de backend.main :
load_dotenv(override=False) ne les écrase pas, donc les tests tournent
toujours en mode simulé + stub LLM, sur une base SQLite jetable, même si
un .env avec de vraies clés existe à la racine.
"""
from __future__ import annotations

import itertools
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_tmpdir = Path(tempfile.mkdtemp(prefix="notaireai-tests-"))

os.environ["NOTAIRE_AI_DB"] = str(_tmpdir / "test_notaire_ai.db")
os.environ["MAIL_MODE"] = "simulated"
os.environ["ANTHROPIC_API_KEY"] = ""  # vide → mode stub, aucun appel réseau
os.environ["MICROSOFT_CLIENT_ID"] = ""
os.environ["MICROSOFT_CLIENT_SECRET"] = ""
os.environ["GOOGLE_CLIENT_ID"] = ""
os.environ["GOOGLE_CLIENT_SECRET"] = ""
os.environ["GOOGLE_CALENDAR_ENABLED"] = "false"
os.environ["SESSION_SECRET"] = "test-session-secret-0123456789abcdefghijklmnop"

import pytest  # noqa: E402

from backend import gmail, google_calendar  # noqa: E402

# Neutralise le fallback client_secret.json éventuellement présent à la racine
gmail.CLIENT_SECRET_PATH = _tmpdir / "absent.json"
google_calendar.CLIENT_SECRET_PATH = _tmpdir / "absent.json"

from fastapi.testclient import TestClient  # noqa: E402

from backend import main as main_module  # noqa: E402
from backend import storage  # noqa: E402
from backend.main import app  # noqa: E402

storage.init_db()

_user_counter = itertools.count(1)

TEST_PASSWORD = "mot-de-passe-de-test"


@pytest.fixture()
def client():
    main_module._LOGIN_FAILURES.clear()
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def auth_client(client):
    """Client authentifié avec un compte de test frais (email unique)."""
    n = next(_user_counter)
    email = f"test-{n}@etude-test.fr"
    r = client.post(
        "/auth/signup",
        json={"email": email, "password": TEST_PASSWORD, "display_name": f"Notaire Test {n}"},
    )
    assert r.status_code == 200, r.text
    client.test_email = email
    return client
