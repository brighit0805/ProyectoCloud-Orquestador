"""test_registro.py — logs en archivo por módulo (R1, troubleshooting)."""
from __future__ import annotations

import logging
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from slice_orchestrator import registro


def leer(carpeta, nombre):
    ruta = os.path.join(carpeta, nombre)
    if not os.path.exists(ruta):
        return ""
    with open(ruta, encoding="utf-8") as f:
        return f.read()


class TestRegistro(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self._previos = list(logging.getLogger().handlers)
        self._nivel = logging.getLogger().level

    def tearDown(self):
        raiz = logging.getLogger()
        for h in list(raiz.handlers):
            if h not in self._previos:
                raiz.removeHandler(h)
                h.close()
        raiz.setLevel(self._nivel)
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_todo_en_orquestador_log_y_cada_modulo_en_el_suyo(self):
        registro.configurar_logs(self.dir, nivel_consola=None)
        logging.getLogger("scheduler").info("[ana] slice-007: vm1 -> server2")
        logging.getLogger("driver_linux").warning("[REAL] crear_vm falló")
        logging.getLogger("r1b.servicio").info("[ana] desplegó slice-007")
        logging.getLogger("slice_orchestrator.api_http").info("POST /slices 202")
        todo = leer(self.dir, "orquestador.log")
        for texto in ("vm1 -> server2", "crear_vm falló", "desplegó slice-007", "POST /slices 202"):
            self.assertIn(texto, todo)
        self.assertIn("vm1 -> server2", leer(self.dir, "placement.log"))
        self.assertNotIn("crear_vm falló", leer(self.dir, "placement.log"))
        self.assertIn("crear_vm falló", leer(self.dir, "drivers.log"))
        self.assertIn("desplegó slice-007", leer(self.dir, "orquestacion.log"))
        self.assertIn("POST /slices 202", leer(self.dir, "api.log"))
        self.assertRegex(todo, r"\d{4}-\d\d-\d\d .* WARNING \[driver_linux\] \[REAL\] crear_vm falló")

    def test_llamar_dos_veces_no_duplica_lineas(self):
        registro.configurar_logs(self.dir, nivel_consola=None)
        registro.configurar_logs(self.dir, nivel_consola=None)
        logging.getLogger("scheduler").info("una sola vez")
        self.assertEqual(leer(self.dir, "orquestador.log").count("una sola vez"), 1)

    def test_carpeta_vacia_no_escribe_archivos(self):
        self.assertIsNone(registro.configurar_logs("", nivel_consola=None))
        self.assertEqual(os.listdir(self.dir), [])

    def test_rotacion_configurada(self):
        registro.configurar_logs(self.dir, nivel_consola=None)
        rot = [h for h in logging.getLogger().handlers
               if isinstance(h, logging.handlers.RotatingFileHandler)]
        self.assertEqual(len(rot), 1 + len(registro.ARCHIVOS))
        self.assertTrue(all(h.maxBytes == registro.TAMANO_MAXIMO and h.backupCount == registro.COPIAS
                            for h in rot))

    def test_filtro_incluye_hijos_y_no_prefijos_parciales(self):
        f = registro.FiltroModulo(("scheduler",))
        hacer = lambda n: logging.LogRecord(n, logging.INFO, "", 0, "x", None, None)
        self.assertTrue(f.filter(hacer("scheduler")))
        self.assertTrue(f.filter(hacer("scheduler.filtros")))
        self.assertFalse(f.filter(hacer("scheduler_viejo")))


if __name__ == "__main__":
    unittest.main()
