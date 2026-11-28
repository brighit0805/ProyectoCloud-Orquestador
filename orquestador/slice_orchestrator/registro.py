"""
registro.py
-----------
Logs en archivo para troubleshooting (R1: «logs con la información necesaria
para hacer troubleshooting de cada módulo»).

``configurar_logs()`` deja en la carpeta ``ORQ_LOG_DIR`` (por defecto
``logs/``):

* ``orquestador.log``: todo, en orden.
* un archivo por módulo, con solo lo de ese módulo (ver ``ARCHIVOS``), para
  seguir un problema sin el ruido del resto.

Cada archivo rota al llegar a 2 MB y guarda 5 copias. Cada línea lleva fecha,
nivel y módulo; el usuario y el slice ya van en el mensaje (``[ana] desplegó
slice-007...``). Con ``ORQ_LOG_DIR=""`` no se escribe ningún archivo.
"""
from __future__ import annotations

import logging
import logging.handlers
import os
import sys

FORMATO = "%(asctime)s %(levelname)-7s [%(name)s] %(message)s"
TAMANO_MAXIMO = 2 * 1024 * 1024
COPIAS = 5

# archivo -> nombres de logger que van a él (el nombre exacto o sus hijos)
ARCHIVOS: dict[str, tuple[str, ...]] = {
    "api.log": ("slice_orchestrator.api_http", "slice_orchestrator.control_acceso"),
    "orquestacion.log": ("r1b.servicio", "orchestrator", "cola_trabajos", "r1b.sqlite"),
    "placement.log": ("scheduler", "slice_orchestrator.vm_placement", "slice_orchestrator.placement_exacto"),
    "drivers.log": ("driver_linux", "slice_orchestrator.driver_openstack"),
    "red.log": ("slice_orchestrator.control_broadcast", "slice_orchestrator.network_manager"),
    "monitoreo.log": ("slice_orchestrator.monitor_reconciliador", "slice_orchestrator.monitoreo_uso"),
}

_MARCA = "_orq_registro"          # para no duplicar handlers si se llama dos veces


class FiltroModulo(logging.Filter):
    """Deja pasar solo los registros de ciertos loggers (y sus hijos)."""

    def __init__(self, nombres: tuple[str, ...]):
        super().__init__()
        self.nombres = nombres

    def filter(self, registro: logging.LogRecord) -> bool:
        return any(registro.name == n or registro.name.startswith(n + ".") for n in self.nombres)


def _archivo(ruta: str, nivel: int, filtro: logging.Filter | None = None) -> logging.Handler:
    h = logging.handlers.RotatingFileHandler(ruta, maxBytes=TAMANO_MAXIMO, backupCount=COPIAS,
                                             encoding="utf-8")
    h.setLevel(nivel)
    h.setFormatter(logging.Formatter(FORMATO))
    if filtro is not None:
        h.addFilter(filtro)
    setattr(h, _MARCA, True)
    return h


def configurar_logs(directorio: str | None = None, nivel: int = logging.INFO,
                    nivel_consola: int | None = logging.INFO) -> str | None:
    """Configura el logging del proceso. Devuelve la carpeta usada, o None si
    solo se escribe en consola. ``nivel_consola=None``: sin salida por consola.
    Se puede llamar más de una vez: reemplaza lo que configuró antes."""
    raiz = logging.getLogger()
    for h in [h for h in raiz.handlers if getattr(h, _MARCA, False)]:
        raiz.removeHandler(h)
        h.close()
    raiz.setLevel(min(nivel, nivel_consola if nivel_consola is not None else nivel))

    if nivel_consola is not None:
        consola = logging.StreamHandler(sys.stderr)
        consola.setLevel(nivel_consola)
        consola.setFormatter(logging.Formatter(FORMATO))
        setattr(consola, _MARCA, True)
        raiz.addHandler(consola)

    directorio = os.environ.get("ORQ_LOG_DIR", "logs") if directorio is None else directorio
    if not directorio:
        return None
    try:
        os.makedirs(directorio, exist_ok=True)
        raiz.addHandler(_archivo(os.path.join(directorio, "orquestador.log"), nivel))
        for nombre, loggers in ARCHIVOS.items():
            raiz.addHandler(_archivo(os.path.join(directorio, nombre), nivel, FiltroModulo(loggers)))
    except OSError as exc:            # carpeta sin permisos: seguir solo con la consola
        logging.getLogger(__name__).warning("No se pudieron crear los logs en %s: %s", directorio, exc)
        return None
    return directorio
