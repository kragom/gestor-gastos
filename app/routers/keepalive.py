"""Mantenimiento: estado de la app (nube, keep-alive) y copia de seguridad.

El keep-alive ya no necesita ningún token personal: el workflow de GitHub se
relanza a sí mismo con su GITHUB_TOKEN y la propia app hace auto-ping.
"""
import os
from datetime import datetime

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, Response, RedirectResponse
from sqlalchemy import func
from sqlalchemy.orm import Session

from ..config import GITHUB_REPO
from ..db import get_db
from ..deps import require_user
from ..models import User, Transaction
from ..templating import templates
from .. import persistence

router = APIRouter()


def _es_propietario(db: Session, user: User) -> bool:
    # La copia contiene la BD entera: solo para el primer usuario (el dueño).
    return user.id == db.query(func.min(User.id)).scalar()


@router.get("/mantenimiento", response_class=HTMLResponse)
def mantenimiento(request: Request, db: Session = Depends(get_db),
                  user: User = Depends(require_user)):
    from ..main import selfping
    n_tx = db.query(func.count(Transaction.id)).filter(Transaction.user_id == user.id).scalar()
    return templates.TemplateResponse("mantenimiento.html", {
        "request": request, "user": user, "active": "mantenimiento",
        "repo": GITHUB_REPO, "s": persistence.state, "ping": selfping,
        "n_tx": n_tx, "propietario": _es_propietario(db, user),
        "render": bool(os.getenv("RENDER")),
    })


@router.post("/mantenimiento/sincronizar")
def sincronizar(user: User = Depends(require_user)):
    persistence.state["pending"] = True
    persistence.flush()
    return RedirectResponse("/mantenimiento", status_code=303)


@router.get("/mantenimiento/copia")
def copia(db: Session = Depends(get_db), user: User = Depends(require_user)):
    if not _es_propietario(db, user):
        return RedirectResponse("/mantenimiento", status_code=303)
    tmp = persistence._snapshot()
    try:
        data = open(tmp, "rb").read()
    finally:
        os.remove(tmp)
    stamp = datetime.now().strftime("%Y%m%d_%H%M")
    return Response(data, media_type="application/octet-stream",
                    headers={"Content-Disposition": f"attachment; filename=balance_{stamp}.db"})
