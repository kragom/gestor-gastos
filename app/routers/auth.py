"""Autenticación: registro, login y logout."""
import os
import threading
import time

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse, HTMLResponse
from sqlalchemy.orm import Session

from ..db import get_db
from ..deps import get_current_user
from ..models import User
from ..security import hash_password, verify_password, make_session, COOKIE_NAME, MAX_AGE
from ..templating import templates
from ..store import save
from ..seed import bootstrap_user

router = APIRouter()

# Límite de intentos de login: 8 fallos en 15 min por IP -> bloqueo temporal.
_fails: dict[str, list[float]] = {}
_fails_lock = threading.Lock()
_WINDOW, _MAX_FAILS = 15 * 60, 8


def _ip(request: Request) -> str:
    return request.client.host if request.client else "?"


def _blocked(ip: str) -> bool:
    now = time.time()
    with _fails_lock:
        lst = [t for t in _fails.get(ip, []) if now - t < _WINDOW]
        _fails[ip] = lst
        return len(lst) >= _MAX_FAILS


def _fail(ip: str) -> None:
    with _fails_lock:
        _fails.setdefault(ip, []).append(time.time())


def _set_session(resp, request: Request, uid: int):
    resp.set_cookie(COOKIE_NAME, make_session(uid), max_age=MAX_AGE, httponly=True,
                    samesite="lax", secure=request.url.scheme == "https")


def registro_abierto(db: Session) -> bool:
    """App personal: el registro solo está abierto si no hay ningún usuario
    todavía o si se fuerza con ALLOW_REGISTER=1."""
    return os.getenv("ALLOW_REGISTER") == "1" or db.query(User.id).first() is None


@router.get("/login", response_class=HTMLResponse)
def login_form(request: Request, db: Session = Depends(get_db)):
    if get_current_user(request, db):
        return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse("login.html", {
        "request": request, "error": None, "registro": registro_abierto(db)})


@router.post("/login")
def login(request: Request, email: str = Form(...), password: str = Form(...),
          db: Session = Depends(get_db)):
    ip = _ip(request)
    if _blocked(ip):
        return templates.TemplateResponse(
            "login.html", {"request": request, "registro": registro_abierto(db),
                           "error": "Demasiados intentos. Espera unos minutos."},
            status_code=429)
    user = db.query(User).filter(User.email == email.strip().lower()).first()
    if not user or not verify_password(password, user.password_hash):
        _fail(ip)
        return templates.TemplateResponse(
            "login.html", {"request": request, "registro": registro_abierto(db),
                           "error": "Correo o contraseña incorrectos."},
            status_code=401)
    resp = RedirectResponse("/", status_code=303)
    _set_session(resp, request, user.id)
    return resp


@router.get("/register", response_class=HTMLResponse)
def register_form(request: Request, db: Session = Depends(get_db)):
    if get_current_user(request, db):
        return RedirectResponse("/", status_code=303)
    if not registro_abierto(db):
        return RedirectResponse("/login", status_code=303)
    return templates.TemplateResponse("register.html", {"request": request, "error": None})


@router.post("/register")
def register(request: Request, nombre: str = Form(...), email: str = Form(...),
             password: str = Form(...), db: Session = Depends(get_db)):
    if not registro_abierto(db):
        return RedirectResponse("/login", status_code=303)
    email = email.strip().lower()
    if db.query(User).filter(User.email == email).first():
        return templates.TemplateResponse(
            "register.html", {"request": request, "error": "Ese correo ya está registrado."},
            status_code=400)
    if len(password) < 8:
        return templates.TemplateResponse(
            "register.html", {"request": request, "error": "La contraseña debe tener al menos 8 caracteres."},
            status_code=400)
    user = User(nombre=nombre.strip() or "Usuario", email=email,
                password_hash=hash_password(password))
    db.add(user)
    db.flush()
    bootstrap_user(db, user)
    save(db)
    resp = RedirectResponse("/", status_code=303)
    _set_session(resp, request, user.id)
    return resp


@router.post("/logout")
@router.get("/logout")
def logout():
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(COOKIE_NAME)
    return resp
