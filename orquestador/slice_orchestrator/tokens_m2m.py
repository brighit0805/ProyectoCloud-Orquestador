
"""Tokens de autenticacion Machine-to-Machine (R1C)."""

import hashlib
import hmac
import json
import os
import time
import binascii

from .control_acceso import (
    ErrorAcceso,
    CredencialesInvalidas,
    _b64u_encode,
    _b64u_decode,
)

TTL_M2M = 900


def _secreto_m2m():
    secreto = os.environ.get("ORQ_M2M_SECRET")

    if not secreto:
        raise ErrorAcceso("Falta configurar ORQ_M2M_SECRET")

    if secreto == os.environ.get("ORQ_API_SECRET"):
        raise ErrorAcceso("El secreto M2M debe ser independiente")

    return secreto


def generar_token_m2m(client_id, ttl_seg=TTL_M2M):
    secreto = _secreto_m2m()

    header = _b64u_encode(json.dumps({
        "alg": "HS256",
        "typ": "JWT"
    }).encode())

    payload = _b64u_encode(json.dumps({
        "sub": client_id,
        "tipo": "service_account",
        "iat": int(time.time()),
        "exp": int(time.time()) + ttl_seg
    }).encode())

    firma = hmac.new(
        secreto.encode(),
        f"{header}.{payload}".encode(),
        hashlib.sha256
    ).digest()

    return f"{header}.{payload}.{_b64u_encode(firma)}"


def verificar_token_m2m(token):
    secreto = _secreto_m2m()

    try:
        header, payload, firma = token.split(".")

        esperada = hmac.new(
            secreto.encode(),
            f"{header}.{payload}".encode(),
            hashlib.sha256
        ).digest()

        if not hmac.compare_digest(
            _b64u_decode(firma), esperada
        ):
            raise CredencialesInvalidas("Firma M2M invalida")

        cabecera = json.loads(_b64u_decode(header))
        datos = json.loads(_b64u_decode(payload))

        if not isinstance(cabecera, dict):
            raise CredencialesInvalidas("Cabecera invalida")

        if cabecera.get("alg") != "HS256":
            raise CredencialesInvalidas("Algoritmo invalido")

        if not isinstance(datos, dict):
            raise CredencialesInvalidas("Contenido invalido")

        if datos.get("tipo") != "service_account":
            raise CredencialesInvalidas("Tipo de token invalido")

        if type(datos.get("exp")) is not int:
            raise CredencialesInvalidas("Expiracion invalida")

        if datos["exp"] <= time.time():
            raise CredencialesInvalidas("Token M2M expirado")

        if not isinstance(datos.get("sub"), str) or not datos["sub"]:
            raise CredencialesInvalidas("Identidad invalida")

        return {
            "client_id": datos["sub"],
            "tipo": "service_account"
        }

    except (ValueError, TypeError, AttributeError, binascii.Error):
        raise CredencialesInvalidas(
            "Token M2M con formato invalido"
        ) from None
