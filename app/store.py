"""Helper para guardar cambios y programar la sincronización con HF."""
from fastapi import HTTPException
from sqlalchemy.orm import Session

from . import persistence


def save(db: Session) -> None:
    # Si la BD no se pudo descargar al arrancar, NO se guarda nada: lo que se
    # escribiera aquí se perdería o, peor, pisaría la BD buena de HF.
    if persistence.enabled() and not persistence.state["pull_ok"]:
        db.rollback()
        raise HTTPException(status_code=503,
                            detail="La base de datos aún no se ha cargado. Inténtalo en un minuto.")
    db.commit()
    persistence.schedule_upload()
