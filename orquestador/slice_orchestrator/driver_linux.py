"""Driver Linux explícito para simulación o ejecución con libvirt.

La simulación es el modo predeterminado y nunca cambia por sí sola a modo
real. Esto evita tocar accidentalmente los servidores por el solo hecho de
tener instalado ``libvirt-python``.

Qué hace en modo REAL al crear una VM:
  1. deriva su disco QCOW2 de la imagen base (backing file);
  2. arma la «semilla» cloud-init (IPs, usuario) y la sube al pool como un
     CD-ROM virtual;
  3. define el dominio con una MAC fija por interfaz y lo arranca.
Al eliminarla borra el dominio, su disco derivado y su semilla; la imagen
base se conserva.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import json
import logging
import os
import shutil
import subprocess
import tempfile
import time

from .models import Host

logger = logging.getLogger("driver_linux")


class ModoDriver(str, Enum):
    SIMULADO = "simulado"
    REAL = "real"


class DriverLinuxError(Exception):
    pass


@dataclass
class DriverLinux:
    modo: ModoDriver = ModoDriver.SIMULADO
    bridge_provider: str = "br-provider"
    bridges_por_host: dict[str, str] = field(default_factory=dict)
    pool_almacenamiento: str = "default"
    reintentos_conexion: int = 3
    espera_reintento_s: float = 2.0
    redes_simuladas: set[tuple[str, str]] = field(default_factory=set)
    vms_simuladas: set[tuple[str, str]] = field(default_factory=set)
    # (host_uri, nombre_vm, nombre_red) -> (vlan_id, mac) de cada interfaz
    # agregada en vivo (conectar_interfaz/desconectar_interfaz, 13-nov). Se
    # guarda también en modo REAL porque libvirt exige la MISMA definición
    # de interfaz (mac/vlan/bridge) para poder desconectarla después.
    interfaces_conectadas: dict[tuple[str, str, str], tuple[int | None, str | None]] = field(
        default_factory=dict)
    semillas_simuladas: dict[tuple[str, str], dict[str, str]] = field(default_factory=dict)
    historial: list[tuple[str, str, str]] = field(default_factory=list)
    fallar_en_operacion: int | None = None
    fallas_consecutivas: int = 1          # cuántas operaciones seguidas fallan (simulación)
    repo_imagenes: str = "imagenes"       # carpeta con las imágenes base (en quien orquesta)
    estado_imagenes_path: str | None = None   # JSON con las copias que creó el orquestador
    imagenes_simuladas: set[tuple[str, str]] = field(default_factory=set)
    vm_imagen_simulada: dict[tuple[str, str], str] = field(default_factory=dict)
    _creadas_memoria: set[tuple[str, str]] = field(default_factory=set)
    _numero_operacion: int = 0
    # Inventario de hosts reales que este driver sabe consultar por libvirt
    # (hallazgo del 13-nov: antes no existía -- el CLI nunca podía activar el
    # modo REAL porque nada sabía CUÁLES eran los workers ni cómo conectarse).
    # Solo se usa en modo REAL; en modo SIMULADO queda vacío sin efecto.
    hosts_conocidos: list[Host] = field(default_factory=list)
    # Con QinQ, cada br-int ve una VLAN de enlace una sola vez aunque otro
    # slice la use en otro servidor (ver network_manager.VLANAllocator).
    admite_vlan_por_host = True
    # Último reporte de aplicar_control_broadcast (R5): comandos por host y errores.
    ultimo_control_broadcast: dict | None = None
    # MTU de las interfaces de enlace de las VMs. Con QinQ cada trama lleva dos
    # etiquetas (8 bytes) y el uplink solo tolera una de más: se baja el MTU
    # de la VM (1496) para que un paquete de 1500 no se descarte en silencio.
    mtu_enlaces: int | None = None

    # ------------------------------------------------------------ utilidades
    def _registrar(self, accion: str, host_uri: str, recurso: str) -> None:
        self._numero_operacion += 1
        n = self._numero_operacion
        if (self.fallar_en_operacion is not None
                and self.fallar_en_operacion <= n < self.fallar_en_operacion + self.fallas_consecutivas):
            raise DriverLinuxError(f"Falla simulada en {accion} de {recurso}")
        self.historial.append((accion, host_uri, recurso))

    def _bridge_para(self, host_uri: str) -> str:
        """Devuelve el bridge OVS correspondiente al worker."""
        return self.bridges_por_host.get(host_uri, self.bridge_provider)

    def _libvirt(self):
        if self.modo != ModoDriver.REAL:
            return None
        try:
            import libvirt  # type: ignore
        except ImportError as exc:
            raise DriverLinuxError(
                "El modo real requiere libvirt-python; use modo simulado para las pruebas locales"
            ) from exc
        return libvirt

    def _conectar(self, uri: str):
        """Abre la conexión libvirt con reintentos: un SSH que se corta una vez
        no debe tumbar todo el despliegue."""
        libvirt = self._libvirt()
        ultimo: Exception | None = None
        for intento in range(1, self.reintentos_conexion + 1):
            try:
                conn = libvirt.open(uri)
                if conn is not None:
                    return conn
            except Exception as exc:       # noqa: BLE001
                ultimo = exc
            logger.warning("Conexión a %s falló (intento %d/%d): %s",
                           uri, intento, self.reintentos_conexion, ultimo)
            time.sleep(self.espera_reintento_s)
        raise DriverLinuxError(f"No se pudo conectar a {uri}: {ultimo}")

    # ----------------------------------------------------------------- redes
    def crear_red(self, host_uri: str, nombre_red: str, vlan_id: int) -> str:
        self._registrar("crear_red", host_uri, nombre_red)
        if self.modo == ModoDriver.SIMULADO:
            self.redes_simuladas.add((host_uri, nombre_red))
            logger.info("[SIMULADO] crear_red host=%s red=%s vlan=%s", host_uri, nombre_red, vlan_id)
            return nombre_red

        # La VLAN se aplica en cada interfaz de VM sobre el bridge OVS del
        # worker; no hay nada más que crear en el host.
        logger.info("[REAL] red lógica %s usa el bridge del worker, VLAN %s", nombre_red, vlan_id)
        return nombre_red

    def eliminar_red(self, host_uri: str, nombre_red: str) -> None:
        self._registrar("eliminar_red", host_uri, nombre_red)
        if self.modo == ModoDriver.SIMULADO:
            self.redes_simuladas.discard((host_uri, nombre_red))
            logger.info("[SIMULADO] eliminar_red host=%s red=%s", host_uri, nombre_red)

    # ------------------------------------------------------------------ XML
    @staticmethod
    def _interfaz_xml(vlan: int | None, mac: str | None, bridge: str,
                      mtu: int | None = None) -> str:
        """XML libvirt de una interfaz de red sobre el bridge OVS del
        worker. Factorizado (13-nov) para que lo use tanto la definición
        inicial de la VM (``_xml_vm``) como conectar/desconectar_interfaz en
        caliente -- libvirt exige la MISMA definición para poder
        desconectar después una interfaz que se conectó así."""
        etiqueta = f"<vlan><tag id='{vlan}'/></vlan>" if vlan is not None else ""
        m = f"<mac address='{mac}'/>" if mac else ""
        t = f"<mtu size='{mtu}'/>" if mtu else ""
        return (f"<interface type='bridge'>{m}<source bridge='{bridge}'/>"
                f"<virtualport type='openvswitch'/>{etiqueta}"
                f"<model type='virtio'/>{t}</interface>")

    def _xml_vm(self, nombre_vm: str, vcpu: int, ram_mb: int,
                volumen: str, redes: list[tuple[str, int]],
                bridge: str | None = None,
                macs: list[str] | None = None,
                semilla: str | None = None,
                acceso_vlan: int | None = None,
                con_acceso: bool = False,
                mac_acceso: str | None = None,
                red_libvirt: str | None = None) -> str:
        bridge = bridge or self.bridge_provider

        def itf(vlan: int | None, mac: str | None, mtu: int | None = None) -> str:
            return self._interfaz_xml(vlan, mac, bridge, mtu)

        macs = macs or []
        interfaces = [itf(vlan_id, macs[i] if i < len(macs) else None, self.mtu_enlaces)
                      for i, (_, vlan_id) in enumerate(redes)]
        if con_acceso:
            if red_libvirt:      # NAT de libvirt (red 'default'): salida a Internet sin tocar el headnode
                m = f"<mac address='{mac_acceso}'/>" if mac_acceso else ""
                interfaces.append(f"<interface type='network'>{m}<source network='{red_libvirt}'/>"
                                  f"<model type='virtio'/></interface>")
            else:
                interfaces.append(itf(acceso_vlan, mac_acceso))
        cdrom = ""
        if semilla:
            cdrom = (f"<disk type='file' device='cdrom'><driver name='qemu' type='raw'/>"
                     f"<source file='{semilla}'/><target dev='hdc' bus='ide'/><readonly/></disk>")
        return f"""<domain type='kvm'>
          <name>{nombre_vm}</name>
          <memory unit='MiB'>{ram_mb}</memory>
          <vcpu>{vcpu}</vcpu>
          <os><type arch='x86_64'>hvm</type></os>
          <devices>
            <disk type='file' device='disk'>
              <driver name='qemu' type='qcow2'/>
              <source file='{volumen}'/>
              <target dev='vda' bus='virtio'/>
            </disk>
            {cdrom}
            {''.join(interfaces)}
            <serial type='pty'><target port='0'/></serial><console type='pty'><target type='serial' port='0'/></console><graphics type='vnc' port='-1' autoport='yes'/>
          </devices>
        </domain>"""

    # --------------------------------------------------------------- discos
    def _crear_volumen(self, conn, nombre_vm: str, disco_gb: float, imagen: str) -> str:
        pool = conn.storagePoolLookupByName(self.pool_almacenamiento)
        pool.refresh(0)
        nombre_volumen = f"{nombre_vm}.qcow2"
        try:
            return pool.storageVolLookupByName(nombre_volumen).path()
        except Exception:
            pass
        try:
            base = pool.storageVolLookupByName(imagen)
        except Exception as exc:
            raise DriverLinuxError(
                f"La imagen base '{imagen}' no existe en el pool '{self.pool_almacenamiento}'"
            ) from exc
        capacidad_bytes = int(disco_gb * 1024 ** 3)
        xml = f"""<volume>
          <name>{nombre_volumen}</name>
          <capacity unit='bytes'>{capacidad_bytes}</capacity>
          <target><format type='qcow2'/></target>
          <backingStore><path>{base.path()}</path><format type='qcow2'/></backingStore>
        </volume>"""
        return pool.createXML(xml, 0).path()

    @staticmethod
    def construir_iso_semilla(archivos: dict[str, str]) -> bytes:
        """Empaqueta user-data / meta-data / network-config en una ISO cloud-init
        (volumen «cidata»). Usa cloud-localds o genisoimage, lo que haya."""
        with tempfile.TemporaryDirectory() as tmp:
            for nombre, texto in archivos.items():
                with open(os.path.join(tmp, nombre), "w") as f:
                    f.write(texto)
            iso = os.path.join(tmp, "seed.iso")
            if shutil.which("cloud-localds"):
                cmd = ["cloud-localds"]
                if "network-config" in archivos:
                    cmd += [f"--network-config={os.path.join(tmp, 'network-config')}"]
                cmd += [iso, os.path.join(tmp, "user-data"), os.path.join(tmp, "meta-data")]
            else:
                herramienta = shutil.which("genisoimage") or shutil.which("mkisofs")
                if herramienta is None:
                    raise DriverLinuxError(
                        "Falta cloud-localds o genisoimage para crear la semilla. "
                        "Instale: sudo apt install -y cloud-image-utils")
                cmd = [herramienta, "-output", iso, "-volid", "cidata", "-joliet", "-rock"] + \
                      [os.path.join(tmp, n) for n in archivos]
            r = subprocess.run(cmd, capture_output=True, text=True)
            if r.returncode != 0:
                raise DriverLinuxError(f"No se pudo crear la ISO de semilla: {r.stderr.strip()}")
            with open(iso, "rb") as f:
                return f.read()

    def _subir_semilla(self, conn, nombre_vm: str, contenido: bytes) -> str:
        """Sube la ISO al pool de libvirt (sin necesitar sudo en el worker)."""
        pool = conn.storagePoolLookupByName(self.pool_almacenamiento)
        nombre = f"seed-{nombre_vm}.iso"
        try:
            pool.storageVolLookupByName(nombre).delete(0)      # regenerar siempre
        except Exception:
            pass
        xml = (f"<volume><name>{nombre}</name><capacity unit='bytes'>{len(contenido)}</capacity>"
               f"<target><format type='raw'/></target></volume>")
        vol = pool.createXML(xml, 0)
        flujo = conn.newStream(0)
        vol.upload(flujo, 0, len(contenido), 0)
        flujo.send(contenido)
        flujo.finish()
        return vol.path()

    # ------------------------------------------------------------------- VMs
    def crear_vm(self, host_uri: str, nombre_vm: str, vcpu: int, ram_mb: int,
                 disco_gb: float, imagen: str, redes: list[tuple[str, int]],
                 macs: list[str] | None = None,
                 semilla: dict[str, str] | None = None,
                 acceso: dict | None = None) -> str:
        """``macs``: una MAC por entrada de ``redes``. ``semilla``: archivos
        cloud-init. ``acceso``: {"vlan": int|None, "mac": str} si la VM lleva
        una interfaz extra hacia el headnode (salida a Internet)."""
        self._registrar("crear_vm", host_uri, nombre_vm)
        if self.modo == ModoDriver.SIMULADO:
            self.vms_simuladas.add((host_uri, nombre_vm))
            self.vm_imagen_simulada[(host_uri, nombre_vm)] = imagen
            if semilla is not None:
                self.semillas_simuladas[(host_uri, nombre_vm)] = semilla
            logger.info("[SIMULADO] crear_vm host=%s vm=%s redes=%s", host_uri, nombre_vm, redes)
            return nombre_vm

        libvirt = self._libvirt()
        conn = self._conectar(host_uri)
        try:
            try:
                dom = conn.lookupByName(nombre_vm)
                if not dom.isActive():
                    dom.create()
                return nombre_vm
            except libvirt.libvirtError:
                pass
            volumen = self._crear_volumen(conn, nombre_vm, disco_gb, imagen)
            ruta_semilla = None
            if semilla:
                ruta_semilla = self._subir_semilla(conn, nombre_vm, self.construir_iso_semilla(semilla))
            dom = conn.defineXML(self._xml_vm(
                nombre_vm, vcpu, ram_mb, volumen, redes, self._bridge_para(host_uri),
                macs=macs, semilla=ruta_semilla,
                acceso_vlan=(acceso or {}).get("vlan"), con_acceso=acceso is not None,
                mac_acceso=(acceso or {}).get("mac"),
                red_libvirt=(acceso or {}).get("red_libvirt")))
            dom.create()
            return nombre_vm
        finally:
            conn.close()

    def eliminar_vm(self, host_uri: str, nombre_vm: str) -> None:
        self._registrar("eliminar_vm", host_uri, nombre_vm)
        if self.modo == ModoDriver.SIMULADO:
            self.vms_simuladas.discard((host_uri, nombre_vm))
            self.vm_imagen_simulada.pop((host_uri, nombre_vm), None)
            self.semillas_simuladas.pop((host_uri, nombre_vm), None)
            logger.info("[SIMULADO] eliminar_vm host=%s vm=%s", host_uri, nombre_vm)
            return

        libvirt = self._libvirt()
        conn = self._conectar(host_uri)
        try:
            try:
                dom = conn.lookupByName(nombre_vm)
            except libvirt.libvirtError:
                dom = None
            if dom is not None:
                if dom.isActive():
                    dom.destroy()
                dom.undefine()
            pool = conn.storagePoolLookupByName(self.pool_almacenamiento)
            for vol in (f"{nombre_vm}.qcow2", f"seed-{nombre_vm}.iso"):
                try:
                    pool.storageVolLookupByName(vol).delete(0)
                except libvirt.libvirtError:
                    pass          # ya no existe: la operación es idempotente
        finally:
            conn.close()

    # ------------------------------------------------- SSH entrante (R5)
    @staticmethod
    def _usuario_y_host(host_uri: str) -> tuple[str, str]:
        """'qemu+ssh://ubuntu@192.168.201.1/system' -> ('ubuntu', '192.168.201.1')."""
        sin_esquema = host_uri.split("://", 1)[-1]
        autoridad = sin_esquema.split("/", 1)[0]
        usuario, _, host = autoridad.partition("@")
        if not host:
            raise DriverLinuxError(f"host_uri sin usuario@host: {host_uri!r}")
        return usuario, host

    def _ejecutar_remoto(self, host_uri: str, comando: str) -> None:
        """Corre ``comando`` por SSH real en el worker (no libvirt: iptables no
        tiene API en libvirt). Falla ruidosamente salvo que el propio comando
        ya sea idempotente (se arma así en los llamadores)."""
        usuario, host = self._usuario_y_host(host_uri)
        self._ejecutar_ssh(f"{usuario}@{host}", comando)

    @staticmethod
    def _ejecutar_ssh(destino: str, comando: str, timeout_s: int = 120) -> None:
        # timeout_s en 120s (antes 60s): encontrado en vivo el 26-nov que el
        # servidor puede tardar más de 60s en responder por SSH justo cuando
        # está ocupado arrancando/copiando el disco de una VM al mismo tiempo
        # (coincidencia de carga, no un comando lento: los mismos comandos,
        # probados a mano con el servidor libre, tardan <1s). El comando
        # remoto siempre terminaba bien solo que el cliente local se rendía
        # antes de tiempo -- este colchón evita que un pico de carga puntual
        # dispare el timeout antes de que el servidor alcance a responder.
        r = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                            destino, comando],
                           capture_output=True, text=True, timeout=timeout_s)
        if r.returncode != 0:
            raise DriverLinuxError(
                f"No se pudo ejecutar en {destino}: {comando!r} -> rc={r.returncode} "
                f"stderr={r.stderr.strip()}")

    @staticmethod
    def _ejecutar_con_auto_reversion(destino: str, cmds: list[str], cmds_revertir: list[str],
                                      espera_revertir_s: int = 30) -> None:
        """Red de seguridad para comandos que pueden cortar la conexión de
        gestión (p. ej. cambiar el modo VLAN del puerto uplink): equivalente
        a lo que hace ``netplan try`` para la red del sistema operativo, pero
        aplicado a comandos OVS sueltos.

        Encontrado en vivo el 26-nov: si uno de estos comandos deja mal
        configurado el puerto (o simplemente la sesión SSH que los aplica se
        corta a mitad de camino por cualquier otro motivo), antes esto dejaba
        el servidor inalcanzable para siempre -- había que entrar por consola
        local a arreglarlo a mano. Con esto, un vigía en segundo plano en el
        PROPIO servidor (no en el cliente SSH, que puede perder la conexión)
        revierte solo si no se confirma a tiempo:

          1. Se lanza en background (``disown``, stdin/stdout/stderr
             redirigidos para no depender de esta sesión SSH) un vigía que
             espera ``espera_revertir_s`` segundos y, si no encuentra el
             archivo marcador, corre ``cmds_revertir``.
          2. Se corren los comandos reales.
          3. Si terminan bien, se crea el archivo marcador -- el vigía lo ve
             y no revierte nada.

        Si la sesión SSH se corta ANTES del paso 3 (el escenario que nos
        pasó), el marcador nunca se crea y el vigía revierte solo, sin
        depender de que nadie vuelva a conectarse."""
        if not cmds_revertir:
            # Nada que revertir (p. ej. sin uplink configurado): corre tal cual.
            DriverLinux._ejecutar_ssh(destino, " && ".join(cmds))
            return
        marcador = f"/tmp/.orq_ctrlbcast_ok_{os.getpid()}_{int(time.time())}"
        revertir = " ; ".join(cmds_revertir)
        vigia = (f"(sleep {espera_revertir_s}; "
                 f"if [ ! -f {marcador} ]; then {revertir}; fi; "
                 f"rm -f {marcador}) "
                 f"</dev/null >/tmp/.orq_ctrlbcast_revertir.log 2>&1 & disown")
        real = " && ".join(cmds)
        comando = f"{vigia}; {real} && touch {marcador}"
        DriverLinux._ejecutar_ssh(destino, comando)

    # --------------------------------------------- control de broadcast (R5)
    def aplicar_control_broadcast(self, plan, cfg, uri_por_host: dict[str, str]) -> dict:
        """Deja los bridges OVS (y ovs1, si está configurado) en el estado del
        plan de ``control_broadcast``: poda de VLANs en uplinks y storm control
        por puerto de VM. Se llama con el plan COMPLETO tras cada cambio, así
        que es idempotente.

        Es de mejor esfuerzo: si un servidor falla, se reporta y se sigue con
        los demás; nunca revierte un slice ya desplegado por esto."""
        from .control_broadcast import (comandos_host, comandos_revertir_host,
                                         comandos_revertir_switch, comandos_switch)

        reporte: dict = {"hosts": {}, "switch": None, "errores": []}
        hosts = sorted(set(plan.vlans_por_host) | set(cfg.bridge_por_host))
        for host in hosts:
            cmds = comandos_host(host, plan, cfg)
            if not cmds:
                continue
            uri = uri_por_host.get(host)
            self.historial.append(("control_broadcast", uri or host, host))
            reporte["hosts"][host] = cmds
            if self.modo == ModoDriver.SIMULADO:
                logger.info("[SIMULADO] control_broadcast %s: %d comandos", host, len(cmds))
                continue
            try:
                if uri is None:
                    raise DriverLinuxError(f"sin URI conocida para {host}")
                usuario, destino_host = self._usuario_y_host(uri)
                self._ejecutar_con_auto_reversion(
                    f"{usuario}@{destino_host}", cmds, comandos_revertir_host(host, cfg))
            except DriverLinuxError as exc:
                logger.warning("Control de broadcast no aplicado en %s: %s", host, exc)
                reporte["errores"].append(f"{host}: {exc}")
        cmds = comandos_switch(plan, cfg)
        if cmds:
            reporte["switch"] = cmds
            self.historial.append(("control_broadcast", cfg.switch.destino_ssh, "switch"))
            if self.modo == ModoDriver.REAL:
                try:
                    revertir_por_host = comandos_revertir_switch(cfg)
                    revertir = [c for cs in revertir_por_host.values() for c in cs]
                    self._ejecutar_con_auto_reversion(cfg.switch.destino_ssh, cmds, revertir)
                except DriverLinuxError as exc:
                    logger.warning("Poda de VLANs en el switch no aplicada: %s", exc)
                    reporte["errores"].append(f"switch: {exc}")
        self.ultimo_control_broadcast = reporte
        return reporte

    def configurar_ssh_entrante(self, host_uri: str, red_libvirt: str, mac_acceso: str,
                                 puerto_externo: int, intentos: int = 10,
                                 espera_s: float = 2.0) -> str:
        """Publica el puerto 22 de la VM (identificada por la MAC de su NIC de
        acceso) en ``puerto_externo`` del worker, vía DNAT. Devuelve la IP que
        la VM recibió por DHCP en la red NAT de libvirt.

        Idempotente: usa -C (check) antes de -A (append) en ambas reglas, así
        que puede llamarse de nuevo sin duplicar reglas."""
        self._registrar("configurar_ssh_entrante", host_uri, f"{mac_acceso}:{puerto_externo}")
        if self.modo == ModoDriver.SIMULADO:
            logger.info("[SIMULADO] configurar_ssh_entrante host=%s mac=%s puerto=%d",
                       host_uri, mac_acceso, puerto_externo)
            return "0.0.0.0"

        conn = self._conectar(host_uri)
        try:
            red = conn.networkLookupByName(red_libvirt)
            ip_vm: str | None = None
            for _ in range(max(1, intentos)):
                for lease in red.DHCPLeases():
                    if lease.get("mac", "").lower() == mac_acceso.lower():
                        ip_vm = lease.get("ipaddr")
                        break
                if ip_vm:
                    break
                time.sleep(espera_s)
            if not ip_vm:
                raise DriverLinuxError(
                    f"La VM con MAC {mac_acceso} no tiene (todavía) IP por DHCP en "
                    f"la red '{red_libvirt}' -- no se pudo publicar el puerto SSH")
        finally:
            conn.close()

        # Hallazgo 18-nov-2026: antes esto se mandaba como 'sudo sh -c "iptables ..."',
        # lo que hace que sudo autorice el comando "sh" (no "iptables") -- un
        # NOPASSWD en sudoers para /usr/sbin/iptables NUNCA matchea eso, porque
        # el binario que sudo ve es sh, con iptables como argumento interno de
        # sh. Confirmado en vivo contra el clúster real: con el NOPASSWD puesto
        # para iptables, seguía pidiendo terminal para la contraseña. Se cambia
        # a invocar 'sudo iptables ...' directo (sin sh -c envolviendo el sudo);
        # el '||'/'&&' de arriba lo sigue evaluando el shell de login remoto
        # (vía el propio comando de ssh), que no necesita privilegios.
        nat = (f"sudo iptables -t nat -C PREROUTING -p tcp --dport {puerto_externo} "
               f"-j DNAT --to-destination {ip_vm}:22 2>/dev/null || "
               f"sudo iptables -t nat -A PREROUTING -p tcp --dport {puerto_externo} "
               f"-j DNAT --to-destination {ip_vm}:22")
        # Hallazgo 18-nov-2026 (segunda ronda, mismo despliegue de prueba):
        # agregar la regla ACCEPT al FINAL de FORWARD (-A) no basta -- libvirt
        # genera sus propias cadenas (LIBVIRT_FWX/FWI/FWO) y las engancha en
        # FORWARD ANTES de donde -A agrega la nuestra. LIBVIRT_FWI en particular
        # sólo deja pasar tráfico RELATED,ESTABLISHED hacia la red NAT y
        # rechaza (REJECT icmp-port-unreachable) cualquier paquete NUEVO --
        # exactamente el caso de una conexión SSH entrante. Confirmado en vivo:
        # con la regla en -A, 'ssh -p <puerto> ...' daba "Connection refused"
        # aunque la propia VM sí tenía sshd arriba (ssh directo a su IP interna
        # funcionaba). Se cambia a insertar al INICIO de FORWARD (-I FORWARD 1)
        # para que nuestra regla se evalúe antes que la de libvirt.
        fwd = (f"sudo iptables -C FORWARD -p tcp -d {ip_vm} --dport 22 -j ACCEPT 2>/dev/null || "
               f"sudo iptables -I FORWARD 1 -p tcp -d {ip_vm} --dport 22 -j ACCEPT")
        self._ejecutar_remoto(host_uri, f"{nat} && {fwd}")
        logger.info("SSH entrante: worker %s puerto %d -> %s:22", host_uri, puerto_externo, ip_vm)
        return ip_vm

    def eliminar_ssh_entrante(self, host_uri: str, puerto_externo: int, ip_vm: str | None) -> None:
        """Inversa de ``configurar_ssh_entrante``. Idempotente: si la regla ya
        no existe (p. ej. la VM nunca llegó a tener IP), no falla."""
        self._registrar("eliminar_ssh_entrante", host_uri, str(puerto_externo))
        if self.modo == ModoDriver.SIMULADO or not ip_vm:
            return
        # Mismo fix que configurar_ssh_entrante: sudo directo sobre iptables,
        # no envuelto en 'sh -c'.
        nat = (f"sudo iptables -t nat -D PREROUTING -p tcp --dport {puerto_externo} "
               f"-j DNAT --to-destination {ip_vm}:22 2>/dev/null; true")
        fwd = f"sudo iptables -D FORWARD -p tcp -d {ip_vm} --dport 22 -j ACCEPT 2>/dev/null; true"
        try:
            self._ejecutar_remoto(host_uri, f"{nat}; {fwd}")
        except DriverLinuxError as exc:
            logger.warning("No se pudo limpiar la regla SSH entrante (se ignora): %s", exc)

    # ------------------------------------------ edición en vivo (13-nov)
    def conectar_interfaz(self, host_uri: str, nombre_vm: str, nombre_red: str,
                          vlan_id: int, mac: str | None = None, ip: str | None = None) -> None:
        """Agrega una interfaz a una VM YA CORRIENDO, sin recrearla (edición
        en vivo de un slice ACTIVO). ``nombre_red`` debe existir de antemano
        (``crear_red()``). ``ip`` no se usa aquí: a diferencia de OpenStack
        (donde la IP se fija en el puerto de Neutron), en libvirt la IP la
        configura la propia VM (cloud-init/DHCP), no la interfaz de red."""
        self._registrar("conectar_interfaz", host_uri, f"{nombre_vm}:{nombre_red}")
        clave = (host_uri, nombre_vm, nombre_red)
        if self.modo == ModoDriver.SIMULADO:
            self.interfaces_conectadas[clave] = (vlan_id, mac)
            logger.info("[SIMULADO] conectar_interfaz vm=%s red=%s vlan=%s", nombre_vm, nombre_red, vlan_id)
            return

        libvirt = self._libvirt()
        conn = self._conectar(host_uri)
        try:
            dom = conn.lookupByName(nombre_vm)
            xml = self._interfaz_xml(vlan_id, mac, self._bridge_para(host_uri), self.mtu_enlaces)
            try:
                dom.attachDeviceFlags(xml, libvirt.VIR_DOMAIN_AFFECT_LIVE | libvirt.VIR_DOMAIN_AFFECT_CONFIG)
            except libvirt.libvirtError as exc:
                if "does not support hotplugging" in str(exc) or "hotplug" in str(exc).lower():
                    logger.warning("Hotplug no soportado para %s en %s; "
                                   "fallback: apagar → agregar interfaz → reiniciar",
                                   nombre_vm, host_uri)
                    # 1) Añadir la interfaz a la config persistente (offline)
                    dom.attachDeviceFlags(xml, libvirt.VIR_DOMAIN_AFFECT_CONFIG)
                    # 2) Apagar la VM
                    if dom.isActive():
                        dom.destroy()
                    # 3) Reiniciar la VM (con la nueva interfaz ya en su config)
                    dom.create()
                    logger.info("VM %s reiniciada con la nueva interfaz (fallback hotplug)", nombre_vm)
                else:
                    raise
            self.interfaces_conectadas[clave] = (vlan_id, mac)
        finally:
            conn.close()

    def desconectar_interfaz(self, host_uri: str, nombre_vm: str, nombre_red: str) -> None:
        """Inversa de ``conectar_interfaz``. Idempotente: no falla si la
        interfaz (o la VM) ya no existen."""
        self._registrar("desconectar_interfaz", host_uri, f"{nombre_vm}:{nombre_red}")
        clave = (host_uri, nombre_vm, nombre_red)
        if self.modo == ModoDriver.SIMULADO:
            self.interfaces_conectadas.pop(clave, None)
            logger.info("[SIMULADO] desconectar_interfaz vm=%s red=%s", nombre_vm, nombre_red)
            return

        vlan_id, mac = self.interfaces_conectadas.get(clave, (None, None))
        libvirt = self._libvirt()
        conn = self._conectar(host_uri)
        try:
            try:
                dom = conn.lookupByName(nombre_vm)
            except libvirt.libvirtError:
                return      # la VM ya no existe: nada que desconectar
            xml = self._interfaz_xml(vlan_id, mac, self._bridge_para(host_uri), self.mtu_enlaces)
            try:
                dom.detachDeviceFlags(xml, libvirt.VIR_DOMAIN_AFFECT_LIVE | libvirt.VIR_DOMAIN_AFFECT_CONFIG)
            except libvirt.libvirtError:
                pass        # ya estaba desconectada: operación idempotente
            self.interfaces_conectadas.pop(clave, None)
        finally:
            conn.close()

    # ------------------------------------------------- imágenes base (R2)
    # El orquestador copia la imagen base a un worker solo si hace falta y la
    # borra cuando ya ninguna VM de ese worker depende de ella («borrado
    # inteligente»). Solo borra las copias que ÉL creó, nunca las que ya
    # estaban en el worker.

    def _leer_creadas(self) -> set[tuple[str, str]]:
        if self.estado_imagenes_path and os.path.exists(self.estado_imagenes_path):
            with open(self.estado_imagenes_path) as f:
                return {(h, i) for h, i in json.load(f)}
        return set(self._creadas_memoria)

    def _guardar_creadas(self, creadas: set[tuple[str, str]]) -> None:
        self._creadas_memoria = set(creadas)
        if self.estado_imagenes_path:
            with open(self.estado_imagenes_path, "w") as f:
                json.dump(sorted(creadas), f)

    def asegurar_imagen(self, host_uri: str, imagen: str) -> bool:
        """Garantiza que la imagen base exista en el worker. Devuelve True si
        la tuvo que copiar, False si ya estaba. Idempotente."""
        if self.modo == ModoDriver.SIMULADO:
            if (host_uri, imagen) in self.imagenes_simuladas:
                return False
            self.imagenes_simuladas.add((host_uri, imagen))
            self._guardar_creadas(self._leer_creadas() | {(host_uri, imagen)})
            logger.info("[SIMULADO] copiar imagen %s a %s", imagen, host_uri)
            return True

        libvirt = self._libvirt()
        conn = self._conectar(host_uri)
        try:
            pool = conn.storagePoolLookupByName(self.pool_almacenamiento)
            pool.refresh(0)
            try:
                pool.storageVolLookupByName(imagen)
                return False
            except libvirt.libvirtError:
                pass
            origen = os.path.join(self.repo_imagenes, imagen)
            if not os.path.isfile(origen):
                raise DriverLinuxError(f"No existe la imagen base '{origen}' para copiarla al worker")
            tam = os.path.getsize(origen)
            capacidad = max(tam, self._tamano_virtual(origen))
            xml = (f"<volume><name>{imagen}</name><capacity unit='bytes'>{capacidad}</capacity>"
                   f"<target><format type='qcow2'/></target></volume>")
            vol = pool.createXML(xml, 0)
            flujo = conn.newStream(0)
            vol.upload(flujo, 0, tam, 0)
            with open(origen, "rb") as f:
                flujo.sendAll(lambda st, nbytes, fd: fd.read(nbytes), f)
            flujo.finish()
            self._guardar_creadas(self._leer_creadas() | {(host_uri, imagen)})
            logger.info("[REAL] imagen %s copiada a %s (%d bytes)", imagen, host_uri, tam)
            return True
        finally:
            conn.close()

    @staticmethod
    def _tamano_virtual(ruta: str) -> int:
        """Tamaño virtual del disco según qemu-img (0 si no está disponible)."""
        if not shutil.which("qemu-img"):
            return 0
        r = subprocess.run(["qemu-img", "info", "--output=json", ruta],
                           capture_output=True, text=True)
        try:
            return int(json.loads(r.stdout)["virtual-size"])
        except Exception:      # noqa: BLE001
            return 0

    def imagenes_disponibles(self) -> set[str] | None:
        """Nombres de las imágenes base que hay en ``repo_imagenes`` (de donde
        ``asegurar_imagen`` las copia a cada worker). None en modo SIMULADO:
        ahí no se sabe ni importa, cualquier imagen del catálogo sirve."""
        if self.modo != ModoDriver.REAL:
            return None
        try:
            return {f for f in os.listdir(self.repo_imagenes)
                    if f.endswith((".qcow2", ".img")) and os.path.isfile(os.path.join(self.repo_imagenes, f))}
        except OSError:
            return set()

    def subir_imagen(self, nombre: str, ruta) -> str:
        """Deja la imagen importada en ``repo_imagenes`` con su nombre, que es
        de donde ``asegurar_imagen`` la copia a los workers al desplegar.
        Devuelve la ruta en el repositorio si la copió el orquestador, o ""
        si ya estaba ahí (así ``borrar_imagen`` nunca borra una imagen que
        no puso él)."""
        destino = os.path.join(self.repo_imagenes, nombre)
        if os.path.abspath(str(ruta)) == os.path.abspath(destino) or os.path.isfile(destino):
            return ""
        os.makedirs(self.repo_imagenes, exist_ok=True)
        shutil.copyfile(str(ruta), destino)
        logger.info("[REAL] imagen %s copiada al repositorio %s", nombre, self.repo_imagenes)
        return destino

    def borrar_imagen(self, nombre: str, imagen_id: str | None = None) -> bool:
        """Quita del repositorio la copia que dejó ``subir_imagen`` (solo esa)."""
        if not imagen_id or os.path.basename(imagen_id) != nombre or not os.path.isfile(imagen_id):
            return False
        os.remove(imagen_id)
        logger.info("[REAL] imagen %s borrada del repositorio", nombre)
        return True

    def liberar_imagen_si_huerfana(self, host_uri: str, imagen: str) -> bool:
        """Borra la copia de la imagen base en el worker SI la creó el
        orquestador y NINGUNA VM de ese worker depende ya de ella.
        Devuelve True si la borró."""
        creadas = self._leer_creadas()
        if (host_uri, imagen) not in creadas:
            return False

        if self.modo == ModoDriver.SIMULADO:
            if any(h == host_uri and img == imagen for (h, _), img in self.vm_imagen_simulada.items()):
                return False
            self.imagenes_simuladas.discard((host_uri, imagen))
            self._guardar_creadas(creadas - {(host_uri, imagen)})
            logger.info("[SIMULADO] borrar imagen huérfana %s en %s", imagen, host_uri)
            return True

        import xml.etree.ElementTree as ET
        libvirt = self._libvirt()
        conn = self._conectar(host_uri)
        try:
            pool = conn.storagePoolLookupByName(self.pool_almacenamiento)
            pool.refresh(0)
            try:
                base = pool.storageVolLookupByName(imagen)
            except libvirt.libvirtError:
                self._guardar_creadas(creadas - {(host_uri, imagen)})
                return False
            ruta_base = base.path()
            for vol in pool.listAllVolumes():
                if vol.name() == imagen:
                    continue
                for ruta in ET.fromstring(vol.XMLDesc(0)).iter("path"):
                    if ruta.text == ruta_base:
                        return False          # una VM todavía depende de la base
            base.delete(0)
            self._guardar_creadas(creadas - {(host_uri, imagen)})
            logger.info("[REAL] imagen base %s eliminada de %s (ya sin VMs que la usen)", imagen, host_uri)
            return True
        finally:
            conn.close()

    # ----------------------------------------------------- monitoreo (Lab 7)
    def descubrir_hosts(self) -> list[Host]:
        """Lee cuántos vCPU/RAM están REALMENTE en uso en cada host de
        ``hosts_conocidos``, sumando TODOS los dominios activos de libvirt
        (no solo los que creó este orquestador -- así el ResourceMonitor ve
        lo mismo que vería un administrador con 'virsh list').

        Hallazgo del 13-nov: este método no existía. El ResourceMonitor lo
        necesita (ver scheduler.ProveedorEstado) y, al no encontrarlo,
        fallaba en silencio y el Scheduler usaba el inventario interno del
        orquestador en vez de leer libvirt de verdad -- por eso las pruebas
        con --driver linux hasta hoy habían sido simulación, no validación
        real, aunque el mensaje de error no era obvio.

        En modo SIMULADO no hay nada externo que leer -- se avisa con un
        error claro en vez de devolver números inventados; el
        ResourceMonitor ya sabe caer de vuelta al inventario interno ante
        cualquier excepción (ver scheduler.ResourceMonitor.refrescar)."""
        if self.modo == ModoDriver.SIMULADO:
            raise DriverLinuxError(
                "descubrir_hosts() solo lee estado real vía libvirt; en modo SIMULADO "
                "no hay nada externo que leer (el monitor usa el inventario interno)")
        libvirt = self._libvirt()
        resultado: list[Host] = []
        for host in self.hosts_conocidos:
            try:
                conn = self._conectar(host.uri_libvirt)
            except Exception as exc:       # noqa: BLE001
                # Un host caído o con IP mal puesta no debe impedir ver ni usar
                # los demás: queda INACTIVO (el scheduler no lo elige).
                logger.warning("No se pudo leer el host %s (%s): queda inactivo", host.id, exc)
                resultado.append(Host(
                    id=host.id, nombre=host.nombre, uri_libvirt=host.uri_libvirt,
                    capacidad_vcpu=host.capacidad_vcpu, capacidad_ram_mb=host.capacidad_ram_mb,
                    zona_disponibilidad=host.zona_disponibilidad,
                    capacidad_disco_gb=host.capacidad_disco_gb, activo=False,
                    overcommit_vcpu=host.overcommit_vcpu, overcommit_ram=host.overcommit_ram))
                continue
            try:
                # RAM física REAL del servidor (libvirt: getInfo()[1], en MB). Antes se
                # usaba un número fijo (32768) y el scheduler creía tener 8 veces la RAM
                # que existe. Si el dato no se puede leer, se conserva el configurado.
                capacidad_ram_mb = host.capacidad_ram_mb
                try:
                    ram_fisica = int(conn.getInfo()[1])
                    if ram_fisica > 0:
                        capacidad_ram_mb = ram_fisica
                except Exception as exc:    # noqa: BLE001
                    logger.warning("No se pudo leer la RAM física de %s (%s); se usa la configurada",
                                   host.id, exc)
                vcpu_usados = 0
                ram_usados_mb = 0
                for dom_id in conn.listDomainsID():
                    try:
                        dom = conn.lookupByID(dom_id)
                        _estado, _maxmem_kb, memoria_kb, vcpus, _cputime = dom.info()
                    except libvirt.libvirtError:
                        continue    # el dominio desapareció entre listar y leer: se ignora
                    vcpu_usados += vcpus
                    ram_usados_mb += memoria_kb // 1024
            finally:
                conn.close()
            resultado.append(Host(
                id=host.id, nombre=host.nombre, uri_libvirt=host.uri_libvirt,
                capacidad_vcpu=host.capacidad_vcpu, capacidad_ram_mb=capacidad_ram_mb,
                zona_disponibilidad=host.zona_disponibilidad,
                vcpu_usados=vcpu_usados, ram_usados_mb=ram_usados_mb,
                capacidad_disco_gb=host.capacidad_disco_gb,
                activo=host.activo,
                overcommit_vcpu=host.overcommit_vcpu, overcommit_ram=host.overcommit_ram,
            ))
        return resultado

    # ------------------------------------------- reconciliación (Lab 7, 23-nov)
    def verificar_vm(self, host_uri: str, nombre_vm: str) -> str:
        """Consulta el estado REAL de la VM en libvirt (D) Monitoreo /
        DeploymentVerifier-Reconciler, ver monitor_reconciliador.py).

        A diferencia de DriverOpenStack, DriverLinux no necesita esto para
        confirmar una creación recién hecha (crear_vm() es síncrona: no
        retorna hasta que la VM existe o lanza excepción). Pero el
        reconciliador lo necesita igual para una pasada POSTERIOR sobre
        slices ya desplegados, por si una VM se cayó o la borraron por
        fuera del orquestador (p. ej. directo con 'virsh destroy').

        Devuelve "ACTIVE" si el dominio existe y está corriendo, "SHUTOFF"
        si existe pero está apagado, y "ERROR" si ya no existe -- mismos
        valores que usa DriverOpenStack.verificar_vm(), para que el
        reconciliador trate ambos drivers igual.

        En modo SIMULADO no hay libvirt real: se responde con el registro
        interno (self.vms_simuladas) en vez de levantar una excepción, para
        que el reconciliador se pueda probar y demostrar sin clúster real."""
        if self.modo == ModoDriver.SIMULADO:
            return "ACTIVE" if (host_uri, nombre_vm) in self.vms_simuladas else "ERROR"
        libvirt = self._libvirt()
        conn = self._conectar(host_uri)
        try:
            try:
                dom = conn.lookupByName(nombre_vm)
            except libvirt.libvirtError:
                return "ERROR"
            return "ACTIVE" if dom.isActive() else "SHUTOFF"
        finally:
            conn.close()
