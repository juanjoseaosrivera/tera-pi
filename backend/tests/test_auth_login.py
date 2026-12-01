"""Entrar, salir, sesión con cookie y límite de intentos (ADR-004, reglas 1, 4, 5 y 9)."""

from datetime import timedelta

import pytest
from sqlalchemy import select

from app.db.models import AuthSession, User, utcnow
from app.services import elevenlabs, passwords
from app.services.auth_tokens import SESSION_COOKIE, hash_token
from tests.conftest import FRONTEND_HEADERS
from tests.test_auth import GOOD_PASSWORD, login, sign_up, token_from, verify


@pytest.fixture
def laura(client, db_session, outbox) -> User:
    """Una cuenta registrada con el email sin verificar, y la bandeja vacía."""
    sign_up(client)
    outbox.clear()
    return db_session.scalar(select(User).where(User.email == "laura@example.com"))


def me(client):
    return client.get("/api/auth/me")


def session_rows(db_session):
    db_session.expire_all()
    return db_session.scalars(select(AuthSession)).all()


# --- Entrar ---------------------------------------------------------------------


def test_login_sets_host_cookie_with_safe_attributes(client, laura):
    response = login(client)

    assert response.status_code == 200
    assert response.json() == {
        "email": "laura@example.com",
        "nombre": "Laura",
        "email_verificado": False,
    }
    cookie = response.headers["set-cookie"]
    assert cookie.startswith(f"{SESSION_COOKIE}=")
    lowered = cookie.lower()
    for attribute in ("secure", "httponly", "samesite=lax", "path=/", "max-age=2592000"):
        assert attribute in lowered
    assert "domain" not in lowered


def test_login_stores_only_token_hash(client, db_session, laura):
    login(client)
    token = client.cookies[SESSION_COOKIE]

    (row,) = session_rows(db_session)
    assert row.token_hash == hash_token(token)
    assert row.expires_at - row.created_at == timedelta(days=30)


def test_login_email_is_case_insensitive(client, laura):
    assert login(client, email="LAURA@example.com").status_code == 200


def test_wrong_password_and_unknown_email_get_same_answer(client, laura):
    wrong = login(client, password="otra frase que no es la buena")
    unknown = login(client, email="nadie@example.com")

    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json() == unknown.json() == {"detail": "Email o contraseña incorrectos"}
    assert "set-cookie" not in wrong.headers


def test_unknown_email_still_computes_a_hash(client, monkeypatch):
    from app.api.routes import auth

    calls = []
    monkeypatch.setattr(auth, "verify_dummy", lambda password: calls.append(password))
    login(client, email="nadie@example.com")
    assert calls == [GOOD_PASSWORD]


def test_dev_user_without_password_cannot_log_in(client, db_session):
    db_session.add(User(email="dev@example.com", display_name="Dev", is_adult_confirmed=True))
    db_session.commit()
    assert login(client, email="dev@example.com").status_code == 401


def test_login_always_creates_new_token_and_drops_old_one(client, db_session, laura):
    login(client)
    first = client.cookies[SESSION_COOKIE]
    login(client)
    second = client.cookies[SESSION_COOKIE]

    assert first != second
    (row,) = session_rows(db_session)
    assert row.token_hash == hash_token(second)


def test_login_rehashes_outdated_hash(client, db_session, laura, monkeypatch):
    from app.api.routes import auth

    old_hash = laura.password_hash
    monkeypatch.setattr(auth, "needs_rehash", lambda h: True)
    login(client)

    db_session.refresh(laura)
    assert laura.password_hash != old_hash
    assert passwords.verify_password(laura.password_hash, GOOD_PASSWORD)


# --- /me y la sesión --------------------------------------------------------------


def test_me_without_cookie_is_401(client):
    assert me(client).status_code == 401


def test_me_with_cookie(client, laura):
    login(client)
    response = me(client)
    assert response.status_code == 200
    assert response.json()["email"] == "laura@example.com"


def test_unknown_cookie_is_401(client):
    client.cookies.set(SESSION_COOKIE, "inventada")
    assert me(client).status_code == 401


def test_session_expires_after_14_idle_days(client, db_session, laura):
    login(client)
    (row,) = session_rows(db_session)
    row.last_seen_at = utcnow() - timedelta(days=14, seconds=1)
    db_session.commit()

    assert me(client).status_code == 401
    assert session_rows(db_session) == []


def test_session_expires_after_30_days_even_if_used(client, db_session, laura):
    login(client)
    (row,) = session_rows(db_session)
    row.expires_at = utcnow() - timedelta(seconds=1)
    row.last_seen_at = utcnow()
    db_session.commit()

    assert me(client).status_code == 401


def test_session_renewal_at_most_once_an_hour(client, db_session, laura):
    login(client)
    (row,) = session_rows(db_session)
    recent = utcnow() - timedelta(minutes=30)
    row.last_seen_at = recent
    db_session.commit()

    me(client)
    (row,) = session_rows(db_session)
    assert row.last_seen_at == recent

    old = utcnow() - timedelta(hours=2)
    row.last_seen_at = old
    db_session.commit()
    me(client)
    (row,) = session_rows(db_session)
    assert row.last_seen_at > old + timedelta(hours=1)


# --- Salir ------------------------------------------------------------------------


def test_logout_deletes_session_and_cookie(client, db_session, laura):
    login(client)
    token = client.cookies[SESSION_COOKIE]

    response = client.post("/api/auth/logout", json={}, headers=FRONTEND_HEADERS)
    assert response.status_code == 204
    assert "max-age=0" in response.headers["set-cookie"].lower()
    assert session_rows(db_session) == []

    # Aunque alguien hubiera copiado la cookie, ya no vale.
    client.cookies.set(SESSION_COOKIE, token)
    assert me(client).status_code == 401


def test_logout_without_session_is_fine(client):
    assert client.post("/api/auth/logout", json={}, headers=FRONTEND_HEADERS).status_code == 204


# --- Sesión de voz: email verificado y Origin --------------------------------------


def start_voice_session(client):
    return client.post("/api/sesiones", json={}, headers=FRONTEND_HEADERS)


def test_voice_session_needs_verified_email(client, laura, monkeypatch):
    monkeypatch.setattr(elevenlabs, "get_signed_url", lambda: "wss://example/signed")
    login(client)

    response = start_voice_session(client)
    assert response.status_code == 403
    assert "Verifica tu email" in response.json()["detail"]


def test_voice_session_with_verified_email(client, monkeypatch, outbox):
    monkeypatch.setattr(elevenlabs, "get_signed_url", lambda: "wss://example/signed")
    sign_up(client)
    verify(client, token_from(outbox[0]))
    login(client)

    response = start_voice_session(client)
    assert response.status_code == 201
    assert response.json()["dynamic_variables"]["nombre"] == "Laura"


@pytest.mark.parametrize("origin", [None, "null", "https://pygmalion.cloud"])
def test_voice_session_rejects_untrusted_origin(client, laura, origin):
    login(client)
    headers = {"Origin": origin} if origin else {}
    assert client.post("/api/sesiones", json={}, headers=headers).status_code == 403


def test_voice_session_requires_json(client, laura):
    login(client)
    response = client.post("/api/sesiones", headers=FRONTEND_HEADERS)
    assert response.status_code == 415


def test_tools_do_not_need_origin(client, voice_session):
    body = {"session_id": voice_session.id, "momento": "inicio", "valor": 4}
    response = client.post(
        "/tools/registrar-animo", json=body, headers={"X-Tool-Secret": "test-tool-secret"}
    )
    assert response.status_code == 200


def test_get_requests_do_not_need_origin(client, laura):
    login(client)
    assert client.get("/api/auth/me").status_code == 200


# --- Límite de intentos fallidos (paso 7) -------------------------------------------


def fail(client, times=1):
    for _ in range(times):
        assert login(client, password="otra frase que no es la buena").status_code == 401


def test_five_failures_lock_the_account_for_15_minutes(client, db_session, laura, outbox):
    fail(client, 4)
    db_session.refresh(laura)
    assert laura.failed_login_count == 4
    assert laura.locked_until is None
    assert outbox == []

    fail(client)
    db_session.refresh(laura)
    assert laura.lock_count == 1
    assert laura.failed_login_count == 0
    wait = laura.locked_until - utcnow()
    assert timedelta(minutes=14) < wait <= timedelta(minutes=15)

    (message,) = outbox
    assert "15 minutos" in message.text


def test_locked_account_rejects_correct_password_with_same_message(client, laura):
    fail(client, 5)
    response = login(client)
    assert response.status_code == 401
    assert response.json() == {"detail": "Email o contraseña incorrectos"}


def test_attempts_during_lock_do_not_count(client, db_session, laura, outbox):
    fail(client, 5)
    db_session.refresh(laura)
    locked_until = laura.locked_until

    fail(client, 10)
    db_session.refresh(laura)
    assert laura.failed_login_count == 0
    assert laura.lock_count == 1
    assert laura.locked_until == locked_until
    assert len(outbox) == 1  # un solo aviso por bloqueo


def expire_lock(db_session, user):
    user.locked_until = utcnow() - timedelta(seconds=1)
    db_session.commit()


def test_lock_doubles_up_to_one_hour(client, db_session, laura):
    waits = []
    for _ in range(4):
        fail(client, 5)
        db_session.refresh(laura)
        waits.append(round((laura.locked_until - utcnow()).total_seconds() / 60))
        expire_lock(db_session, laura)
    assert waits == [15, 30, 60, 60]


def test_successful_login_resets_counters(client, db_session, laura):
    fail(client, 5)
    db_session.refresh(laura)
    expire_lock(db_session, laura)
    fail(client, 2)

    assert login(client).status_code == 200
    db_session.refresh(laura)
    assert (laura.failed_login_count, laura.lock_count, laura.locked_until) == (0, 0, None)


def test_login_never_logs_password(client, laura, caplog):
    with caplog.at_level("DEBUG"):
        login(client)
        fail(client, 5)
    assert GOOD_PASSWORD not in caplog.text
    assert "otra frase que no es la buena" not in caplog.text


# --- Limpieza ---------------------------------------------------------------------


def test_purge_removes_only_expired_sessions_and_old_tokens(db_session, laura):
    from sqlalchemy import delete

    from app.db.models import AuthToken
    from app.services.auth_tokens import purge_expired

    # Fuera el token del registro: el test crea los suyos.
    db_session.execute(delete(AuthToken))
    now = utcnow()
    long_ago = now - timedelta(days=2)

    def session(token_hash, expires_at, last_seen_at):
        db_session.add(
            AuthSession(
                user_id=laura.id,
                token_hash=token_hash,
                expires_at=expires_at,
                last_seen_at=last_seen_at,
            )
        )

    session("a" * 64, now + timedelta(days=1), now)  # válida
    session("b" * 64, now - timedelta(seconds=1), now)  # caducada
    session("c" * 64, now + timedelta(days=10), now - timedelta(days=15))  # inactiva

    def token(token_hash, created_at, expires_at, used_at=None):
        db_session.add(
            AuthToken(
                user_id=laura.id,
                kind="reset_password",
                token_hash=token_hash,
                created_at=created_at,
                expires_at=expires_at,
                used_at=used_at,
            )
        )

    token("1" * 64, now, now + timedelta(minutes=30))  # válido
    token("2" * 64, long_ago, long_ago + timedelta(minutes=30))  # caducado
    token("3" * 64, long_ago, now + timedelta(hours=1), used_at=long_ago)  # usado
    token("4" * 64, now, now + timedelta(minutes=30), used_at=now)  # usado, cuenta para el límite
    db_session.commit()

    assert purge_expired(db_session) == (2, 2)
    db_session.expire_all()
    assert {s.token_hash[0] for s in db_session.scalars(select(AuthSession))} == {"a"}
    assert {t.token_hash[0] for t in db_session.scalars(select(AuthToken))} == {"1", "4"}
