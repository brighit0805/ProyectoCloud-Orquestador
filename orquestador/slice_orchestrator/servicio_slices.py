"""
servicio_slices.py
------------------
Capa de servicio que consume la interfaz de usuario (R1B).

Qué es y qué no es
------------------
El HLD (§3.2 y §3.7) separa R1B, que traduce intenciones en peticiones, de R1C,
el Slice Manager que expone la API, autentica y valida. R1C todavía no existe
como API HTTP. Este módulo es su **precursor mínimo**: una clase Python con las
mismas operaciones que el HLD lista (catálogo, crear, editar, listar, borrar,
recursos, imágenes, plantillas, consola) y con las dos reglas que el HLD pone del
lado servidor:

* **Aislamiento por usuario.** Toda operación recibe el ``usuario`` y solo ve y
  toca sus propios slices; un slice ajeno es indistinguible de uno inexistente.
* **Toda validación ocurre aquí, no en la interfaz.** La CLI no valida nada que
  este módulo no vuelva a validar.

Lo que NO hace (ver ``README`` / ``LEEME``): no autentica (no hay JWT ni RBAC; el
usuario es el texto que llega), no encola jobs (las operaciones son síncronas),
no despliega en paralelo (el despliegue se serializa con un cerrojo) y no edita
slices ya activos. Todo eso es R1C / Control de Acceso, y está sin implementar.

Concurrencia
------------
Un cerrojo reentrante protege el estado compartido (slices, inventario de hosts,
VLAN, catálogo de imágenes y tokens). Varios usuarios, desde varios hilos, pueden
usar el mismo ``ServicioSlices`` sin que se pisen los datos. Es concurrencia de
*sesiones*: dos despliegues no corren a la vez. La concurrencia real de despliegue
con reservas atómicas es el diseño de HLD §2.6, aún no implementado.

Persistencia
------------
Si se pasa ``ruta_estado`` el estado se guarda tras cada cambio y se recarga al
crear el servicio. El almacén depende de la extensión de la ruta:

* ``.db`` / ``.sqlite`` / ``.sqlite3`` -> **SQLite** (``persistencia_sqlite.py``,
  HLD §6.4): transaccional, consultable con SQL y seguro entre procesos (la CLI y
  la API pueden usar el mismo archivo). Es el almacén por defecto desde el
  23-nov-2026, por sugerencia del coach. Si junto a la base existe el JSON
  anterior (mismo nombre, extensión ``.json``), se migra una sola vez.
* ``.json`` -> el JSON con escritura atómica de siempre (un solo proceso).
"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import logging
import os
import re
import secrets
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable

try:                                   # exclusión entre procesos (solo POSIX)
    import fcntl
except ImportError:                    # pragma: no cover -- Windows
    fcntl = None  # type: ignore[assignment]

from . import composicion, control_broadcast, direccionamiento, network_manager, serializacion
from .cola_trabajos import ColaTrabajos, ErrorCola
from .driver_linux import DriverLinux
from .monitoreo_uso import ErrorMedicion, MedidorUso, destino_ssh
from .monitor_reconciliador import ReporteReconciliacion, reconciliar as _reconciliar
from .persistencia_sqlite import AlmacenSQLite, ErrorAlmacen, es_ruta_sqlite
import config_cluster as cfg_cluster
from .models import (
    CATALOGO_FLAVORS,
    FLAVOR_POR_DEFECTO,
    EstadoSlice,
    Host,
    Slice,
    TipoTopologia,
)
from .orchestrator import (
    DespliegueFallidoError,
    EdicionEnVivoError,
    desplegar_slice_existente,
    editar_slice_desplegado,
    eliminar_slice,
)
from .topology_manager import Injerto, construir_topologia
from .vm_placement import EstrategiaPlacement

logger = logging.getLogger("r1b.servicio")

TTL_TOKEN_CONSOLA_S = 300
PUERTO_VNC_BASE = 5900
_FIRMA_QCOW2 = b"QFI\xfb"

_RE_USUARIO = re.compile(r"^[A-Za-z0-9._@+-]{1,64}$")
_RE_NOMBRE_SLICE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,29}$")
_RE_NOMBRE_IMAGEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}\.(qcow2|img)$")

_CAMPOS_CAPACIDAD = {"flavor", "vcpu", "ram_mb", "disco_gb", "imagen"}

# Catálogo de topologías que la interfaz ofrece (HLD §3.4). ``disponible`` dice la
# verdad sobre lo implementado: el bus ya está implementado (13-nov) como una
# cadena de n-1 enlaces (igual forma que lineal) que comparten una sola
# VLAN/red -- un único dominio de difusión -- en vez de una VLAN por enlace.
CATALOGO_TOPOLOGIAS: list[dict[str, Any]] = [
    {"tipo": "lineal", "enlaces": "n-1", "minimo_nodos": 2, "restriccion": "n >= 2",
     "disponible": True},
    {"tipo": "anillo", "enlaces": "n", "minimo_nodos": 3,
     "restriccion": "n >= 3 (con 2 nodos el enlace se duplicaría)", "disponible": True},
    {"tipo": "malla", "enlaces": "n(n-1)/2", "minimo_nodos": 3,
     "restriccion": "n >= 3; los enlaces (y las VLAN) crecen de forma cuadrática",
     "disponible": True},
    {"tipo": "arbol", "enlaces": "n-1", "minimo_nodos": 3,
     "restriccion": "n >= 3; requiere el factor de ramificación", "disponible": True},
    {"tipo": "bus", "enlaces": "n-1 (comparten una sola VLAN)", "minimo_nodos": 2,
     "restriccion": "n >= 2; todos los nodos en un único dominio de difusión",
     "disponible": True},
]
_TIPOS_DISPONIBLES = {t["tipo"] for t in CATALOGO_TOPOLOGIAS if t["disponible"]}
# El bus solo se soporta como topología BASE (13-nov): es un único segmento
# compartido a nivel de todo el slice (network_manager.asignar_redes asigna
# UNA vlan cuando slc.tipo_topologia == BUS). Un injerto, en cambio, deja el
# slice en MIXTA, donde esa condición nunca se cumple -- "injertar un bus"
# terminaría creando un enlace punto a punto normal disfrazado de bus, sin
# el segmento compartido real. Se rechaza explícitamente para no simular
# algo que no es, hasta que se decida si también hace falta como injerto.
_TIPOS_INJERTO_DISPONIBLES = _TIPOS_DISPONIBLES - {"bus"}


class ErrorServicio(Exception):
    """Petición rechazada: datos inválidos, estado que no lo permite o conflicto."""


class NoEncontrado(ErrorServicio):
    """El recurso no existe o no pertenece al usuario (no se distingue a propósito)."""


def inventario_simulado() -> list[Host]:
    """Tres workers como los de la EX1 (16 vCPU, 32 GB). Sustituir por el
    inventario real del clúster cuando exista una fuente de verdad (HLD §2.4)."""
    return [Host(f"worker{i}", f"worker{i}", f"sim://worker{i}", 16, 32768, "az-lab")
            for i in (1, 2, 3)]


class ServicioSlices:
    def __init__(self, ruta_estado: str | os.PathLike | None = None,
                 hosts: list[Host] | None = None,
                 driver: Any | None = None,
                 reloj: Callable[[], float] = time.time,
                 medidor_uso: Any | None = None):
        self._medidor = medidor_uso
        self._lock = threading.RLock()
        self._cola_trabajos: ColaTrabajos | None = None
        self._ruta = Path(ruta_estado) if ruta_estado else None
        self._hosts_base = hosts if hosts is not None else inventario_simulado()
        self._driver = driver if driver is not None else DriverLinux()
        self._reloj = reloj
        self._slices: dict[str, Slice] = {}
        self._contador = 0
        self._imagenes: dict[str, dict[str, Any]] = {}
        self._tokens: dict[str, dict[str, Any]] = {}
        self._db: AlmacenSQLite | None = None
        if es_ruta_sqlite(self._ruta):
            try:
                self._db = AlmacenSQLite(self._ruta)
                json_previo = self._ruta.with_suffix(".json")
                if json_previo.exists():
                    self._db.migrar_desde_json(json_previo)
            except ErrorAlmacen as exc:
                raise ErrorServicio(str(exc)) from None
        self._catalogo_inicial()
        self._cargar()

    # ------------------------------------------------------------------
    # Persistencia
    # ------------------------------------------------------------------
    def _catalogo_inicial(self) -> None:
        for f in CATALOGO_FLAVORS.values():
            self._imagenes.setdefault(f.imagen, {
                "nombre": f.imagen, "origen": "catalogo", "formato": "qcow2",
                "tamano_bytes": None, "sha256": None, "importada_por": None})

    def _cargar(self) -> None:
        if self._db is not None:
            try:
                datos = self._db.cargar()
                self._contador = int(datos["contador"])
                self._slices = {d["id"]: serializacion.slice_desde_dict(d) for d in datos["slices"]}
                self._imagenes.update({d["nombre"]: d for d in datos["imagenes"]})
                self._tokens = dict(datos["tokens"])
            except (ErrorAlmacen, ValueError, KeyError, TypeError) as exc:
                raise ErrorServicio(
                    f"No se pudo leer la base de datos {self._ruta}: {exc}") from None
            return
        if self._ruta is None or not self._ruta.exists():
            return
        try:
            datos = json.loads(self._ruta.read_text(encoding="utf-8"))
            self._contador = int(datos["contador"])
            self._slices = {d["id"]: serializacion.slice_desde_dict(d) for d in datos["slices"]}
            self._imagenes.update({d["nombre"]: d for d in datos["imagenes"]})
            self._tokens = dict(datos["tokens"])
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise ErrorServicio(
                f"No se pudo leer el archivo de estado {self._ruta}: {exc}. "
                "Revíselo o bórrelo para empezar de cero.") from None

    def _sincronizar(self) -> None:
        """Incorpora lo que otros procesos escribieron en la base (solo SQLite).

        Se llama al entrar a cada operación. Los slices que cambiaron se
        actualizan EN SITIO (misma identidad de objeto), para no invalidar
        referencias que la operación en curso ya tenga.
        """
        if self._db is None:
            return
        try:
            d = self._db.refrescar()
        except ErrorAlmacen as exc:
            raise ErrorServicio(str(exc)) from None
        self._contador = max(self._contador, int(d["contador"]))
        for sid in d["borrados"]:
            self._slices.pop(sid, None)
        for datos in d["cambiados"]:
            nuevo = serializacion.slice_desde_dict(datos)
            actual = self._slices.get(nuevo.id)
            if actual is None:
                self._slices[nuevo.id] = nuevo
            else:
                actual.__dict__.update(nuevo.__dict__)
        self._imagenes = {}
        self._catalogo_inicial()
        self._imagenes.update({i["nombre"]: i for i in d["imagenes"]})
        self._tokens = dict(d["tokens"])

    def _guardar(self) -> None:
        if self._db is not None:
            try:
                self._db.guardar(
                    self._contador,
                    [serializacion.slice_a_dict(s) for s in self._slices.values()],
                    list(self._imagenes.values()), self._tokens)
            except ErrorAlmacen as exc:
                raise ErrorServicio(str(exc)) from None
            return
        if self._ruta is None:
            return
        datos = {
            "version": 1,
            "contador": self._contador,
            "slices": [serializacion.slice_a_dict(s) for s in self._slices.values()],
            "imagenes": list(self._imagenes.values()),
            "tokens": self._tokens,
        }
        self._ruta.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(self._ruta.parent), prefix=".estado-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(datos, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self._ruta)          # atómico: nunca queda un JSON a medias
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise

    # ------------------------------------------------------------------
    # Utilidades internas
    # ------------------------------------------------------------------
    @staticmethod
    def _usuario(usuario: Any) -> str:
        if not isinstance(usuario, str) or not _RE_USUARIO.match(usuario):
            raise ErrorServicio("Usuario inválido: use 1 a 64 caracteres (letras, números, . _ @ + -)")
        return usuario

    @contextlib.contextmanager
    def _bloqueo_despliegue(self, espera_max_s: float = 900.0):
        """Exclusión ENTRE PROCESOS para desplegar (hallazgo R1B-02, 7-dic).

        Cada ``desplegar_slice`` reserva sus VLAN/S-VLAN en memoria y solo las
        guarda en la base al terminar (~50 s). Dos procesos CLI a la vez no se
        veían y recibían las mismas etiquetas. Con este lock el segundo espera
        a que el primero termine; al entrar, ``_propio`` -> ``_sincronizar``
        ya lee las VLAN del primero. Solo aplica con SQLite (estado compartido).
        Cuesta paralelismo: dos despliegues entre procesos se hacen en serie."""
        if self._db is None or fcntl is None:
            yield
            return
        ruta = Path(str(self._ruta) + ".deploy.lock")
        fd = os.open(ruta, os.O_CREAT | os.O_RDWR, 0o666)
        try:
            limite = time.monotonic() + espera_max_s
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic() >= limite:
                        raise ErrorServicio(
                            "Otro despliegue sigue en curso y no terminó a tiempo; "
                            "reintente en unos minutos") from None
                    time.sleep(0.2)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def _propio(self, usuario: str, slice_id: str) -> Slice:
        self._sincronizar()
        slc = self._slices.get(slice_id)
        if slc is None or slc.owner != usuario:
            raise NoEncontrado(f"El slice '{slice_id}' no existe o no le pertenece")
        return slc

    def _nuevo_id(self) -> str:
        if self._db is not None:
            # El contador vive en la base: dos procesos nunca reciben el mismo ID.
            try:
                self._contador = self._db.siguiente_id()
            except ErrorAlmacen as exc:
                raise ErrorServicio(str(exc)) from None
            return f"slice-{self._contador:03d}"
        self._contador += 1
        return f"slice-{self._contador:03d}"

    def _inventario(self) -> list[Host]:
        """Hosts con el uso que dejan los slices activos (se recalcula siempre)."""
        hosts = [Host(**{**h.__dict__, "vcpu_usados": 0, "ram_usados_mb": 0})
                 for h in self._hosts_base]
        por_id = {h.id: h for h in hosts}
        for slc in self._slices.values():
            if slc.estado != EstadoSlice.ACTIVO:
                continue
            for n in slc.nodos:
                h = por_id.get(n.host_id) if n.host_id else None
                if h is not None:
                    h.vcpu_usados += n.vcpu
                    h.ram_usados_mb += n.ram_mb
        return hosts

    def _allocator(self, tolerante: bool = False) -> network_manager.VLANAllocator:
        """Reconstruye el asignador con las VLAN de los slices activos.

        Estricto por defecto: si dos slices activos comparten VLAN/S-VLAN
        (estado heredado del hallazgo R1B-02), lanza RuntimeError para no
        crear nada nuevo sobre una red inconsistente. ``tolerante=True`` es
        solo para ELIMINAR: omite (con aviso en el log) al slice que choca,
        de modo que se pueda borrar y así salir del estado inconsistente."""
        alloc = network_manager.VLANAllocator(
            inicio=int(getattr(cfg_cluster, "VLAN_INICIO", 3000)),
            fin=int(getattr(cfg_cluster, "VLAN_FIN", 3999)),
            por_host=self._vlan_por_host())
        for slc in self._slices.values():
            if slc.estado == EstadoSlice.ACTIVO:
                try:
                    alloc.restaurar(slc.id, [e.vlan_id for e in slc.enlaces if e.vlan_id is not None],
                                    slc.vlan_servicio, network_manager.hosts_por_vlan(slc))
                except RuntimeError as exc:
                    if not tolerante:
                        raise
                    logger.warning("Asignador: %s comparte etiquetas con otro slice (%s); "
                                   "se omite al reconstruir para poder eliminar", slc.id, exc)
        return alloc

    def _vlan_por_host(self) -> bool:
        """VLAN de enlace únicas por servidor (y no en todo el clúster): solo si
        se pidió en config_cluster, QinQ está activo y el driver lo admite (Linux)."""
        qinq = getattr(cfg_cluster, "QINQ", None) or {}
        return bool(getattr(cfg_cluster, "VLAN_POR_HOST", False) and qinq.get("activo")
                    and getattr(self._driver, "admite_vlan_por_host", False))

    def _actualizar_control_broadcast(self) -> dict | None:
        """R5: recalcula el plan de broadcast con TODOS los slices activos y
        se lo pasa al driver (si sabe aplicarlo). De mejor esfuerzo: un error
        aquí se registra, pero no deshace el cambio que lo disparó."""
        if not hasattr(self._driver, "aplicar_control_broadcast"):
            return None
        self._asegurar_vlan_servicio()
        plan = control_broadcast.calcular_plan(self._slices.values())
        cfg = control_broadcast.ConfigBroadcast.desde_modulo(cfg_cluster)
        uris = {h.id: h.uri_libvirt for h in self._hosts_base}
        try:
            reporte = self._driver.aplicar_control_broadcast(plan, cfg, uris)
        except Exception as exc:      # noqa: BLE001 -- nunca debe tumbar el ciclo de vida
            logger.warning("Control de broadcast no aplicado: %s", exc)
            return None
        for err in reporte.get("errores", []):
            logger.warning("Control de broadcast: %s", err)
        return reporte

    def _asegurar_vlan_servicio(self) -> None:
        """QinQ: los slices desplegados antes de QinQ no tienen S-VLAN. Se les
        asigna una (libre) la primera vez que se recalcula la red, y se guarda."""
        faltan = [s for s in self._slices.values()
                  if s.estado == EstadoSlice.ACTIVO and s.vlan_servicio is None]
        if not faltan:
            return
        alloc = self._allocator()
        for slc in faltan:
            slc.vlan_servicio = alloc.reservar_servicio(slc.id)
            logger.info("Slice %s sin S-VLAN (anterior a QinQ): se le asigna %d",
                        slc.id, slc.vlan_servicio)
        self._guardar()

    def estado_broadcast(self) -> list[dict[str, Any]]:
        """Por servidor: VLANs con VMs, cuáles cruzan el uplink (las que tienen
        VMs en otro servidor) y cuántos puertos de VM tienen storm control."""
        with self._lock:
            return control_broadcast.calcular_plan(self._slices.values()).resumen()

    def _imagenes_disponibles(self) -> set[str] | None:
        """Imágenes que la infraestructura tiene de verdad, o None si el
        driver no lo sabe (simulado, OpenStack): entonces no se restringe."""
        consultar = getattr(self._driver, "imagenes_disponibles", None)
        if consultar is None:
            return None
        try:
            return consultar()
        except Exception:          # noqa: BLE001 -- no saberlo no debe impedir trabajar
            return None

    def _validar_imagenes(self, slc: Slice, original: Slice | None = None) -> None:
        """``original``: al editar, las VMs que ya existían con la misma imagen
        no se revisan contra el clúster (ya tienen su copia en el worker)."""
        previas = {(n.id, n.imagen) for n in original.nodos} if original is not None else set()
        for n in slc.nodos:
            if n.imagen not in self._imagenes:
                raise ErrorServicio(
                    f"La imagen '{n.imagen}' de {composicion.clave_de(n)} no está en el catálogo. "
                    "Impórtela primero con 'imagen importar'.")
        disponibles = self._imagenes_disponibles()
        if disponibles is None:
            return
        faltan: dict[str, list[str]] = {}
        for n in slc.nodos:
            if n.imagen not in disponibles and (n.id, n.imagen) not in previas:
                faltan.setdefault(n.imagen, []).append(composicion.clave_de(n))
        if faltan:
            detalle = "; ".join(f"'{img}' (de {', '.join(vms)})" for img, vms in faltan.items())
            hay = ", ".join(sorted(disponibles)) or "ninguna"
            raise ErrorServicio(
                f"Imagen no disponible en el clúster: {detalle}. Imágenes disponibles: {hay}. "
                "Elija otro flavor o imagen para esas VMs, o importe la imagen que necesita.")

    def listar_zonas(self) -> list[dict]:
        """Lista las zonas de disponibilidad reales vistas en los hosts ya
        descubiertos (self._hosts_base), con los hosts de cada una. Para que
        el usuario nunca tenga que leer el codigo para saber que pasarle a --zona."""
        por_zona: dict[str, list[str]] = {}
        for h in self._hosts_base:
            por_zona.setdefault(h.zona_disponibilidad, []).append(h.id)
        return [{"zona": z, "hosts": sorted(hosts)} for z, hosts in sorted(por_zona.items())]

    def _validar_zona(self, zona: Any) -> None:
        if zona is None:
            return
        zonas = {h.zona_disponibilidad for h in self._hosts_base}
        if not isinstance(zona, str) or zona not in zonas:
            raise ErrorServicio(f"La zona '{zona}' no existe. Zonas: {', '.join(sorted(zonas))}")

    # ------------------------------------------------------------------
    # Área A: diseño del slice
    # ------------------------------------------------------------------
    def listar_topologias(self) -> list[dict[str, Any]]:
        return copy.deepcopy(CATALOGO_TOPOLOGIAS)

    def listar_flavors(self) -> list[dict[str, Any]]:
        """``disponible``: si la imagen del flavor está en el clúster (None si
        el driver no lo puede saber)."""
        disponibles = self._imagenes_disponibles()
        return [{"nombre": f.nombre, "vcpu": f.vcpu, "ram_mb": f.ram_mb,
                 "disco_gb": f.disco_gb, "imagen": f.imagen,
                 "disponible": None if disponibles is None else f.imagen in disponibles}
                for f in CATALOGO_FLAVORS.values()]

    def _construir(self, slice_id: str, nombre: str, usuario: str, spec: dict) -> Slice:
        top = spec.get("topologia")
        if not isinstance(top, dict):
            raise ErrorServicio("Falta 'topologia' (un objeto con la topología base)")
        base = top.get("base")
        if isinstance(base, dict):                 # forma de HLD §3.5
            tipo_txt, nodos, ramif = base.get("tipo"), base.get("nodos"), base.get("ramificacion", 2)
        else:                                      # forma de HLD §3.7: "base": "anillo", "nodos": 4
            tipo_txt, nodos, ramif = base, top.get("nodos"), top.get("ramificacion", 2)
        if tipo_txt not in _TIPOS_DISPONIBLES:
            raise ErrorServicio(f"Topología '{tipo_txt}' no válida. Disponibles: "
                                f"{', '.join(sorted(_TIPOS_DISPONIBLES))}")
        if not isinstance(nodos, int) or isinstance(nodos, bool):
            raise ErrorServicio("'nodos' debe ser un número entero")
        if not isinstance(ramif, int) or isinstance(ramif, bool):
            raise ErrorServicio("'ramificacion' debe ser un número entero")
        if nodos > composicion.MAX_NODOS:
            raise ErrorServicio(f"El máximo es {composicion.MAX_NODOS} nodos por slice")

        injertos_json = list(top.get("injertos") or [])
        for r in top.get("ramas") or []:           # alias de HLD §3.7
            injertos_json.append({"sobre": r.get("desde"), "tipo": r.get("tipo"),
                                  "nodos": r.get("nodos"), "ramificacion": r.get("ramificacion", 2)})
        injertos = []
        for j in injertos_json:
            if not isinstance(j, dict) or j.get("tipo") not in _TIPOS_INJERTO_DISPONIBLES:
                if isinstance(j, dict) and j.get("tipo") == "bus":
                    raise ErrorServicio("'bus' solo se soporta como topología base, no como injerto")
                raise ErrorServicio("Cada injerto necesita 'sobre', 'tipo' (del catálogo) y 'nodos'")
            if not isinstance(j.get("nodos"), int) or not isinstance(j.get("sobre"), str):
                raise ErrorServicio("Cada injerto necesita 'sobre' (texto) y 'nodos' (entero)")
            injertos.append(Injerto(sobre=j["sobre"], tipo=TipoTopologia(j["tipo"]),
                                    num_nodos=j["nodos"], ramificacion=j.get("ramificacion", 2)))

        flavores = spec.get("flavores") or {}
        acceso = spec.get("acceso_internet") or []
        if not isinstance(flavores, dict) or not isinstance(acceso, list):
            raise ErrorServicio("'flavores' debe ser un objeto y 'acceso_internet' una lista")

        slc = construir_topologia(
            slice_id=slice_id, nombre=nombre, owner=usuario,
            tipo=TipoTopologia(tipo_txt), num_nodos=nodos,
            flavor_map=flavores, internet_access=acceso,
            injertos=injertos or None, ramificacion=ramif)
        slc.estado = EstadoSlice.BORRADOR
        # Los nodos que no nombran un flavor salen de construir_topologia con la imagen
        # genérica heredada de los primeros laboratorios; aquí toman el flavor por defecto.
        for n in slc.nodos:
            if n.imagen == "generic-linux.qcow2":
                composicion.aplicar_capacidad(n, flavor=FLAVOR_POR_DEFECTO)

        capacidad = spec.get("capacidad") or {}
        if not isinstance(capacidad, dict):
            raise ErrorServicio("'capacidad' debe ser un objeto {nodo: {vcpu, ram_mb, disco_gb, imagen}}")
        for clave, valores in capacidad.items():
            self._aplicar_capacidad(slc, clave, valores)

        # edición libre del grafo (HLD §3.5)
        editado = False
        for par in spec["topologia"].get("enlaces_extra") or []:
            composicion.agregar_enlace(slc, *self._par(par))
            editado = True
        for par in spec["topologia"].get("enlaces_quitados") or []:
            composicion.quitar_enlace(slc, *self._par(par))
            editado = True
        if editado:
            slc.tipo_topologia = composicion.clasificar(slc)

        zona = spec.get("zona_disponibilidad")
        self._validar_zona(zona)
        slc.zona_disponibilidad = zona
        return slc

    @staticmethod
    def _par(par: Any) -> tuple[str, str]:
        if not (isinstance(par, (list, tuple)) and len(par) == 2
                and all(isinstance(x, str) for x in par)):
            raise ErrorServicio("Un enlace se indica como un par de nodos, p. ej. [\"vm2\", \"vm5\"]")
        return par[0], par[1]

    @staticmethod
    def _aplicar_capacidad(slc: Slice, clave: str, valores: Any) -> None:
        if not isinstance(valores, dict) or not valores:
            raise ErrorServicio(f"La capacidad de '{clave}' debe ser un objeto no vacío")
        desconocidos = set(valores) - _CAMPOS_CAPACIDAD
        if desconocidos:
            raise ErrorServicio(f"Campos de capacidad desconocidos: {', '.join(sorted(desconocidos))}")
        for campo, tipo in (("vcpu", int), ("ram_mb", int)):
            if campo in valores and (not isinstance(valores[campo], tipo) or isinstance(valores[campo], bool)):
                raise ErrorServicio(f"'{campo}' debe ser un número entero")
        if "disco_gb" in valores and (not isinstance(valores["disco_gb"], (int, float))
                                      or isinstance(valores["disco_gb"], bool)):
            raise ErrorServicio("'disco_gb' debe ser un número")
        composicion.aplicar_capacidad(composicion.resolver(slc, clave), **valores)

    def crear_slice(self, usuario: str, spec: dict, desplegar: bool = False,
                    estrategia: str = "objetivo") -> dict[str, Any]:
        """Crea un slice BORRADOR (sin reservar recursos) y, si se pide, lo despliega."""
        usuario = self._usuario(usuario)
        with self._lock:
            self._sincronizar()
            if not isinstance(spec, dict):
                raise ErrorServicio("La especificación debe ser un objeto JSON")
            nombre = spec.get("nombre")
            if not isinstance(nombre, str) or not _RE_NOMBRE_SLICE.match(nombre):
                raise ErrorServicio("Nombre inválido: use letras, números, guiones y guiones bajos (1 a 30)")
            if any(s.owner == usuario and s.nombre == nombre for s in self._slices.values()):
                raise ErrorServicio(f"Ya tiene un slice llamado '{nombre}'")
            contador_previo = self._contador
            slice_id = self._nuevo_id()
            try:
                slc = self._construir(slice_id, nombre, usuario, spec)
                composicion.exigir_valido(slc)
                self._validar_imagenes(slc)
            except ValueError as exc:
                self._contador = contador_previo
                raise ErrorServicio(str(exc)) from None
            except ErrorServicio:
                self._contador = contador_previo
                raise
            self._slices[slice_id] = slc
            self._guardar()
            logger.info("[%s] creó %s (%s, %d nodos)", usuario, slice_id, nombre, len(slc.nodos))
            if desplegar:
                try:
                    return self.desplegar_slice(usuario, slice_id, estrategia)
                except ErrorServicio:
                    # Hallazgo 13-nov-2026 (ver estado-proyecto §9novies): antes,
                    # si "crear --desplegar" fallaba al desplegar, el slice
                    # quedaba registrado en estado ERROR y su NOMBRE bloqueado
                    # para un reintento inmediato -- había que hacer "eliminar
                    # <id>" a mano antes de poder reintentar con el mismo
                    # nombre. Mala experiencia, sobre todo en una demo en vivo.
                    # "crear --desplegar" es, desde la perspectiva del usuario,
                    # una operación atómica: si el despliegue falla, no debe
                    # quedar ningún rastro y el nombre queda libre de inmediato.
                    # (Un "slice desplegar <id>" hecho aparte sobre un BORRADOR
                    # ya existente SÍ debe seguir dejando estado ERROR, para
                    # poder inspeccionarlo o reintentar por id -- ese caso no
                    # cambia, ver desplegar_slice().)
                    self._slices.pop(slice_id, None)
                    self._guardar()
                    raise
            return self.ver_slice(usuario, slice_id)

    def editar_slice(self, usuario: str, slice_id: str, operaciones: list[dict]) -> dict[str, Any]:
        """Aplica una lista de operaciones de composición, todas o ninguna.

        Operaciones: agregar_nodo, agregar_enlace, quitar_enlace, eliminar_nodo,
        injertar, capacidad, acceso_internet. En BORRADOR/ERROR, la edición
        resetea todo a BORRADOR para un despliegue completo posterior. Si el
        slice está ACTIVO (13-nov), se aplica en vivo: solo se crea/conecta lo
        agregado y se borra/desconecta lo quitado, contra la infraestructura
        real, sin tumbar las VMs/enlaces que no cambiaron.
        """
        usuario = self._usuario(usuario)
        with self._lock:
            slc = self._propio(usuario, slice_id)
            if slc.estado not in (EstadoSlice.BORRADOR, EstadoSlice.ERROR, EstadoSlice.ACTIVO):
                raise ErrorServicio(
                    f"El slice está '{slc.estado.value}': no se puede editar en ese estado. "
                    "Exporte su plantilla, elimínelo y cree uno nuevo desde ella.")
            if not isinstance(operaciones, list) or not operaciones:
                raise ErrorServicio("Indique al menos una operación de edición")
            trabajo = copy.deepcopy(slc)               # si algo falla, el original no se toca
            try:
                for op in operaciones:
                    self._aplicar_operacion(trabajo, op)
                self._validar_imagenes(trabajo, original=slc)
            except ValueError as exc:
                raise ErrorServicio(str(exc)) from None

            if slc.estado == EstadoSlice.ACTIVO:
                problemas = composicion.validar(trabajo)
                if problemas:
                    raise ErrorServicio("El diseño editado no es válido: " + "; ".join(problemas))
                try:
                    editar_slice_desplegado(
                        slc, trabajo, self._inventario(), self._driver, self._allocator(),
                        reintentos=1, espera_reintento_s=0.0,
                config_acceso=cfg_cluster.config_acceso() if getattr(self._driver, 'modo', None) == 'real' else None)
                except EdicionEnVivoError as exc:
                    logger.error("[%s] edición en vivo de %s falló: %s", usuario, slice_id, exc)
                    raise ErrorServicio(f"No se pudo editar en vivo: {exc}") from None
                self._slices[slice_id] = trabajo
                self._guardar()
                self._actualizar_control_broadcast()
                logger.info("[%s] editó en vivo %s (%d operaciones)", usuario, slice_id, len(operaciones))
                return self.ver_slice(usuario, slice_id)

            trabajo.estado = EstadoSlice.BORRADOR
            for n in trabajo.nodos:
                n.host_id = None
            for e in trabajo.enlaces:
                e.vlan_id = None
                e.nombre_red = None
            trabajo.vlan_servicio = None
            self._slices[slice_id] = trabajo
            self._guardar()
            logger.info("[%s] editó %s (%d operaciones)", usuario, slice_id, len(operaciones))
            return self.ver_slice(usuario, slice_id)

    def _aplicar_operacion(self, slc: Slice, op: Any) -> None:
        if not isinstance(op, dict) or "op" not in op:
            raise ErrorServicio("Cada operación debe ser un objeto con el campo 'op'")
        nombre = op["op"]
        if nombre == "agregar_nodo":
            capacidad = op.get("capacidad")
            if capacidad is not None:
                if not isinstance(capacidad, dict) or set(capacidad) - _CAMPOS_CAPACIDAD:
                    raise ErrorServicio("Capacidad inválida en agregar_nodo")
            composicion.agregar_nodo(slc, flavor=op.get("flavor"), capacidad=capacidad,
                                     acceso_internet=bool(op.get("acceso_internet", False)))
        elif nombre == "agregar_enlace":
            composicion.agregar_enlace(slc, *self._par([op.get("a"), op.get("b")]))
        elif nombre == "quitar_enlace":
            composicion.quitar_enlace(slc, *self._par([op.get("a"), op.get("b")]))
        elif nombre == "eliminar_nodo":
            if not isinstance(op.get("nodo"), str):
                raise ErrorServicio("eliminar_nodo necesita 'nodo'")
            composicion.eliminar_nodo(slc, op["nodo"])
        elif nombre == "injertar":
            if op.get("tipo") not in _TIPOS_INJERTO_DISPONIBLES:
                if op.get("tipo") == "bus":
                    raise ErrorServicio("'bus' solo se soporta como topología base, no como injerto")
                raise ErrorServicio(f"Tipo de injerto inválido. Disponibles: "
                                    f"{', '.join(sorted(_TIPOS_INJERTO_DISPONIBLES))}")
            if not isinstance(op.get("sobre"), str) or not isinstance(op.get("nodos"), int):
                raise ErrorServicio("injertar necesita 'sobre' (texto) y 'nodos' (entero)")
            composicion.injertar(slc, op["sobre"], TipoTopologia(op["tipo"]), op["nodos"],
                                 ramificacion=op.get("ramificacion", 2), flavor=op.get("flavor"))
        elif nombre == "capacidad":
            valores = {k: v for k, v in op.items() if k not in ("op", "nodo")}
            if not isinstance(op.get("nodo"), str):
                raise ErrorServicio("capacidad necesita 'nodo'")
            self._aplicar_capacidad(slc, op["nodo"], valores)
        elif nombre == "acceso_internet":
            if not isinstance(op.get("nodo"), str) or not isinstance(op.get("valor"), bool):
                raise ErrorServicio("acceso_internet necesita 'nodo' y 'valor' (verdadero/falso)")
            composicion.resolver(slc, op["nodo"]).acceso_internet = op["valor"]
        elif nombre == "zona":
            # Permite fijar/cambiar la zona de disponibilidad de un slice en
            # borrador después de creado -- necesario porque, desde el fix del
            # 12-nov, desplegar con 'objetivo' o el driver real exige una zona,
            # y sin esto quien olvidó --zona al crear quedaría sin forma de
            # arreglarlo salvo borrar y recrear el slice.
            zona = op.get("zona")
            self._validar_zona(zona)
            slc.zona_disponibilidad = zona
        else:
            raise ErrorServicio(f"Operación desconocida: '{nombre}'")

    # ------------------------------------------------------------------
    # Área B: ciclo de vida
    # ------------------------------------------------------------------
    def desplegar_slice(self, usuario: str, slice_id: str,
                        estrategia: str = "objetivo") -> dict[str, Any]:
        usuario = self._usuario(usuario)
        with self._bloqueo_despliegue(), self._lock:
            slc = self._propio(usuario, slice_id)
            if slc.estado not in (EstadoSlice.BORRADOR, EstadoSlice.ERROR):
                raise ErrorServicio(f"El slice ya está '{slc.estado.value}'")
            try:
                est = EstrategiaPlacement(estrategia)
            except ValueError:
                raise ErrorServicio(
                    "Estrategia inválida: use 'balanceado', 'round_robin' u 'objetivo'") from None
            # Hallazgo del 12-nov (confirmado con German): la elección de
            # estrategia de colocación NO debe quedar en manos del usuario --
            # "su solución debería decidirlo". Por eso la CLI ya no expone
            # --estrategia (ver cli.py); el valor por defecto de este método
            # pasó de 'balanceado' a 'objetivo' para que el sistema SIEMPRE use
            # el Scheduler inteligente (filtros + pesadores + función objetivo,
            # Lab 7) salvo que algo interno (pruebas) pida otra cosa a propósito.
            #
            # La zona de disponibilidad obligatoria (informe previo Lab 7) ya
            # NO se amarra a la estrategia -- con 'objetivo' siempre activo por
            # defecto, eso la volvería obligatoria para TODO despliegue, incluso
            # los simulados de uso normal/pruebas, lo cual no es lo que pedía el
            # informe. Se amarra solo a si el driver activo es el real: ahí sí
            # hace falta una garantía real de aislamiento/ubicación.
            es_driver_real = getattr(self._driver, "modo", None) == "real"
            if es_driver_real and slc.zona_disponibilidad is None:
                raise ErrorServicio(
                    "La zona de disponibilidad es obligatoria para desplegar contra "
                    "el driver real activo (Lab 7). Indíquela al crear el slice "
                    "(--zona en 'slice crear') o edítelo con 'slice editar --zona "
                    "<zona>' antes de desplegar.")
            problemas = composicion.validar(slc)
            if problemas:
                raise ErrorServicio("El diseño no es desplegable: " + "; ".join(problemas))
            self._validar_imagenes(slc)
            try:
                desplegar_slice_existente(slc, self._inventario(), self._driver,
                                          self._allocator(), est, reintentos=1,
                                          espera_reintento_s=0.0,
                                       config_acceso=cfg_cluster.config_acceso() if es_driver_real else None)
            except (DespliegueFallidoError, ValueError) as exc:
                slc.estado = EstadoSlice.ERROR
                self._guardar()
                logger.error("[%s] despliegue de %s falló: %s", usuario, slice_id, exc)
                raise ErrorServicio(f"No se pudo desplegar: {exc}") from None
            self._guardar()
            self._actualizar_control_broadcast()
            logger.info("[%s] desplegó %s", usuario, slice_id)
            return self.ver_slice(usuario, slice_id)

    def listar_slices(self, usuario: str) -> list[dict[str, Any]]:
        usuario = self._usuario(usuario)
        with self._lock:
            self._sincronizar()
            return [{
                "id": s.id, "nombre": s.nombre, "estado": s.estado.value,
                "tipo": s.tipo_topologia.value, "nodos": len(s.nodos),
                "enlaces": len(s.enlaces), "zona": s.zona_disponibilidad,
            } for s in self._slices.values() if s.owner == usuario]

    def ver_slice(self, usuario: str, slice_id: str) -> dict[str, Any]:
        usuario = self._usuario(usuario)
        with self._lock:
            slc = self._propio(usuario, slice_id)
            activo = slc.estado == EstadoSlice.ACTIVO
            nodos = []
            for n in slc.nodos:
                interfaces: list[dict[str, Any]] = []
                if activo:
                    interfaces = [{"enlace": i.enlace_id, "vlan": i.vlan, "ip": i.cidr}
                                  for i in direccionamiento.interfaces_de(slc, n)]
                nodos.append({
                    "clave": composicion.clave_de(n), "nombre": n.nombre, "flavor": n.flavor,
                    "vcpu": n.vcpu, "ram_mb": n.ram_mb, "disco_gb": n.disco_gb,
                    "imagen": n.imagen, "host": n.host_id, "estado": n.estado,
                    "acceso_internet": n.acceso_internet, "interfaces": interfaces,
                    "puerto_ssh": n.puerto_ssh, "ip_acceso": n.ip_acceso,
                    "ssh": self._comando_ssh(n) if activo else None,
                })
            claves = {n.id: composicion.clave_de(n) for n in slc.nodos}
            enlaces = [{"id": e.id, "a": claves.get(e.nodo_origen), "b": claves.get(e.nodo_destino),
                        "vlan": e.vlan_id, "red": e.nombre_red} for e in slc.enlaces]
            return {"id": slc.id, "nombre": slc.nombre, "owner": slc.owner,
                    "estado": slc.estado.value, "tipo": slc.tipo_topologia.value,
                    "zona": slc.zona_disponibilidad, "vlan_servicio": slc.vlan_servicio,
                    "nodos": nodos, "enlaces": enlaces}

    @staticmethod
    def _comando_ssh(n: Any) -> str | None:
        """Comando SSH listo para copiar hacia la VM (R5, acceso entrante).

        Linux: la VM se publica con DNAT en un puerto de su worker, pero la IP
        del worker es de la red de gestión y no se alcanza desde fuera (29-nov):
        se salta por el headnode con ProxyJump (``BASTION_SSH``). OpenStack: la
        IP de acceso ya es externa, SSH directo."""
        cred = direccionamiento.CREDENCIALES.get(n.flavor)
        usuario = cred[0] if cred else "<usuario>"
        if n.puerto_ssh:
            worker = getattr(cfg_cluster, "WORKERS", {}).get(n.host_id, {})
            ip_worker = worker.get("ip", n.host_id)
            bastion = getattr(cfg_cluster, "BASTION_SSH", None)
            salto = f"-J {bastion} " if bastion else ""
            return f"ssh {salto}-p {n.puerto_ssh} {usuario}@{ip_worker}"
        if n.ip_acceso:
            return f"ssh {usuario}@{n.ip_acceso}"
        return None

    def eliminar_slice(self, usuario: str, slice_id: str) -> dict[str, Any]:
        usuario = self._usuario(usuario)
        with self._lock:
            slc = self._propio(usuario, slice_id)
            estaba_activo = slc.estado == EstadoSlice.ACTIVO
            if estaba_activo:
                eliminar_slice(slc, self._inventario(), self._driver,
                               self._allocator(tolerante=True))
            del self._slices[slice_id]
            self._tokens = {h: t for h, t in self._tokens.items() if t["slice_id"] != slice_id}
            self._guardar()
            if estaba_activo:
                self._actualizar_control_broadcast()
            logger.info("[%s] eliminó %s", usuario, slice_id)
            return {"id": slice_id, "estado": EstadoSlice.ELIMINADO.value}

    # ------------------------------------------------------------------
    # Cola de trabajos (R1): despliegues y eliminaciones asíncronos
    # ------------------------------------------------------------------
    def _cola(self) -> ColaTrabajos:
        with self._lock:
            if self._cola_trabajos is None:
                self._cola_trabajos = ColaTrabajos(
                    {"desplegar": lambda t: self.desplegar_slice(
                        t.parametros["owner"], t.slice_id, t.parametros.get("estrategia", "objetivo")),
                     "eliminar": lambda t: self.eliminar_slice(t.parametros["owner"], t.slice_id)},
                    trabajadores=int(os.environ.get("ORQ_COLA_TRABAJADORES", "1")),
                    max_pendientes_por_usuario=int(os.environ.get("ORQ_COLA_MAX_POR_USUARIO", "5")))
            return self._cola_trabajos

    def _encolar(self, tipo: str, usuario: str, slc: Slice, **parametros: Any) -> dict[str, Any]:
        try:
            return self._cola().encolar(tipo, usuario, slc.id, owner=slc.owner, **parametros)
        except ErrorCola as exc:
            raise ErrorServicio(str(exc)) from None

    def encolar_despliegue(self, usuario: str, slice_id: str,
                           estrategia: str = "objetivo") -> dict[str, Any]:
        """Valida y encola el despliegue; responde al instante con el trabajo."""
        usuario = self._usuario(usuario)
        with self._lock:
            slc = self._propio(usuario, slice_id)
            if slc.estado not in (EstadoSlice.BORRADOR, EstadoSlice.ERROR):
                raise ErrorServicio(f"El slice ya está '{slc.estado.value}'")
            return self._encolar("desplegar", usuario, slc, estrategia=estrategia)

    def encolar_eliminacion(self, usuario: str, slice_id: str, admin: bool = False) -> dict[str, Any]:
        """Encola la eliminación. Con ``admin`` puede ser un slice de otro usuario."""
        usuario = self._usuario(usuario)
        with self._lock:
            if admin:
                slc = self._slices.get(slice_id)
                if slc is None:
                    raise NoEncontrado(f"El slice '{slice_id}' no existe")
            else:
                slc = self._propio(usuario, slice_id)
            return self._encolar("eliminar", usuario, slc)

    def ver_trabajo(self, usuario: str, trabajo_id: str, admin: bool = False) -> dict[str, Any]:
        t = self._cola().obtener(trabajo_id)
        if t is None or not (admin or usuario in (t["usuario"], t["parametros"].get("owner"))):
            raise NoEncontrado(f"El trabajo '{trabajo_id}' no existe o no le pertenece")
        return t

    def listar_trabajos(self, usuario: str, todos: bool = False) -> list[dict[str, Any]]:
        return self._cola().listar(None if todos else self._usuario(usuario))

    def purgar_trabajos(self, usuario: str, todos: bool = False) -> dict[str, Any]:
        """Limpia del historial los trabajos ya terminados (propios, o de
        todos si ``todos``, solo para admin desde la API)."""
        return {"purgados": self._cola().purgar(None if todos else self._usuario(usuario))}

    def esperar_trabajo(self, trabajo_id: str, timeout: float | None = None) -> dict[str, Any]:
        return self._cola().esperar(trabajo_id, timeout)

    # ------------------------------------------------------------------
    # Operaciones de administración (R1C — solo para el rol 'admin' de la
    # API de control_acceso.py; nunca expuestas en la CLI de usuario normal).
    # ------------------------------------------------------------------
    def listar_todos_slices(self) -> list[dict[str, Any]]:
        """Como listar_slices(), pero de TODOS los usuarios (uso admin)."""
        with self._lock:
            self._sincronizar()
            return [{
                "id": s.id, "nombre": s.nombre, "owner": s.owner,
                "estado": s.estado.value, "tipo": s.tipo_topologia.value,
                "nodos": len(s.nodos), "enlaces": len(s.enlaces),
                "zona": s.zona_disponibilidad,
            } for s in self._slices.values()]

    def ver_slice_admin(self, slice_id: str) -> dict[str, Any]:
        """Como ver_slice(), pero sin exigir que el slice sea del admin."""
        with self._lock:
            self._sincronizar()
            slc = self._slices.get(slice_id)
            if slc is None:
                raise NoEncontrado(f"El slice '{slice_id}' no existe")
            return self.ver_slice(slc.owner, slice_id)

    def eliminar_slice_admin(self, slice_id: str) -> dict[str, Any]:
        """Como eliminar_slice(), pero sin exigir que el slice sea del admin."""
        with self._lock:
            self._sincronizar()
            slc = self._slices.get(slice_id)
            if slc is None:
                raise NoEncontrado(f"El slice '{slice_id}' no existe")
            return self.eliminar_slice(slc.owner, slice_id)

    # ------------------------------------------------------------------
    # Plantillas (HLD §3.6)
    # ------------------------------------------------------------------
    def exportar_plantilla(self, usuario: str, slice_id: str) -> dict[str, Any]:
        usuario = self._usuario(usuario)
        with self._lock:
            return serializacion.plantilla_de(self._propio(usuario, slice_id))

    def crear_desde_plantilla(self, usuario: str, plantilla: Any,
                              nombre: str | None = None) -> dict[str, Any]:
        """Crea un BORRADOR a partir de una plantilla; los recursos no se comparten."""
        usuario = self._usuario(usuario)
        with self._lock:
            if nombre is None and isinstance(plantilla, dict):
                nombre = plantilla.get("nombre_sugerido")
            if not isinstance(nombre, str) or not _RE_NOMBRE_SLICE.match(nombre):
                raise ErrorServicio("Nombre inválido: use letras, números, guiones y guiones bajos (1 a 30)")
            if any(s.owner == usuario and s.nombre == nombre for s in self._slices.values()):
                raise ErrorServicio(f"Ya tiene un slice llamado '{nombre}'")
            contador_previo = self._contador
            slice_id = self._nuevo_id()
            try:
                slc = serializacion.slice_desde_plantilla(
                    plantilla, slice_id, nombre, usuario, set(self._imagenes),
                    {h.zona_disponibilidad for h in self._hosts_base})
            except ValueError as exc:
                self._contador = contador_previo
                raise ErrorServicio(str(exc)) from None
            self._slices[slice_id] = slc
            self._guardar()
            logger.info("[%s] creó %s desde una plantilla", usuario, slice_id)
            return self.ver_slice(usuario, slice_id)

    # ------------------------------------------------------------------
    # Área C: recursos e imágenes
    # ------------------------------------------------------------------
    def consumo_recursos(self, usuario: str) -> dict[str, Any]:
        """Uso del clúster por host (agregado, sin detalle de otros usuarios) y de
        los slices del propio usuario."""
        usuario = self._usuario(usuario)
        with self._lock:
            self._sincronizar()
            hosts = self._inventario()
            disco_por_host: dict[str, float] = {h.id: 0.0 for h in hosts}
            for s in self._slices.values():
                if s.estado == EstadoSlice.ACTIVO:
                    for n in s.nodos:
                        if n.host_id in disco_por_host:
                            disco_por_host[n.host_id] += n.disco_gb
            plataforma = self.plataforma()
            salida_hosts = [{
                "host": h.id, "nombre": h.nombre, "zona": h.zona_disponibilidad,
                "plataforma": plataforma, "activo": h.activo,
                "vcpu_usados": h.vcpu_usados, "vcpu_total": h.capacidad_vcpu,
                "ram_usada_mb": h.ram_usados_mb, "ram_total_mb": h.capacidad_ram_mb,
                "disco_usado_gb": round(disco_por_host[h.id], 2),
                "disco_total_gb": h.capacidad_disco_gb,
            } for h in hosts]
            mios = []
            total = {"vcpu": 0, "ram_mb": 0, "disco_gb": 0.0}
            for s in self._slices.values():
                if s.owner != usuario or s.estado != EstadoSlice.ACTIVO:
                    continue
                v = sum(n.vcpu for n in s.nodos)
                r = sum(n.ram_mb for n in s.nodos)
                d = round(sum(n.disco_gb for n in s.nodos), 2)
                mios.append({"id": s.id, "nombre": s.nombre, "nodos": len(s.nodos),
                             "vcpu": v, "ram_mb": r, "disco_gb": d})
                total["vcpu"] += v
                total["ram_mb"] += r
                total["disco_gb"] = round(total["disco_gb"] + d, 2)
            return {"hosts": salida_hosts, "mis_slices": mios, "total_mio": total}

    def plataforma(self) -> str:
        """'openstack' o 'linux', según el driver con el que corre el servicio."""
        return "openstack" if "openstack" in type(self._driver).__name__.lower() else "linux"

    def monitoreo_uso(self, intervalo_s: float = 5.0) -> dict[str, Any]:
        """Uso REAL (CPU y RAM) de cada host y de sus VMs frente a lo ASIGNADO.

        Lee los hosts por SSH (ver ``monitoreo_uso.py``), así que solo tiene
        sentido con un driver real. Un host que no responde queda con
        ``error`` y no impide medir los demás.
        """
        if not (intervalo_s > 0):
            raise ErrorServicio("El intervalo debe ser mayor que 0 segundos")
        medidor = self._medidor
        if medidor is None:
            if getattr(self._driver, "modo", None) != "real":
                raise ErrorServicio(
                    "El monitoreo de uso real lee los hosts por SSH: use un driver real "
                    "(--driver openstack, o --driver linux con ORQ_LINUX_REAL=1).")
            medidor = MedidorUso()
        with self._lock:
            self._sincronizar()
            asignado = {h.id: h for h in self._inventario()}
            hosts = list(self._hosts_base)
        nombres: dict[str, str] = {}
        if hasattr(self._driver, "nombres_de_instancias"):
            try:
                nombres = self._driver.nombres_de_instancias()
            except Exception:
                nombres = {}
        from concurrent.futures import ThreadPoolExecutor

        def medir(h: Host) -> dict[str, Any]:
            fila: dict[str, Any] = {
                "host": h.id, "zona": h.zona_disponibilidad,
                "vcpu_asignadas": asignado[h.id].vcpu_usados if h.id in asignado else 0,
                "vcpu_total": h.capacidad_vcpu,
                "ram_asignada_mb": asignado[h.id].ram_usados_mb if h.id in asignado else 0,
                "ram_total_mb": h.capacidad_ram_mb}
            try:
                u = medidor.medir(h.id, destino_ssh(h.id, h.uri_libvirt), intervalo_s)
            except ErrorMedicion as exc:
                fila["error"] = str(exc)
                return fila
            fila.update({"cpu_pct": u.cpu_pct, "ram_usada_mb": u.ram_usada_mb,
                         "ram_fisica_mb": u.ram_total_mb,
                         "vms": [{"vm": nombres.get(v.dominio, v.dominio), "dominio": v.dominio,
                                  "vcpu": v.vcpu, "cpu_pct": v.cpu_pct,
                                  "ram_asignada_mb": v.ram_asignada_mb,
                                  "ram_usada_mb": v.ram_usada_mb, "ram_origen": v.ram_origen}
                                 for v in u.vms]})
            return fila

        with ThreadPoolExecutor(max_workers=max(1, len(hosts))) as ex:
            filas = list(ex.map(medir, hosts))      # los hosts se miden a la vez
        return {"intervalo_s": intervalo_s, "hosts": filas}

    def reconciliar(self, usuario: str | None = None) -> list[ReporteReconciliacion]:
        """Monitoreo (HLD dominio D): compara el estado DESEADO (slices que el
        orquestador tiene registrados como ACTIVO) contra el estado REAL que
        el driver puede confirmar (``verificar_vm``, ver monitor_reconciliador.py).
        Detecta, por ejemplo, una VM apagada o borrada por fuera del
        orquestador -- pero no corrige nada, solo reporta.

        Con ``usuario=None`` (uso administrativo) reconcilia TODOS los
        slices activos; con un usuario, solo los suyos -- mismo patrón de
        aislamiento que el resto del servicio."""
        with self._lock:
            self._sincronizar()
            slices = [s for s in self._slices.values()
                     if usuario is None or s.owner == usuario]
            hosts = list(self._hosts_base)
            driver = self._driver
        return _reconciliar(slices, hosts, driver, composicion.clave_de)

    def listar_imagenes(self) -> list[dict[str, Any]]:
        """El catálogo, con ``disponible``: si la imagen está de verdad en el
        clúster (None si el driver no lo puede saber)."""
        disponibles = self._imagenes_disponibles()
        with self._lock:
            self._sincronizar()
            return [{**i, "disponible": None if disponibles is None else i["nombre"] in disponibles}
                    for i in self._imagenes.values()]

    def importar_imagen(self, usuario: str, nombre: str, origen: str) -> dict[str, Any]:
        """Registra una imagen qcow2 en el catálogo tras validar el archivo.

        Valida el nombre, que el archivo exista y que empiece con la firma qcow2, y
        guarda su tamaño y SHA-256. NO sube la imagen al repositorio de imágenes del
        servidor ni a los workers: en el despliegue real el driver la copia por nombre
        desde ese repositorio, así que el archivo debe estar ya allí.
        """
        usuario = self._usuario(usuario)
        with self._lock:
            self._sincronizar()
            if not isinstance(nombre, str) or not _RE_NOMBRE_IMAGEN.match(nombre):
                raise ErrorServicio("Nombre de imagen inválido: use letras, números, . _ - y termine en .qcow2 o .img")
            existente = self._imagenes.get(nombre)
            if existente is not None and existente.get("origen") != "catalogo":
                raise ErrorServicio(f"La imagen '{nombre}' ya está en el catálogo")
            # Si "existente" es solo el placeholder que el catalogo precarga desde el
            # nombre de imagen de un flavor (origen == "catalogo"), nunca se subio de
            # verdad -- se permite importar/sobrescribir con el archivo real.
            ruta = Path(str(origen))
            if not ruta.is_file():
                raise ErrorServicio(f"No se encontró el archivo de origen: {origen}")
            try:
                with ruta.open("rb") as f:
                    if f.read(4) != _FIRMA_QCOW2:
                        raise ErrorServicio("El archivo no es una imagen qcow2 (firma incorrecta)")
                    f.seek(0)
                    h = hashlib.sha256()
                    for bloque in iter(lambda: f.read(1024 * 1024), b""):
                        h.update(bloque)
                tamano = ruta.stat().st_size
            except OSError as exc:
                raise ErrorServicio(f"No se pudo leer el archivo: {exc}") from None
            registro = {"nombre": nombre, "origen": str(ruta), "formato": "qcow2",
                        "tamano_bytes": tamano, "sha256": h.hexdigest(), "importada_por": usuario}
            if getattr(self._driver, "modo", None) == "real" and hasattr(self._driver, "subir_imagen"):
                try:
                    imagen_id = self._driver.subir_imagen(nombre, ruta)
                except Exception as exc:
                    raise ErrorServicio(
                        f"La imagen paso la validacion local pero no se pudo subir "
                        f"a la plataforma real: {exc}") from None
                registro["subida_a_plataforma"] = True
                registro["id_plataforma"] = imagen_id
            else:
                registro["subida_a_plataforma"] = False
            self._imagenes[nombre] = registro
            self._guardar()
            logger.info("[%s] importó la imagen %s (%d bytes)", usuario, nombre, tamano)
            return dict(registro)

    def eliminar_imagen(self, usuario: str, nombre: str) -> dict[str, Any]:
        """Quita una imagen IMPORTADA del catálogo y, con el driver real que lo
        soporte, también de la plataforma (Glance). Las del catálogo base no se
        pueden borrar, ni una imagen que algún slice no eliminado todavía use."""
        usuario = self._usuario(usuario)
        with self._lock:
            self._sincronizar()
            reg = self._imagenes.get(nombre)
            if reg is None:
                raise ErrorServicio(f"La imagen '{nombre}' no está en el catálogo")
            if reg.get("origen") == "catalogo":
                raise ErrorServicio(f"'{nombre}' es una imagen del catálogo base y no se puede eliminar")
            en_uso = sorted({s.id for s in self._slices.values()
                             if any(n.imagen == nombre for n in s.nodos)})
            if en_uso:
                raise ErrorServicio(
                    f"La imagen '{nombre}' la usan los slices: {', '.join(en_uso)}. "
                    "Elimínelos primero.")
            borrada = False
            if getattr(self._driver, "modo", None) == "real" and hasattr(self._driver, "borrar_imagen"):
                try:
                    borrada = bool(self._driver.borrar_imagen(nombre, reg.get("id_plataforma")))
                except Exception as exc:
                    raise ErrorServicio(
                        f"No se pudo borrar la imagen de la plataforma real: {exc}") from None
            del self._imagenes[nombre]
            self._guardar()
            logger.info("[%s] eliminó la imagen %s", usuario, nombre)
            return {"nombre": nombre, "borrada_de_plataforma": borrada}

    # ------------------------------------------------------------------
    # Área D: acceso a consola (HLD §3.8, §5.5)
    # ------------------------------------------------------------------
    @staticmethod
    def _hash_token(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def _purgar_tokens(self) -> None:
        ahora = self._reloj()
        self._tokens = {h: t for h, t in self._tokens.items() if t["expira"] > ahora}

    def emitir_token_consola(self, usuario: str, slice_id: str, nodo: str) -> dict[str, Any]:
        """Emite un token de un solo uso, nominativo y con caducidad para la consola
        de una VM del usuario. Contra el driver OpenStack REAL, además pide a Nova
        una URL noVNC real (ver ``DriverOpenStack.url_consola``) y la incluye en la
        respuesta -- hallazgo 18-nov-2026: ese método ya existía en el driver pero
        nunca se llamaba desde aquí, así que el usuario siempre veía el aviso de
        "simulado" sin importar el driver activo. Contra Linux (o si Nova falla)
        sigue siendo solo el token simulado, como antes."""
        usuario = self._usuario(usuario)
        with self._lock:
            self._sincronizar()
            slc = self._propio(usuario, slice_id)
            if slc.estado != EstadoSlice.ACTIVO:
                raise ErrorServicio("Solo se emite consola de slices activos")
            try:
                n = composicion.resolver(slc, nodo)
            except ValueError as exc:
                raise ErrorServicio(str(exc)) from None
            self._purgar_tokens()
            # Hallazgo 27-nov-2026: secrets.token_urlsafe() usa el alfabeto
            # base64url (incluye '-'), asi que a veces el token empieza con
            # '-'. Pasado como argumento posicional en "orq consola canjear
            # <token>", argparse lo confunde con una bandera y falla con
            # "the following arguments are required: token" -- le paso a
            # cualquier usuario real, no solo a los tests. Se regenera hasta
            # que no empiece con '-' (probabilidad ~1/64 cada vez, converge
            # casi siempre al primer intento); no cambia la entropia real
            # del token, solo descarta el caso que rompe la CLI.
            token = secrets.token_urlsafe(32)
            while token.startswith("-"):
                token = secrets.token_urlsafe(32)
            posicion = slc.nodos.index(n)
            self._tokens[self._hash_token(token)] = {
                "usuario": usuario, "slice_id": slice_id, "nodo": composicion.clave_de(n),
                "host": n.host_id, "puerto": PUERTO_VNC_BASE + posicion,
                "expira": self._reloj() + TTL_TOKEN_CONSOLA_S,
            }
            self._guardar()
            logger.info("[%s] emitió token de consola de %s/%s", usuario, slice_id, composicion.clave_de(n))
            resultado = {"host": n.host_id, "puerto": PUERTO_VNC_BASE + posicion, "token": token,
                         "expira_en": TTL_TOKEN_CONSOLA_S, "simulado": True}
            if getattr(self._driver, "modo", None) == "real" and hasattr(self._driver, "url_consola"):
                try:
                    # Mismo hallazgo del 12-nov que ya se corrigió para eliminar_slice
                    # (ver orchestrator.py): cada invocación de la CLI crea una
                    # instancia NUEVA del driver, así que proyecto_id nunca está
                    # resuelto todavía para un slice que ya estaba ACTIVO de una
                    # invocación anterior. preparar_slice() es idempotente (reutiliza
                    # el proyecto por nombre si ya existe), así que llamarlo aquí
                    # antes de pedir la consola es seguro.
                    if hasattr(self._driver, "preparar_slice"):
                        self._driver.preparar_slice(slc)
                    resultado["url_consola_real"] = self._driver.url_consola(n.nombre)
                    resultado["simulado"] = False
                except Exception as exc:
                    logger.warning("No se pudo obtener la consola real de %s: %s", n.nombre, exc)
            return resultado

    def limpiar_residuos(self, confirmar: bool = False) -> dict[str, Any]:
        """Delega en el driver activo la detección (y, si ``confirmar=True``, el
        borrado) de recursos huérfanos del clúster (proyectos/redes/flavors que
        ya no usa ningún slice -- ver hallazgo del 12-nov-2026 en estado-proyecto).

        Es duck-typed (como ``preparar_slice``/``descubrir_hosts``/etc.): solo
        tiene sentido contra el driver OpenStack real (Lab 7), que es el único
        que habla con un clúster que puede acumular residuos entre sesiones; el
        driver Linux simulado no lo implementa."""
        if not hasattr(self._driver, "limpiar_residuos"):
            raise ErrorServicio(
                "La limpieza de residuos solo está disponible con el driver "
                "OpenStack real (--driver openstack); el driver activo no la "
                "soporta.")
        with self._lock:
            # Hallazgo 13-nov-2026 (ver estado-proyecto §9novies): se borro por
            # error el proyecto real de un slice ACTIVO porque el driver creyo
            # que no tenia instancias (dependia solo de que Nova devolviera
            # bien el all_tenants). Pasamos los slice_id que el orquestador
            # todavia tiene registrados para que el driver nunca los toque,
            # sin importar lo que reporte Nova.
            ids_propios = set(self._slices.keys())
            return self._driver.limpiar_residuos(confirmar=confirmar, ids_protegidos=ids_propios)

    def canjear_token_consola(self, token: str) -> dict[str, Any]:
        """Valida y CONSUME un token. Lo usaría el proxy de consola; aquí sirve para
        demostrar que es de un solo uso y que caduca."""
        with self._lock:
            self._sincronizar()
            self._purgar_tokens()
            registro = self._tokens.pop(self._hash_token(str(token)), None)
            if registro is None:
                raise ErrorServicio("Token inválido, ya usado o caducado")
            self._guardar()
            logger.info("[%s] canjeó el token de consola de %s/%s",
                        registro["usuario"], registro["slice_id"], registro["nodo"])
            return {k: registro[k] for k in ("usuario", "slice_id", "nodo", "host", "puerto")}
