import asyncio
import secrets

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError

from app_base.core.database import database_ready
from app_base.core.errors import (
    ApiError,
    api_error_handler,
    infrastructure_error_handler,
    request_validation_error_handler,
    unhandled_exception_handler,
)
from app_base.core.lifespan import lifespan
from app_base.core.metrics import render_prometheus
from app_base.core.observability import setup_observability, worker_health
from app_base.core.settings import settings
from app_base.modules.auth.presentation.router import router as auth_router
from app_base.modules.notification.presentation import router as notification_router
from app_base.modules.observability.presentation.router import router as observability_router
from app_base.modules.partner.presentation.internal_router import router as partner_internal_router
from app_base.modules.partner.presentation.router import admin_router as partner_admin_router
from app_base.modules.partner.presentation.router import router as partner_router
from app_base.modules.payment.presentation.router import (
    admin_payment_router,
    admin_wallet_router,
    passenger_debt_router,
    wallet_router,
)
from app_base.modules.payment.presentation.router import internal_router as payment_internal_router
from app_base.modules.payment.presentation.router import return_router as payment_return_router
from app_base.modules.payment.presentation.router import router as payment_router
from app_base.modules.ride.presentation.capabilities_router import pro_router
from app_base.modules.ride.presentation.capabilities_router import router as capabilities_router
from app_base.modules.ride.presentation.comms_task_router import router as comms_task_router
from app_base.modules.ride.presentation.dispatch_admin_router import router as dispatch_admin_router
from app_base.modules.ride.presentation.driver_internal_router import router as driver_internal_router
from app_base.modules.ride.presentation.driver_router import admin_vehicle_router
from app_base.modules.ride.presentation.driver_router import router as driver_router
from app_base.modules.ride.presentation.fissa_internal_router import router as fissa_internal_router
from app_base.modules.ride.presentation.fissa_router import router as fissa_router
from app_base.modules.ride.presentation.kyc_internal_router import router as kyc_internal_router
from app_base.modules.ride.presentation.pricing_admin_router import router as pricing_admin_router
from app_base.modules.ride.presentation.rewards_router import driver_bonuses_router
from app_base.modules.ride.presentation.rewards_router import router as me_offers_router
from app_base.modules.ride.presentation.ride_admin_router import router as ride_admin_router
from app_base.modules.ride.presentation.router import places_router
from app_base.modules.ride.presentation.router import router as ride_router
from app_base.modules.ride.presentation.score_contract_router import router as score_contract_router
from app_base.modules.ride.presentation.summary_router import router as ride_summary_router
from app_base.modules.ride.presentation.support_context_router import router as support_context_router
from app_base.modules.ride.presentation.websocket import router as ride_ws_router

app = FastAPI(title=settings.app_name, lifespan=lifespan)
# P1-P6 (standard section 10): logs, tracing, X-Request-ID in and out, crash 500 included.
setup_observability(
    app,
    environment=settings.environment,
    component=settings.diddi_component,
    log_level=settings.log_level,
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_origin_regex=settings.cors_origin_regex,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_exception_handler(ApiError, api_error_handler)
app.add_exception_handler(RequestValidationError, request_validation_error_handler)
app.add_exception_handler(SQLAlchemyError, infrastructure_error_handler)
app.add_exception_handler(RedisError, infrastructure_error_handler)
app.add_exception_handler(Exception, unhandled_exception_handler)

app.include_router(auth_router, prefix="/v1")
app.include_router(notification_router, prefix="/v1")
app.include_router(observability_router, prefix="/v1")
app.include_router(capabilities_router, prefix="/v1")
app.include_router(me_offers_router, prefix="/v1")
app.include_router(driver_bonuses_router, prefix="/v1")
app.include_router(pro_router, prefix="/v1")
app.include_router(places_router, prefix="/v1")
app.include_router(fissa_router, prefix="/v1")
app.include_router(ride_router, prefix="/v1")
app.include_router(ride_summary_router)
app.include_router(score_contract_router)
app.include_router(comms_task_router)
app.include_router(support_context_router)
app.include_router(driver_internal_router)
app.include_router(kyc_internal_router)
app.include_router(ride_admin_router)
app.include_router(dispatch_admin_router)
app.include_router(pricing_admin_router)
app.include_router(fissa_internal_router)
app.include_router(partner_internal_router)
app.include_router(driver_router, prefix="/v1")
app.include_router(admin_vehicle_router, prefix="/v1")
app.include_router(payment_router, prefix="/v1")
app.include_router(passenger_debt_router, prefix="/v1")
app.include_router(wallet_router, prefix="/v1")
app.include_router(admin_wallet_router, prefix="/v1")
app.include_router(admin_payment_router, prefix="/v1")
app.include_router(partner_admin_router, prefix="/v1")
app.include_router(partner_router, prefix="/v1")
app.include_router(ride_ws_router, prefix="/v1")
app.include_router(payment_internal_router)
app.include_router(payment_return_router)


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "app": settings.app_name, "service": "diddigo", "version": settings.service_version}


@app.get("/ready")
async def readiness(request: Request) -> Response:
    try:
        db_ok = await asyncio.wait_for(database_ready(), timeout=2.5)
    except Exception:
        db_ok = False
    redis_pool = getattr(request.app.state, "redis", None)
    try:
        redis_ok = redis_pool is not None and bool(await asyncio.wait_for(redis_pool.ping(), timeout=2.5))
    except Exception:
        redis_ok = False
    payload = {
        "status": "ready"
        if db_ok and redis_ok and all(v == "ok" for v in worker_health().values())
        else ("degraded" if db_ok and redis_ok else "unavailable"),
        "app": settings.app_name,
        "components": {
            "database": "ok" if db_ok else "unavailable",
            "redis": "ok" if redis_ok else "unavailable",
            "workers": worker_health(),
        },
    }
    return JSONResponse(status_code=200 if db_ok and redis_ok else 503, content=payload)


def _metrics_response(request: Request) -> Response:
    if not settings.observability_metrics_token:
        return Response("metrics not configured\n", status_code=503, media_type="text/plain")
    authorization = request.headers.get("authorization", "")
    supplied = authorization.removeprefix("Bearer ").strip()
    if not secrets.compare_digest(supplied, settings.observability_metrics_token):
        return Response("unauthorized\n", status_code=401, media_type="text/plain")
    return Response(render_prometheus(), media_type="text/plain; version=0.0.4; charset=utf-8")


@app.get("/internal/metrics", include_in_schema=False)
def internal_metrics(request: Request) -> Response:
    return _metrics_response(request)


@app.get("/metrics", include_in_schema=False)
def metrics(request: Request) -> Response:
    return _metrics_response(request)
