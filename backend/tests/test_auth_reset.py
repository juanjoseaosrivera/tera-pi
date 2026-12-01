"""Restablecer la contraseña (ADR-004, regla 8)."""

from datetime import timedelta

import pytest
from sqlalchemy import select

from app.db.models import AuthSession, AuthToken, AuthTokenKind, User, utcnow
from app.services import passwords
from tests.conftest import FRONTEND_HEADERS
from tests.test_auth import GOOD_PASSWORD, login, sign_up, token_from

NEW_PASSWORD = "barcos dormidos bajo la niebla"


@pytest.fixture
def laura(client, db_session, outbox) -> User:
    sign_up(client)
    outbox.clear()
    return db_session.scalar(select(User).where(User.email == "laura@example.com"))


def forgot(client, email="laura@example.com"):
    return client.post(
        "/api/auth/olvide-contrasena", json={"email": email}, headers=FRONTEND_HEADERS
    )


def reset(client, token, password=NEW_PASSWORD):
    return client.post(
        "/api/auth/restablecer-contrasena",
        json={"token": token, "password": password},
        headers=FRONTEND_HEADERS,
    )


def test_forgot_password_same_answer_for_unknown_email(client, laura, outbox):
    known = forgot(client)
    unknown = forgot(client, "nadie@example.com")

    assert known.status_code == unknown.status_code == 202
    assert known.json() == unknown.json()
    (message,) = outbox
    assert message.to == "laura@example.com"
    assert "http://localhost:4200/restablecer#token=" in message.text


def test_reset_token_lasts_30_minutes(client, db_session, laura):
    forgot(client)
    stored = db_session.scalar(
        select(AuthToken).where(AuthToken.kind == AuthTokenKind.RESET_PASSWORD)
    )
    assert stored.expires_at - stored.created_at == timedelta(minutes=30)


def test_forgot_password_limit_three_per_hour(client, laura, outbox):
    for _ in range(5):
        assert forgot(client).status_code == 202
    assert len(outbox) == 3


def test_new_reset_link_invalidates_previous(client, laura, outbox):
    forgot(client)
    forgot(client)
    first, second = (token_from(m) for m in outbox)

    assert reset(client, first).status_code == 400
    assert reset(client, second).status_code == 200


def test_reset_changes_password(client, db_session, laura, outbox):
    forgot(client)
    response = reset(client, token_from(outbox[0]))

    assert response.status_code == 200
    db_session.refresh(laura)
    assert passwords.verify_password(laura.password_hash, NEW_PASSWORD)
    assert login(client, password=GOOD_PASSWORD).status_code == 401
    assert login(client, password=NEW_PASSWORD).status_code == 200


def test_reset_link_works_once(client, laura, outbox):
    forgot(client)
    token = token_from(outbox[0])
    assert reset(client, token).status_code == 200
    assert reset(client, token, "otra frase nueva y bastante larga").status_code == 400


def test_expired_reset_link_is_rejected(client, db_session, laura, outbox):
    forgot(client)
    stored = db_session.scalar(select(AuthToken).where(AuthToken.kind == "reset_password"))
    stored.expires_at = utcnow() - timedelta(seconds=1)
    db_session.commit()

    assert reset(client, token_from(outbox[0])).status_code == 400


def test_verification_token_cannot_reset_password(client, db_session, outbox):
    sign_up(client)
    assert reset(client, token_from(outbox[0])).status_code == 400


def test_weak_password_keeps_link_valid(client, laura, outbox):
    forgot(client)
    token = token_from(outbox[0])

    weak = reset(client, token, "corta")
    assert weak.status_code == 422
    assert "al menos 15" in weak.json()["detail"]
    assert reset(client, token).status_code == 200


def test_reset_rejects_password_with_name(client, laura, outbox):
    forgot(client)
    response = reset(client, token_from(outbox[0]), "laura quiere una frase larga")
    assert response.status_code == 422


def test_reset_closes_all_sessions_and_notifies(client, db_session, laura, outbox):
    login(client)
    login(client)
    db_session.add(
        AuthSession(user_id=laura.id, token_hash="x" * 64, expires_at=utcnow() + timedelta(days=1))
    )
    db_session.commit()
    forgot(client)

    response = reset(client, token_from(outbox[0]))
    assert "max-age=0" in response.headers["set-cookie"].lower()
    db_session.expire_all()
    assert db_session.scalars(select(AuthSession)).all() == []
    assert client.get("/api/auth/me").status_code == 401
    assert outbox[-1].subject == "Tu contraseña de Tera-pi ha cambiado"


def test_reset_marks_email_verified(client, db_session, laura, outbox):
    assert laura.email_verified_at is None
    forgot(client)
    reset(client, token_from(outbox[0]))

    db_session.refresh(laura)
    assert laura.email_verified_at is not None


def test_reset_unlocks_account(client, db_session, laura, outbox):
    for _ in range(5):
        login(client, password="otra frase que no es la buena")
    db_session.refresh(laura)
    assert laura.locked_until is not None

    forgot(client)
    reset(client, token_from(outbox[-1]))
    db_session.refresh(laura)
    assert (laura.failed_login_count, laura.lock_count, laura.locked_until) == (0, 0, None)
    assert login(client, password=NEW_PASSWORD).status_code == 200


def test_reset_never_echoes_or_logs_password(client, laura, outbox, caplog):
    forgot(client)
    with caplog.at_level("DEBUG"):
        response = reset(client, token_from(outbox[0]), "corta-secreta")
    assert "corta-secreta" not in response.text
    assert "corta-secreta" not in caplog.text
