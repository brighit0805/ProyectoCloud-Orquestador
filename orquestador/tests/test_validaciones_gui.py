"""Validaciones pedidas tras probar la GUI contra el clúster real: imágenes que
no existen en el clúster, zona obligatoria con el driver real, reintento de un
despliegue fallido y GUI servida sin caché."""
from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from unittest import mock

from slice_orchestrator.driver_linux import DriverLinux, ModoDriver
from slice_orchestrator.servicio_slices import ErrorServicio, ServicioSlices

SOLO_CIRROS = {"cirros-0.6.2.qcow2"}


def spec(nombre, **extra):
    return {"nombre": nombre, "topologia": {"base": {"tipo": "lineal", "nodos": 2}}, **extra}


class TestDriverLinuxImagenes(unittest.TestCase):
    def setUp(self):
        self.repo = tempfile.mkdtemp()
        self.otra = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.repo, True)
        self.addCleanup(shutil.rmtree, self.otra, True)
        with open(os.path.join(self.repo, "cirros-0.6.2.qcow2"), "wb") as f:
            f.write(b"QFI\xfb")
        open(os.path.join(self.repo, "notas.txt"), "w").close()
        self.real = DriverLinux(modo=ModoDriver.REAL, repo_imagenes=self.repo)

    def test_lista_solo_imagenes_del_repositorio(self):
        self.assertEqual(self.real.imagenes_disponibles(), SOLO_CIRROS)
        self.assertIsNone(DriverLinux().imagenes_disponibles())          # simulado: no se sabe
        self.assertEqual(DriverLinux(modo=ModoDriver.REAL, repo_imagenes=os.path.join(self.repo, "x"))
                         .imagenes_disponibles(), set())

    def test_subir_copia_al_repositorio_y_borrar_solo_lo_suyo(self):
        origen = os.path.join(self.otra, "mia.qcow2")
        with open(origen, "wb") as f:
            f.write(b"QFI\xfb" + b"\0" * 8)
        ruta = self.real.subir_imagen("mia.qcow2", origen)
        self.assertIn("mia.qcow2", self.real.imagenes_disponibles())
        self.assertEqual(self.real.subir_imagen("cirros-0.6.2.qcow2", origen), "")   # ya estaba: no la pisa
        self.assertFalse(self.real.borrar_imagen("cirros-0.6.2.qcow2", ""))
        self.assertIn("cirros-0.6.2.qcow2", self.real.imagenes_disponibles())
        self.assertTrue(self.real.borrar_imagen("mia.qcow2", ruta))
        self.assertNotIn("mia.qcow2", self.real.imagenes_disponibles())


@mock.patch.object(DriverLinux, "imagenes_disponibles", return_value=SOLO_CIRROS)
class TestServicioImagenes(unittest.TestCase):
    def test_catalogo_marca_disponibles(self, _):
        svc = ServicioSlices()
        img = {i["nombre"]: i["disponible"] for i in svc.listar_imagenes()}
        self.assertEqual(img, {"ubuntu-22.04.qcow2": False, "cirros-0.6.2.qcow2": True,
                               "ubuntu-24.04-minimal-cloudimg-amd64.img": False,
                               "ubuntu-20.04-cloudimg-amd64.img": False})
        fl = {f["nombre"]: f["disponible"] for f in svc.listar_flavors()}
        self.assertEqual(fl, {"ubuntu": False, "cirros": True, "ubuntu24": False, "ubuntu20": False})

    def test_no_deja_crear_con_imagen_que_no_esta_en_el_cluster(self, _):
        svc = ServicioSlices()
        with self.assertRaises(ErrorServicio) as ctx:
            svc.crear_slice("ana", spec("malo"))                        # flavor por defecto: ubuntu
        self.assertIn("no disponible en el clúster", str(ctx.exception))
        self.assertIn("cirros-0.6.2.qcow2", str(ctx.exception))
        ok = svc.crear_slice("ana", spec("bueno", capacidad={"vm1": {"flavor": "cirros"},
                                                            "vm2": {"flavor": "cirros"}}))
        self.assertEqual({n["imagen"] for n in ok["nodos"]}, SOLO_CIRROS)

    def test_editar_no_revisa_las_vms_que_ya_existian(self, disponibles):
        svc = ServicioSlices()
        disponibles.return_value = {"ubuntu-22.04.qcow2", "cirros-0.6.2.qcow2"}
        d = svc.crear_slice("ana", spec("viejo"), desplegar=True, estrategia="round_robin")
        disponibles.return_value = SOLO_CIRROS                           # ubuntu ya no está en el repo
        e = svc.editar_slice("ana", d["id"], [{"op": "agregar_nodo", "flavor": "cirros"},
                                              {"op": "agregar_enlace", "a": "vm2", "b": "vm3"}])
        self.assertEqual(len(e["nodos"]), 3)
        with self.assertRaises(ErrorServicio):
            svc.editar_slice("ana", d["id"], [{"op": "agregar_nodo", "flavor": "ubuntu"},
                                              {"op": "agregar_enlace", "a": "vm3", "b": "vm4"}])


class TestReintentoTrasFallo(unittest.TestCase):
    def test_un_trabajo_fallido_no_bloquea_reintentar(self):
        svc = ServicioSlices()
        d = svc.crear_slice("ana", spec("reintento"))
        with mock.patch.object(ServicioSlices, "_validar_imagenes", side_effect=ErrorServicio("falla")):
            t = svc.encolar_despliegue("ana", d["id"], "round_robin")
            self.assertEqual(svc.esperar_trabajo(t["id"], 10)["estado"], "fallido")
        t2 = svc.encolar_despliegue("ana", d["id"], "round_robin")      # no da "ya tiene un trabajo"
        self.assertEqual(svc.esperar_trabajo(t2["id"], 10)["estado"], "completado")
        self.assertEqual(svc.purgar_trabajos("ana"), {"purgados": 2})

    def test_zona_obligatoria_con_driver_real(self):
        svc = ServicioSlices()
        d = svc.crear_slice("ana", spec("sin-zona"))
        with mock.patch.object(svc._driver, "modo", "real"):
            with self.assertRaises(ErrorServicio) as ctx:
                svc.desplegar_slice("ana", d["id"])
        self.assertIn("zona de disponibilidad es obligatoria", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
