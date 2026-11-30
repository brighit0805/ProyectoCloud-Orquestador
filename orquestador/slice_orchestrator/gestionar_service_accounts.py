"""CLI administrativo de Service Accounts para R1C."""

import argparse
import json
import sys

from .service_accounts import GestorServiceAccounts
from .control_acceso import ErrorAcceso

PERMISOS_VALIDOS = (
    "identidad:leer",
    "infraestructura:leer",
    "vm:leer",
)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Administracion de Service Accounts M2M"
    )

    parser.add_argument("--archivo", default=None)

    sub = parser.add_subparsers(
        dest="comando", required=True
    )

    crear = sub.add_parser("crear")
    crear.add_argument("client_id")
    crear.add_argument(
        "--permisos",
        nargs="+",
        choices=PERMISOS_VALIDOS,
        required=True
    )

    sub.add_parser("listar")

    revocar = sub.add_parser("revocar")
    revocar.add_argument("client_id")

    args = parser.parse_args(argv)
    gestor = GestorServiceAccounts(args.archivo)

    try:
        if args.comando == "crear":
            secret = gestor.crear(
                args.client_id, args.permisos
            )
            print("Service Account creada correctamente")
            print("Client ID:", args.client_id)
            print("Client Secret:", secret)
            print("Guarde el secreto de forma segura.")

        elif args.comando == "listar":
            print(json.dumps(
                gestor.listar(), indent=2
            ))

        elif args.comando == "revocar":
            gestor.revocar(args.client_id)
            print("Service Account revocada correctamente")

        return 0

    except (ErrorAcceso, OSError) as exc:
        print("Error:", exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
