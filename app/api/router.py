import logging
import uuid
from datetime import datetime, timedelta
from decimal import Decimal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from starlette.concurrency import run_in_threadpool
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.schemas import (
    CatalogSourceActivationUpdate, CatalogSourceCreate, CatalogSourceRead, CatalogSyncResult, DashboardSummary, ExternalOrderCreate, ExternalOrderResponse, ExternalPaymentCreate, ExternalPaymentResponse, ExternalPlatformConfigUpdate, LimitCreate, LimitRead, LoginRequest, LoginResponse, MerchantQrPaymentCreate, MerchantQrPaymentResponse, OperationalPolicyRead, OperationalPolicyUpsert, ProjectActivationUpdate, ProjectCommissionUpdate, ProjectCreate, ProjectRead, ProviderCommissionUpdate, ProviderCreate, ProviderRead, ProviderRouteActivationUpdate, ProviderRouteCreate, ProviderRouteRead, ProviderRouteUpdate, ProjectRoutingAnalytics,
    OrderCreate, OrderRead, ProductCreate, ProductRead, SupportConversationCreate, SupportConversationRead, SupportMessageCreate, SupportMessageRead, TransactionCreate, TransactionListItem, TransactionPage, TransactionRead, TransactionTrace, UserCreate, UserEmailImport, UserImportResult, UserPage, UserRead, UserUpdate,
)
from app.db.session import get_session
from app.db.models import ActorRole, TransactionState
from app.api.security import require_roles
from app.payments.service import PaymentService
from app.services.catalog import CatalogService
from app.services.dashboard import DashboardService
from app.services.support import SupportService
from app.services.policies import OperationalPolicyService
from app.services.routing import RoutingService
from app.services.routing_analytics import RoutingAnalyticsService
from app.services.orders import OrderService
from app.services.catalog_sync import CatalogSyncService
from app.services.external_platform import ExternalPlatformService
from app.dao.repositories import TransactionDAO
from app.api.auth import login

router = APIRouter()
logger = logging.getLogger(__name__)


@router.post("/auth/login", response_model=LoginResponse)
async def panel_login(payload: LoginRequest):
    return LoginResponse(access_token=await run_in_threadpool(login, payload.username, payload.password))


@router.post("/users", response_model=UserRead, status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_roles(ActorRole.admin))])
async def add_user(payload: UserCreate, session: AsyncSession = Depends(get_session)):
    return await CatalogService.create_user(session, payload)


@router.get("/users", response_model=UserPage, dependencies=[Depends(require_roles(ActorRole.admin, ActorRole.operator))])
async def list_users(
    page: int = Query(default=1, ge=1), page_size: int = Query(default=50, ge=10, le=200),
    query: str | None = Query(default=None, min_length=1, max_length=200), session: AsyncSession = Depends(get_session),
):
    return await CatalogService.list_users(session, page, page_size, query)


@router.post("/users/import", response_model=UserImportResult, dependencies=[Depends(require_roles(ActorRole.admin))])
async def import_users(payload: UserEmailImport, session: AsyncSession = Depends(get_session)):
    return await CatalogService.import_user_emails(session, payload)


@router.patch("/users/{user_id}", response_model=UserRead, dependencies=[Depends(require_roles(ActorRole.admin))])
async def update_user(user_id: uuid.UUID, payload: UserUpdate, session: AsyncSession = Depends(get_session)):
    return await CatalogService.update_user(session, user_id, payload)


@router.post("/projects", response_model=ProjectRead, status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_roles(ActorRole.admin))])
async def add_project(payload: ProjectCreate, session: AsyncSession = Depends(get_session)):
    return await CatalogService.create_project(session, payload)


@router.get("/projects", response_model=list[ProjectRead], dependencies=[Depends(require_roles(ActorRole.admin, ActorRole.operator, ActorRole.viewer))])
async def list_projects(session: AsyncSession = Depends(get_session)):
    return await CatalogService.list_projects(session)


@router.patch("/projects/{project_id}/activation", response_model=ProjectRead, dependencies=[Depends(require_roles(ActorRole.admin))])
async def set_project_activation(project_id: uuid.UUID, payload: ProjectActivationUpdate, session: AsyncSession = Depends(get_session)):
    return await CatalogService.set_project_activation(session, project_id, payload.is_active)


@router.patch("/projects/{project_id}/commission", response_model=ProjectRead, dependencies=[Depends(require_roles(ActorRole.admin))])
async def set_project_commission(project_id: uuid.UUID, payload: ProjectCommissionUpdate, session: AsyncSession = Depends(get_session)):
    return await CatalogService.set_project_commission(session, project_id, payload)


@router.put("/projects/{project_id}/external-platform", response_model=ProjectRead, dependencies=[Depends(require_roles(ActorRole.admin))])
async def set_external_platform(project_id: uuid.UUID, payload: ExternalPlatformConfigUpdate, session: AsyncSession = Depends(get_session)):
    return await CatalogService.set_external_platform_config(session, project_id, payload)


@router.post("/providers", response_model=ProviderRead, status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_roles(ActorRole.admin))])
async def add_provider(payload: ProviderCreate, session: AsyncSession = Depends(get_session)):
    return await CatalogService.create_provider(session, payload)


@router.get("/providers", response_model=list[ProviderRead], dependencies=[Depends(require_roles(ActorRole.admin, ActorRole.operator))])
async def list_providers(session: AsyncSession = Depends(get_session)):
    return await CatalogService.list_providers(session)


@router.patch("/providers/{provider_id}/commission", response_model=ProviderRead, dependencies=[Depends(require_roles(ActorRole.admin))])
async def set_provider_commission(provider_id: uuid.UUID, payload: ProviderCommissionUpdate, session: AsyncSession = Depends(get_session)):
    return await CatalogService.set_provider_commission(session, provider_id, payload)


@router.post("/limits", response_model=LimitRead, status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_roles(ActorRole.admin))])
async def add_limit(payload: LimitCreate, session: AsyncSession = Depends(get_session)):
    return await CatalogService.create_limit(session, payload)


@router.get("/limits", response_model=list[LimitRead], dependencies=[Depends(require_roles(ActorRole.admin, ActorRole.operator, ActorRole.viewer))])
async def list_limits(project_id: uuid.UUID, session: AsyncSession = Depends(get_session)):
    return await CatalogService.list_limits(session, project_id)


@router.get("/projects/{project_id}/operational-policy", response_model=OperationalPolicyRead, dependencies=[Depends(require_roles(ActorRole.admin, ActorRole.operator, ActorRole.viewer))])
async def get_operational_policy(project_id: uuid.UUID, session: AsyncSession = Depends(get_session)):
    return await OperationalPolicyService.get(session, project_id)


@router.put("/projects/{project_id}/operational-policy", response_model=OperationalPolicyRead, dependencies=[Depends(require_roles(ActorRole.admin))])
async def set_operational_policy(
    project_id: uuid.UUID, payload: OperationalPolicyUpsert, session: AsyncSession = Depends(get_session),
):
    return await OperationalPolicyService.upsert(session, project_id, payload)


@router.post("/projects/{project_id}/provider-routes", response_model=ProviderRouteRead, status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_roles(ActorRole.admin))])
async def create_provider_route(project_id: uuid.UUID, payload: ProviderRouteCreate, session: AsyncSession = Depends(get_session)):
    return await RoutingService.create_route(session, project_id, payload)


@router.get("/projects/{project_id}/provider-routes", response_model=list[ProviderRouteRead], dependencies=[Depends(require_roles(ActorRole.admin, ActorRole.operator, ActorRole.viewer))])
async def list_provider_routes(project_id: uuid.UUID, session: AsyncSession = Depends(get_session)):
    return await RoutingService.list_routes(session, project_id)


@router.put("/provider-routes/{route_id}", response_model=ProviderRouteRead, dependencies=[Depends(require_roles(ActorRole.admin))])
async def update_provider_route(route_id: uuid.UUID, payload: ProviderRouteUpdate, session: AsyncSession = Depends(get_session)):
    return await RoutingService.update_route(session, route_id, payload)


@router.post("/products", response_model=ProductRead, status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_roles(ActorRole.admin))])
async def create_product(payload: ProductCreate, session: AsyncSession = Depends(get_session)):
    return await OrderService.create_product(session, payload)


@router.get("/products", response_model=list[ProductRead], dependencies=[Depends(require_roles(ActorRole.admin, ActorRole.operator, ActorRole.viewer))])
async def list_products(project_id: uuid.UUID, session: AsyncSession = Depends(get_session)):
    return await OrderService.list_products(session, project_id)


@router.post("/catalog-sources", response_model=CatalogSourceRead, status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_roles(ActorRole.admin))])
async def create_catalog_source(payload: CatalogSourceCreate, session: AsyncSession = Depends(get_session)):
    return await CatalogSyncService.create_source(session, payload)


@router.get("/catalog-sources", response_model=list[CatalogSourceRead], dependencies=[Depends(require_roles(ActorRole.admin, ActorRole.operator, ActorRole.viewer))])
async def list_catalog_sources(project_id: uuid.UUID, session: AsyncSession = Depends(get_session)):
    return await CatalogSyncService.list_sources(session, project_id)


@router.patch("/catalog-sources/{source_id}/activation", response_model=CatalogSourceRead, dependencies=[Depends(require_roles(ActorRole.admin))])
async def set_catalog_source_activation(source_id: uuid.UUID, payload: CatalogSourceActivationUpdate, session: AsyncSession = Depends(get_session)):
    return await CatalogSyncService.set_activation(session, source_id, payload.is_active)


@router.post("/catalog-sources/{source_id}/sync", response_model=CatalogSyncResult, dependencies=[Depends(require_roles(ActorRole.admin, ActorRole.operator))])
async def sync_catalog_source(source_id: uuid.UUID, session: AsyncSession = Depends(get_session)):
    return await CatalogSyncService.sync(session, source_id)


@router.post("/orders", response_model=OrderRead, status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_roles(ActorRole.admin, ActorRole.operator))])
async def create_order(payload: OrderCreate, idempotency_key: str = Header(..., alias="Idempotency-Key", min_length=8, max_length=128), session: AsyncSession = Depends(get_session)):
    return await OrderService.create_order(session, payload, idempotency_key)


@router.post("/external/{project_key}/orders", response_model=ExternalOrderResponse, status_code=status.HTTP_201_CREATED)
async def accept_external_order(project_key: str, payload: ExternalOrderCreate, request: Request, session: AsyncSession = Depends(get_session)):
    """Public integration endpoint; only the configured platform token may call it."""
    token = request.headers.get("x-platform-token")
    authorization = request.headers.get("authorization", "")
    if not token and authorization.lower().startswith("bearer "):
        token = authorization[7:]
    project = await ExternalPlatformService.project_for_request(session, project_key, token)
    request_payload = payload.model_dump(mode="json")
    try:
        order = await OrderService.create_external_order(session, project.id, payload)
        response = ExternalOrderResponse(
            external_order_id=payload.external_order_id, order_id=order.id, transaction_id=order.transaction_id,
            status=order.status, payment_url=order.payment_url,
        )
        await ExternalPlatformService.log_request(
            session, project.id, payload.external_order_id, request_payload, outcome="accepted", http_status=201,
            response_payload=response.model_dump(mode="json"),
        )
        return response
    except HTTPException as exc:
        logger.warning(
            "External order rejected project=%s external_order_id=%s http_status=%s reason=%s",
            project_key, payload.external_order_id, exc.status_code, str(exc.detail)[:2000],
        )
        await ExternalPlatformService.log_request(
            session, project.id, payload.external_order_id, request_payload, outcome="rejected", http_status=exc.status_code,
            response_payload={"detail": exc.detail} if isinstance(exc.detail, (str, dict)) else None, error=str(exc.detail),
        )
        raise


def _partner_status(transaction_state: TransactionState) -> tuple[str, bool]:
    if transaction_state == TransactionState.succeeded:
        return "paid", True
    if transaction_state == TransactionState.failed:
        return "failed", False
    if transaction_state == TransactionState.cancelled:
        return "canceled", False
    if transaction_state == TransactionState.refunded:
        return "refunded", False
    return "pending", False


def _external_payment_response(transaction, transaction_id: uuid.UUID, expiry_minutes: int) -> ExternalPaymentResponse:
    status_name, paid = _partner_status(transaction.state)
    raw = transaction.raw_provider_payload or {}
    return ExternalPaymentResponse(
        transaction_id=transaction_id,
        status=status_name,
        paid=paid,
        amount_rub=int(transaction.amount),
        payment_url=transaction.payment_url,
        qr_url=raw.get("qr_url") or transaction.payment_url,
        qr_acquisition_ms=getattr(transaction, "qr_acquisition_ms", None),
        qr_timings_ms=(getattr(transaction, "extra", None) or {}).get("_qr_timings_ms"),
        qr_source=(getattr(transaction, "extra", None) or {}).get("_qr_source"),
        expires_at=transaction.created_at + timedelta(minutes=expiry_minutes),
    )


def _is_direct_nspk_url(value: str | None) -> bool:
    return bool(value and value.startswith("https://qr.nspk.ru/"))


@router.post("/external/{project_key}/payments", response_model=ExternalPaymentResponse, status_code=status.HTTP_201_CREATED)
async def accept_external_payment(
    project_key: str, payload: ExternalPaymentCreate, request: Request, session: AsyncSession = Depends(get_session),
):
    """Partner API: select a pooled email and create checkout through project routing."""
    token = request.headers.get("x-platform-token")
    authorization = request.headers.get("authorization", "")
    if not token and authorization.lower().startswith("bearer "):
        token = authorization[7:]
    raw_body = await request.body()
    project = await ExternalPlatformService.project_for_signed_payment_request(
        session, project_key, token, request.headers.get("x-platform-timestamp"),
        request.headers.get("x-platform-signature"), request.method, request.url.path, raw_body,
    )
    project_id = project.id
    callback_url = project.external_callback_url
    expiry_minutes = project.payment_expiry_minutes
    await session.rollback()
    merchant_payload = MerchantQrPaymentCreate(
        amount=payload.amount_rub,
        currency="RUB",
        merchant_transaction_id=str(payload.transaction_id),
        webhook_url=callback_url,
        description=payload.description,
    )
    request_payload = payload.model_dump(mode="json")
    try:
        transaction = await PaymentService.create_external_platform_payment(session, project_id, merchant_payload)
        response = _external_payment_response(transaction, payload.transaction_id, expiry_minutes)
        if transaction.state == TransactionState.pending and (
            not _is_direct_nspk_url(response.payment_url) or not _is_direct_nspk_url(response.qr_url)
        ):
            raise HTTPException(status_code=502, detail="Provider did not return a direct NSPK QR URL")
        await ExternalPlatformService.log_request(
            session, project_id, str(payload.transaction_id), request_payload, outcome="accepted", http_status=201,
            response_payload=response.model_dump(mode="json"),
        )
        return response
    except HTTPException as exc:
        logger.warning(
            "External payment rejected project=%s transaction_id=%s http_status=%s reason=%s",
            project_id, payload.transaction_id, exc.status_code, str(exc.detail)[:2000],
        )
        await ExternalPlatformService.log_request(
            session, project_id, str(payload.transaction_id), request_payload, outcome="rejected", http_status=exc.status_code,
            response_payload={"detail": exc.detail} if isinstance(exc.detail, (str, dict)) else None, error=str(exc.detail),
        )
        raise


@router.get("/external/{project_key}/payments/{transaction_id}", response_model=ExternalPaymentResponse)
async def get_external_payment_status(
    project_key: str, transaction_id: uuid.UUID, request: Request, session: AsyncSession = Depends(get_session),
):
    token = request.headers.get("x-platform-token")
    authorization = request.headers.get("authorization", "")
    if not token and authorization.lower().startswith("bearer "):
        token = authorization[7:]
    project = await ExternalPlatformService.project_for_signed_payment_request(
        session, project_key, token, request.headers.get("x-platform-timestamp"),
        request.headers.get("x-platform-signature"), request.method, request.url.path, b"",
    )
    transaction = await TransactionDAO.get_by_idempotency(session, project.id, f"external-api:{transaction_id}")
    if not transaction:
        raise HTTPException(status_code=404, detail="Payment not found")
    return _external_payment_response(transaction, transaction_id, project.payment_expiry_minutes)


@router.post("/transactions/qr", response_model=MerchantQrPaymentResponse, status_code=status.HTTP_201_CREATED)
async def create_merchant_qr_payment(payload: MerchantQrPaymentCreate, request: Request, session: AsyncSession = Depends(get_session)):
    """PayGateCore-compatible merchant endpoint: no buyer or product in the body."""
    authorization = request.headers.get("authorization", "")
    token = authorization[7:] if authorization.lower().startswith("bearer ") else None
    # Keep authentication in its own completed read scope. The payment service
    # below then starts and owns the only write transaction for the payment.
    async with session.begin():
        project = await ExternalPlatformService.project_for_token(session, token)
        project_id = project.id
        expiry_minutes = project.payment_expiry_minutes
        project_rate = project.default_platform_fee_percent
        default_description = f"Покупка в магазине {project.external_key}"
    request_payload = payload.model_dump(mode="json")
    if not payload.description:
        payload = payload.model_copy(update={"description": default_description})
    try:
        transaction = await PaymentService.create_merchant_qr_payment(session, project_id, payload)
        if not transaction.payment_url or not transaction.payment_url.startswith("https://qr.nspk.ru/"):
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail={
                    "code": "sbp_qr_unavailable",
                    "message": "Payment provider did not return a direct NSPK QR payment URL",
                    "transaction_id": str(transaction.id),
                },
            )
        response = MerchantQrPaymentResponse(
            id=transaction.id,
            merchant_transaction_id=payload.merchant_transaction_id,
            expires_at=transaction.created_at + timedelta(minutes=expiry_minutes),
            amount=transaction.amount,
            currency=transaction.currency,
            currency_rate=payload.currency_rate,
            amount_in_usd=(transaction.amount / payload.currency_rate) if payload.currency_rate else None,
            rate=project_rate,
            commission=transaction.amount * project_rate / 100,
            payment_url=transaction.payment_url,
            qr_acquisition_ms=getattr(transaction, "qr_acquisition_ms", None),
            qr_timings_ms=(getattr(transaction, "extra", None) or {}).get("_qr_timings_ms"),
            qr_source=(getattr(transaction, "extra", None) or {}).get("_qr_source"),
        )
        await ExternalPlatformService.log_request(
            session, project_id, payload.merchant_transaction_id, request_payload, outcome="accepted", http_status=201,
            response_payload=response.model_dump(mode="json"),
        )
        return response
    except HTTPException as exc:
        logger.warning(
            "Merchant QR request rejected project=%s merchant_transaction_id=%s http_status=%s reason=%s",
            project_id, payload.merchant_transaction_id, exc.status_code, str(exc.detail)[:2000],
        )
        await ExternalPlatformService.log_request(
            session, project_id, payload.merchant_transaction_id, request_payload, outcome="rejected", http_status=exc.status_code,
            response_payload={"detail": exc.detail} if isinstance(exc.detail, (str, dict)) else None, error=str(exc.detail),
        )
        raise


@router.patch("/provider-routes/{route_id}/activation", response_model=ProviderRouteRead, dependencies=[Depends(require_roles(ActorRole.admin))])
async def set_provider_route_activation(route_id: uuid.UUID, payload: ProviderRouteActivationUpdate, session: AsyncSession = Depends(get_session)):
    return await RoutingService.set_activation(session, route_id, payload.is_active)


@router.post("/transactions", response_model=TransactionRead, status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_roles(ActorRole.admin, ActorRole.operator))])
async def add_transaction(
    payload: TransactionCreate,
    idempotency_key: str = Header(..., alias="Idempotency-Key", min_length=8, max_length=128),
    session: AsyncSession = Depends(get_session),
):
    return await PaymentService.create(session, payload, idempotency_key)



@router.get("/transactions", response_model=TransactionPage, dependencies=[Depends(require_roles(ActorRole.admin, ActorRole.operator, ActorRole.viewer))])
async def list_transactions(
    project_id: uuid.UUID,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=10, le=200),
    transaction_id: str | None = Query(default=None, min_length=1, max_length=128),
    amount_from: Decimal | None = Query(default=None, ge=0),
    amount_to: Decimal | None = Query(default=None, ge=0),
    created_from: datetime | None = Query(default=None),
    created_to: datetime | None = Query(default=None),
    state: TransactionState | None = Query(default=None),
    session: AsyncSession = Depends(get_session),
):
    if amount_from is not None and amount_to is not None and amount_from > amount_to:
        raise HTTPException(status_code=422, detail="amount_from must not exceed amount_to")
    for name, value in (("created_from", created_from), ("created_to", created_to)):
        if value is not None and value.utcoffset() is None:
            raise HTTPException(422, f"{name} must include a timezone")
    if created_from is not None and created_to is not None and created_from >= created_to:
        raise HTTPException(status_code=422, detail="created_from must not be later than created_to")
    return await PaymentService.list(
        session, project_id, page, page_size, transaction_id, amount_from, amount_to,
        created_from, created_to, state,
    )


@router.get("/transactions/{transaction_id}/trace", response_model=TransactionTrace, dependencies=[Depends(require_roles(ActorRole.admin, ActorRole.operator))])
async def transaction_trace(transaction_id: uuid.UUID, session: AsyncSession = Depends(get_session)):
    """The complete read-only route: platform → provider → webhook → callback."""
    return await PaymentService.trace(session, transaction_id)


@router.get("/transactions/{transaction_id}/events", dependencies=[Depends(require_roles(ActorRole.admin, ActorRole.operator))])
async def transaction_events(transaction_id: uuid.UUID, session: AsyncSession = Depends(get_session)):
    events = await PaymentService.events(session, transaction_id)
    return [{"id": e.id, "event_type": e.event_type, "previous_state": e.previous_state, "state": e.state,
             "actor": e.actor, "payload": e.payload, "created_at": e.created_at} for e in events]


@router.post("/webhooks/{provider_code}", status_code=status.HTTP_204_NO_CONTENT)
async def provider_webhook(provider_code: str, request: Request, session: AsyncSession = Depends(get_session)):
    body = await request.body()
    await PaymentService.process_webhook(session, provider_code, body, {key.lower(): value for key, value in request.headers.items()})


@router.post("/support/conversations", status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_roles(ActorRole.admin, ActorRole.operator))])
async def create_conversation(payload: SupportConversationCreate, session: AsyncSession = Depends(get_session)):
    conversation = await SupportService.create_conversation(session, payload)
    return {"id": conversation.id, "status": conversation.status}


@router.get("/support/conversations", response_model=list[SupportConversationRead], dependencies=[Depends(require_roles(ActorRole.admin, ActorRole.operator))])
async def list_support_conversations(session: AsyncSession = Depends(get_session)):
    return await SupportService.list_conversations(session)


@router.get("/support/conversations/{conversation_id}/messages", response_model=list[SupportMessageRead], dependencies=[Depends(require_roles(ActorRole.admin, ActorRole.operator))])
async def list_support_messages(conversation_id: uuid.UUID, session: AsyncSession = Depends(get_session)):
    return await SupportService.list_messages(session, conversation_id)


@router.post("/support/conversations/{conversation_id}/messages", status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_roles(ActorRole.admin, ActorRole.operator))])
async def add_support_message(conversation_id: uuid.UUID, payload: SupportMessageCreate, session: AsyncSession = Depends(get_session)):
    message = await SupportService.add_message(session, conversation_id, payload)
    return {"id": message.id, "created_at": message.created_at}


@router.get("/dashboard/summary", response_model=DashboardSummary, dependencies=[Depends(require_roles(ActorRole.admin, ActorRole.operator, ActorRole.viewer))])
async def dashboard_summary(
    project_id: uuid.UUID, currency: str = "USDT", from_date: datetime | None = None,
    to_date: datetime | None = None, session: AsyncSession = Depends(get_session),
):
    return await DashboardService.summary(session, project_id, currency, from_date, to_date)


@router.get("/analytics/projects", response_model=list[ProjectRoutingAnalytics], dependencies=[Depends(require_roles(ActorRole.admin, ActorRole.operator, ActorRole.viewer))])
async def routing_analytics(session: AsyncSession = Depends(get_session)):
    return await RoutingAnalyticsService.all_projects(session)
