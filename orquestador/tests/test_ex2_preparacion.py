"""Preparación del Ex2: flavors Ubuntu 24.04/20.04, zona por servidor y emparejado exacto de imágenes."""
import os
import unittest
from unittest import mock

import config_cluster
from slice_orchestrator import direccionamiento
from slice_orchestrator.driver_openstack import DriverOpenStack
from slice_orchestrator.models import CATALOGO_FLAVORS


class _Resp:
    def __init__(self, datos): self._d = datos
    def json(self): return self._d


class TestPreparacionEx2(unittest.TestCase):
    def test_flavors_del_anexo_1(self):
        for nombre, imagen, disco in (("ubuntu24", "ubuntu-24.04-minimal-cloudimg-amd64.img", 3.5),
                                      ("ubuntu20", "ubuntu-20.04-cloudimg-amd64.img", 2.5)):
            f = CATALOGO_FLAVORS[nombre]
            self.assertEqual((f.vcpu, f.ram_mb, f.disco_gb, f.imagen), (1, 512, disco, imagen))
            self.assertIn(nombre, direccionamiento.CREDENCIALES)

    def test_zonas_por_servidor_con_variable_de_entorno(self):
        with mock.patch.dict(os.environ, {"ORQ_ZONAS_LINUX": "server1=az-hn, server3=az-s3,noexiste=x"}):
            z = config_cluster.zonas_linux()
        self.assertEqual(z, {"server1": "az-hn", "server3": "az-s3"})
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ORQ_ZONAS_LINUX", None)
            self.assertEqual(config_cluster.zonas_linux(), {})

    def test_glance_distingue_ubuntu_24_de_20(self):
        d = DriverOpenStack()
        glance = {"images": [{"name": "ubuntu-24.04-minimal-cloudimg-amd64.img", "id": "G24"},
                             {"name": "ubuntu-20.04-cloudimg-amd64", "id": "G20"},
                             {"name": "cirros", "id": "GC"}]}
        with mock.patch.object(DriverOpenStack, "_api", return_value=_Resp(glance)):
            m = d.sincronizar_catalogo_imagenes(forzar=True)
        self.assertEqual(m["ubuntu-24.04-minimal-cloudimg-amd64.img"], "G24")
        self.assertEqual(m["ubuntu-20.04-cloudimg-amd64.img"], "G20")
        self.assertEqual(m["cirros-0.6.2.qcow2"], "GC")

    def test_glance_no_confunde_ubuntu_por_nombre_normalizado(self):
        d = DriverOpenStack()
        glance = {"images": [{"name": "ubuntu", "id": "GX"}]}
        with mock.patch.object(DriverOpenStack, "_api", return_value=_Resp(glance)):
            m = d.sincronizar_catalogo_imagenes(forzar=True)
        self.assertNotIn("ubuntu-24.04-minimal-cloudimg-amd64.img", m)
        self.assertNotIn("ubuntu-20.04-cloudimg-amd64.img", m)


if __name__ == "__main__":
    unittest.main()
