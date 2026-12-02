"""Gráficos y análisis financiero."""
from datetime import date

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from ..db import get_db
from ..deps import require_user
from ..models import User
from ..templating import templates
from ..services import finance

router = APIRouter()


@router.get("/graficos", response_class=HTMLResponse)
def graficos(request: Request, anio: int | None = None, mes: int | None = None,
             db: Session = Depends(get_db), user: User = Depends(require_user)):
    hoy = date.today()
    anio = anio if anio and 1900 <= anio <= 2100 else hoy.year
    # mes 1-12 => distribución de ese mes; 0/None => todo el año.
    if mes and 1 <= mes <= 12:
        start, end = finance.month_bounds(anio, mes)
        periodo_label = f"{finance.MESES[mes - 1].capitalize()} {anio}"
    else:
        mes = 0
        start, end = date(anio, 1, 1), date(anio, 12, 31)
        periodo_label = str(anio)
    dist, dist_total = finance.spend_by_category(db, user.id, start, end)
    cat_txs = finance.transactions_by_category(db, user.id, start, end)
    comp = finance.year_comparison(db, user.id, anio)
    # Año en curso: los 12 meses que acaban en el mes actual (no meses futuros vacíos).
    ref = date(anio, hoy.month, 1) if anio == hoy.year else date(anio, 12, 1)
    monthly = finance.last_12_months(db, user.id, ref)
    meses = list(enumerate(finance.MESES, start=1))
    return templates.TemplateResponse("graficos.html", {
        "request": request, "user": user, "active": "graficos",
        "anio": anio, "mes": mes, "periodo_label": periodo_label, "meses": meses,
        "dist": dist, "dist_total": dist_total, "cat_txs": cat_txs,
        "comp": comp, "monthly": monthly,
    })
