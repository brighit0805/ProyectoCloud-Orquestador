
"""Operaciones de consulta M2M sobre los drivers de plataforma."""

from .control_acceso import ErrorAcceso


class AccesoDrivers:

    def __init__(self, driver):
        self._driver = driver

    def consultar_hosts(self):
        hosts = self._driver.descubrir_hosts()

        return [
            {
                "id": h.id,
                "nombre": h.nombre,
                "zona": h.zona_disponibilidad,
                "activo": h.activo,
                "capacidad_vcpu": h.capacidad_vcpu,
                "vcpu_usados": h.vcpu_usados,
                "capacidad_ram_mb": h.capacidad_ram_mb,
                "ram_usados_mb": h.ram_usados_mb,
            }
            for h in hosts
        ]

    def consultar_vm(self, host_id, nombre_vm):
        if not isinstance(host_id, str) or not host_id.strip():
            raise ErrorAcceso("Host invalido")

        if not isinstance(nombre_vm, str) or not nombre_vm.strip():
            raise ErrorAcceso("Nombre de VM invalido")

        hosts = self._driver.descubrir_hosts()

        host = next(
            (h for h in hosts if h.id == host_id),
            None
        )

        if host is None or not host.activo:
            raise ErrorAcceso("Host inexistente o inactivo")

        estado = self._driver.verificar_vm(
            host.uri_libvirt,
            nombre_vm
        )

        return {
            "host": host_id,
            "vm": nombre_vm,
            "estado": estado,
        }
