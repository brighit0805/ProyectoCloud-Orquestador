"""Pruebas de tokens M2M para R1C."""

import os
import unittest
from unittest.mock import patch

from slice_orchestrator.tokens_m2m import (
    generar_token_m2m,
    verificar_token_m2m,
)

from slice_orchestrator.control_acceso import (
    ErrorAcceso,
    CredencialesInvalidas,
    generar_token,
    verificar_token,
)


@patch.dict(os.environ, {
    "ORQ_API_SECRET": "secreto-humano-de-prueba",
    "ORQ_M2M_SECRET": "secreto-m2m-de-prueba",
})
class TestTokensM2M(unittest.TestCase):

    def test_token_valido(self):
        token = generar_token_m2m("monitor")
        datos = verificar_token_m2m(token)

        self.assertEqual(datos["client_id"], "monitor")
        self.assertEqual(datos["tipo"], "service_account")

    def test_token_expirado(self):
        token = generar_token_m2m("monitor", ttl_seg=-1)

        with self.assertRaises(CredencialesInvalidas):
            verificar_token_m2m(token)

    def test_firma_alterada(self):
        token = generar_token_m2m("monitor")
        h, p, f = token.split(".")

        falsa = ("A" if f[0] != "A" else "B") + f[1:]

        with self.assertRaises(CredencialesInvalidas):
            verificar_token_m2m(f"{h}.{p}.{falsa}")

    def test_formato_invalido(self):
        with self.assertRaises(CredencialesInvalidas):
            verificar_token_m2m("token-invalido")

    def test_token_humano_no_es_m2m(self):
        token = generar_token("ana", "admin")

        with self.assertRaises(CredencialesInvalidas):
            verificar_token_m2m(token)

    def test_token_m2m_no_es_humano(self):
        token = generar_token_m2m("monitor")

        with self.assertRaises(CredencialesInvalidas):
            verificar_token(token)

    def test_secreto_m2m_ausente(self):
        with patch.dict(os.environ, {"ORQ_M2M_SECRET": ""}):
            with self.assertRaises(ErrorAcceso):
                generar_token_m2m("monitor")

    def test_secretos_no_deben_ser_iguales(self):
        with patch.dict(os.environ, {
            "ORQ_M2M_SECRET": os.environ["ORQ_API_SECRET"]
        }):
            with self.assertRaises(ErrorAcceso):
                generar_token_m2m("monitor")


if __name__ == "__main__":
    unittest.main()
