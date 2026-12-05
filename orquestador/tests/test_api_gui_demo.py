"""Rutas de la API que usa la GUI para la demo del 7-dic: editar un slice,
catálogo de flavors e imágenes, monitoreo en vivo, reconciliar, purgar el
historial de trabajos y el comando SSH (con salto por el headnode) de cada VM."""
from __future__ import annotations

import os
import shutil
import tempfile
import threading
import unittest
from unittest.mock import patch

import config_cluster
from slice_orchestrator import api_http
from slice_orchestrator.control_acceso import GestorUsuarios
from slice_orchestrator.monitoreo_uso import UsoHost, UsoVM
from tests.test_api_http import _peticion


class MedidorFalso:
    """Reemplaza la lectura por SSH: devuelve un uso fijo por host."""

    def medir(self, host_id, destino, intervalo_s):
        return UsoHost(host=host_id, cpu_pct=85.0, ram_usada_mb=20000, ram_total_mb=32768,
                       vms=[UsoVM(dominio="vm-x", vcpu=1, cpu_pct=97.0, ram_asignada_mb=512,
                                  ram_usada_mb=300, ram_origen="invitado")])


class TestApiGuiDemo(unittest.TestCase):
    def setUp(self):
        entorno = patch.dict(os.environ, {"ORQ_API_SECRET": "secreto-de-prueba-para-los-tests"})
        entorno.start()
        self.addCleanup(entorno.stop)
        self.dir = tempfile.mkdtemp()
        usuarios = os.path.join(self.dir, "usuarios.json")
        gestor = GestorUsuarios(usuarios)
        gestor.agregar("brighit", "clave-admin-1", "admin")
        gestor.agregar("ana", "clave-usuario-1", "usuario")
        gestor.agregar("bob", "clave-bob-123", "usuario")
        self.servidor = api_http.crear_servidor(
            driver_nombre="linux", ruta_estado=os.path.join(self.dir, "estado.json"),
            ruta_usuarios=usuarios, puerto=0, host="127.0.0.1")
        self.base = f"http://127.0.0.1:{self.servidor.server_address[1]}"
        threading.Thread(target=self.servidor.serve_forever, daemon=True).start()
        self.ana = self._token("ana", "clave-usuario-1")
        self.admin = self._token("brighit", "clave-admin-1")

    def tearDown(self):
        self.servidor.shutdown()
        self.servidor.server_close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def _token(self, u, c):
        st, cuerpo = _peticion("POST", f"{self.base}/login", cuerpo={"usuario": u, "contrasena": c})
        self.assertEqual(st, 200)
        return cuerpo["token"]

    def _crear(self, nombre="demo", desplegar=False, **extra):
        spec = {"nombre": nombre, "topologia": {"base": {"tipo": "lineal", "nodos": 2}},
                "desplegar": desplegar, "estrategia": "round_robin", **extra}
        st, cuerpo = _peticion("POST", f"{self.base}/slices", self.ana, spec)
        self.assertEqual(st, 201, cuerpo)
        return cuerpo

    # -- Gap 1: flavor / imagen por nodo ------------------------------------
    def test_flavors_e_imagen_por_nodo_al_crear(self):
        st, flavors = _peticion("GET", f"{self.base}/flavors", self.ana)
        self.assertEqual(st, 200)
        self.assertTrue({"nombre", "vcpu", "ram_mb", "disco_gb", "imagen"} <= set(flavors[0]))
        st, imagenes = _peticion("GET", f"{self.base}/imagenes", self.ana)
        self.assertEqual(st, 200)
        imagen = imagenes[0]["nombre"]
        d = self._crear(capacidad={"vm1": {"vcpu": 2, "ram_mb": 1024, "disco_gb": 3, "imagen": imagen}})
        vm1 = next(n for n in d["nodos"] if n["clave"] == "vm1")
        self.assertEqual((vm1["vcpu"], vm1["ram_mb"], vm1["disco_gb"], vm1["imagen"]),
                         (2, 1024, 3, imagen))

    # -- Gap 2: editar ------------------------------------------------------
    def test_editar_borrador_y_slice_activo(self):
        d = self._crear()
        st, e = _peticion("PUT", f"{self.base}/slices/{d['id']}/editar", self.ana,
                          {"operaciones": [{"op": "agregar_nodo"},
                                           {"op": "agregar_enlace", "a": "vm2", "b": "vm3"}]})
        self.assertEqual(st, 200, e)
        self.assertEqual((len(e["nodos"]), len(e["enlaces"])), (3, 2))
        activo = self._crear("vivo", desplegar=True)
        st, e = _peticion("PUT", f"{self.base}/slices/{activo['id']}/editar", self.ana,
                          {"operaciones": [{"op": "agregar_nodo"},
                                           {"op": "agregar_enlace", "a": "vm2", "b": "vm3"}]})
        self.assertEqual(st, 200, e)
        self.assertEqual(e["estado"], "activo")
        self.assertEqual(len(e["nodos"]), 3)

    def test_editar_sin_operaciones_ajeno_y_admin(self):
        d = self._crear()
        st, _ = _peticion("PUT", f"{self.base}/slices/{d['id']}/editar", self.ana, {})
        self.assertEqual(st, 400)
        bob = self._token("bob", "clave-bob-123")
        st, _ = _peticion("PUT", f"{self.base}/slices/{d['id']}/editar", bob,
                          {"operaciones": [{"op": "agregar_nodo"}]})
        self.assertEqual(st, 404)
        st, e = _peticion("PUT", f"{self.base}/slices/{d['id']}/editar", self.admin,
                          {"operaciones": [{"op": "agregar_nodo"}]})
        self.assertEqual(st, 200, e)                 # el admin edita en nombre del dueño
        self.assertEqual(e["owner"], "ana")

    # -- Gap 3: imágenes ----------------------------------------------------
    def test_importar_y_eliminar_imagen(self):
        ruta = os.path.join(self.dir, "mia.qcow2")
        with open(ruta, "wb") as f:
            f.write(b"QFI\xfb" + b"\0" * 100)
        st, r = _peticion("POST", f"{self.base}/imagenes", self.ana, {"nombre": "mia.qcow2", "origen": ruta})
        self.assertEqual(st, 201, r)
        self.assertEqual(r["tamano_bytes"], 104)
        st, lista = _peticion("GET", f"{self.base}/imagenes", self.ana)
        self.assertIn("mia.qcow2", [i["nombre"] for i in lista])
        st, _ = _peticion("POST", f"{self.base}/imagenes", self.ana,
                          {"nombre": "x.qcow2", "origen": os.path.join(self.dir, "no-existe.qcow2")})
        self.assertEqual(st, 400)
        st, r = _peticion("DELETE", f"{self.base}/imagenes/mia.qcow2", self.ana)
        self.assertEqual(st, 200, r)
        st, lista = _peticion("GET", f"{self.base}/imagenes", self.ana)
        self.assertNotIn("mia.qcow2", [i["nombre"] for i in lista])

    # -- Gap 4: monitoreo y tabla de workers --------------------------------
    def test_monitoreo_simulado_responde_400_con_explicacion(self):
        st, r = _peticion("GET", f"{self.base}/monitoreo", self.ana)
        self.assertEqual(st, 400)
        self.assertIn("driver real", r["error"])

    def test_monitoreo_admin_ve_vms_y_usuario_no(self):
        api_http._svc._medidor = MedidorFalso()
        st, r = _peticion("GET", f"{self.base}/monitoreo?intervalo=0.1", self.admin)
        self.assertEqual(st, 200, r)
        self.assertEqual(r["hosts"][0]["cpu_pct"], 85.0)
        self.assertEqual(r["hosts"][0]["vms"][0]["cpu_pct"], 97.0)
        st, r = _peticion("GET", f"{self.base}/monitoreo?intervalo=0.1", self.ana)
        self.assertEqual(st, 200, r)
        self.assertNotIn("vms", r["hosts"][0])
        st, _ = _peticion("GET", f"{self.base}/monitoreo?intervalo=99", self.ana)
        self.assertEqual(st, 400)

    def test_recursos_tiene_datos_para_la_tabla_de_workers(self):
        st, r = _peticion("GET", f"{self.base}/recursos", self.ana)
        self.assertEqual(st, 200)
        h = r["hosts"][0]
        self.assertEqual(h["plataforma"], "linux")
        self.assertTrue(h["activo"])
        self.assertIn("disco_total_gb", h)

    # -- Gap 7: SSH con salto por el headnode -------------------------------
    def test_comando_ssh_con_proxyjump(self):
        d = self._crear("ssh", desplegar=True,
                        acceso_internet=["vm1"])
        vm1 = next(n for n in d["nodos"] if n["clave"] == "vm1")
        vm2 = next(n for n in d["nodos"] if n["clave"] == "vm2")
        self.assertIsNone(vm2["ssh"])
        if vm1["puerto_ssh"]:
            self.assertEqual(vm1["ssh"].split()[:3], ["ssh", "-J", config_cluster.BASTION_SSH])
            self.assertIn(f"-p {vm1['puerto_ssh']}", vm1["ssh"])

    def test_comando_ssh_por_plataforma(self):
        from types import SimpleNamespace as N
        from slice_orchestrator.servicio_slices import ServicioSlices
        linux = N(flavor="cirros", puerto_ssh=22001, host_id="worker1", ip_acceso="10.0.0.5")
        with patch.object(config_cluster, "WORKERS", {"worker1": {"ip": "192.168.201.1"}}),                 patch.object(config_cluster, "BASTION_SSH", "ubuntu@10.20.11.110"):
            self.assertEqual(ServicioSlices._comando_ssh(linux),
                             "ssh -J ubuntu@10.20.11.110 -p 22001 cirros@192.168.201.1")
        openstack = N(flavor="ubuntu", puerto_ssh=None, host_id="w1", ip_acceso="10.60.4.20")
        self.assertEqual(ServicioSlices._comando_ssh(openstack), "ssh ubuntu@10.60.4.20")
        self.assertIsNone(ServicioSlices._comando_ssh(N(flavor="x", puerto_ssh=None, host_id=None, ip_acceso=None)))

    # -- plantillas (botón Exportar del detalle e Importar del diseñador) ----
    def test_exportar_e_importar_plantilla(self):
        d = self._crear("origen")
        st, plantilla = _peticion("GET", f"{self.base}/slices/{d['id']}/plantilla", self.ana)
        self.assertEqual(st, 200, plantilla)
        st, nuevo = _peticion("POST", f"{self.base}/plantillas", self.ana,
                              {"plantilla": plantilla, "nombre": "copia"})
        self.assertEqual(st, 201, nuevo)
        self.assertEqual((nuevo["nombre"], len(nuevo["nodos"])), ("copia", 2))

    def test_gui_se_sirve_sin_cache_y_con_las_pestanas_nuevas(self):
        import urllib.request
        with urllib.request.urlopen(self.base + "/", timeout=5) as r:
            self.assertIn("no-cache", r.headers.get("Cache-Control", ""))
            html = r.read().decode("utf-8")
        for marca in ('data-tab="monitoreo"', 'data-tab="imagenes"', 'id="dlg-editar"', 'id="d-flavor"'):
            self.assertIn(marca, html)

    # -- Gaps 5 y 6 ---------------------------------------------------------
    def test_reconciliar(self):
        self._crear("rec", desplegar=True)
        st, r = _peticion("POST", f"{self.base}/reconciliar", self.ana, {})
        self.assertEqual(st, 200, r)
        self.assertEqual([x["nombre"] for x in r], ["rec"])
        self.assertTrue({"coincide", "discrepancias", "error"} <= set(r[0]))

    def test_purgar_trabajos(self):
        d = self._crear("cola")
        st, t = _peticion("POST", f"{self.base}/slices/{d['id']}/desplegar", self.ana,
                          {"estrategia": "round_robin"})
        self.assertEqual(st, 202)
        api_http._svc.esperar_trabajo(t["id"], timeout=10)
        st, r = _peticion("DELETE", f"{self.base}/trabajos", self.ana)
        self.assertEqual((st, r), (200, {"purgados": 1}))
        st, lista = _peticion("GET", f"{self.base}/trabajos", self.ana)
        self.assertEqual(lista, [])


if __name__ == "__main__":
    unittest.main()
