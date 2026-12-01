"""Envío de emails (ADR-004, regla 10)."""

import json

import httpx
import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.services import auth_emails
from app.services.email import EmailError, EmailMessage
from app.services.email.console import ConsoleEmailSender
from app.services.email.scaleway import ScalewayEmailSender

MESSAGE = EmailMessage(to="laura@example.com", subject="Asunto", text="Texto")


def scaleway(handler) -> ScalewayEmailSender:
    return ScalewayEmailSender(
        secret_key="scw-secret",
        project_id="project-id",
        region="fr-par",
        from_address="no-responder@tera-pi.pygmalion.cloud",
        from_name="Tera-pi",
        transport=httpx.MockTransport(handler),
    )


def test_scaleway_sends_expected_request():
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"emails": [{"id": "e1"}]})

    scaleway(handler).send(MESSAGE)

    (request,) = requests
    assert request.method == "POST"
    assert str(request.url) == (
        "https://api.scaleway.com/transactional-email/v1alpha1/regions/fr-par/emails"
    )
    assert request.headers["X-Auth-Token"] == "scw-secret"
    assert json.loads(request.content) == {
        "from": {"email": "no-responder@tera-pi.pygmalion.cloud", "name": "Tera-pi"},
        "to": [{"email": "laura@example.com"}],
        "subject": "Asunto",
        "text": "Texto",
        "project_id": "project-id",
    }


def test_scaleway_error_raises_email_error_without_details():
    sender = scaleway(lambda request: httpx.Response(400, json={"message": "laura@example.com"}))
    with pytest.raises(EmailError) as excinfo:
        sender.send(MESSAGE)
    assert "400" in str(excinfo.value)
    assert "laura@example.com" not in str(excinfo.value)


def test_scaleway_network_error_raises_email_error():
    def handler(request):
        raise httpx.ConnectTimeout("timeout")

    with pytest.raises(EmailError):
        scaleway(handler).send(MESSAGE)


def test_console_sender_writes_to_log(caplog):
    with caplog.at_level("INFO"):
        ConsoleEmailSender().send(MESSAGE)
    assert "laura@example.com" in caplog.text
    assert "Asunto" in caplog.text


def test_send_quietly_logs_failure_without_address_or_link(caplog):
    class Broken:
        def send(self, message):
            raise EmailError("Scaleway respondió 500")

    message = auth_emails.verification("laura@example.com", "Laura", "token-secreto")
    with caplog.at_level("WARNING"):
        auth_emails.send_quietly(Broken(), message, "user-1")

    assert "user-1" in caplog.text
    assert "laura@example.com" not in caplog.text
    assert "token-secreto" not in caplog.text


def test_links_put_token_after_hash():
    message = auth_emails.password_reset("laura@example.com", "Laura", "abc")
    assert "http://localhost:4200/restablecer#token=abc" in message.text


def production_env(monkeypatch, **overrides):
    env = {
        "ENVIRONMENT": "production",
        "ALLOW_DEV_AUTH": "false",
        "EMAIL_BACKEND": "scaleway",
        "SCALEWAY_SECRET_KEY": "scw-secret",
        "SCALEWAY_PROJECT_ID": "project-id",
        "FRONTEND_BASE_URL": "https://tera-pi.pygmalion.cloud",
    }
    env.update(overrides)
    for key, value in env.items():
        monkeypatch.setenv(key, value)


def test_production_accepts_scaleway(monkeypatch):
    production_env(monkeypatch)
    assert Settings(_env_file=None).email_backend == "scaleway"


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"EMAIL_BACKEND": "console"}, "EMAIL_BACKEND"),
        ({"SCALEWAY_SECRET_KEY": ""}, "SCALEWAY_SECRET_KEY"),
        ({"SCALEWAY_PROJECT_ID": ""}, "SCALEWAY_PROJECT_ID"),
        ({"FRONTEND_BASE_URL": "http://tera-pi.pygmalion.cloud"}, "FRONTEND_BASE_URL"),
    ],
)
def test_production_rejects_incomplete_email_config(monkeypatch, overrides, message):
    production_env(monkeypatch, **overrides)
    with pytest.raises(ValidationError, match=message):
        Settings(_env_file=None)
