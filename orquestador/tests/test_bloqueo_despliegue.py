"""Despliegues simultáneos desde procesos distintos (hallazgo R1B-02, 7-dic):
dos usuarios que despliegan a la vez contra la misma base SQLite no deben
recibir las mismas VLAN ni la misma S-VLAN.

Cada ``ServicioSlices`` hace de "proceso" (memoria propia, base compartida).
El driver simulado se retrasa a propósito para ensanchar la ventana en la
que, sin exclusión entre procesos, el segundo no ve la reserva del primero.
"""

import tempfile
import threading
import time
import unittest
from pathlib import Path

from slice_orchestrator.driver_linux import DriverLinux
from slice_orchestrator.servicio_slices import ErrorServicio, ServicioSlices
from tests.test_r1b import spec_simple


class _DriverLento(DriverLinux):
    """Driver simulado cuyo ``crear_red`` tarda: mantiene 'en vuelo' el despliegue."""

    def crear_red(self, host_uri, nombre_red, vlan_id):
        time.sleep(0.4)
        return super().crear_red(host_uri, nombre_red, vlan_id)


class TestDesplieguesEntreProcesos(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.db = str(Path(self.dir.name) / "estado.db")

    def _servicio(self):
        return ServicioSlices(ruta_estado=self.db, driver=_DriverLento())

    def test_dos_usuarios_simultaneos_no_repiten_vlan_ni_svlan(self):
        ana, beto = self._servicio(), self._servicio()
        s_ana = ana.crear_slice("ana", spec_simple("conc-ana"))["id"]
        s_beto = beto.crear_slice("beto", spec_simple("conc-beto"))["id"]
        errores = []

        def desplegar(svc, usuario, sid):
            try:
                svc.desplegar_slice(usuario, sid)
            except Exception as exc:          # noqa: BLE001
                errores.append(exc)

        hilos = [threading.Thread(target=desplegar, args=(ana, "ana", s_ana)),
                 threading.Thread(target=desplegar, args=(beto, "beto", s_beto))]
        for h in hilos:
            h.start()
        for h in hilos:
            h.join(timeout=60)
        self.assertEqual(errores, [])

        final = self._servicio()                      # lee lo que quedó en la base
        a, b = final._slices[s_ana], final._slices[s_beto]
        self.assertEqual(a.estado.value, "activo")
        self.assertEqual(b.estado.value, "activo")
        vlans_a = {e.vlan_id for e in a.enlaces}
        vlans_b = {e.vlan_id for e in b.enlaces}
        self.assertFalse(vlans_a & vlans_b, f"VLAN repetidas: {vlans_a & vlans_b}")
        self.assertNotEqual(a.vlan_servicio, b.vlan_servicio)
        # y un tercer despliegue ya no se rompe al reconstruir el asignador
        s_ceci = final.crear_slice("ceci", spec_simple("tercero"))["id"]
        final.desplegar_slice("ceci", s_ceci)

    def test_espera_maxima_agotada_da_error_claro(self):
        svc = self._servicio()
        with svc._bloqueo_despliegue():
            otro = self._servicio()
            with self.assertRaises(ErrorServicio):
                with otro._bloqueo_despliegue(espera_max_s=0.3):
                    pass

    def test_sin_sqlite_no_bloquea(self):
        svc = ServicioSlices()                        # sin ruta: nada que compartir
        with svc._bloqueo_despliegue():
            with svc._bloqueo_despliegue():           # reentrante, no se bloquea solo
                pass


class TestRecuperarSlicesConVlanDuplicada(unittest.TestCase):
    """Estado heredado de R1B-02: dos slices activos con las mismas etiquetas.
    Desplegar sigue siendo estricto, pero ELIMINAR debe poder sacarlos del
    estado inconsistente (antes fallaba en _allocator antes de borrar nada)."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.db = str(Path(self.dir.name) / "estado.db")
        svc = ServicioSlices(ruta_estado=self.db)
        self.s_ana = svc.crear_slice("ana", spec_simple("conc-ana"), desplegar=True)["id"]
        self.s_beto = svc.crear_slice("beto", spec_simple("conc-beto"), desplegar=True)["id"]
        ana, beto = svc._slices[self.s_ana], svc._slices[self.s_beto]
        for e_a, e_b in zip(ana.enlaces, beto.enlaces):      # reproduce 089/090
            e_b.vlan_id = e_a.vlan_id
        beto.vlan_servicio = ana.vlan_servicio
        svc._guardar()

    def test_desplegar_sigue_estricto_con_duplicados(self):
        svc = ServicioSlices(ruta_estado=self.db)
        nuevo = svc.crear_slice("ceci", spec_simple("tercero"))["id"]
        with self.assertRaises(RuntimeError):
            svc.desplegar_slice("ceci", nuevo)

    def test_eliminar_funciona_y_sale_del_estado_inconsistente(self):
        svc = ServicioSlices(ruta_estado=self.db)
        svc.eliminar_slice("beto", self.s_beto)               # antes: RuntimeError
        svc.eliminar_slice("ana", self.s_ana)
        fresco = ServicioSlices(ruta_estado=self.db)
        self.assertEqual(fresco.listar_slices("ana"), [])
        self.assertEqual(fresco.listar_slices("beto"), [])
        nuevo = fresco.crear_slice("ceci", spec_simple("tercero"))["id"]
        fresco.desplegar_slice("ceci", nuevo)                 # el asignador ya no se rompe

    def test_eliminar_uno_deja_al_otro_activo_y_desplegar_ya_funciona(self):
        svc = ServicioSlices(ruta_estado=self.db)
        svc.eliminar_slice("beto", self.s_beto)
        fresco = ServicioSlices(ruta_estado=self.db)
        self.assertEqual(fresco.listar_slices("ana")[0]["estado"], "activo")
        nuevo = fresco.crear_slice("ceci", spec_simple("tercero"))["id"]
        fresco.desplegar_slice("ceci", nuevo)


if __name__ == "__main__":
    unittest.main()
