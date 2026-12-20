import asyncio
import logging
import uuid
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
from fastapi import HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.schemas import MerchantQrPaymentCreate, PaymentTraceCustomer, PaymentTraceEntry, TransactionCreate, TransactionListItem, TransactionPage, TransactionTrace
from app.dao.repositories import (
    ExternalCallbackAttemptDAO, ExternalPaymentRequestDAO, IntegrationRequestLogDAO, LimitDAO, OrderDAO,
    ProjectDAO, ProviderDAO, ProviderRequestAttemptDAO, TransactionDAO,
    TransactionEventDAO, UserDAO,
)
from app.db.models import ExternalPaymentRequest, LimitPeriod, ProviderRequestAttempt, Transaction, TransactionEvent, TransactionState
from app.payments.adapters.base import RetryableProviderError
from app.payments.adapters.base import CreatePaymentRequest, ProviderPayment
from app.payments.registry import registry
from app.core.request_timing import request_started_at
from app.services.policies import OperationalPolicyService
from app.services.routing import MOSCOW, RoutingService, start_of_day, start_of_week
from app.services.external_platform import ExternalPlatformService

LIMIT_COUNTED_STATES = (TransactionState.created, TransactionState.pending, TransactionState.processing, TransactionState.succeeded)
logger = logging.getLogger(__name__)
VALID_TRANSITIONS: dict[TransactionState, set[TransactionState]] = {
    TransactionState.created: {TransactionState.pending, TransactionState.processing, TransactionState.failed, TransactionState.cancelled},
    TransactionState.pending: {TransactionState.processing, TransactionState.succeeded, TransactionState.failed, TransactionState.cancelled},
    TransactionState.processing: {TransactionState.succeeded, TransactionState.failed, TransactionState.cancelled},
    TransactionState.succeeded: {TransactionState.refunded},
    TransactionState.failed: set(),
    TransactionState.cancelled: set(),
    TransactionState.refunded: set(),
}
TERMINAL_STATES = frozenset({
    TransactionState.succeeded,
    TransactionState.failed,
    TransactionState.cancelled,
    TransactionState.refunded,
})


def is_sbp_qr_unavailable(provider_payment: ProviderPayment) -> bool:
    """Whether the provider could not supply the required direct NSPK QR URL.

    Adapters normally return this condition as ``failed``.  Keep the routing
    safeguard independent of that status too: a provider response with this
    error must never leave the route accepting requests in a tight retry loop.
    """
    error = (provider_payment.payload or {}).get("error")
    return isinstance(error, dict) and error.get("code") == "sbp_qr_unavailable"


def period_start(period: LimitPeriod, now: datetime) -> datetime:
    if period == LimitPeriod.daily:
        return start_of_day(now)
    if period == LimitPeriod.weekly:
        return start_of_week(now)
    if period == LimitPeriod.monthly:
        return now.astimezone(MOSCOW).replace(day=1, hour=0, minute=0, second=0, microsecond=0).astimezone(UTC)
    return datetime(1970, 1, 1, tzinfo=UTC)


async def assert_limits(session: AsyncSession, payload: TransactionCreate) -> None:
    """Called while the project is locked, serializing competing limit reservations."""
    limits = await LimitDAO.list_for_scope(session, payload.project_id, payload.direction, payload.currency.upper())
    now = datetime.now(UTC)
    for limit in limits:
        used = await TransactionDAO.amount_used(
            session, payload.project_id, payload.direction, payload.currency.upper(), period_start(limit.period, now), LIMIT_COUNTED_STATES,
        )
        if used + payload.amount > limit.amount:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail={
                    "code": "limit_exceeded",
                    "period": limit.period.value,
                    "limit": str(limit.amount),
                    "used": str(used),
                    "requested": str(payload.amount),
                },
            )


async def append_event(
    session: AsyncSession,
    transaction: Transaction,
    event_type: str,
    state: TransactionState,
    *,
    actor: str = "system",
    payload: dict | None = None,
) -> None:
    previous = transaction.state
    transaction.state = state
    await TransactionEventDAO.append(session, TransactionEvent(
        transaction_id=transaction.id,
        event_type=event_type,
        previous_state=previous if event_type != "transaction.created" else None,
        state=state,
        actor=actor,
        payload=payload or {},
    ))


async def _persist_external_create_failure(
    session: AsyncSession, transaction: Transaction, reference: str, error: str, http_status: int | None = None,
) -> Transaction:
    """Keep failed partner attempts visible and cool down the selected route."""
    transaction.external_id = reference
    transaction.payment_url = None
    transaction.raw_provider_payload = {
        "error": {"code": "provider_create_failed", "message": error, "http_status": http_status},
    }
    await append_event(
        session, transaction, "provider.create_failed", TransactionState.failed,
        actor="provider", payload={"message": error, "http_status": http_status},
    )
    await RoutingService.schedule_post_terminal_cooldown(
        session, transaction.project_id, transaction.provider_id, datetime.now(UTC),
    )
    return transaction


async def create_transaction(session: AsyncSession, payload: TransactionCreate, idempotency_key: str) -> Transaction:
    started = request_started_at.get() or time.perf_counter()
    # Project row lock makes calculate-and-reserve limits safe under concurrent requests.
    project = await ProjectDAO.get_for_update(session, payload.project_id)
    if not project or not project.is_active:
        raise HTTPException(status_code=404, detail="Active project not found")

    existing = await TransactionDAO.get_by_idempotency(session, payload.project_id, idempotency_key)
    if existing:
        if (existing.amount != payload.amount or existing.currency.upper() != payload.currency.upper()
                or existing.user_id != payload.user_id or existing.direction != payload.direction):
            raise HTTPException(409, "Idempotency-Key is already used for a different payment")
        return existing

    payload.currency = payload.currency.upper()
    provider = await RoutingService.resolve_provider(session, payload.project_id, payload.amount, payload.provider_code)
    await OperationalPolicyService.assert_allows(session, payload)
    await assert_limits(session, payload)
    transaction = Transaction(
        project_id=payload.project_id,
        user_id=payload.user_id,
        provider_id=provider.id,
        idempotency_key=idempotency_key,
        direction=payload.direction,
        amount=payload.amount,
        currency=payload.currency,
        description=payload.description,
        extra=payload.extra,
        state=TransactionState.created,
    )
    await TransactionDAO.create(session, transaction)
    await append_event(session, transaction, "transaction.created", TransactionState.created, payload={"amount": str(payload.amount), "currency": payload.currency})

    adapter = registry.get(provider.adapter_type, {**provider.settings, **provider.credentials_encrypted})
    customer_email = None
    if payload.user_id:
        customer = await UserDAO.get(session, payload.user_id)
        if not customer:
            raise HTTPException(status_code=404, detail="User not found")
        customer_email = customer.email
    if getattr(adapter, "requires_customer_email", False) and not customer_email:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="This payment provider requires an email on the selected user",
        )
    reference = str(transaction.id)
    try:
        reference_factory = getattr(adapter, "payment_reference", None)
        if reference_factory:
            reference = reference_factory(idempotency_key, payload.extra)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    request = CreatePaymentRequest(reference=reference, amount=payload.amount, currency=payload.currency,
                                   direction=payload.direction, description=payload.description, extra=payload.extra,
                                   customer_email=customer_email)
    try:
        validator = getattr(adapter, "validate_payment_request", None)
        if validator:
            validator(request)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    max_attempts = max(1, min(int(provider.settings.get("max_attempts", 3)), 8))
    provider_started = time.perf_counter()
    for attempt in range(1, max_attempts + 1):
        try:
            provider_payment = await adapter.create_payment(request)
            provider_error = (provider_payment.payload or {}).get("error")
            sbp_status = ((provider_payment.payload or {}).get("sbp") or {}).get("status_code")
            provider_error_message = provider_error.get("message") if isinstance(provider_error, dict) else None
            await ProviderRequestAttemptDAO.append(session, ProviderRequestAttempt(
                transaction_id=transaction.id,
                operation="create_payment",
                attempt=attempt,
                outcome="error" if provider_error else "success",
                request_payload={
                    "reference": request.reference,
                    "amount": str(request.amount),
                    "currency": request.currency,
                    "hold_time_seconds": request.extra.get("hold_time_seconds"),
                },
                response_payload=provider_payment.payload,
                http_status=sbp_status or 201,
                error=provider_error_message,
            ))
            break
        except RetryableProviderError as exc:
            await ProviderRequestAttemptDAO.append(session, ProviderRequestAttempt(transaction_id=transaction.id, operation="create_payment", attempt=attempt, outcome="retryable_error" if exc.retryable else "error", request_payload={"reference": request.reference}, response_payload=None, http_status=exc.status_code, error=str(exc)))
            if attempt == max_attempts or not exc.retryable:
                logger.warning("Payment provider create failed for %s after %s attempts (retryable=%s): %s", idempotency_key, attempt, exc.retryable, exc)
                if payload.extra.get("_persist_provider_failure") or payload.extra.get("_signed_external_api"):
                    return await _persist_external_create_failure(
                        session, transaction, request.reference, str(exc), exc.status_code,
                    )
                raise HTTPException(status_code=503 if exc.retryable else 502,
                                    detail="Payment provider unavailable after retries" if exc.retryable else "Payment provider rejected the request") from exc
            await asyncio.sleep(min(2 ** (attempt - 1), 4))
        except httpx.HTTPStatusError as exc:
            # A 4xx is a rejected provider request (credentials, Shop ID or
            # request schema), not an unhandled panel error.  Preserve it in
            # the trace and give the operator an actionable API response.
            await ProviderRequestAttemptDAO.append(session, ProviderRequestAttempt(
                transaction_id=transaction.id, operation="create_payment", attempt=attempt, outcome="error",
                request_payload={"reference": request.reference}, response_payload={"body": exc.response.text[:1000]},
                http_status=exc.response.status_code, error=f"HTTP {exc.response.status_code}",
            ))
            logger.warning(
                "Payment provider create rejected for %s with HTTP %s",
                idempotency_key, exc.response.status_code,
            )
            if payload.extra.get("_persist_provider_failure") or payload.extra.get("_signed_external_api"):
                return await _persist_external_create_failure(
                    session, transaction, request.reference, f"HTTP {exc.response.status_code}", exc.response.status_code,
                )
            raise HTTPException(status_code=502, detail="Payment provider rejected the create request") from exc
    transaction.external_id = provider_payment.external_id
    transaction.payment_url = (provider_payment.payload or {}).get("payment_url")
    if transaction.payment_url and transaction.payment_url.startswith("https://qr.nspk.ru/"):
        transaction.qr_acquisition_ms = max(0, round((time.perf_counter() - started) * 1000))
        timings = dict((provider_payment.payload or {}).get("timings_ms") or {})
        timings["panel_before_provider_ms"] = max(0, round((provider_started - started) * 1000))
        timings["provider_total_ms"] = max(0, round((time.perf_counter() - provider_started) * 1000))
        transaction.extra = {**(transaction.extra or {}), "_qr_timings_ms": timings}
        transaction.extra["_qr_source"] = (provider_payment.payload or {}).get("qr_source")
    transaction.raw_provider_payload = provider_payment.payload
    transaction.settled_amount = provider_payment.settled_amount
    transaction.fee_amount = provider_payment.fee_amount
    await append_event(session, transaction, "provider.payment_created", provider_payment.state, payload=provider_payment.payload)
    # Some providers reject a payment immediately instead of first creating a
    # pending one.  That is a terminal result too, so it must start the same
    # route pause as a terminal status received later via webhook or polling.
    # An unavailable NSPK QR link gets the same protection even if a provider
    # incorrectly labels its response as pending.
    if provider_payment.state in TERMINAL_STATES or is_sbp_qr_unavailable(provider_payment):
        await RoutingService.schedule_post_terminal_cooldown(
            session, transaction.project_id, transaction.provider_id, datetime.now(UTC),
        )
    return transaction


async def apply_provider_update(session: AsyncSession, transaction: Transaction, payment: ProviderPayment) -> Transaction:
    if payment.state != transaction.state and payment.state not in VALID_TRANSITIONS[transaction.state]:
        raise HTTPException(status_code=409, detail=f"Invalid state change: {transaction.state.value} -> {payment.state.value}")
    transaction.raw_provider_payload = payment.payload
    transaction.settled_amount = payment.settled_amount or transaction.settled_amount
    transaction.fee_amount = payment.fee_amount
    if payment.state != transaction.state:
        await append_event(session, transaction, "provider.status_changed", payment.state, payload=payment.payload)
        if payment.state in TERMINAL_STATES:
            await RoutingService.schedule_post_terminal_cooldown(
                session, transaction.project_id, transaction.provider_id, datetime.now(UTC),
            )
    return transaction


class PaymentService:
    """Application service. It owns payment rules; DAOs only perform persistence."""

    @staticmethod
    def _merchant_qr_transaction_payload(
        project_id, buyer_id, payload: MerchantQrPaymentCreate, *, direct_qr: bool = True, signed_external_api: bool = False,
    ) -> TransactionCreate:
        """Translate the merchant contract into the internal payment command."""
        extra = {
            "merchant_transaction_id": payload.merchant_transaction_id,
            "merchant_webhook_url": payload.webhook_url,
            "website_url": payload.return_url,
            "auto_amount_step": payload.auto_amount_step,
            "auto_amount_limit": payload.auto_amount_limit,
            "hold_time_seconds": payload.hold_time_seconds,
            "currency_rate": str(payload.currency_rate) if payload.currency_rate is not None else None,
        }
        if direct_qr:
            extra["_require_direct_qr"] = True
        if direct_qr or signed_external_api:
            extra["_persist_provider_failure"] = True
        if signed_external_api:
            extra["_signed_external_api"] = True
        return TransactionCreate(
            project_id=project_id,
            user_id=buyer_id,
            amount=payload.amount,
            currency=payload.currency,
            description=payload.description or f"QR payment {payload.merchant_transaction_id}",
            extra=extra,
        )

    @staticmethod
    async def create(session: AsyncSession, payload: TransactionCreate, idempotency_key: str) -> Transaction:
        async with session.begin():
            transaction = await create_transaction(session, payload, idempotency_key)
        await session.refresh(transaction)
        return transaction

    @staticmethod
    async def create_merchant_qr_payment(
        session: AsyncSession, project_id, payload: MerchantQrPaymentCreate,
    ) -> Transaction:
        """Create or return an idempotent merchant QR payment.

        Lock the project before looking up idempotency or selecting a buyer.
        This serializes concurrent merchant creates for a project and keeps a
        failed remote create as a local failed transaction instead of rolling
        the entire request out of the panel.
        """
        idempotency_key = f"merchant-qr:{payload.merchant_transaction_id}"
        async with session.begin():
            project = await ProjectDAO.get_for_update(session, project_id)
            if not project or not project.is_active:
                raise HTTPException(status_code=404, detail="Active project not found")
            transaction = await TransactionDAO.get_by_idempotency(session, project_id, idempotency_key)
            if transaction and (
                transaction.amount != payload.amount or transaction.currency.upper() != payload.currency.upper()
            ):
                raise HTTPException(status_code=409, detail="merchant_transaction_id was already used with a different amount")
            if not transaction:
                buyer = await UserDAO.random_active_with_email(session)
                if not buyer:
                    raise HTTPException(
                        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                        detail="No active buyer with an email is available in the user pool",
                    )
                transaction = await create_transaction(
                    session,
                    PaymentService._merchant_qr_transaction_payload(project_id, buyer.id, payload),
                    idempotency_key,
                )
        await session.refresh(transaction)
        return transaction

    @staticmethod
    async def create_external_platform_payment(
        session: AsyncSession, project_id, payload: MerchantQrPaymentCreate,
    ) -> Transaction:
        """Create an idempotent hosted payment for the signed generic partner API."""
        transaction_id = uuid.UUID(payload.merchant_transaction_id)
        async with session.begin():
            project = await ProjectDAO.get_for_update(session, project_id)
            if not project or not project.is_active:
                raise HTTPException(status_code=404, detail="Active project not found")
            reservation = await ExternalPaymentRequestDAO.get(session, project_id, transaction_id)
            if reservation and (
                reservation.amount != payload.amount or reservation.currency.upper() != payload.currency.upper()
            ):
                raise HTTPException(status_code=409, detail="transaction_id was already used with a different amount")
            if not reservation:
                buyer = await UserDAO.random_active_with_email(session)
                if not buyer:
                    raise HTTPException(
                        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                        detail="No active buyer with an email is available in the user pool",
                    )
                reservation = await ExternalPaymentRequestDAO.create(session, ExternalPaymentRequest(
                    project_id=project_id,
                    transaction_id=transaction_id,
                    user_id=buyer.id,
                    amount=payload.amount,
                    currency=payload.currency.upper(),
                ))

        internal_payload = PaymentService._merchant_qr_transaction_payload(
            project_id, reservation.user_id, payload, direct_qr=True, signed_external_api=True,
        )
        return await PaymentService.create(
            session, internal_payload, f"external-api:{transaction_id}",
        )

    @staticmethod
    async def process_webhook(session: AsyncSession, provider_code: str, body: bytes, headers: dict[str, str]) -> None:
        # Local import avoids a service-layer cycle: order creation invokes the
        # payment service, while a provider update synchronizes its order.
        from app.services.orders import OrderService
        provider = await ProviderDAO.get_by_code(session, provider_code)
        if not provider or not provider.is_active:
            raise HTTPException(status_code=404, detail="Provider not found")
        provider_id = provider.id
        adapter = registry.get(provider.adapter_type, {**provider.settings, **provider.credentials_encrypted})
        try:
            if not await adapter.verify_webhook(body, headers):
                raise HTTPException(status_code=401, detail="Invalid webhook signature")
            callback_payment = await adapter.parse_webhook(body)
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise HTTPException(status_code=400, detail="Invalid provider webhook payload") from exc
        # Provider lookup above starts an implicit read transaction.  Do not
        # keep it open while waiting on a remote HTTP request or before taking
        # the row lock used below.
        await session.rollback()
        # Callback is only a signal; fetch the authoritative provider state before changing local money status.
        try:
            payment = await adapter.get_payment(callback_payment.external_id)
        except RetryableProviderError as exc:
            raise HTTPException(status_code=503, detail="Payment provider is temporarily unavailable") from exc
        except httpx.HTTPStatusError as exc:
            # MulenPay's dashboard test sends a placeholder payment id. There
            # is no local payment to update in that case, so acknowledge the
            # delivery instead of returning 500 and making the dashboard show
            # a false webhook failure. Authentication and other provider
            # failures must remain visible to the caller.
            if exc.response.status_code == 404:
                return
            raise HTTPException(status_code=502, detail="Could not verify payment with provider") from exc
        callback_order_id = None
        callback_transaction_id = None
        async with session.begin():
            transaction = await TransactionDAO.get_by_provider_external_for_update(session, provider_id, payment.external_id)
            if not transaction:
                raise HTTPException(status_code=404, detail="Transaction not found")
            await ProviderRequestAttemptDAO.append(session, ProviderRequestAttempt(
                transaction_id=transaction.id, operation="webhook_received", attempt=1, outcome="success",
                request_payload={"external_id": callback_payment.external_id}, response_payload=callback_payment.payload,
                http_status=204, error=None,
            ))
            if payment.amount is not None and payment.amount != transaction.amount:
                raise HTTPException(status_code=409, detail="Provider amount does not match local transaction")
            if payment.currency and payment.currency.upper() != transaction.currency.upper():
                raise HTTPException(status_code=409, detail="Provider currency does not match local transaction")
            await apply_provider_update(session, transaction, payment)
            order = await OrderService.sync_status_from_transaction(session, transaction.id, transaction.state.value)
            if order and order.external_order_id and transaction.state in (TransactionState.succeeded, TransactionState.failed, TransactionState.cancelled, TransactionState.refunded):
                project = await ProjectDAO.get(session, transaction.project_id)
                if project:
                    callback_order_id = order.id
            if getattr(transaction, "extra", {}).get("merchant_transaction_id") and transaction.state in (TransactionState.succeeded, TransactionState.failed, TransactionState.cancelled, TransactionState.refunded):
                callback_transaction_id = transaction.id
        if callback_order_id:
            await ExternalPlatformService.deliver_final_status_for_order(session, callback_order_id)
        if callback_transaction_id:
            await ExternalPlatformService.deliver_merchant_status_for_transaction(session, callback_transaction_id)

    @staticmethod
    async def events(session: AsyncSession, transaction_id) -> list[TransactionEvent]:
        if not await TransactionDAO.get(session, transaction_id):
            raise HTTPException(status_code=404, detail="Transaction not found")
        return await TransactionEventDAO.list_by_transaction(session, transaction_id)

    @staticmethod
    def _operation_row(row) -> TransactionListItem:
        transaction, provider_code, provider_name, order_id, order_reference, external_order_id = row
        return TransactionListItem(
            id=transaction.id, project_id=transaction.project_id, user_id=transaction.user_id,
            provider_id=transaction.provider_id, external_id=transaction.external_id,
            payment_url=transaction.payment_url, direction=transaction.direction,
            qr_acquisition_ms=getattr(transaction, "qr_acquisition_ms", None),
            state=transaction.state, amount=transaction.amount, currency=transaction.currency,
            settled_amount=transaction.settled_amount, fee_amount=transaction.fee_amount,
            description=transaction.description, created_at=transaction.created_at,
            updated_at=transaction.updated_at, provider_code=provider_code,
            provider_name=provider_name, order_id=order_id, order_reference=order_reference,
            external_order_id=external_order_id,
            merchant_transaction_id=transaction.extra.get("merchant_transaction_id"),
        )

    @staticmethod
    async def list(
        session: AsyncSession,
        project_id,
        page: int,
        page_size: int,
        transaction_id: str | None = None,
        amount_from: Decimal | None = None,
        amount_to: Decimal | None = None,
        created_from: datetime | None = None,
        created_to: datetime | None = None,
        state: TransactionState | None = None,
    ) -> TransactionPage:
        page_size = min(max(page_size, 10), 200)
        rows, total = await TransactionDAO.page_operation_rows(
            session, project_id, page, page_size, transaction_id, amount_from,
            amount_to, created_from, created_to, state,
        )
        return TransactionPage(
            items=[PaymentService._operation_row(row) for row in rows], total=total,
            page=page, page_size=page_size, pages=max(1, (total + page_size - 1) // page_size),
        )

    @staticmethod
    async def trace(session: AsyncSession, transaction_id) -> TransactionTrace:
        """Return the full, chronologically ordered audit trail for one payment.

        The data already exists in separate append-only logs. This projection is
        deliberately read-only: operators can see the path without changing the
        payment or retrying a provider request by accident.
        """
        transaction = await TransactionDAO.get(session, transaction_id)
        if not transaction:
            raise HTTPException(status_code=404, detail="Transaction not found")
        provider = await ProviderDAO.get(session, transaction.provider_id)
        order = await OrderDAO.get_by_transaction(session, transaction.id)
        customer = await UserDAO.get(session, transaction.user_id) if transaction.user_id else None
        payment = TransactionListItem(
            id=transaction.id, project_id=transaction.project_id, user_id=transaction.user_id,
            provider_id=transaction.provider_id, external_id=transaction.external_id,
            payment_url=transaction.payment_url, direction=transaction.direction,
            qr_acquisition_ms=getattr(transaction, "qr_acquisition_ms", None),
            state=transaction.state, amount=transaction.amount, currency=transaction.currency,
            settled_amount=transaction.settled_amount, fee_amount=transaction.fee_amount,
            description=transaction.description, created_at=transaction.created_at,
            updated_at=transaction.updated_at,
            provider_code=provider.code if provider else "unknown",
            provider_name=provider.name if provider else "Удалённое подключение",
            order_id=order.id if order else None,
            order_reference=order.reference if order else None,
            external_order_id=order.external_order_id if order else None,
            merchant_transaction_id=transaction.extra.get("merchant_transaction_id"),
        )
        events = await TransactionEventDAO.list_by_transaction(session, transaction.id)
        provider_attempts = await ProviderRequestAttemptDAO.list_by_transaction(session, transaction.id)
        platform_requests = await IntegrationRequestLogDAO.list_for_external_order(
            session, transaction.project_id, order.external_order_id if order else None,
        )
        callbacks = await ExternalCallbackAttemptDAO.list_by_order(session, order.id if order else None)

        timeline: list[PaymentTraceEntry] = []
        for record in platform_requests:
            timeline.append(PaymentTraceEntry(
                id=f"platform-request:{record.id}", stage="platform_request",
                title="Площадка отправила заказ в панель", outcome=record.outcome,
                http_status=record.http_status, payload={
                    "request": record.request_payload, "response": record.response_payload,
                }, error=record.error, created_at=record.created_at,
            ))
        for record in events:
            timeline.append(PaymentTraceEntry(
                id=f"payment-event:{record.id}", stage="payment_event",
                title={
                    "transaction.created": "Платёж создан в панели",
                    "provider.payment_created": "Платёжка приняла создание платежа",
                    "provider.status_changed": "Статус подтверждён у платёжки",
                }.get(record.event_type, record.event_type),
                state=record.state, previous_state=record.previous_state,
                actor=record.actor, payload=record.payload, created_at=record.created_at,
            ))
        for record in provider_attempts:
            title = {
                "create_payment": "Панель отправила платёж в платёжку",
                "webhook_received": "Получен webhook от платёжки",
                "merchant_status_webhook": "Панель отправила статус площадке",
            }.get(record.operation, f"Платёжка: {record.operation}")
            timeline.append(PaymentTraceEntry(
                id=f"provider-attempt:{record.id}", stage="provider_attempt", title=title,
                outcome=record.outcome, attempt=record.attempt, http_status=record.http_status,
                payload={"request": record.request_payload, "response": record.response_payload},
                error=record.error, created_at=record.created_at,
            ))
        for record in callbacks:
            timeline.append(PaymentTraceEntry(
                id=f"platform-callback:{record.id}", stage="platform_callback",
                title="Панель отправила финальный статус на площадку", outcome=record.outcome,
                attempt=record.attempt, http_status=record.http_status,
                payload={"request": record.request_payload, "response": record.response_payload},
                error=record.error, created_at=record.created_at,
            ))
        timeline.sort(key=lambda entry: entry.created_at)
        return TransactionTrace(
            payment=payment,
            customer=PaymentTraceCustomer(id=customer.id, full_name=customer.full_name, email=customer.email) if customer else None,
            timeline=timeline,
        )
