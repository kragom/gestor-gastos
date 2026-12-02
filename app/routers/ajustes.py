"""Ajustes: perfil, apariencia, moneda."""
from fastapi import APIRouter, Depends, Request, Form
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from ..db import get_db
from ..deps import require_user
from ..models import User, ApiKey
from ..templating import templates
from ..store import save
from ..security import make_api_token
from . import api_v2

router = APIRouter()


@router.get("/ajustes", response_class=HTMLResponse)
def ajustes(request: Request, db: Session = Depends(get_db),
            user: User = Depends(require_user)):
    return _render_ajustes(request, db, user)


def _render_ajustes(request: Request, db: Session, user: User, nueva_clave: str = ""):
    claves = (db.query(ApiKey).filter(ApiKey.user_id == user.id)
              .order_by(ApiKey.revocada, ApiKey.created_at.desc()).all())
    return templates.TemplateResponse("ajustes.html", {
        "request": request, "user": user, "active": "ajustes",
        "api_token": make_api_token(user.id),
        "api_base": str(request.base_url).rstrip("/"),
        "api_keys": claves, "nueva_clave": nueva_clave,
    })


@router.post("/ajustes/api-keys/nueva", response_class=HTMLResponse)
def api_key_nueva(request: Request, nombre: str = Form("Clave"),
                  db: Session = Depends(get_db), user: User = Depends(require_user)):
    token = api_v2.new_token()
    db.add(ApiKey(user_id=user.id, nombre=(nombre.strip() or "Clave")[:80],
                  token_hash=api_v2.hash_token(token), prefijo=token[:10]))
    save(db)
    # El valor en claro solo se muestra en esta respuesta.
    return _render_ajustes(request, db, user, nueva_clave=token)


@router.post("/ajustes/api-keys/{kid}/revocar")
def api_key_revocar(kid: int, db: Session = Depends(get_db),
                    user: User = Depends(require_user)):
    k = db.query(ApiKey).filter(ApiKey.id == kid, ApiKey.user_id == user.id).first()
    if k:
        k.revocada = True
        save(db)
    return RedirectResponse("/ajustes#api-keys", status_code=303)


@router.get("/ayuda", response_class=HTMLResponse)
def ayuda(request: Request, db: Session = Depends(get_db),
          user: User = Depends(require_user)):
    return templates.TemplateResponse("ayuda.html", {
        "request": request, "user": user, "active": "ayuda",
    })


@router.post("/ajustes/tema")
def set_tema(tema: str = Form(...), db: Session = Depends(get_db),
             user: User = Depends(require_user)):
    if tema in ("light", "dark", "system"):
        user.tema = tema
        save(db)
    return RedirectResponse("/ajustes", status_code=303)


@router.post("/ajustes/perfil")
def set_perfil(nombre: str = Form(...), moneda: str = Form("EUR"),
               db: Session = Depends(get_db), user: User = Depends(require_user)):
    user.nombre = nombre.strip() or user.nombre
    user.moneda = moneda
    save(db)
    return RedirectResponse("/ajustes", status_code=303)
