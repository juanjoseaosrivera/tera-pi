"""Sender de desarrollo: escribe el email en el log en lugar de enviarlo.

Solo para local: el texto lleva los enlaces de verificación y de restablecimiento. En
producción la configuración no permite este sender (Settings._real_email_in_production).
"""

import logging

from app.services.email import EmailMessage

logger = logging.getLogger(__name__)


class ConsoleEmailSender:
    def send(self, message: EmailMessage) -> None:
        logger.info(
            "Email (no enviado, EMAIL_BACKEND=console)\nPara: %s\nAsunto: %s\n\n%s",
            message.to,
            message.subject,
            message.text,
        )
