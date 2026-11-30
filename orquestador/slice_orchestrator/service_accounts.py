
"""Gestion de cuentas de servicio para R1C - M2M."""

from __future__ import annotations

import json
import os
import secrets
from pathlib import Path

from .control_acceso import (
    ErrorAcceso,
    CredencialesInvalidas,
    PermisoInsuficiente,
    hash_password,
    verificar_password,
)


class GestorServiceAccounts:

    def __init__(self, ruta=None):
        self._ruta = Path(
            ruta or os.environ.get(
                "ORQ_SERVICE_ACCOUNTS",
                "service_accounts.json"
            )
        )

    def _cargar(self):
        if not self._ruta.exists():
            return {}

        with open(self._ruta, "r", encoding="utf-8") as f:
            return json.load(f)

    def _guardar(self, datos):
        tmp = self._ruta.with_suffix(".json.tmp")

        fd = os.open(
            str(tmp),
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            0o600
        )

        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(datos, f, indent=2)

            tmp.replace(self._ruta)

        finally:
            if tmp.exists():
                tmp.unlink()

    def crear(self, client_id, permisos):
        datos = self._cargar()

        if not isinstance(client_id, str) or not client_id.strip():
            raise ErrorAcceso("Client ID invalido")

        if client_id in datos:
            raise ErrorAcceso("La cuenta ya existe")

        if not isinstance(permisos, list) or not permisos:
            raise ErrorAcceso("Debe indicar permisos")

        if not all(
            isinstance(p, str) and p.strip()
            for p in permisos
        ):
            raise ErrorAcceso("Permisos invalidos")

        client_secret = secrets.token_urlsafe(32)
        sal, hash_secret = hash_password(client_secret)

        datos[client_id] = {
            "sal": sal,
            "hash": hash_secret,
            "permisos": sorted(set(permisos)),
            "activo": True,
        }

        self._guardar(datos)

        return client_secret

    def autenticar(self, client_id, client_secret):
        if not isinstance(client_id, str) or not isinstance(client_secret, str):
            raise CredencialesInvalidas("Credenciales M2M invalidas")

        cuenta = self._cargar().get(client_id)

        sal = cuenta["sal"] if cuenta else "00" * 16
        hash_secret = cuenta["hash"] if cuenta else "00" * 32

        valido = verificar_password(
            client_secret, sal, hash_secret
        )

        if not cuenta or not valido or not cuenta["activo"]:
            raise CredencialesInvalidas(
                "Credenciales M2M invalidas"
            )

        return {
            "client_id": client_id,
            "permisos": cuenta["permisos"]
        }

    def listar(self):
        return [
            {
                "client_id": client_id,
                "permisos": cuenta["permisos"],
                "activo": cuenta["activo"]
            }
            for client_id, cuenta in self._cargar().items()
        ]

    def revocar(self, client_id):
        datos = self._cargar()

        if client_id not in datos:
            raise ErrorAcceso("La cuenta no existe")

        datos[client_id]["activo"] = False
        self._guardar(datos)

    def exigir_permiso(self, client_id, permiso):
        cuenta = self._cargar().get(client_id)

        if not cuenta or not cuenta["activo"]:
            raise CredencialesInvalidas(
                "Cuenta inexistente o revocada"
            )

        if permiso not in cuenta["permisos"]:
            raise PermisoInsuficiente(
                f"Permiso requerido: {permiso}"
            )
