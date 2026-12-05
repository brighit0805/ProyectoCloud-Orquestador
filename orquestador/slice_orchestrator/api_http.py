"""API HTTP mínima para R1C (Control de Acceso) sobre ServicioSlices.

Deliberadamente construida solo con la librería estándar de Python
(``http.server``), sin Flask/FastAPI, para no depender de instalar
paquetes nuevos en el headnode justo antes de la presentación.

Endpoints:
    POST /login                              {usuario, contrasena} -> {token, rol}
    GET  /slices                             (propios; admin + ?todos=1 -> de todos)
    POST /slices                             crea (y opcionalmente despliega) un slice
    GET  /slices/<id>                        detalle (admin puede ver cualquiera)
    DELETE /slices/<id>                      elimina (admin puede eliminar cualquiera)
    GET  /recursos                           consumo de recursos (propio)
    GET  /zonas                              zonas de disponibilidad reales (GUI, 23-nov)
    GET  /catalogo                           catálogo de topologías disponibles (GUI, 23-nov)
    POST /mantenimiento/limpiar-residuos     SOLO admin
    GET  /, /app.js, /style.css, ...         sirve la GUI estática (misma API, sin CORS)
    POST /slices/<id>/desplegar              encola el despliegue -> 202 {trabajo}
    DELETE /slices/<id>?asincrono=1          encola la eliminación -> 202 {trabajo}
    GET  /trabajos                           sus trabajos (admin + ?todos=1 -> de todos)
    GET  /trabajos/<id>                      estado de un trabajo (pendiente, en_curso...)
    GET  /red/broadcast                      control de broadcast: VLANs por servidor (R5)
    PUT  /slices/<id>/editar                 {operaciones: [...]} edita (en vivo si está ACTIVO)
    GET  /flavors                            catálogo de flavors
    GET  /imagenes                           catálogo de imágenes
    POST /imagenes                           {nombre, origen} importa una imagen qcow2
    DELETE /imagenes/<nombre>                quita una imagen importada
    GET  /monitoreo?intervalo=2              uso REAL de CPU/RAM por host (y por VM, solo admin)
    POST /reconciliar                        estado deseado vs real (admin: todos los slices)
    DELETE /trabajos                         purga los trabajos terminados (admin + ?todos=1)
    GET  /slices/<id>/plantilla              exporta el diseño como plantilla JSON
    POST /plantillas                         {plantilla, nombre?} crea un borrador desde ella

Con ``"asincrono": true`` en el cuerpo de POST /slices (y ``"desplegar": true``),
el slice se crea como borrador y su despliegue se encola: responde 202 al
instante en lugar de esperar a que terminen las VMs (cola de trabajos, R1).

Todas las rutas salvo /login y los archivos estáticos exigen el header
``Authorization: Bearer <token>``.

Arranque:
    python3 -m slice_orchestrator.api_http --driver linux --puerto 8080
"""

from __future__ import annotations

import argparse
import json
import logging
import mimetypes
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from .control_acceso import (
    PERMISOS_POR_ROL,
    CredencialesInvalidas,
    ErrorAcceso,
    GestorUsuarios,
    PermisoInsuficiente,
    exigir_rol,
    generar_token,
    verificar_token,
)
from .servicio_slices import ErrorServicio, NoEncontrado, ServicioSlices

from .service_accounts import GestorServiceAccounts
from .acceso_drivers import AccesoDrivers
from .tokens_m2m import (
    generar_token_m2m,
    verificar_token_m2m,
    TTL_M2M,
)


logger = logging.getLogger(__name__)

_svc: ServicioSlices | None = None
_gestor: GestorUsuarios | None = None
_gestor_m2m: GestorServiceAccounts | None = None

def _construir_servicio(driver_nombre: str, ruta_estado: str | None) -> ServicioSlices:
    ruta_estado = ruta_estado or "estado_r1b.db"
    if driver_nombre == "openstack":
        # Reusa exactamente la misma función que ya usa la CLI de R1B para
        # este camino (ver cli.py), así la API y la CLI nunca se desalinean
        # en cómo arman el driver real.
        from .cli import _construir_servicio_openstack_real
        return _construir_servicio_openstack_real(ruta_estado)
    if driver_nombre == "linux" and os.environ.get("ORQ_LINUX_REAL") == "1":
        from .cli import _construir_servicio_linux_real
        return _construir_servicio_linux_real(ruta_estado)

    return ServicioSlices(ruta_estado=ruta_estado)


class Handler(BaseHTTPRequestHandler):
    server_version = "OrquestadorR1C/1.0"

    def log_message(self, formato: str, *args: object) -> None:  # silencia el log por defecto
        logger.info("%s - %s", self.address_string(), formato % args)

    # -- helpers ----------------------------------------------------------
    def _enviar_json(self, status: int, obj: object) -> None:
        cuerpo = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(cuerpo)))
        self.end_headers()
        self.wfile.write(cuerpo)

    def _cuerpo_crudo(self) -> bytes:
        # Se lee una sola vez y se guarda: también lo usa _responder_error.
        if not hasattr(self, "_cuerpo"):
            largo = int(self.headers.get("Content-Length", 0) or 0)
            self._cuerpo = self.rfile.read(largo) if largo else b""
        return self._cuerpo

    def _leer_json(self) -> dict:
        crudo = self._cuerpo_crudo() or b"{}"
        try:
            return json.loads(crudo or b"{}")
        except json.JSONDecodeError:
            raise ErrorServicio("Cuerpo JSON inválido") from None

    def _sesion(self) -> dict:
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            raise ErrorAcceso("Falta el header 'Authorization: Bearer <token>'")
        return verificar_token(auth[len("Bearer "):].strip())

    def _sesion_m2m(self) -> dict:
        auth = self.headers.get("Authorization", "")

        if not auth.startswith("Bearer "):
            raise CredencialesInvalidas("Falta token M2M")

        sesion = verificar_token_m2m(
            auth[len("Bearer "):].strip()
        )

        return sesion

    def _responder_error(self, exc: Exception) -> None:
        # Si la petición se rechaza antes de leer su cuerpo (p. ej. sin token),
        # hay que consumirlo igual: si no, el servidor cierra la conexión con
        # datos sin leer y en Windows el cliente recibe ConnectionAbortedError
        # en vez del 401/403.
        try:
            self._cuerpo_crudo()
        except (OSError, ValueError):
            pass
        if isinstance(exc, PermisoInsuficiente):
            status = 403
        elif isinstance(exc, (CredencialesInvalidas, ErrorAcceso)):
            # CredencialesInvalidas: login con credenciales malas, o token
            # ausente/inválido/expirado -- siempre 401. ErrorAcceso "pelado"
            # (p.ej. falta ORQ_API_SECRET) se trata igual por seguridad: es
            # un fallo de autenticación, nunca uno de permisos insuficientes.
            status = 401
        elif isinstance(exc, NoEncontrado):
            status = 404
        elif isinstance(exc, ErrorServicio):
            status = 400
        else:
            status = 500
            logger.exception("Error no controlado")
        self._enviar_json(status, {"error": str(exc)})

    # -- rutas --------------------------------------------------------------
    def do_POST(self) -> None:  # noqa: N802 (nombre exigido por BaseHTTPRequestHandler)
        ruta = urlparse(self.path).path
        try:
            if ruta == "/login":
                cuerpo = self._leer_json()
                rol = _gestor.autenticar(cuerpo.get("usuario", ""), cuerpo.get("contrasena", ""))
                token = generar_token(cuerpo["usuario"], rol)
                self._enviar_json(200, {"token": token, "rol": rol})
            elif ruta == "/m2m/token":
                cuerpo = self._leer_json()

                cuenta = _gestor_m2m.autenticar(
                    cuerpo.get("client_id", ""),
                    cuerpo.get("client_secret", "")
                )

                token = generar_token_m2m(
                    cuenta["client_id"]
                )

                self._enviar_json(200, {
                    "access_token": token,
                    "token_type": "Bearer",
                    "expires_in": TTL_M2M
                })
            elif ruta == "/slices":
                sesion = self._sesion()
                cuerpo = self._leer_json()
                desplegar = bool(cuerpo.pop("desplegar", False))
                estrategia = cuerpo.pop("estrategia", "objetivo")
                asincrono = bool(cuerpo.pop("asincrono", False))
                if desplegar and asincrono:
                    borrador = _svc.crear_slice(sesion["usuario"], cuerpo)
                    trabajo = _svc.encolar_despliegue(sesion["usuario"], borrador["id"], estrategia)
                    self._enviar_json(202, {"slice": borrador, "trabajo": trabajo})
                    return
                resultado = _svc.crear_slice(sesion["usuario"], cuerpo, desplegar=desplegar,
                                              estrategia=estrategia)
                self._enviar_json(201, resultado)
            elif ruta == "/usuarios":
                sesion = self._sesion()
                exigir_rol(sesion, "admin")
                cuerpo = self._leer_json()
                usuario = str(cuerpo.get("usuario", "")).strip()
                try:
                    _gestor.crear(usuario, str(cuerpo.get("contrasena", "")),
                                  str(cuerpo.get("rol", "usuario")))
                except ErrorAcceso as exc:
                    raise ErrorServicio(str(exc)) from None
                logger.info("[%s] creó el usuario %s", sesion["usuario"], usuario)
                self._enviar_json(201, {"usuario": usuario, "rol": cuerpo.get("rol", "usuario")})
            elif ruta == "/cuenta/contrasena":
                sesion = self._sesion()
                cuerpo = self._leer_json()
                try:
                    _gestor.cambiar_password(sesion["usuario"], str(cuerpo.get("actual", "")),
                                             str(cuerpo.get("nueva", "")))
                except CredencialesInvalidas:
                    # 400 y no 401: la sesión sigue siendo válida, solo falló la clave actual.
                    raise ErrorServicio("La contraseña actual no es correcta") from None
                except ErrorAcceso as exc:
                    raise ErrorServicio(str(exc)) from None
                self._enviar_json(200, {"ok": True})
            elif ruta.startswith("/slices/") and ruta.endswith("/consola"):
                sesion = self._sesion()
                slice_id = ruta[len("/slices/"):-len("/consola")]
                cuerpo = self._leer_json()
                self._enviar_json(200, _svc.emitir_token_consola(
                    sesion["usuario"], slice_id, str(cuerpo.get("nodo", ""))))
            elif ruta.startswith("/slices/") and ruta.endswith("/desplegar"):
                sesion = self._sesion()
                slice_id = ruta[len("/slices/"):-len("/desplegar")]
                cuerpo = self._leer_json()
                trabajo = _svc.encolar_despliegue(sesion["usuario"], slice_id,
                                                  cuerpo.get("estrategia", "objetivo"))
                self._enviar_json(202, trabajo)
            elif ruta.startswith("/slices/") and ruta.endswith("/editar"):
                self._editar(ruta)
            elif ruta == "/plantillas":
                sesion = self._sesion()
                cuerpo = self._leer_json()
                self._enviar_json(201, _svc.crear_desde_plantilla(
                    sesion["usuario"], cuerpo.get("plantilla"), cuerpo.get("nombre")))
            elif ruta == "/imagenes":
                sesion = self._sesion()
                cuerpo = self._leer_json()
                self._enviar_json(201, _svc.importar_imagen(
                    sesion["usuario"], str(cuerpo.get("nombre", "")), str(cuerpo.get("origen", ""))))
            elif ruta == "/reconciliar":
                sesion = self._sesion()
                usuario = None if sesion["rol"] == "admin" else sesion["usuario"]
                self._enviar_json(200, [_reporte_a_dict(r) for r in _svc.reconciliar(usuario)])
            elif ruta == "/mantenimiento/limpiar-residuos":
                sesion = self._sesion()
                exigir_rol(sesion, "admin")
                cuerpo = self._leer_json()
                resultado = _svc.limpiar_residuos(confirmar=bool(cuerpo.get("confirmar", False)))
                self._enviar_json(200, resultado)
            else:
                self._enviar_json(404, {"error": f"Ruta no encontrada: POST {ruta}"})
        except Exception as exc:  # noqa: BLE001 (frontera HTTP: todo error se traduce a JSON)
            self._responder_error(exc)

    def do_GET(self) -> None:  # noqa: N802
        partes = urlparse(self.path)
        ruta, qs = partes.path, parse_qs(partes.query)
        try:
            if ruta == "/slices":
                sesion = self._sesion()
                if sesion["rol"] == "admin" and qs.get("todos", ["0"])[0] == "1":
                    self._enviar_json(200, _svc.listar_todos_slices())
                else:
                    self._enviar_json(200, _svc.listar_slices(sesion["usuario"]))
            elif ruta.startswith("/slices/") and ruta.endswith("/plantilla"):
                sesion = self._sesion()
                slice_id = ruta[len("/slices/"):-len("/plantilla")]
                usuario = sesion["usuario"]
                if sesion["rol"] == "admin":
                    usuario = _svc.ver_slice_admin(slice_id)["owner"]
                self._enviar_json(200, _svc.exportar_plantilla(usuario, slice_id))
            elif ruta.startswith("/slices/"):
                sesion = self._sesion()
                slice_id = ruta[len("/slices/"):]
                if sesion["rol"] == "admin":
                    self._enviar_json(200, _svc.ver_slice_admin(slice_id))
                else:
                    self._enviar_json(200, _svc.ver_slice(sesion["usuario"], slice_id))
            elif ruta == "/m2m/hosts":
                sesion = self._sesion_m2m()

                _gestor_m2m.exigir_permiso(
                    sesion["client_id"],
                    "infraestructura:leer"
                )

                acceso = AccesoDrivers(_svc._driver)
                self._enviar_json(200, acceso.consultar_hosts())

            elif ruta == "/m2m/vm":
                sesion = self._sesion_m2m()

                _gestor_m2m.exigir_permiso(
                    sesion["client_id"],
                    "vm:leer"
                )

                host = qs.get("host", [""])[0]
                vm = qs.get("nombre", [""])[0]

                if not host or not vm:
                    raise ErrorServicio("Indique host y nombre de VM")

                acceso = AccesoDrivers(_svc._driver)
                self._enviar_json(
                    200, acceso.consultar_vm(host, vm)
                )

            elif ruta == "/m2m/identidad":
                sesion = self._sesion_m2m()

                _gestor_m2m.exigir_permiso(
                    sesion["client_id"],
                    "identidad:leer"
                )

                self._enviar_json(200, sesion)

            elif ruta == "/recursos":
                sesion = self._sesion()
                self._enviar_json(200, _svc.consumo_recursos(sesion["usuario"]))
            elif ruta == "/trabajos":
                sesion = self._sesion()
                todos = sesion["rol"] == "admin" and qs.get("todos", ["0"])[0] == "1"
                self._enviar_json(200, _svc.listar_trabajos(sesion["usuario"], todos=todos))
            elif ruta.startswith("/trabajos/"):
                sesion = self._sesion()
                self._enviar_json(200, _svc.ver_trabajo(sesion["usuario"], ruta[len("/trabajos/"):],
                                                        admin=sesion["rol"] == "admin"))
            elif ruta == "/usuarios":
                sesion = self._sesion()
                exigir_rol(sesion, "admin")
                slices = _svc.listar_todos_slices()
                filas = []
                for u in sorted(_gestor.listar(), key=lambda x: x["usuario"]):
                    propios = [s for s in slices if s["owner"] == u["usuario"]]
                    filas.append({**u, "slices": len(propios),
                                  "activos": sum(1 for s in propios if s["estado"] == "activo")})
                self._enviar_json(200, filas)
            elif ruta == "/permisos":
                sesion = self._sesion()
                self._enviar_json(200, {"rol": sesion["rol"], "permisos": PERMISOS_POR_ROL})
            elif ruta == "/red/broadcast":
                self._sesion()
                self._enviar_json(200, _svc.estado_broadcast())
            elif ruta == "/zonas":
                self._sesion()
                self._enviar_json(200, _svc.listar_zonas())
            elif ruta == "/catalogo":
                self._sesion()
                self._enviar_json(200, _svc.listar_topologias())
            elif ruta == "/flavors":
                self._sesion()
                self._enviar_json(200, _svc.listar_flavors())
            elif ruta == "/imagenes":
                self._sesion()
                self._enviar_json(200, _svc.listar_imagenes())
            elif ruta == "/monitoreo":
                sesion = self._sesion()
                try:
                    intervalo = float(qs.get("intervalo", ["2"])[0])
                except ValueError:
                    raise ErrorServicio("'intervalo' debe ser un número de segundos") from None
                if not 0 < intervalo <= 30:
                    raise ErrorServicio("'intervalo' debe estar entre 0 y 30 segundos")
                datos = _svc.monitoreo_uso(intervalo)
                if sesion["rol"] != "admin":     # un usuario no ve las VMs de los demás
                    for h in datos["hosts"]:
                        h.pop("vms", None)
                self._enviar_json(200, datos)
            elif self._servir_estatico(ruta):
                pass
            else:
                self._enviar_json(404, {"error": f"Ruta no encontrada: GET {ruta}"})
        except Exception as exc:  # noqa: BLE001
            self._responder_error(exc)

    # -- GUI estática (agregado 23-nov-2026) ---------------------------------
    def _servir_estatico(self, ruta: str) -> bool:
        """Sirve los archivos de la GUI (carpeta ``gui/`` junto a este módulo)
        en el mismo origen que la API, para no necesitar CORS ni un segundo
        servidor. Devuelve False (sin escribir nada) si la ruta no calza con
        ningún archivo, para que el llamador pueda seguir con su propio 404."""
        base = Path(__file__).resolve().parent / "gui"
        if not base.is_dir():
            return False
        rel = "index.html" if ruta == "/" else ruta.lstrip("/")
        destino = (base / rel).resolve()
        try:
            destino.relative_to(base.resolve())
        except ValueError:
            return False  # intento de escapar de la carpeta (../..) -- se ignora
        if not destino.is_file():
            return False
        tipo, _ = mimetypes.guess_type(str(destino))
        cuerpo = destino.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", tipo or "application/octet-stream")
        self.send_header("Content-Length", str(len(cuerpo)))
        # Sin caché: tras un 'git pull' en el headnode, el navegador debe pedir
        # siempre la GUI nueva (si no, sigue mostrando la versión anterior).
        self.send_header("Cache-Control", "no-cache, must-revalidate")
        self.end_headers()
        self.wfile.write(cuerpo)
        return True

    def _editar(self, ruta: str) -> None:
        sesion = self._sesion()
        slice_id = ruta[len("/slices/"):-len("/editar")]
        operaciones = self._leer_json().get("operaciones")
        if sesion["rol"] == "admin":
            # el admin puede editar cualquier slice: se edita en nombre del dueño
            usuario = _svc.ver_slice_admin(slice_id)["owner"]
        else:
            usuario = sesion["usuario"]
        self._enviar_json(200, _svc.editar_slice(usuario, slice_id, operaciones))

    def do_PUT(self) -> None:  # noqa: N802
        ruta = urlparse(self.path).path
        try:
            if ruta.startswith("/slices/") and ruta.endswith("/editar"):
                self._editar(ruta)
            else:
                self._enviar_json(404, {"error": f"Ruta no encontrada: PUT {ruta}"})
        except Exception as exc:  # noqa: BLE001
            self._responder_error(exc)

    def do_DELETE(self) -> None:  # noqa: N802
        partes = urlparse(self.path)
        ruta, qs = partes.path, parse_qs(partes.query)
        try:
            if ruta == "/trabajos":
                sesion = self._sesion()
                todos = sesion["rol"] == "admin" and qs.get("todos", ["0"])[0] == "1"
                self._enviar_json(200, _svc.purgar_trabajos(sesion["usuario"], todos=todos))
            elif ruta.startswith("/imagenes/"):
                sesion = self._sesion()
                self._enviar_json(200, _svc.eliminar_imagen(sesion["usuario"],
                                                            unquote(ruta[len("/imagenes/"):])))
            elif ruta.startswith("/usuarios/"):
                sesion = self._sesion()
                exigir_rol(sesion, "admin")
                usuario = unquote(ruta[len("/usuarios/"):])
                if usuario == sesion["usuario"]:
                    raise ErrorServicio("No puedes eliminar tu propio usuario")
                if any(s["owner"] == usuario for s in _svc.listar_todos_slices()):
                    raise ErrorServicio(f"'{usuario}' todavía tiene slices: elimínalos primero")
                try:
                    _gestor.eliminar(usuario)
                except ErrorAcceso as exc:
                    raise NoEncontrado(str(exc)) from None
                logger.info("[%s] eliminó el usuario %s", sesion["usuario"], usuario)
                self._enviar_json(200, {"eliminado": usuario})
            elif ruta.startswith("/slices/"):
                sesion = self._sesion()
                slice_id = ruta[len("/slices/"):]
                if qs.get("asincrono", ["0"])[0] == "1":
                    self._enviar_json(202, _svc.encolar_eliminacion(
                        sesion["usuario"], slice_id, admin=sesion["rol"] == "admin"))
                elif sesion["rol"] == "admin":
                    self._enviar_json(200, _svc.eliminar_slice_admin(slice_id))
                else:
                    self._enviar_json(200, _svc.eliminar_slice(sesion["usuario"], slice_id))
            else:
                self._enviar_json(404, {"error": f"Ruta no encontrada: DELETE {ruta}"})
        except Exception as exc:  # noqa: BLE001
            self._responder_error(exc)


def _reporte_a_dict(r: Any) -> dict:
    return {"slice_id": r.slice_id, "nombre": r.nombre, "coincide": r.coincide, "error": r.error,
            "discrepancias": [{"nodo": d.nodo, "nombre_vm": d.nombre_vm, "host_id": d.host_id,
                               "esperado": d.esperado, "real": d.real} for d in r.discrepancias]}


def crear_servidor(driver_nombre: str = "linux", ruta_estado: str | None = None,
                    ruta_usuarios: str | None = None, puerto: int = 8080,
                    host: str = "0.0.0.0") -> ThreadingHTTPServer:
    global _svc, _gestor, _gestor_m2m
    _svc = _construir_servicio(driver_nombre, ruta_estado)
    _gestor = GestorUsuarios(ruta_usuarios)
    _gestor_m2m = GestorServiceAccounts()
    return ThreadingHTTPServer((host, puerto), Handler)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="api_http")
    p.add_argument("--driver", choices=["linux", "openstack"],
                   default=os.environ.get("ORQ_DRIVER", "linux"))
    p.add_argument("--estado", default=None, help="archivo JSON de estado de los slices")
    p.add_argument("--usuarios", default=None, help="archivo JSON de usuarios de la API")
    p.add_argument("--puerto", type=int, default=8080)
    p.add_argument("--host", default="0.0.0.0")
    args = p.parse_args(argv)

    from .registro import configurar_logs
    carpeta = configurar_logs()
    if carpeta:
        print(f"Logs en {os.path.abspath(carpeta)} (orquestador.log y uno por módulo)")
    try:
        servidor = crear_servidor(args.driver, args.estado, args.usuarios, args.puerto, args.host)
    except ErrorAcceso as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(f"API de R1C escuchando en http://{args.host}:{args.puerto} (driver={args.driver})")
    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
