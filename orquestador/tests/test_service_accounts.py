"""Pruebas unitarias de Service Accounts para R1C."""

import tempfile
import unittest
from pathlib import Path

from slice_orchestrator.service_accounts import GestorServiceAccounts
from slice_orchestrator.control_acceso import (
    ErrorAcceso,
    CredencialesInvalidas,
    PermisoInsuficiente,
)


class TestServiceAccounts(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ruta = Path(self.tmp.name) / "cuentas.json"
        self.gestor = GestorServiceAccounts(self.ruta)
        self.secret = self.gestor.crear(
            "monitor", ["vm:leer"]
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_autenticacion_correcta(self):
        cuenta = self.gestor.autenticar(
            "monitor", self.secret
        )
        self.assertEqual(cuenta["client_id"], "monitor")

    def test_secreto_incorrecto(self):
        with self.assertRaises(CredencialesInvalidas):
            self.gestor.autenticar("monitor", "incorrecto")

    def test_cuenta_inexistente(self):
        with self.assertRaises(CredencialesInvalidas):
            self.gestor.autenticar("desconocido", self.secret)

    def test_secreto_no_almacenado_en_texto_plano(self):
        self.assertNotIn(self.secret, self.ruta.read_text())

    def test_permiso_autorizado(self):
        self.gestor.exigir_permiso("monitor", "vm:leer")

    def test_permiso_insuficiente(self):
        with self.assertRaises(PermisoInsuficiente):
            self.gestor.exigir_permiso("monitor", "vm:eliminar")

    def test_revocacion(self):
        self.gestor.revocar("monitor")

        with self.assertRaises(CredencialesInvalidas):
            self.gestor.autenticar("monitor", self.secret)

    def test_permiso_de_cuenta_revocada(self):
        self.gestor.revocar("monitor")

        with self.assertRaises(CredencialesInvalidas):
            self.gestor.exigir_permiso("monitor", "vm:leer")

    def test_cuenta_duplicada(self):
        with self.assertRaises(ErrorAcceso):
            self.gestor.crear("monitor", ["vm:leer"])

    def test_listado_no_expone_credenciales(self):
        cuenta = self.gestor.listar()[0]

        self.assertNotIn("hash", cuenta)
        self.assertNotIn("sal", cuenta)
        self.assertNotIn("client_secret", cuenta)


if __name__ == "__main__":
    unittest.main()
