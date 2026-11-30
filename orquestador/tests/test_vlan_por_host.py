"""
test_vlan_por_host.py
---------------------
VLAN de enlace únicas por servidor (con QinQ): dos slices pueden repetir una
VLAN si no comparten ningún servidor; dentro de un slice nunca se repiten.
"""
from __future__ import annotations

import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from slice_orchestrator import control_broadcast as cb
from slice_orchestrator import network_manager as nm
from slice_orchestrator.driver_linux import DriverLinux
from slice_orchestrator.models import EstadoSlice, TipoTopologia
from slice_orchestrator.network_manager import VLANAllocator, asignar_redes
from slice_orchestrator.servicio_slices import ServicioSlices
from slice_orchestrator.topology_manager import construir_topologia

F = frozenset


def slice_en(slice_id, hosts, tipo=TipoTopologia.LINEAL, alloc=None):
    """Slice con un nodo por host (en orden), VLANs asignadas y ACTIVO."""
    slc = construir_topologia(slice_id, slice_id, "ana", tipo, len(hosts))
    for nodo, h in zip(slc.nodos, hosts):
        nodo.host_id = h
    if alloc is not None:
        asignar_redes(slc, alloc)
    slc.estado = EstadoSlice.ACTIVO
    return slc


class TestAsignador(unittest.TestCase):
    def test_modo_global_no_repite_nunca(self):
        a = VLANAllocator(inicio=100, fin=199)
        self.assertEqual(a.reservar("s1", 2, [F({"h1", "h2"}), F({"h2"})]), [100, 101])
        self.assertEqual(a.reservar("s2", 1, [F({"h3"})]), [102])     # por_host apagado: ignora hosts

    def test_por_host_repite_entre_slices_sin_servidores_en_comun(self):
        a = VLANAllocator(inicio=100, fin=199, por_host=True)
        self.assertEqual(a.reservar("s1", 1, [F({"h1", "h2"})]), [100])
        self.assertEqual(a.reservar("s2", 1, [F({"h3", "h4"})]), [100])   # otros servidores: se reutiliza
        self.assertEqual(a.reservar("s3", 1, [F({"h2", "h3"})]), [101])   # comparte h2 y h3: otra

    def test_dentro_de_un_slice_nunca_se_repite(self):
        a = VLANAllocator(inicio=100, fin=199, por_host=True)
        # dos enlaces en servidores distintos del mismo slice: comparten S-VLAN en ovs1
        self.assertEqual(a.reservar("s1", 2, [F({"h1", "h2"}), F({"h3", "h4"})]), [100, 101])

    def test_sin_ubicar_cuenta_como_global(self):
        a = VLANAllocator(inicio=100, fin=199, por_host=True)
        a.reservar("s1", 1, [None])
        self.assertEqual(a.reservar("s2", 1, [F({"h9"})]), [101])
        self.assertEqual(a.reservar("s3", 1, [None]), [102])

    def test_capacidad_mas_alla_del_rango(self):
        # rango de 2 VLAN: en modo global solo caben 2 enlaces; por host, uno por servidor
        a = VLANAllocator(inicio=100, fin=101, por_host=True)
        for i in range(5):
            a.reservar(f"s{i}", 2, [F({f"h{i}"}), F({f"h{i}"})])
        g = VLANAllocator(inicio=100, fin=101)
        g.reservar("s0", 2)
        with self.assertRaises(RuntimeError):
            g.reservar("s1", 1)

    def test_falla_todo_o_nada_y_libera(self):
        a = VLANAllocator(inicio=100, fin=100, por_host=True)
        with self.assertRaises(RuntimeError):
            a.reservar("s1", 2, [F({"h1"}), F({"h1"})])
        self.assertEqual(a.reservar("s2", 1, [F({"h1"})]), [100])    # no quedó nada reservado
        a.liberar("s2")
        self.assertEqual(a.reservar("s3", 1, [F({"h1"})]), [100])

    def test_reservar_una_y_liberar_una(self):
        a = VLANAllocator(inicio=100, fin=199, por_host=True)
        a.reservar("s1", 1, [F({"h1"})])
        self.assertEqual(a.reservar_una("s2", F({"h1"})), 101)
        self.assertEqual(a.reservar_una("s3", F({"h2"})), 100)
        a.liberar_una("s2", 101)
        self.assertEqual(a.reservar_una("s4", F({"h1"})), 101)

    def test_restaurar_detecta_choque_solo_en_el_mismo_servidor(self):
        a = VLANAllocator(inicio=100, fin=199, por_host=True)
        a.restaurar("s1", [100], 2000, {100: F({"h1", "h2"})})
        a.restaurar("s2", [100], 2001, {100: F({"h3"})})              # otro servidor: válido
        with self.assertRaises(RuntimeError):
            a.restaurar("s3", [100], 2002, {100: F({"h2"})})
        # bus: la misma VLAN repetida en la lista no es un choque consigo mismo
        a.restaurar("s4", [150, 150, 150], 2003, {150: None})


class TestAsignarRedes(unittest.TestCase):
    def test_slices_en_servidores_distintos_reutilizan_vlan(self):
        a = VLANAllocator(por_host=True)
        s1 = slice_en("s1", ["h1", "h2"], alloc=a)
        s2 = slice_en("s2", ["h3", "h4"], alloc=a)
        self.assertEqual(s1.enlaces[0].vlan_id, s2.enlaces[0].vlan_id)
        self.assertNotEqual(s1.vlan_servicio, s2.vlan_servicio)        # los separa la S-VLAN

    def test_bus_se_reserva_global(self):
        a = VLANAllocator(por_host=True)
        b = slice_en("bus", ["h1", "h2", "h3"], TipoTopologia.BUS, alloc=a)
        s = slice_en("s2", ["h7", "h8"], alloc=a)
        self.assertNotEqual(b.enlaces[0].vlan_id, s.enlaces[0].vlan_id)

    def test_hosts_por_vlan(self):
        a = VLANAllocator(por_host=True)
        s = slice_en("s1", ["h1", "h2", "h3"], alloc=a)
        hv = nm.hosts_por_vlan(s)
        self.assertEqual(set(hv.values()), {F({"h1", "h2"}), F({"h2", "h3"})})


class TestPlanPorSlice(unittest.TestCase):
    def test_vlan_repetida_en_otro_slice_no_hace_salir_a_un_slice_local(self):
        a = VLANAllocator(por_host=True)
        local = slice_en("local", ["h1", "h1"], alloc=a)            # todo en h1
        otro = slice_en("otro", ["h2", "h3"], alloc=a)              # misma VLAN, otros servidores
        self.assertEqual(local.enlaces[0].vlan_id, otro.enlaces[0].vlan_id)
        plan = cb.calcular_plan([local, otro])
        self.assertEqual(plan.slices_que_salen("h1"), {})           # no cruza el uplink
        self.assertEqual(set(plan.slices_que_salen("h2")), {"otro"})
        self.assertEqual(plan.svlans_que_salen("h1"), set())


class TestServicio(unittest.TestCase):
    def spec(self, nombre):
        return {"nombre": nombre, "topologia": {"base": {"tipo": "lineal", "nodos": 2}}}

    def test_apagado_por_defecto(self):
        import config_cluster
        self.assertFalse(config_cluster.VLAN_POR_HOST)
        self.assertEqual((config_cluster.VLAN_INICIO, config_cluster.VLAN_FIN), (3000, 3999))
        self.assertFalse(ServicioSlices(driver=DriverLinux())._allocator().por_host)

    def test_encendido_solo_con_qinq_y_driver_linux(self):
        import config_cluster
        svc = ServicioSlices(driver=DriverLinux())
        with mock.patch.object(config_cluster, "VLAN_POR_HOST", True):
            with mock.patch.object(config_cluster, "QINQ", {**config_cluster.QINQ, "activo": True}):
                self.assertTrue(svc._allocator().por_host)
            with mock.patch.object(config_cluster, "QINQ", {**config_cluster.QINQ, "activo": False}):
                self.assertFalse(svc._allocator().por_host)
            svc._driver = object()                                  # driver sin soporte (p. ej. OpenStack)
            self.assertFalse(svc._allocator().por_host)

    def test_despliegues_reales_del_servicio_restauran_sin_choques(self):
        import config_cluster
        with mock.patch.object(config_cluster, "VLAN_POR_HOST", True), \
                mock.patch.object(config_cluster, "QINQ", {**config_cluster.QINQ, "activo": True}):
            svc = ServicioSlices(driver=DriverLinux())
            for i in range(4):
                d = svc.crear_slice("ana", self.spec(f"s{i}"), desplegar=True, estrategia="round_robin")
                self.assertEqual(d["estado"], "activo")
            svc._allocator()                                        # restaurar todo no debe chocar
            # en cada servidor, ninguna VLAN la usan dos slices distintos
            uso = {}
            for slc in svc._slices.values():
                for e, hs in [(e, nm.hosts_de_enlace(slc, e)) for e in slc.enlaces]:
                    for h in hs:
                        self.assertNotIn((h, e.vlan_id), {k: v for k, v in uso.items() if v != slc.id})
                        uso[(h, e.vlan_id)] = slc.id


if __name__ == "__main__":
    unittest.main()
