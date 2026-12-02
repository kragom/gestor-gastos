"""API de acceso completo (v2).

Autenticación: `Authorization: Bearer bal_...` con una clave generada en
Ajustes (tabla api_keys, solo se guarda el hash; revocable).

Permite leer cuentas, categorías y movimientos, y crear o editar movimientos
(gasto, ingreso y transferencia). NO permite borrar nada.
"""
import hashlib
import secrets
from datetime import date, datetime

from fastapi import APIRouter, Depends, Request, HTTPException
from pydantic import BaseModel
from sqlalchemy import func
from sqlalchemy.orm import Session

from ..db import get_db
from ..models import User, Account, Category, Transaction, ApiKey
from ..store import save
from ..services import finance

router = APIRouter(prefix="/api/v2")

TOKEN_PREFIX = "bal_"
TIPOS = ("gasto", "ingreso", "transferencia")


# ---------------------------------------------------------------------------
# Claves
# ---------------------------------------------------------------------------

def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def new_token() -> str:
    return TOKEN_PREFIX + secrets.token_urlsafe(32)


def require_api_user(request: Request, db: Session = Depends(get_db)) -> User:
    auth = request.headers.get("Authorization", "")
    token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    if not token.startswith(TOKEN_PREFIX):
        raise HTTPException(status_code=401, detail="Falta la clave de API")
    key = db.query(ApiKey).filter(ApiKey.token_hash == hash_token(token)).first()
    if not key or key.revocada:
        raise HTTPException(status_code=401, detail="Clave inválida o revocada")
    user = db.get(User, key.user_id)
    if not user:
        raise HTTPException(status_code=401, detail="Usuario no encontrado")
    key.last_used_at = datetime.utcnow()
    db.commit()
    return user


# ---------------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------------

def _account(db: Session, user_id: int, ref) -> Account:
    """Cuenta por id o por nombre exacto (sin distinguir mayúsculas). Error si no existe."""
    if ref is None or str(ref).strip() == "":
        raise HTTPException(status_code=400, detail="Falta la cuenta")
    q = db.query(Account).filter(Account.user_id == user_id)
    s = str(ref).strip()
    acc = q.filter(Account.id == int(s)).first() if s.isdigit() else \
        q.filter(func.lower(Account.nombre) == s.lower()).first()
    if not acc:
        raise HTTPException(status_code=400, detail=f"Cuenta no encontrada: {s}")
    return acc


def _category(db: Session, user_id: int, ref) -> Category | None:
    if ref is None or str(ref).strip() == "":
        return None
    q = db.query(Category).filter(Category.user_id == user_id)
    s = str(ref).strip()
    cat = q.filter(Category.id == int(s)).first() if s.isdigit() else \
        q.filter(func.lower(Category.nombre) == s.lower()).first()
    if not cat:
        raise HTTPException(status_code=400, detail=f"Categoría no encontrada: {s}")
    return cat


def _fecha(s: str | None) -> date:
    if not s:
        raise HTTPException(status_code=400, detail="Falta la fecha (AAAA-MM-DD)")
    try:
        return date.fromisoformat(s)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Fecha no válida: {s}")


def _tx_json(t: Transaction) -> dict:
    return {
        "id": t.id,
        "fecha": t.fecha.isoformat(),
        "tipo": t.tipo,
        "importe": round(t.importe, 2),
        "concepto": t.concepto,
        "cuenta": t.account.nombre if t.account else None,
        "cuenta_id": t.account_id,
        "cuenta_destino": t.cuenta_destino.nombre if t.cuenta_destino else None,
        "cuenta_destino_id": t.cuenta_destino_id,
        "categoria": t.category.nombre if t.category else None,
        "categoria_id": t.category_id,
        "nota": t.nota or "",
        "es_reintegrable": bool(t.es_reintegrable),
        "reintegrado": bool(t.reintegrado),
    }


def _duplicado(db: Session, user_id: int, t: Transaction) -> Transaction | None:
    """Movimiento ya existente con misma fecha, importe, tipo y cuenta(s)."""
    q = db.query(Transaction).filter(
        Transaction.user_id == user_id,
        Transaction.fecha == t.fecha,
        Transaction.tipo == t.tipo,
        Transaction.account_id == t.account_id,
        func.abs(Transaction.importe - t.importe) < 0.005,
    )
    if t.tipo == "transferencia":
        q = q.filter(Transaction.cuenta_destino_id == t.cuenta_destino_id)
    return q.first()


# ---------------------------------------------------------------------------
# Lectura
# ---------------------------------------------------------------------------

@router.get("/cuentas")
def cuentas(db: Session = Depends(get_db), user: User = Depends(require_api_user)):
    return [{"id": a.id, "nombre": a.nombre, "tipo": a.tipo, "activa": a.activa,
             "saldo": bal}
            for a, bal in finance.accounts_with_balance(db, user.id)]


@router.get("/categorias")
def categorias(db: Session = Depends(get_db), user: User = Depends(require_api_user)):
    cats = (db.query(Category).filter(Category.user_id == user.id)
            .order_by(Category.orden, Category.id).all())
    return [{"id": c.id, "nombre": c.nombre, "tipo": c.tipo, "archivada": c.archivada}
            for c in cats]


@router.get("/movimientos")
def movimientos(desde: str = "", hasta: str = "", cuenta: str = "", tipo: str = "",
                q: str = "", limit: int = 1000,
                db: Session = Depends(get_db), user: User = Depends(require_api_user)):
    query = db.query(Transaction).filter(Transaction.user_id == user.id)
    if desde:
        query = query.filter(Transaction.fecha >= _fecha(desde))
    if hasta:
        query = query.filter(Transaction.fecha <= _fecha(hasta))
    if cuenta:
        acc = _account(db, user.id, cuenta)
        query = query.filter((Transaction.account_id == acc.id) |
                             (Transaction.cuenta_destino_id == acc.id))
    if tipo in TIPOS:
        query = query.filter(Transaction.tipo == tipo)
    if q:
        query = query.filter(Transaction.concepto.ilike(f"%{q}%"))
    limit = max(1, min(limit, 5000))
    rows = query.order_by(Transaction.fecha.desc(), Transaction.id.desc()).limit(limit).all()
    return [_tx_json(t) for t in rows]


# ---------------------------------------------------------------------------
# Escritura (sin borrado)
# ---------------------------------------------------------------------------

class MovIn(BaseModel):
    fecha: str
    importe: float
    tipo: str = "gasto"
    concepto: str = ""
    cuenta: str | int
    cuenta_destino: str | int | None = None
    categoria: str | int | None = None
    nota: str = ""
    es_reintegrable: bool = False


def _build(db: Session, user: User, m: MovIn) -> Transaction:
    if m.tipo not in TIPOS:
        raise HTTPException(status_code=400, detail=f"Tipo no válido: {m.tipo}")
    if not m.importe or abs(m.importe) < 0.005:
        raise HTTPException(status_code=400, detail="Importe no válido")
    acc = _account(db, user.id, m.cuenta)
    t = Transaction(user_id=user.id, account_id=acc.id, fecha=_fecha(m.fecha),
                    importe=round(abs(m.importe), 2), tipo=m.tipo,
                    nota=m.nota or "")
    if m.tipo == "transferencia":
        dest = _account(db, user.id, m.cuenta_destino)
        if dest.id == acc.id:
            raise HTTPException(status_code=400, detail="Origen y destino son la misma cuenta")
        t.cuenta_destino_id = dest.id
        t.category_id = None
        t.es_reintegrable = False
        t.concepto = m.concepto.strip() or "Transferencia"
    else:
        cat = _category(db, user.id, m.categoria)
        t.category_id = cat.id if cat else None
        t.es_reintegrable = bool(m.es_reintegrable)
        t.concepto = m.concepto.strip() or ("Ingreso" if m.tipo == "ingreso" else "Gasto")
    return t


class LoteIn(BaseModel):
    movimientos: list[MovIn]
    omitir_duplicados: bool = True
    simular: bool = False


@router.post("/movimientos")
def crear(lote: LoteIn, db: Session = Depends(get_db),
          user: User = Depends(require_api_user)):
    """Crea uno o varios movimientos. Valida TODOS antes de guardar (todo o nada).

    - omitir_duplicados: salta los que ya existen (misma fecha, importe, tipo y cuenta).
    - simular: no guarda nada; devuelve lo que haría.
    """
    if not lote.movimientos:
        raise HTTPException(status_code=400, detail="Lista vacía")
    if len(lote.movimientos) > 500:
        raise HTTPException(status_code=400, detail="Máximo 500 por lote")
    nuevos, omitidos = [], []
    for i, m in enumerate(lote.movimientos):
        try:
            t = _build(db, user, m)
        except HTTPException as e:
            raise HTTPException(status_code=400, detail=f"Movimiento {i + 1}: {e.detail}")
        dup = _duplicado(db, user.id, t) if lote.omitir_duplicados else None
        if dup:
            omitidos.append({"indice": i, "existente": _tx_json(dup)})
        else:
            nuevos.append((i, t))
    if lote.simular:
        return {"simulado": True, "crearia": [i for i, _ in nuevos], "omitidos": omitidos}
    for _, t in nuevos:
        db.add(t)
    save(db)
    return {"creados": [_tx_json(t) for _, t in nuevos], "omitidos": omitidos}


class MovPatch(BaseModel):
    fecha: str | None = None
    importe: float | None = None
    tipo: str | None = None
    concepto: str | None = None
    cuenta: str | int | None = None
    cuenta_destino: str | int | None = None
    categoria: str | int | None = None
    nota: str | None = None
    es_reintegrable: bool | None = None
    reintegrado: bool | None = None


@router.patch("/movimientos/{tid}")
def editar(tid: int, p: MovPatch, db: Session = Depends(get_db),
           user: User = Depends(require_api_user)):
    t = db.query(Transaction).filter(Transaction.id == tid,
                                     Transaction.user_id == user.id).first()
    if not t:
        raise HTTPException(status_code=404, detail="Movimiento no encontrado")
    antes = _tx_json(t)
    if p.tipo is not None:
        if p.tipo not in TIPOS:
            raise HTTPException(status_code=400, detail=f"Tipo no válido: {p.tipo}")
        t.tipo = p.tipo
    if p.fecha is not None:
        t.fecha = _fecha(p.fecha)
    if p.importe is not None:
        if abs(p.importe) < 0.005:
            raise HTTPException(status_code=400, detail="Importe no válido")
        t.importe = round(abs(p.importe), 2)
    if p.concepto is not None and p.concepto.strip():
        t.concepto = p.concepto.strip()
    if p.cuenta is not None:
        t.account_id = _account(db, user.id, p.cuenta).id
    if p.nota is not None:
        t.nota = p.nota
    if t.tipo == "transferencia":
        if p.cuenta_destino is not None:
            t.cuenta_destino_id = _account(db, user.id, p.cuenta_destino).id
        if not t.cuenta_destino_id or t.cuenta_destino_id == t.account_id:
            db.rollback()
            raise HTTPException(status_code=400, detail="Transferencia sin cuenta destino válida")
        t.category_id = None
        t.es_reintegrable = False
        t.reintegrado = False
    else:
        t.cuenta_destino_id = None
        if p.categoria is not None:
            cat = _category(db, user.id, p.categoria)
            t.category_id = cat.id if cat else None
        if p.es_reintegrable is not None:
            t.es_reintegrable = p.es_reintegrable
        if p.reintegrado is not None:
            t.reintegrado = p.reintegrado
    save(db)
    db.refresh(t)
    return {"antes": antes, "despues": _tx_json(t)}
