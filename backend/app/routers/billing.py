"""Router de billing y webhooks de pago para Brotal Cloud (/api/v1/billing/*, /api/v1/webhooks/*)."""
from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict

from app.cloud.auth import CurrentUserDep
from app.cloud.billing import (
    BillingConfigError,
    BillingUserNotFoundError,
    CheckoutSession,
    PaymentProviderError,
    WebhookProcessResult,
    WebhookSignatureError,
    get_billing_provider,
    process_mercadopago_webhook,
)
from app.config import is_cloud_mode
from app.db.adapter import DbConnection
from app.db.database import get_conn

router = APIRouter(tags=["billing"])

DbConn = Annotated[DbConnection, Depends(get_conn)]


class CheckoutRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["pass_30d"] = "pass_30d"
    provider: Literal["mercadopago"] = "mercadopago"


@router.post("/billing/checkout", response_model=CheckoutSession)
def create_billing_checkout(
    current_user: CurrentUserDep,
    body: Annotated[CheckoutRequest | None, Body()] = None,
) -> CheckoutSession:
    """Crea una preferencia de pago unico (Pase Plus 30 dias) en Mercado Pago Checkout Pro."""
    if not is_cloud_mode():
        raise HTTPException(
            status_code=403,
            detail="Billing endpoints are only available in cloud mode.",
        )

    req = body or CheckoutRequest()
    try:
        provider = get_billing_provider(req.provider)
        return provider.create_checkout(user=current_user, kind=req.kind)
    except BillingConfigError as exc:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "BILLING_NOT_CONFIGURED",
                "message": "El checkout automático todavía no está habilitado en este entorno.",
                "reason": str(exc),
            },
        ) from exc
    except PaymentProviderError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/webhooks/mercadopago", response_model=WebhookProcessResult)
async def mercadopago_webhook(
    request: Request,
    conn: DbConn,
) -> WebhookProcessResult:
    """Recibe notificaciones de Mercado Pago, verifica firma HMAC y acredita Plus idempotentemente."""
    if not is_cloud_mode():
        raise HTTPException(
            status_code=403,
            detail="Billing webhooks are only available in cloud mode.",
        )

    raw_body = await request.body()
    headers = {k: v for k, v in request.headers.items()}
    query_params = {k: v for k, v in request.query_params.items()}

    try:
        return process_mercadopago_webhook(
            conn,
            headers=headers,
            query_params=query_params,
            raw_body=raw_body,
        )
    except WebhookSignatureError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    except BillingConfigError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except BillingUserNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PaymentProviderError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
