"""Sincronización del fichero SQLite con un HF Dataset privado.

- Al arrancar: descarga balance.db del dataset. Si la descarga FALLA (red, HF
  caído...) se reintenta y, si sigue fallando, la subida queda BLOQUEADA para no
  sobrescribir la base buena de HF con una base vacía.
- Tras escrituras: sube una instantánea consistente (API de backup de SQLite)
  con debounce; si falla, se reintenta con espera creciente.
- Una vez al día guarda además una copia con fecha en backups/AAAA-MM-DD.db.

Sin HF_TOKEN / HF_DATASET_REPO todo funciona en local sin sincronización.
"""
import os
import shutil
import sqlite3
import tempfile
import threading
import time
from datetime import datetime, timezone

from . import config

_lock = threading.Lock()          # serializa subidas
_tlock = threading.Lock()         # protege _timer
_timer: threading.Timer | None = None
_enabled = bool(config.HF_TOKEN and config.HF_DATASET_REPO)

# Estado visible en la UI / healthz
state = {
    "enabled": _enabled,
    "pull_ok": not _enabled,      # sin HF no hay nada que proteger
    "pull_error": "",
    "tx_at_start": None,
    "pending": False,
    "last_upload": None,
    "last_error": "",
    "last_error_at": None,
    "retries": 0,
    "last_backup_day": None,
}


def enabled() -> bool:
    return _enabled


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _count_tx(path) -> int | None:
    try:
        con = sqlite3.connect(str(path))
        try:
            return con.execute("SELECT count(*) FROM transactions").fetchone()[0]
        finally:
            con.close()
    except Exception:  # noqa: BLE001
        return None


def pull_db() -> None:
    """Descarga la base de datos del dataset al arrancar (con reintentos)."""
    if not _enabled:
        return
    from huggingface_hub import hf_hub_download
    try:
        from huggingface_hub.utils import EntryNotFoundError
    except Exception:  # noqa: BLE001
        EntryNotFoundError = ()  # type: ignore
    config.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    last = ""
    for intento in range(6):
        try:
            local = hf_hub_download(
                repo_id=config.HF_DATASET_REPO, filename=config.HF_DB_FILENAME,
                repo_type="dataset", token=config.HF_TOKEN, force_download=True)
            tmp = config.DB_PATH.with_suffix(".download")
            shutil.copyfile(local, tmp)
            con = sqlite3.connect(str(tmp))
            try:
                ok = con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            finally:
                con.close()
            if not ok:
                raise RuntimeError("la BD descargada no pasa integrity_check")
            os.replace(tmp, config.DB_PATH)
            state["pull_ok"] = True
            state["tx_at_start"] = _count_tx(config.DB_PATH)
            print(f"[persistence] DB descargada ({state['tx_at_start']} movimientos)")
            return
        except EntryNotFoundError:  # type: ignore[misc]
            # El fichero no existe en el dataset: solo es válido en el primer despliegue.
            if os.getenv("ALLOW_EMPTY_DB") == "1":
                state["pull_ok"] = True
                print("[persistence] No hay DB en HF; se crea una nueva (ALLOW_EMPTY_DB=1)")
            else:
                state["pull_error"] = "No existe balance.db en HF (define ALLOW_EMPTY_DB=1 si es la primera vez)"
                print("[persistence] " + state["pull_error"])
            return
        except Exception as e:  # noqa: BLE001
            last = str(e)[:300]
            print(f"[persistence] pull intento {intento + 1} fallido: {last}")
            time.sleep(min(2 ** intento, 20))
    state["pull_error"] = "No se pudo descargar la BD de HF: " + last
    print("[persistence] SUBIDAS BLOQUEADAS: " + state["pull_error"])


def _snapshot() -> str:
    fd, tmp = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    src = sqlite3.connect(str(config.DB_PATH))
    dst = sqlite3.connect(tmp)
    try:
        with dst:
            src.backup(dst)
    finally:
        src.close()
        dst.close()
    return tmp


def _do_upload() -> None:
    with _lock:
        if not config.DB_PATH.exists():
            return
        if not state["pull_ok"]:
            state["last_error"] = "Subida bloqueada: la BD no se descargó bien al arrancar"
            state["last_error_at"] = _now()
            print("[persistence] " + state["last_error"])
            return
        # Protección: no subir una BD que haya perdido de golpe la mayoría de movimientos.
        n = _count_tx(config.DB_PATH)
        base = state["tx_at_start"]
        if base and n is not None and base >= 20 and n < base * 0.5:
            state["last_error"] = f"Subida bloqueada: {n} movimientos frente a {base} al arrancar"
            state["last_error_at"] = _now()
            print("[persistence] " + state["last_error"])
            return
        tmp = None
        try:
            from huggingface_hub import HfApi
            api = HfApi(token=config.HF_TOKEN)
            tmp = _snapshot()
            api.upload_file(
                path_or_fileobj=tmp, path_in_repo=config.HF_DB_FILENAME,
                repo_id=config.HF_DATASET_REPO, repo_type="dataset",
                commit_message="update balance.db")
            day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            if state["last_backup_day"] != day:
                api.upload_file(
                    path_or_fileobj=tmp, path_in_repo=f"backups/{day}.db",
                    repo_id=config.HF_DATASET_REPO, repo_type="dataset",
                    commit_message=f"backup {day}")
                state["last_backup_day"] = day
            state.update(pending=False, last_upload=_now(), last_error="", retries=0)
            print("[persistence] DB subida a HF Dataset")
        except Exception as e:  # noqa: BLE001
            state["last_error"] = str(e)[:300]
            state["last_error_at"] = _now()
            state["retries"] += 1
            print(f"[persistence] Error subiendo la DB: {e}")
            _schedule(min(30 * 2 ** (state["retries"] - 1), 600))
        finally:
            if tmp:
                try:
                    os.remove(tmp)
                except OSError:
                    pass


def start_pull_retry(on_success) -> None:
    """Si la descarga inicial falló, reintenta cada 60 s en segundo plano.
    Mientras tanto save() no escribe nada, así que sustituir el fichero es seguro."""
    if not _enabled or state["pull_ok"]:
        return

    def loop():
        while not state["pull_ok"]:
            time.sleep(60)
            state["pull_error"] = ""
            pull_db()
            if state["pull_ok"]:
                on_success()
                print("[persistence] BD recuperada en segundo plano")

    threading.Thread(target=loop, daemon=True, name="pull-retry").start()


def _schedule(delay: float) -> None:
    global _timer
    with _tlock:
        if _timer is not None:
            _timer.cancel()
        _timer = threading.Timer(delay, _do_upload)
        _timer.daemon = True
        _timer.start()


def schedule_upload() -> None:
    """Programa una subida con debounce; agrupa varias escrituras seguidas."""
    if not _enabled:
        return
    state["pending"] = True
    _schedule(config.SYNC_DEBOUNCE_SECONDS)


def flush() -> None:
    """Fuerza una subida inmediata (p.ej. al cerrar la app)."""
    global _timer
    if not _enabled:
        return
    with _tlock:
        if _timer is not None:
            _timer.cancel()
            _timer = None
    if state["pending"]:
        _do_upload()
