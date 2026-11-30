"""
network_manager.py
-------------------
Network Manager (submódulo de B) Orquestación).

Responsabilidad en esta primera versión de código: para cada Enlace del
slice, decidir el nombre de red/puente (bridge) que lo representará en
libvirt, y asignarle una VLAN dedicada (red tipo "provider", según
RF-26 del Entregable 1 — no túneles self-service).

Nota de alcance: en esta entrega no se implementan todavía los
sub-componentes de seguridad (Security Group Manager, Broadcast
Control) definidos en la arquitectura del Entregable 2 — el enunciado
de este laboratorio pide explícitamente "sin APIs, solo funciones" de
despliegue lineal/anillo; VLAN Allocator es el único sub-componente que
se necesita para que dos VMs en hosts distintos puedan verse por red.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .models import Slice, TipoTopologia


@dataclass
class VLANAllocator:
    """Reserva las VLAN de enlace (C-VLAN) y la S-VLAN de cada slice.

    Dos modos:

    * **Global** (``por_host=False``, el de siempre): una VLAN de enlace no se
      repite en todo el sistema. Es lo necesario sin QinQ (la VLAN de enlace
      viaja sola por el uplink) y en OpenStack (Neutron exige un
      segmentation_id único por physnet).
    * **Por host** (``por_host=True``, solo con QinQ en el clúster Linux): la
      misma VLAN se puede repetir en slices distintos mientras no coincidan en
      ningún servidor. Entre servidores la separa la S-VLAN de cada slice, y
      dentro de un servidor no hay choque porque cada br-int la ve una sola
      vez. Dentro de un mismo slice todas sus VLAN siguen siendo distintas:
      sus enlaces comparten la misma S-VLAN en ovs1, así que repetir una
      C-VLAN uniría dos enlaces del slice.

    Así el número de enlaces deja de estar limitado por el rango de VLAN en
    todo el clúster (hasta 4094 por servidor y por slice), que es lo que se
    busca con QinQ.
    """

    inicio: int = 3000
    fin: int = 3999
    # QinQ: una S-VLAN (etiqueta externa, 802.1ad) por slice. Es otro espacio
    # de etiquetas que las VLAN de enlace (C-VLAN), pero se toma de un rango
    # aparte para que en logs y en ovs1 no se confunda una con otra.
    inicio_servicio: int = 2000
    fin_servicio: int = 2999
    por_host: bool = False
    _reservas: dict[str, list[int]] = field(default_factory=dict)
    _servicio: dict[str, int] = field(default_factory=dict)
    # (slice_id, vlan) -> hosts donde se usa; None = sin ubicar (cuenta en todos)
    _hosts: dict[tuple[str, int], frozenset | None] = field(default_factory=dict)

    # -------------------------------------------------------- ocupación
    def _choca(self, vlan: int, slice_id: str, hosts: frozenset | None) -> bool:
        """True si ``vlan`` no se puede usar para un enlace de ``slice_id``
        en ``hosts``."""
        if vlan in self._reservas.get(slice_id, []):
            return True                                   # dentro del slice, nunca se repite
        for sid, vlans in self._reservas.items():
            if sid == slice_id or vlan not in vlans:
                continue
            if not self.por_host:
                return True
            otros = self._hosts.get((sid, vlan))
            if hosts is None or otros is None or hosts & otros:
                return True
        return False

    def _primera_libre(self, slice_id: str, hosts: frozenset | None) -> int:
        for vlan in range(self.inicio, self.fin + 1):
            if not self._choca(vlan, slice_id, hosts):
                return vlan
        raise RuntimeError("No quedan VLAN suficientes en el rango configurado")

    def _anotar(self, slice_id: str, vlan: int, hosts: frozenset | None) -> None:
        self._reservas.setdefault(slice_id, []).append(vlan)
        self._hosts[(slice_id, vlan)] = hosts if self.por_host else None

    def reservar(self, slice_id: str, cantidad: int,
                 hosts_por_enlace: list[frozenset | None] | None = None) -> list[int]:
        """Reserva ``cantidad`` VLAN para un slice. ``hosts_por_enlace`` (solo
        en modo por host): los servidores de cada enlace, en el mismo orden."""
        if slice_id in self._reservas:
            reservas = self._reservas[slice_id]
            if len(reservas) != cantidad:
                raise ValueError("El slice ya tiene una cantidad distinta de VLAN reservadas")
            return list(reservas)
        hosts_por_enlace = hosts_por_enlace or [None] * cantidad
        nuevas: list[int] = []
        try:
            for hosts in hosts_por_enlace[:cantidad]:
                vlan = self._primera_libre(slice_id, hosts)
                self._anotar(slice_id, vlan, hosts)
                nuevas.append(vlan)
        except RuntimeError:
            self.liberar(slice_id)                        # todo o nada
            raise
        return nuevas

    def liberar(self, slice_id: str) -> None:
        for vlan in self._reservas.pop(slice_id, []):
            self._hosts.pop((slice_id, vlan), None)
        self._servicio.pop(slice_id, None)

    def reservar_servicio(self, slice_id: str) -> int:
        """S-VLAN del slice (QinQ). Idempotente: un slice tiene una sola."""
        if slice_id in self._servicio:
            return self._servicio[slice_id]
        ocupadas = set(self._servicio.values())
        for vlan in range(self.inicio_servicio, self.fin_servicio + 1):
            if vlan not in ocupadas:
                self._servicio[slice_id] = vlan
                return vlan
        raise RuntimeError("No quedan S-VLAN (QinQ) libres en el rango configurado")

    def reservar_una(self, slice_id: str, hosts: frozenset | None = None) -> int:
        """Reserva UNA VLAN adicional para un slice que ya tiene algunas (o
        ninguna) reservadas, sin tocar las que ya tenía -- a diferencia de
        ``reservar()``, que exige declarar de antemano la cantidad total y
        exacta. La usa la edición en vivo de un slice ya ACTIVO (13-nov):
        agregar un enlace nuevo no debe forzar a recalcular ni revalidar las
        VLAN de los enlaces que no cambiaron."""
        nueva = self._primera_libre(slice_id, hosts)
        self._anotar(slice_id, nueva, hosts)
        return nueva

    def liberar_una(self, slice_id: str, vlan_id: int) -> None:
        """Libera una VLAN puntual de un slice, dejando intactas las demás
        que ese mismo slice tenga reservadas (edición en vivo: quitar un
        enlace sin liberar las VLAN de los enlaces que se quedan)."""
        if slice_id in self._reservas:
            self._reservas[slice_id] = [v for v in self._reservas[slice_id] if v != vlan_id]
            self._hosts.pop((slice_id, vlan_id), None)

    def restaurar(self, slice_id: str, vlans: list[int],
                  vlan_servicio: int | None = None,
                  hosts_por_vlan: dict[int, frozenset | None] | None = None) -> None:
        """Marca como ocupadas las VLAN de un slice ya desplegado (al reconstruir
        el estado desde el almacenamiento persistente), incluida su S-VLAN.
        ``hosts_por_vlan`` (modo por host): dónde usa el slice cada VLAN."""
        hosts_por_vlan = hosts_por_vlan or {}
        repetidas = sorted({v for v in vlans
                            if self._choca_con_otros(v, slice_id, hosts_por_vlan.get(v))})
        if repetidas:
            raise RuntimeError(f"VLAN ya reservadas por otro slice: {repetidas}")
        if vlan_servicio is not None:
            dueno = next((k for k, v in self._servicio.items()
                          if v == vlan_servicio and k != slice_id), None)
            if dueno is not None:
                raise RuntimeError(f"S-VLAN {vlan_servicio} ya reservada por el slice {dueno}")
            self._servicio[slice_id] = vlan_servicio
        self.liberar_vlans(slice_id)
        for vlan in dict.fromkeys(vlans):                  # sin duplicados (bus), en orden
            self._anotar(slice_id, vlan, hosts_por_vlan.get(vlan))

    def liberar_vlans(self, slice_id: str) -> None:
        """Suelta las VLAN de enlace de un slice, pero no su S-VLAN."""
        for vlan in self._reservas.pop(slice_id, []):
            self._hosts.pop((slice_id, vlan), None)

    def _choca_con_otros(self, vlan: int, slice_id: str, hosts: frozenset | None) -> bool:
        propias = self._reservas.pop(slice_id, None)       # se compara solo contra otros slices
        try:
            return self._choca(vlan, slice_id, hosts)
        finally:
            if propias is not None:
                self._reservas[slice_id] = propias


def hosts_de_enlace(slc: Slice, enlace) -> frozenset | None:
    """Servidores de los dos extremos de un enlace, o None si alguno no está ubicado."""
    nodos = {n.id: n for n in slc.nodos}
    hosts = [nodos[i].host_id if i in nodos else None for i in (enlace.nodo_origen, enlace.nodo_destino)]
    return None if None in hosts else frozenset(hosts)


def hosts_por_vlan(slc: Slice) -> dict[int, frozenset | None]:
    """Dónde usa el slice cada una de sus VLAN (para restaurar en modo por host).
    En bus toda la VLAN del slice se trata como global (None)."""
    out: dict[int, frozenset | None] = {}
    for e in slc.enlaces:
        if e.vlan_id is None:
            continue
        hs = None if slc.tipo_topologia == TipoTopologia.BUS else hosts_de_enlace(slc, e)
        if e.vlan_id in out:
            previo = out[e.vlan_id]
            hs = None if previo is None or hs is None else previo | hs
        out[e.vlan_id] = hs
    return out


def asignar_redes(slc: Slice, allocator: VLANAllocator) -> dict[str, str]:
    """
    Genera un nombre de red único y determinístico por cada enlace del
    slice, con una VLAN dedicada. Devuelve un diccionario
    enlace_id -> nombre_red, que luego se usa tanto para crear los
    bridges (Fase de creación) como para conectar cada VM a su
    interfaz correcta (Driver Linux).
    """
    redes: dict[str, str] = {}
    # QinQ: la etiqueta externa del slice (una para todos sus enlaces).
    slc.vlan_servicio = allocator.reservar_servicio(slc.id)

    if slc.tipo_topologia == TipoTopologia.BUS:
        # Un único dominio de difusión para todo el slice: UNA sola VLAN,
        # no una por enlace. Todos los pares de la cadena (ver
        # topology_manager._figura_a_pares) comparten el mismo nombre_red.
        vlan_id = allocator.reservar(slc.id, 1)[0]
        nombre_red = f"br-{slc.id}-bus-vlan{vlan_id}"
        for enlace in slc.enlaces:
            enlace.nombre_red = nombre_red
            enlace.vlan_id = vlan_id
            redes[enlace.id] = nombre_red
        return redes

    vlans = allocator.reservar(slc.id, len(slc.enlaces),
                               [hosts_de_enlace(slc, e) for e in slc.enlaces])
    for i, (enlace, vlan_id) in enumerate(zip(slc.enlaces, vlans)):
        nombre_red = f"br-{slc.id}-{i}-vlan{vlan_id}"
        enlace.nombre_red = nombre_red
        enlace.vlan_id = vlan_id
        redes[enlace.id] = nombre_red
    return redes


def redes_por_nodo(slc: Slice) -> dict[str, list[str]]:
    """
    Para cada nodo, devuelve la lista de nombres de red a los que debe
    conectarse (un nodo puede participar en 1 o 2 enlaces, según si es
    extremo o intermedio de la topología lineal, o siempre 2 en anillo).
    Esto es lo que el Driver Linux usa para saber cuántas interfaces
    crear por VM y a qué bridge conectar cada una.
    """
    resultado: dict[str, list[str]] = {n.id: [] for n in slc.nodos}
    for enlace in slc.enlaces:
        if enlace.nombre_red is None:
            raise RuntimeError(
                "Los enlaces deben tener red asignada antes de calcular "
                "las interfaces por nodo — llama primero a asignar_redes()."
            )
        # En un bus, varios pares de la cadena comparten el mismo nombre_red
        # (ver asignar_redes); sin el chequeo, un nodo intermedio quedaría
        # con DOS interfaces repetidas sobre la misma red en vez de una sola.
        if enlace.nombre_red not in resultado[enlace.nodo_origen]:
            resultado[enlace.nodo_origen].append(enlace.nombre_red)
        if enlace.nombre_red not in resultado[enlace.nodo_destino]:
            resultado[enlace.nodo_destino].append(enlace.nombre_red)
    return resultado
