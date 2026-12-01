"""Textos de los emails de la cuenta (ADR-004, reglas 7, 8, 9 y 10).

Ningún email incluye datos de las sesiones. Los enlaces llevan el token después de `#`, para
que no llegue a los logs de Nginx ni salga en el `Referer`: el frontend lo lee y lo envía a
la API en el cuerpo de un POST.
"""

import logging
from datetime import timedelta

from app.core.config import get_settings
from app.services.email import EmailError, EmailMessage, EmailSender

logger = logging.getLogger(__name__)

SIGNATURE = "\n\nUn saludo,\nTera-pi"


def _base() -> str:
    return get_settings().frontend_base_url.rstrip("/")


def _link(path: str, token: str) -> str:
    return f"{_base()}/{path}#token={token}"


def verification(to: str, name: str, token: str) -> EmailMessage:
    return EmailMessage(
        to=to,
        subject="Confirma tu email en Tera-pi",
        text=(
            f"Hola, {name}:\n\n"
            "Para terminar el registro en Tera-pi, confirma tu email con este enlace:\n\n"
            f"{_link('verificar', token)}\n\n"
            "El enlace vale 24 horas. Si no te has registrado en Tera-pi, ignora este email."
            + SIGNATURE
        ),
    )


def account_exists(to: str, name: str) -> EmailMessage:
    return EmailMessage(
        to=to,
        subject="Alguien ha intentado registrarse con tu email en Tera-pi",
        text=(
            f"Hola, {name}:\n\n"
            "Alguien ha intentado crear una cuenta en Tera-pi con tu email, pero ya tienes "
            "una.\n\n"
            f"Si has sido tú, entra en {_base()}/entrar o, si no recuerdas la contraseña, "
            f"restablécela en {_base()}/olvide-contrasena.\n\n"
            "Si no has sido tú, no tienes que hacer nada: tu cuenta sigue igual." + SIGNATURE
        ),
    )


def password_reset(to: str, name: str, token: str) -> EmailMessage:
    return EmailMessage(
        to=to,
        subject="Restablece tu contraseña de Tera-pi",
        text=(
            f"Hola, {name}:\n\n"
            "Para elegir una contraseña nueva, abre este enlace:\n\n"
            f"{_link('restablecer', token)}\n\n"
            "El enlace vale 30 minutos y solo se puede usar una vez. Si no lo has pedido tú, "
            "ignora este email: tu contraseña no cambia." + SIGNATURE
        ),
    )


def password_changed(to: str, name: str) -> EmailMessage:
    return EmailMessage(
        to=to,
        subject="Tu contraseña de Tera-pi ha cambiado",
        text=(
            f"Hola, {name}:\n\n"
            "La contraseña de tu cuenta de Tera-pi acaba de cambiar, y hemos cerrado todas "
            "las sesiones abiertas.\n\n"
            f"Si no has sido tú, restablécela ahora en {_base()}/olvide-contrasena." + SIGNATURE
        ),
    )


def account_locked(to: str, name: str, wait: timedelta) -> EmailMessage:
    minutes = int(wait.total_seconds() // 60)
    return EmailMessage(
        to=to,
        subject="Hemos pausado el acceso a tu cuenta de Tera-pi",
        text=(
            f"Hola, {name}:\n\n"
            "Ha habido varios intentos seguidos de entrar en tu cuenta con una contraseña "
            f"incorrecta. Por seguridad, no se puede entrar durante {minutes} minutos.\n\n"
            "Si has sido tú, espera ese tiempo o restablece la contraseña en "
            f"{_base()}/olvide-contrasena (eso desbloquea la cuenta al momento).\n\n"
            "Si no has sido tú, tu contraseña sigue a salvo." + SIGNATURE
        ),
    )


def send_quietly(sender: EmailSender, message: EmailMessage, user_id: str) -> None:
    """Envía el email y, si falla, lo registra sin la dirección ni el texto (lleva enlaces).

    Se ejecuta en segundo plano (BackgroundTasks), después de responder: el fallo no cambia
    la respuesta, y el tiempo de respuesta no dice si se ha enviado algo.
    """
    try:
        sender.send(message)
    except EmailError as exc:
        logger.warning("No se pudo enviar el email al usuario %s: %s", user_id, exc)
