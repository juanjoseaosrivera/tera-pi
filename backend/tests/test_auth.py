"""Registro de usuarios (ADR-004, SSA-22)."""

import hashlib
import unicodedata

import httpx
import pytest
from sqlalchemy import select

from app.db.models import Consent, ConsentKind, User
from app.services import passwords
from tests.conftest import FRONTEND_HEADERS

GOOD_PASSWORD = "lluvia tranquila en el puerto"


def sign_up_body(**overrides) -> dict:
    body = {
        "email": "Laura@Example.com",
        "nombre": "Laura",
        "password": GOOD_PASSWORD,
        "mayor_de_edad": True,
        "acepta_terminos": True,
        "acepta_privacidad": True,
        "acepta_datos_salud": True,
    }
    body.update(overrides)
    return body


def sign_up(client, **overrides):
    return client.post(
        "/api/auth/registro", json=sign_up_body(**overrides), headers=FRONTEND_HEADERS
    )


# --- POST /api/auth/registro ---------------------------------------------------


def test_sign_up_creates_user_and_consents(client, db_session):
    response = sign_up(client)

    assert response.status_code == 201
    user = db_session.scalar(select(User).where(User.email == "laura@example.com"))
    assert user is not None
    assert user.display_name == "Laura"
    assert user.is_adult_confirmed is True
    assert user.email_verified_at is None
    consents = db_session.scalars(select(Consent).where(Consent.user_id == user.id)).all()
    assert {c.kind for c in consents} == {
        ConsentKind.TERMS,
        ConsentKind.PRIVACY,
        ConsentKind.HEALTH_DATA,
    }
    assert {c.version for c in consents} == {"2026-11-test"}


def test_sign_up_existing_email_gets_same_answer(client, db_session):
    first = sign_up(client)
    again = sign_up(client, email="laura@example.com", nombre="Otra")

    assert again.status_code == first.status_code == 201
    assert again.json() == first.json()
    users = db_session.scalars(select(User)).all()
    assert len(users) == 1
    assert users[0].display_name == "Laura"


@pytest.mark.parametrize(
    "field", ["mayor_de_edad", "acepta_terminos", "acepta_privacidad", "acepta_datos_salud"]
)
def test_sign_up_requires_adult_and_every_consent(client, db_session, field):
    assert sign_up(client, **{field: False}).status_code == 422
    assert db_session.scalars(select(User)).all() == []


def test_sign_up_rejects_bad_email(client):
    assert sign_up(client, email="no-es-un-email").status_code == 422


@pytest.mark.parametrize(
    ("password", "message"),
    [
        ("corta", "al menos 15"),
        ("x" * 129, "más de 128"),
        ("laura@example.com y algo más", "email ni tu nombre"),
        ("mi nombre es LAURA de verdad", "email ni tu nombre"),
    ],
)
def test_sign_up_rejects_bad_password(client, db_session, password, message):
    response = sign_up(client, password=password)

    assert response.status_code == 422
    assert message in response.json()["detail"]
    assert db_session.scalars(select(User)).all() == []


def test_password_length_counts_characters_after_nfc():
    # "ñ" descompuesta (n + tilde combinable) son 2 puntos de código; tras NFC, 1 carácter.
    decomposed = unicodedata.normalize("NFD", "ñ" * 15)
    assert len(decomposed) == 30
    normalized = passwords.validate_new_password(decomposed, email="a@b.es", display_name="Ana")
    assert normalized == "ñ" * 15

    with pytest.raises(passwords.PasswordPolicyError, match="más de 128"):
        passwords.validate_new_password("ñ" * 129, email="a@b.es", display_name="Ana")


def test_sign_up_rejects_pwned_password(client, monkeypatch):
    digest = hashlib.sha1(GOOD_PASSWORD.encode()).hexdigest().upper()  # noqa: S324
    requested = []

    def fake_range(prefix):
        requested.append(prefix)
        return f"0000000000000000000000000000000000A:0\r\n{digest[5:]}:42\r\n"

    monkeypatch.setattr(passwords, "_fetch_range", fake_range)
    response = sign_up(client)

    assert response.status_code == 422
    assert "filtraciones" in response.json()["detail"]
    # k-anonimato: solo salen los 5 primeros caracteres del hash.
    assert requested == [digest[:5]]


def test_padding_lines_do_not_count_as_pwned(monkeypatch):
    digest = hashlib.sha1(GOOD_PASSWORD.encode()).hexdigest().upper()  # noqa: S324
    monkeypatch.setattr(passwords, "_fetch_range", lambda prefix: f"{digest[5:]}:0\n")
    assert passwords.is_pwned(GOOD_PASSWORD) is False


def test_pwned_api_down_accepts_password_and_logs(client, monkeypatch, caplog):
    def broken(prefix):
        raise httpx.ConnectTimeout("timeout")

    monkeypatch.setattr(passwords, "_fetch_range", broken)
    with caplog.at_level("DEBUG"):
        response = sign_up(client)

    assert response.status_code == 201
    assert "Pwned Passwords no responde" in caplog.text


def test_sign_up_never_echoes_or_logs_password(client, caplog):
    with caplog.at_level("DEBUG"):
        bad_body = sign_up(client, mayor_de_edad=False)
        bad_password = sign_up(client, password="corta-secreta")

    assert GOOD_PASSWORD not in bad_body.text
    assert "corta-secreta" not in bad_password.text
    assert GOOD_PASSWORD not in caplog.text
    assert "corta-secreta" not in caplog.text


# --- Origin y JSON (ADR-004, regla 2) ------------------------------------------


@pytest.mark.parametrize(
    "origin", [None, "null", "https://pygmalion.cloud", "http://localhost:4200.evil.com"]
)
def test_sign_up_rejects_untrusted_origin(client, db_session, origin):
    headers = {"Origin": origin} if origin else {}
    response = client.post("/api/auth/registro", json=sign_up_body(), headers=headers)

    assert response.status_code == 403
    assert db_session.scalars(select(User)).all() == []


def test_sign_up_requires_json(client, db_session):
    response = client.post(
        "/api/auth/registro",
        data=sign_up_body(),
        headers={**FRONTEND_HEADERS, "Content-Type": "application/x-www-form-urlencoded"},
    )
    assert response.status_code == 415
    assert db_session.scalars(select(User)).all() == []


# --- Hash Argon2 (ADR-004, regla 6) --------------------------------------------


def test_sign_up_stores_argon2id_hash_never_clear_text(client, db_session):
    sign_up(client)

    user = db_session.scalar(select(User).where(User.email == "laura@example.com"))
    assert user.password_hash.startswith("$argon2id$")
    assert GOOD_PASSWORD not in user.password_hash
    assert passwords.verify_password(user.password_hash, GOOD_PASSWORD)
    assert not passwords.verify_password(user.password_hash, GOOD_PASSWORD + "!")
    assert user.password_changed_at is not None
    # La contraseña no aparece en ninguna columna de la fila.
    row = {c.key: getattr(user, c.key) for c in User.__table__.columns}
    assert all(GOOD_PASSWORD not in str(value) for value in row.values())


def test_sign_up_existing_email_keeps_original_hash(client, db_session):
    sign_up(client)
    original = db_session.scalar(select(User.password_hash))
    sign_up(client, password="otra frase distinta y larga")

    db_session.expire_all()
    assert db_session.scalar(select(User.password_hash)) == original


def test_hash_uses_nfc_so_composed_and_decomposed_match():
    composed = unicodedata.normalize("NFC", "contraseña de mañana")
    decomposed = unicodedata.normalize("NFD", composed)
    assert composed != decomposed

    stored = passwords.hash_password(decomposed)
    assert passwords.verify_password(stored, composed)


def test_verify_password_rejects_broken_hash():
    assert passwords.verify_password("no-es-un-hash", GOOD_PASSWORD) is False
