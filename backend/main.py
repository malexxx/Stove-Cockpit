"""
Stove Cockpit Server — Point d'entrée principal FastAPI (HTTP pur + Pont Matter + API Compagnon Mode +).
Point d'assemblage léger : cycle de vie (lifespan), middlewares sécurité/CORS et montage des routeurs modulaires.
"""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime
import os
import sys
import time
from typing import Any

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from analytics import (
    calibrate_and_store_thermal_models,
    compute_kg_since_last_event,
    evaluate_and_persist_predictive_health,
    evaluate_legal_compliance,
    refresh_forecast_cache,
    rollup_daily_summary,
)
from clients import close_http_client, init_http_client, mqtt_bridge, notification_service, tempo_service
from config import APP_VERSION, DATA_DIR, DOCKER_VERSION, FRONTEND_DIST_DIR
from database import (
    add_container_log,
    db_log,
    get_active_mode,
    get_db,
    get_settings_dict,
    get_sys_db,
    init_all_databases,
    prune_database_retention,
    seed_simulation_db_if_empty,
)
from matter_service import matter_manager
from middleware.security import register_security_and_error_handlers
from routers.advisor import router as advisor_router
from routers.calibration import router as calibration_router
from routers.dashboard import (
    MAX_SSE_SUBSCRIBERS,
    notify_sse_shutdown,
    router as dashboard_router,
    set_shutting_down,
)
from routers.maintenance import router as maintenance_router
from routers.matter import router as matter_router
from routers.settings_profile import router as settings_profile_router
from routers.silence import router as silence_router
from routers.stove import router as stove_router
from routers.system import router as system_router
from services.api_token_service import get_or_create_api_token
from services.lifecycle import (
    install_windows_proactor_guard,
    prepare_scheduler_for_running_loop,
    scheduler,
)
from services.logging_handlers import attach_logging_handlers
from services.silence_service import (
    _auto_expire_silence_job,
    activate_silence_mode,
    deactivate_silence_mode,
    get_silence_state,
    get_silence_status,
    save_silence_state,
)
from services.storage_service import inspect_storage_persistence
from services.update_bootstrap import mark_active_release_healthy
from services.update_service import scheduled_update_check_job
from telemetry import collect_telemetry_cycle

__all__ = [
    "app",
    "scheduler",
    "MAX_SSE_SUBSCRIBERS",
    "activate_silence_mode",
    "deactivate_silence_mode",
    "get_silence_status",
    "get_silence_state",
    "save_silence_state",
]

install_windows_proactor_guard()
attach_logging_handlers()


def _install_win_loop_exception_filter() -> None:
    if sys.platform != "win32":
        return
    loop = asyncio.get_running_loop()
    orig_handler = loop.get_exception_handler()

    def _win_loop_exc_handler(lp, context):
        exc = context.get("exception")
        if isinstance(exc, ConnectionResetError) and getattr(exc, "winerror", None) == 10054:
            return
        if orig_handler:
            orig_handler(lp, context)
        else:
            lp.default_exception_handler(context)

    loop.set_exception_handler(_win_loop_exc_handler)


async def _restore_or_schedule_silence_on_startup(active_mode: str) -> None:
    st = get_silence_state()
    if not st.get("active"):
        return
    end_ep = float(st.get("end_epoch") or 0.0)
    rem_s = int(end_ep - time.time())
    if rem_s <= 0:
        db_log("INFO", "SILENCE", "Mode Silence ! expiré pendant l'arrêt du superviseur : restauration immédiate.", active_mode)
        try:
            await deactivate_silence_mode(is_auto_expired=True)
        except Exception as e:
            db_log("ERROR", "SILENCE", f"Échec restauration Silence au démarrage: {e}", active_mode)
        return
    end_dt = datetime.fromtimestamp(end_ep)
    scheduler.add_job(
        _auto_expire_silence_job,
        "date",
        run_date=end_dt,
        id="silence_timer_job",
        replace_existing=True,
    )
    db_log(
        "INFO",
        "SILENCE",
        f"Reprise du compte à rebours Silence ! ({rem_s}s restantes jusqu'à {end_dt.strftime('%H:%M:%S')}).",
        active_mode,
    )


def _run_daily_summary_and_cache(mode: str | None = None) -> dict[str, Any]:
    active_m = mode or get_active_mode()
    conn = get_db(active_m)
    try:
        rollup_daily_summary(conn)
        conn.commit()
        tm_count = conn.execute("SELECT COUNT(*) FROM thermal_model").fetchone()[0]
        t15_count = conn.execute("SELECT COUNT(*) FROM telemetry_15m").fetchone()[0]
        if int(tm_count) == 0 and int(t15_count) >= 12:
            calibrate_and_store_thermal_models(conn=conn, mode=active_m)
        else:
            refresh_forecast_cache(conn=conn, mode=active_m)
        events = [dict(r) for r in conn.execute("SELECT * FROM maintenance_events").fetchall()]
        kg_sweep = compute_kg_since_last_event(conn, "stove", ("sweep",))
        row_c = conn.execute("SELECT cat_service_hours FROM telemetry ORDER BY epoch DESC LIMIT 1").fetchone()
        cat_h = float(row_c["cat_service_hours"]) if (row_c and row_c["cat_service_hours"] is not None) else 1420.0
        health = evaluate_and_persist_predictive_health(conn=conn, mode=active_m)
    finally:
        conn.close()

    sconn = get_sys_db()
    try:
        hp_r = sconn.execute("SELECT * FROM house_profile WHERE id = 1").fetchone()
        sec_r = sconn.execute("SELECT * FROM secondary_heating_profile WHERE id = 1").fetchone()
    finally:
        sconn.close()
    legal = evaluate_legal_compliance(
        events,
        dict(hp_r) if hp_r else {},
        dict(sec_r) if sec_r else {},
        kg_sweep,
        cat_h,
    )
    return {"mode": active_m, "legal": legal, "health": health}


async def _nightly_maintenance_job() -> None:
    """Rétention 3 étages, agrégation daily_summary, prévisions Huber-Ridge et alertes J-30."""
    await asyncio.to_thread(prune_database_retention)
    info = await asyncio.to_thread(_run_daily_summary_and_cache)
    settings = get_settings_dict()
    webhook_url = (settings.get("webhook_url") or "").strip()
    if not webhook_url:
        return
    for ob in info["legal"]["obligations"]:
        if ob["status"] in ("DUE_SOON", "OVERDUE", "TONNAGE_WARN"):
            await notification_service.send_category_webhook(
                "legal_deadline_30d",
                webhook_url,
                f"📋 Échéance légale : {ob['label']}",
                ob["summary"],
                f"legal_{ob['key']}_{ob['status']}",
                info["mode"],
            )
    for prec in (info.get("health") or {}).get("precursors", []):
        await notification_service.process_stateful_alert(
            "predictive_warning",
            f"pred_{prec['family']}",
            str(prec.get("state") or "OK"),
            webhook_url,
            f"🛡️ {prec['title']}",
            prec["advice"],
            info["mode"],
        )


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialise les bases, le jeton API, le pool HTTP, APScheduler et le pont Matter puis arrête proprement."""
    set_shutting_down(False)
    _install_win_loop_exception_filter()

    init_all_databases()
    get_or_create_api_token()
    seed_simulation_db_if_empty()
    await asyncio.to_thread(_run_daily_summary_and_cache)
    await init_http_client()

    settings = get_settings_dict()
    try:
        interval_s = max(15, min(3600, int(float(settings.get("poll_interval_s", "120")))))
    except (ValueError, TypeError):
        interval_s = 120

    active_mode = get_active_mode()
    attach_logging_handlers()
    add_container_log(
        "INFO",
        "CONTAINER",
        f"Démarrage Stove Cockpit Server v{APP_VERSION} (mode={active_mode}, docker={DOCKER_VERSION})",
    )
    storage_info = inspect_storage_persistence()
    if storage_info["warning"]:
        add_container_log("WARNING", "STORAGE", storage_info["warning"])
        db_log("WARNING", "STORAGE", storage_info["warning"], active_mode)
    else:
        add_container_log(
            "INFO",
            "STORAGE",
            f"Stockage persistant vérifié ({storage_info['mount_type']} -> {storage_info['data_dir']}).",
        )

    prepare_scheduler_for_running_loop()
    scheduler.add_job(collect_telemetry_cycle, "interval", seconds=interval_s, id="telemetry_job", replace_existing=True)
    scheduler.add_job(
        _nightly_maintenance_job,
        "cron",
        hour=0,
        minute=10,
        id="retention_prune_job",
        replace_existing=True,
    )
    scheduler.add_job(
        tempo_service.check_and_notify_red_eve,
        "cron",
        hour=11,
        minute=15,
        id="tempo_daily_job",
        replace_existing=True,
    )
    scheduler.add_job(
        calibrate_and_store_thermal_models,
        "cron",
        day_of_week="sun",
        hour=3,
        minute=0,
        id="thermal_inertia_weekly_job",
        replace_existing=True,
    )
    scheduler.add_job(scheduled_update_check_job, "interval", hours=6, id="update_check_job", replace_existing=True)
    scheduler.start()

    if matter_manager.is_enabled():
        await matter_manager.ensure_started()
    if mqtt_bridge.is_configured():
        await asyncio.to_thread(mqtt_bridge.start)

    try:
        await collect_telemetry_cycle(active_mode)
    except Exception as e:
        db_log("ERROR", "STARTUP", f"Échec première collecte au démarrage : {str(e)}", active_mode)

    await _restore_or_schedule_silence_on_startup(active_mode)

    active_rel_id = os.environ.get("NOBIS_ACTIVE_RELEASE_ID", "").strip()
    if active_rel_id and await asyncio.to_thread(mark_active_release_healthy, DATA_DIR, active_rel_id):
        ok_msg = f"Mise à jour interne {active_rel_id} vérifiée et validée au démarrage."
        add_container_log("INFO", "UPDATE", ok_msg)
        db_log("INFO", "UPDATE", ok_msg, active_mode)

    try:
        yield
    except (asyncio.CancelledError, KeyboardInterrupt):
        pass
    finally:
        notify_sse_shutdown()
        if scheduler.running:
            scheduler.shutdown(wait=False)
        await asyncio.to_thread(mqtt_bridge.stop)
        await matter_manager.stop()
        await close_http_client()


app = FastAPI(
    title="Stove Cockpit Server — Supervision Micronova & Pont Matter",
    version=APP_VERSION,
    lifespan=lifespan,
)

register_security_and_error_handlers(app)

app.include_router(silence_router)
app.include_router(matter_router)
app.include_router(calibration_router)
app.include_router(stove_router)
app.include_router(system_router)
app.include_router(settings_profile_router)
app.include_router(advisor_router)
app.include_router(maintenance_router)
app.include_router(dashboard_router)

if os.path.isdir(FRONTEND_DIST_DIR):
    for sub in ("assets", "css", "js", "vendor", "icons", "static"):
        sub_path = os.path.join(FRONTEND_DIST_DIR, sub)
        if os.path.isdir(sub_path):
            app.mount(f"/{sub}", StaticFiles(directory=sub_path), name=f"dist_{sub}")

if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host="0.0.0.0", port=8080, reload=True)
