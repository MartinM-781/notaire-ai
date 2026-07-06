"""Tests d'authentification : signup, login, logout, rate limiting."""
from conftest import TEST_PASSWORD


def test_signup_email_invalide(client):
    r = client.post("/auth/signup", json={"email": "pas-un-email", "password": TEST_PASSWORD})
    assert r.status_code == 400


def test_signup_mot_de_passe_trop_court(client):
    r = client.post("/auth/signup", json={"email": "court@etude-test.fr", "password": "abc"})
    assert r.status_code == 400


def test_signup_puis_me(auth_client):
    r = auth_client.get("/auth/me")
    assert r.status_code == 200
    body = r.json()
    assert body["authenticated"] is True
    assert body["user"]["email"] == auth_client.test_email
    # Le hash du mot de passe ne doit JAMAIS sortir de l'API
    assert "password_hash" not in body["user"]


def test_signup_email_deja_pris(auth_client):
    r = auth_client.post(
        "/auth/signup",
        json={"email": auth_client.test_email, "password": TEST_PASSWORD},
    )
    assert r.status_code == 400


def test_login_mauvais_mot_de_passe(auth_client):
    auth_client.post("/auth/logout")
    r = auth_client.post(
        "/auth/login",
        json={"email": auth_client.test_email, "password": "totalement-faux"},
    )
    assert r.status_code == 401
    # Message volontairement vague : ne révèle pas si l'email existe
    assert "incorrect" in r.json()["detail"].lower()


def test_logout(auth_client):
    r = auth_client.post("/auth/logout")
    assert r.status_code == 200
    r = auth_client.get("/auth/me")
    assert r.json()["authenticated"] is False


def test_login_ok_apres_logout(auth_client):
    auth_client.post("/auth/logout")
    r = auth_client.post(
        "/auth/login",
        json={"email": auth_client.test_email, "password": TEST_PASSWORD},
    )
    assert r.status_code == 200
    assert auth_client.get("/auth/me").json()["authenticated"] is True


def test_rate_limiting_apres_5_echecs(client):
    for _ in range(5):
        r = client.post(
            "/auth/login",
            json={"email": "inconnu@etude-test.fr", "password": "n-importe-quoi"},
        )
        assert r.status_code == 401
    r = client.post(
        "/auth/login",
        json={"email": "inconnu@etude-test.fr", "password": "n-importe-quoi"},
    )
    assert r.status_code == 429
    assert "Retry-After" in r.headers


def test_api_sans_auth_renvoie_401(client):
    for path in ("/api/emails", "/api/status", "/api/calendar", "/api/learning"):
        assert client.get(path).status_code == 401, path
