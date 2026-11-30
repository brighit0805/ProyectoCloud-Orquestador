"""Pruebas de integracion HTTP M2M con driver ficticio."""

import json
import os
import secrets
import tempfile
import threading
import unittest
import urllib.request
import urllib.error

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch, Mock

from slice_orchestrator import api_http
from slice_orchestrator.service_accounts import GestorServiceAccounts
from slice_orchestrator.control_acceso import generar_token


class TestApiM2M(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

        ruta = Path(self.tmp.name)

        entorno = patch.dict(os.environ, {
            "ORQ_API_SECRET": secrets.token_hex(32),
            "ORQ_M2M_SECRET": secrets.token_hex(32),
            "ORQ_SERVICE_ACCOUNTS": str(ruta / "cuentas.json")
        })

        entorno.start()
        self.addCleanup(entorno.stop)

        self.gestor = GestorServiceAccounts()

        self.secret = self.gestor.crear(
            "monitor",
            ["identidad:leer", "infraestructura:leer", "vm:leer"]
        )

        self.limitado = self.gestor.crear(
            "limitado", ["identidad:leer"]
        )

        self.driver = Mock()

        self.driver.descubrir_hosts.return_value = [
            SimpleNamespace(
                id="server1",
                nombre="server1",
                uri_libvirt="sim://server1",
                zona_disponibilidad="az-lab",
                activo=True,
                capacidad_vcpu=16,
                vcpu_usados=2,
                capacidad_ram_mb=8192,
                ram_usados_mb=2048
            )
        ]

        self.driver.verificar_vm.return_value = "ACTIVE"

        with patch.object(
            api_http,
            "_construir_servicio",
            return_value=SimpleNamespace(_driver=self.driver)
        ):
            self.servidor = api_http.crear_servidor(
                driver_nombre="linux",
                ruta_estado=str(ruta / "estado.db"),
                ruta_usuarios=str(ruta / "usuarios.json"),
                puerto=0,
                host="127.0.0.1"
            )

        self.hilo = threading.Thread(
            target=self.servidor.serve_forever,
            daemon=True
        )

        self.hilo.start()
        self.addCleanup(self.cerrar_servidor)

        self.base = "http://127.0.0.1:" + str(
            self.servidor.server_address[1]
        )

    def cerrar_servidor(self):
        self.servidor.shutdown()
        self.servidor.server_close()
        self.hilo.join()

    def peticion(self, metodo, ruta, cuerpo=None, token=None):
        datos = json.dumps(cuerpo).encode() if cuerpo is not None else None

        req = urllib.request.Request(
            self.base + ruta,
            data=datos,
            method=metodo
        )

        req.add_header("Content-Type", "application/json")

        if token:
            req.add_header("Authorization", "Bearer " + token)

        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def autenticar(self, client_id="monitor", secret=None):
        status, respuesta = self.peticion(
            "POST", "/m2m/token",
            {
                "client_id": client_id,
                "client_secret": secret or self.secret
            }
        )

        self.assertEqual(status, 200)
        return respuesta["access_token"]

    def test_autenticacion_correcta(self):
        self.assertTrue(self.autenticar())

    def test_credenciales_incorrectas(self):
        status, _ = self.peticion(
            "POST", "/m2m/token",
            {
                "client_id": "monitor",
                "client_secret": "incorrecto"
            }
        )
        self.assertEqual(status, 401)

    def test_identidad(self):
        status, datos = self.peticion(
            "GET", "/m2m/identidad",
            token=self.autenticar()
        )
        self.assertEqual(status, 200)
        self.assertEqual(datos["client_id"], "monitor")

    def test_consultar_hosts(self):
        status, datos = self.peticion(
            "GET", "/m2m/hosts",
            token=self.autenticar()
        )
        self.assertEqual(status, 200)
        self.assertEqual(datos[0]["id"], "server1")
        self.driver.descubrir_hosts.assert_called_once()

    def test_consultar_vm(self):
        status, datos = self.peticion(
            "GET", "/m2m/vm?host=server1&nombre=vm-prueba",
            token=self.autenticar()
        )
        self.assertEqual(status, 200)
        self.assertEqual(datos["estado"], "ACTIVE")

        self.driver.verificar_vm.assert_called_once_with(
            "sim://server1", "vm-prueba"
        )

    def test_sin_token(self):
        status, _ = self.peticion("GET", "/m2m/hosts")
        self.assertEqual(status, 401)
        self.driver.descubrir_hosts.assert_not_called()

    def test_hosts_sin_permiso(self):
        token = self.autenticar("limitado", self.limitado)

        status, _ = self.peticion(
            "GET", "/m2m/hosts", token=token
        )

        self.assertEqual(status, 403)
        self.driver.descubrir_hosts.assert_not_called()

    def test_vm_sin_permiso(self):
        token = self.autenticar("limitado", self.limitado)

        status, _ = self.peticion(
            "GET", "/m2m/vm?host=server1&nombre=vm-prueba",
            token=token
        )

        self.assertEqual(status, 403)
        self.driver.verificar_vm.assert_not_called()
        self.driver.descubrir_hosts.assert_not_called()

    def test_cuenta_revocada(self):
        token = self.autenticar()
        self.gestor.revocar("monitor")

        status, _ = self.peticion(
            "GET", "/m2m/hosts", token=token
        )

        self.assertEqual(status, 401)
        self.driver.descubrir_hosts.assert_not_called()

    def test_token_humano_rechazado(self):
        token = generar_token("ana", "admin")

        status, _ = self.peticion(
            "GET", "/m2m/hosts", token=token
        )

        self.assertEqual(status, 401)
        self.driver.descubrir_hosts.assert_not_called()

    def test_token_m2m_no_accede_a_slices(self):
        status, _ = self.peticion(
            "GET", "/slices",
            token=self.autenticar()
        )

        self.assertEqual(status, 401)


if __name__ == "__main__":
    unittest.main()
