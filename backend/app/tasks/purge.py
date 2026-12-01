"""Borra las sesiones caducadas y los tokens caducados o usados (ADR-004).

En la VPS lo ejecuta cada día el temporizador deploy/tera-pi-purge.timer:
    .venv/bin/python -m app.tasks.purge
"""

import logging

from app.db.session import get_sessionmaker
from app.services.auth_tokens import purge_expired

logger = logging.getLogger("app.tasks.purge")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    with get_sessionmaker()() as db:
        sessions, tokens = purge_expired(db)
    logger.info("Borradas %d sesiones y %d tokens", sessions, tokens)


if __name__ == "__main__":
    main()
