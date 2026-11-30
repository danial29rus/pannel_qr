import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from math import ceil
from secrets import randbelow, SystemRandom
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.schemas import ProviderRouteCreate, ProviderRouteUpdate
from app.dao.repositories import ProviderDAO, ProviderRouteDAO, ProjectDAO, TransactionDAO
from app.db.models import PaymentProvider, ProjectProviderRoute, TransactionState

SUCCESSFUL_STATES = (TransactionState.succeeded,)
MOSCOW = ZoneInfo("Europe/Moscow")
logger = logging.getLogger(__name__)


def start_of_day(now: datetime) -> datetime:
    return now.astimezone(MOSCOW).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(UTC)


def start_of_week(now: datetime) -> datetime:
    day = now.astimezone(MOSCOW).replace(hour=0, minute=0, second=0, microsecond=0)
    return (day - timedelta(days=day.weekday())).astimezone(UTC)


def is_in_time_window(now: time, start: time | None, end: time | None) -> bool:
    if start is None or end is None:
        return True
    if start <= end:
        return start <= now <= end
    return now >= start or now <= end  # window crosses midnight


@dataclass(frozen=True)
class RouteEvaluation:
    daily_amount: Decimal
    weekly_amount: Decimal
    daily_count: int
    weekly_count: int
    ten_minute_count: int
    hourly_count: int
    pending_count: int
    available: bool
    reason: str | None = None
    all_hour_count: int = 0
    all_day_count: int = 0
    retry_after_seconds: int | None = None

    @property
    def utilization(self) -> Decimal:
        return Decimal("0")


class RoutingService:
    @staticmethod
    def _validate_route_bounds(payload: ProviderRouteCreate | ProviderRouteUpdate) -> None:
        if payload.min_amount is not None and payload.max_amount is not None and payload.min_amount > payload.max_amount:
            raise HTTPException(status_code=422, detail="min_amount cannot exceed max_amount")
        if (payload.available_from is None) != (payload.available_to is None):
            raise HTTPException(status_code=422, detail="Set both available_from and available_to, or neither")
        minimum = payload.post_terminal_cooldown_min_seconds
        maximum = payload.post_terminal_cooldown_max_seconds
        if (minimum is None) != (maximum is None):
            raise HTTPException(status_code=422, detail="Set both post-terminal cooldown bounds, or neither")
        if minimum is not None and minimum > maximum:
            raise HTTPException(status_code=422, detail="post_terminal_cooldown_min_seconds cannot exceed maximum")

    @staticmethod
    async def schedule_post_terminal_cooldown(
        session: AsyncSession, project_id: uuid.UUID, provider_id: uuid.UUID, ended_at: datetime,
    ) -> None:
        """Choose and persist one jitter value per terminal provider result.

        Routes for the same project/provider already share usage accounting, so
        they deliberately share the terminal event while retaining their own
        configured jitter range.
        """
        for route in await ProviderRouteDAO.list_by_project(session, project_id):
            if route.provider_id != provider_id:
                continue
            minimum = route.post_terminal_cooldown_min_seconds
            maximum = route.post_terminal_cooldown_max_seconds
            if minimum is None or maximum is None:
                continue
            delay = minimum + randbelow(maximum - minimum + 1)
            route.post_terminal_cooldown_until = ended_at + timedelta(seconds=delay)
            await ProviderRouteDAO.save(session, route)

    @staticmethod
    async def create_route(session: AsyncSession, project_id: uuid.UUID, payload: ProviderRouteCreate) -> ProjectProviderRoute:
        RoutingService._validate_route_bounds(payload)
        if not await ProjectDAO.get(session, project_id):
            raise HTTPException(status_code=404, detail="Project not found")
        provider = await ProviderDAO.get(session, payload.provider_id)
        if not provider:
            raise HTTPException(status_code=404, detail="Payment provider not found")
        route = ProjectProviderRoute(project_id=project_id, **payload.model_dump())
        try:
            await ProviderRouteDAO.create(session, route)
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            raise HTTPException(status_code=409, detail="A route with this provider and name already exists") from exc
        await session.refresh(route)
        return route

    @staticmethod
    async def list_routes(session: AsyncSession, project_id: uuid.UUID) -> list[ProjectProviderRoute]:
        return await ProviderRouteDAO.list_by_project(session, project_id)

    @staticmethod
    async def set_activation(session: AsyncSession, route_id: uuid.UUID, is_active: bool) -> ProjectProviderRoute:
        route = await ProviderRouteDAO.get(session, route_id)
        if not route:
            raise HTTPException(status_code=404, detail="Provider route not found")
        route.is_active = is_active
        await ProviderRouteDAO.save(session, route)
        await session.commit()
        await session.refresh(route)
        return route

    @staticmethod
    async def update_route(session: AsyncSession, route_id: uuid.UUID, payload: ProviderRouteUpdate) -> ProjectProviderRoute:
        RoutingService._validate_route_bounds(payload)
        route = await ProviderRouteDAO.get(session, route_id)
        if not route:
            raise HTTPException(status_code=404, detail="Provider route not found")
        for field, value in payload.model_dump().items():
            setattr(route, field, value)
        await ProviderRouteDAO.save(session, route)
        await session.commit()
        await session.refresh(route)
        return route

    @staticmethod
    async def evaluate(session: AsyncSession, route: ProjectProviderRoute, amount: Decimal | None = None) -> RouteEvaluation:
        now = datetime.now(UTC)
        # All capacity limits count only completed successful payments. The
        # pending queue below is intentionally separate and includes every
        # unfinished payment so a route cannot be flooded with open invoices.
        daily_amount, daily_count = await TransactionDAO.provider_usage(session, route.project_id, route.provider_id, start_of_day(now), SUCCESSFUL_STATES)
        weekly_amount, weekly_count = await TransactionDAO.provider_usage(session, route.project_id, route.provider_id, start_of_week(now), SUCCESSFUL_STATES)
        ten_minute_count = await TransactionDAO.count_succeeded_since(session, route.project_id, now - timedelta(minutes=10), route.provider_id)
        hourly_count = await TransactionDAO.count_succeeded_since(session, route.project_id, now - timedelta(hours=1), route.provider_id)
        all_hour_count = await TransactionDAO.count_all_created_since(session, route.project_id, now - timedelta(hours=1), route.provider_id)
        all_day_count = await TransactionDAO.count_all_created_since(session, route.project_id, start_of_day(now), route.provider_id)
        pending_count = await TransactionDAO.count_pending(session, route.project_id, route.provider_id)
        def result(available: bool, reason: str | None = None, retry_after_seconds: int | None = None) -> RouteEvaluation:
            return RouteEvaluation(
                daily_amount, weekly_amount, daily_count, weekly_count, ten_minute_count,
                hourly_count, pending_count, available, reason, all_hour_count, all_day_count, retry_after_seconds,
            )
        # Route schedules are configured and displayed in Moscow time, the
        # same timezone used for daily and weekly limits.
        current_time = now.astimezone(MOSCOW).time().replace(tzinfo=None)
        if not route.is_active:
            return result(False, "Маршрут выключен")
        provider = await ProviderDAO.get(session, route.provider_id)
        if not provider or not provider.is_active:
            return result(False, "Платёжка выключена")
        if not is_in_time_window(current_time, route.available_from, route.available_to):
            return result(False, "Сейчас вне окна работы")
        if route.post_terminal_cooldown_until and now < route.post_terminal_cooldown_until:
            return result(
                False,
                "Случайная пауза между заявками после завершения платежа",
                max(1, ceil((route.post_terminal_cooldown_until - now).total_seconds())),
            )
        if route.max_all_transactions_hour is not None and all_hour_count >= route.max_all_transactions_hour:
            return result(False, "Лимит всех заявок за час исчерпан")
        if route.max_all_transactions_day is not None and all_day_count >= route.max_all_transactions_day:
            return result(False, "Лимит всех заявок за день исчерпан")
        if route.max_transactions_10m is not None and ten_minute_count >= route.max_transactions_10m:
            return result(False, "Лимит успешных платежей за 10 минут исчерпан")
        if route.max_transactions_hour is not None and hourly_count >= route.max_transactions_hour:
            return result(False, "Лимит успешных платежей за час исчерпан")
        if route.max_pending_transactions is not None and pending_count >= route.max_pending_transactions:
            return result(False, "Лимит ожидающих платежей исчерпан")
        if amount is not None:
            if route.min_amount is not None and amount < route.min_amount:
                return result(False, "Сумма ниже лимита маршрута")
            if route.max_amount is not None and amount > route.max_amount:
                return result(False, "Сумма выше лимита маршрута")
            if route.daily_amount_limit is not None and daily_amount + amount > route.daily_amount_limit:
                return result(False, "Дневной лимит суммы исчерпан")
            if route.weekly_amount_limit is not None and weekly_amount + amount > route.weekly_amount_limit:
                return result(False, "Недельный лимит суммы исчерпан")
            if route.daily_transactions_limit is not None and daily_count + 1 > route.daily_transactions_limit:
                return result(False, "Дневной лимит успешных платежей исчерпан")
            if route.weekly_transactions_limit is not None and weekly_count + 1 > route.weekly_transactions_limit:
                return result(False, "Недельный лимит успешных платежей исчерпан")
        return result(True)

    @staticmethod
    def balance_score(route: ProjectProviderRoute, evaluation: RouteEvaluation) -> tuple[int, Decimal, int]:
        ratios: list[Decimal] = []
        if route.daily_amount_limit:
            ratios.append(evaluation.daily_amount / route.daily_amount_limit)
        if route.weekly_amount_limit:
            ratios.append(evaluation.weekly_amount / route.weekly_amount_limit)
        if route.daily_transactions_limit:
            ratios.append(Decimal(evaluation.daily_count) / route.daily_transactions_limit)
        if route.weekly_transactions_limit:
            ratios.append(Decimal(evaluation.weekly_count) / route.weekly_transactions_limit)
        if route.max_transactions_10m:
            ratios.append(Decimal(evaluation.ten_minute_count) / route.max_transactions_10m)
        if route.max_transactions_hour:
            ratios.append(Decimal(evaluation.hourly_count) / route.max_transactions_hour)
        if route.max_all_transactions_hour:
            ratios.append(Decimal(evaluation.all_hour_count) / route.max_all_transactions_hour)
        if route.max_all_transactions_day:
            ratios.append(Decimal(evaluation.all_day_count) / route.max_all_transactions_day)
        if route.max_pending_transactions:
            ratios.append(Decimal(evaluation.pending_count) / route.max_pending_transactions)
        return route.priority, max(ratios, default=Decimal("0")), -route.weight

    @classmethod
    async def resolve_provider(cls, session: AsyncSession, project_id: uuid.UUID, amount: Decimal, provider_code: str | None) -> PaymentProvider:
        routes = await ProviderRouteDAO.list_by_project(session, project_id, active_only=True)
        if not routes:
            if not provider_code:
                raise HTTPException(status_code=422, detail={
                    "code": "no_active_routes",
                    "message": "No active payment route configured for this project",
                    "amount": str(amount),
                    "route_rejections": [],
                })
            provider = await ProviderDAO.get_by_code(session, provider_code)
            if not provider or not provider.is_active:
                raise HTTPException(status_code=404, detail="Active payment provider not found")
            return provider
        candidates: list[tuple[ProjectProviderRoute, PaymentProvider, RouteEvaluation]] = []
        evaluations: list[tuple[ProjectProviderRoute, PaymentProvider, RouteEvaluation]] = []
        route_rejections: list[dict] = []
        for route in routes:
            provider = await ProviderDAO.get(session, route.provider_id)
            if not provider:
                route_rejections.append({
                    "route_id": str(route.id), "route_name": route.name,
                    "reason": "Связанная платёжка не найдена",
                })
                continue
            if provider_code and provider.code != provider_code:
                route_rejections.append({
                    "route_id": str(route.id), "route_name": route.name, "provider_code": provider.code,
                    "reason": f"Запрошена другая платёжка: {provider_code}",
                })
                continue
            evaluation = await cls.evaluate(session, route, amount)
            evaluations.append((route, provider, evaluation))
            if evaluation.available:
                candidates.append((route, provider, evaluation))
            else:
                route_rejections.append({
                    "route_id": str(route.id),
                    "route_name": route.name,
                    "provider_code": provider.code,
                    "reason": evaluation.reason or "Маршрут недоступен",
                    "retry_after_seconds": evaluation.retry_after_seconds,
                    "constraints": {
                        "min_amount": str(route.min_amount) if route.min_amount is not None else None,
                        "max_amount": str(route.max_amount) if route.max_amount is not None else None,
                        "daily_amount_limit": str(route.daily_amount_limit) if route.daily_amount_limit is not None else None,
                        "daily_amount_used": str(evaluation.daily_amount),
                        "weekly_amount_limit": str(route.weekly_amount_limit) if route.weekly_amount_limit is not None else None,
                        "weekly_amount_used": str(evaluation.weekly_amount),
                        "max_pending_transactions": route.max_pending_transactions,
                        "pending_transactions": evaluation.pending_count,
                    },
                })
        if not candidates:
            cooldowns = [item.retry_after_seconds for _, _, item in evaluations if item.retry_after_seconds is not None]
            if cooldowns and len(cooldowns) == len(evaluations):
                logger.warning(
                    "No eligible payment route project=%s amount=%s cooldowns=%s",
                    project_id, amount, route_rejections,
                )
                raise HTTPException(status_code=429, detail={
                    "code": "route_post_terminal_cooldown",
                    "retry_after_seconds": min(cooldowns),
                    "amount": str(amount),
                    "route_rejections": route_rejections,
                })
            detail = {
                "code": "no_eligible_route",
                "message": "No enabled payment route can process this payment within its schedule and limits",
                "amount": str(amount),
                "route_rejections": route_rejections,
            }
            logger.warning("No eligible payment route project=%s diagnostics=%s", project_id, detail)
            raise HTTPException(status_code=422, detail=detail)
        return cls.pick_weighted(candidates)[1]

    @staticmethod
    def pick_weighted(candidates: list[tuple[ProjectProviderRoute, PaymentProvider, RouteEvaluation]]):
        """Split traffic by weight among the best-priority available routes.

        Lower priority wins outright; routes with a worse priority are a pure
        fallback used only when every better one is unavailable.
        """
        best_priority = min(item[0].priority for item in candidates)
        pool = [item for item in candidates if item[0].priority == best_priority]
        return SystemRandom().choices(pool, weights=[max(1, item[0].weight) for item in pool])[0]
