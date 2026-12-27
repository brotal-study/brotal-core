#!/usr/bin/env python3
"""Script administrativo para activar o extender Plan Plus manualmente desde el dia 1.

Uso:
  python backend/scripts/grant_plus.py --email estudiante@uni.cl --days 30 --reason manual
  python backend/scripts/grant_plus.py --email estudiante@uni.cl --days 30 --reason transfer_cl --amount-clp 5990 --external-id transfer:2026-12-26:001
  python backend/scripts/grant_plus.py --user-id <supabase-uuid> --days 14 --reason beta_tester
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import uuid
from collections.abc import Sequence
from pathlib import Path

_BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from app.cloud.billing import (
    BillingError,
    find_user_by_email,
    find_user_by_id,
    grant_plus_days,
)
from app.cloud.quota import format_utc_iso, utc_now
from app.db.database import _connect, init_db

_SLUG_RE = re.compile(r"[^a-z0-9_-]+")


def _sanitize_reason(reason: str) -> str:
    cleaned = _SLUG_RE.sub("_", (reason or "manual").strip().lower()).strip("_")
    return cleaned or "manual"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Activa o extiende Plan Plus de forma idempotente para un usuario de Brotal Cloud."
    )
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--email", help="Correo registrado del usuario en tabla users.")
    target.add_argument("--user-id", help="ID exacto (UUID/sub) del usuario en tabla users.")
    parser.add_argument(
        "--days",
        type=int,
        default=30,
        help="Cantidad de dias de Plan Plus a acreditar (default: 30).",
    )
    parser.add_argument(
        "--reason",
        default="manual",
        help="Motivo/tipo de activacion (ej: manual, beta_tester, transfer_cl, support).",
    )
    parser.add_argument(
        "--amount-clp",
        type=int,
        default=0,
        help="Monto recibido en CLP para auditoria (default: 0).",
    )
    parser.add_argument(
        "--external-id",
        default="",
        help=(
            "Clave externa unica para garantizar idempotencia si re-ejecutas el comando "
            "(si se omite, se genera una clave unica manual:...)."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Muestra el usuario encontrado sin modificar la base de datos.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Imprime el resultado en formato JSON.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.days <= 0:
        print("Error: --days debe ser mayor a 0.", file=sys.stderr)
        return 1
    if args.amount_clp < 0:
        print("Error: --amount-clp no puede ser negativo.", file=sys.stderr)
        return 1

    init_db()
    conn = _connect()
    try:
        user = (
            find_user_by_email(conn, args.email)
            if args.email
            else find_user_by_id(conn, args.user_id)
        )
        if user is None:
            ident = args.email or args.user_id
            print(
                f"Error: usuario no encontrado ({ident}). "
                "El estudiante debe haber iniciado sesion al menos una vez en Brotal Cloud.",
                file=sys.stderr,
            )
            return 1

        reason_slug = _sanitize_reason(args.reason)
        now = utc_now()
        external_id = (args.external_id or "").strip() or (
            f"manual:{reason_slug}:{user['id']}:{now.strftime('%Y%m%dT%H%M%SZ')}_{uuid.uuid4().hex[:8]}"
        )

        if args.dry_run:
            preview = {
                "dry_run": True,
                "user_id": user["id"],
                "email": user["email"],
                "current_plan": user["plan"],
                "current_plan_expires_at": user["plan_expires_at"],
                "days_to_grant": args.days,
                "kind": reason_slug,
                "amount_clp": args.amount_clp,
                "external_id": external_id,
                "evaluated_at": format_utc_iso(now),
            }
            if args.as_json:
                print(json.dumps(preview, ensure_ascii=False, indent=2))
            else:
                print(
                    f"[DRY-RUN] Usuario {user['id']} ({user['email']}) | "
                    f"plan actual={user['plan']} (vence={user['plan_expires_at']}) | "
                    f"+{args.days} dias | reason={reason_slug} | external_id={external_id}"
                )
            return 0

        result = grant_plus_days(
            conn,
            user_id=str(user["id"]),
            days=args.days,
            provider="manual",
            external_id=external_id,
            kind=reason_slug,
            amount_clp=args.amount_clp,
            raw_status="approved",
            now=now,
        )

        if args.as_json:
            print(json.dumps(result.model_dump(), ensure_ascii=False, indent=2))
        elif result.already_processed:
            print(
                f"[IDEMPOTENTE] external_id='{result.external_id}' ya fue procesado anteriormente "
                f"para {user['email'] or result.user_id}. Plan actual: {result.plan} "
                f"(vence: {result.plan_expires_at})."
            )
        else:
            print(
                f"[OK] Plan Plus activado para {user['email'] or result.user_id} (id={result.user_id}): "
                f"+{result.days_granted} dias | vence={result.plan_expires_at} | "
                f"limite semanal={result.weekly_units_limit} u | external_id={result.external_id}"
            )
        return 0
    except (BillingError, ValueError, RuntimeError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
