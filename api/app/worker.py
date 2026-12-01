from celery import Celery
from celery.schedules import crontab

from app.core.config import settings

celery_app = Celery(
    "myfintech",
    broker=settings.redis_url,
    backend=settings.redis_url,
)

celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="UTC",
    enable_utc=True,
    task_track_started=True,
    task_acks_late=True,
    worker_prefetch_multiplier=1,
    task_time_limit=1800,       # hard kill a hung task after 30 min
    task_soft_time_limit=1500,  # raise SoftTimeLimitExceeded at 25 min
    worker_max_tasks_per_child=200,  # recycle worker process to bound memory growth
)

# ─── Scheduled tasks (UTC) ────────────────────
celery_app.conf.beat_schedule = {
    # Reconciliation agent: statements vs bank, rent vs leases, manager fees (after payouts land)
    # Categorizer agent: each sync that adds transactions starts it (event bus); this daily run is the
    # catch-up for anything missed. 13:30 UTC is morning in Chicago, when the GPU PC is likely on.
    "categorize-daily": {
        "task": "app.services.categorizer.categorize_all",
        "schedule": crontab(hour=13, minute=30),
    },
    # Tax watcher: monthly snapshot, and two weeks before each estimated-tax due date
    "tax-watch-monthly": {
        "task": "app.services.tax_watcher.watch_all",
        "schedule": crontab(day_of_month=5, hour=14, minute=0),
    },
    "tax-watch-estimates": {
        "task": "app.services.tax_watcher.watch_all",
        "schedule": crontab(day_of_month=1, month_of_year="1,4,6,9", hour=14, minute=0),
    },
    # Property watchdog: weekly for renewals and vacancies (spending is also checked after statements)
    "property-watch-weekly": {
        "task": "app.services.property_watchdog.watch_all",
        "schedule": crontab(day_of_week=1, hour=14, minute=0),
    },
    # Data quality: weekly fix suggestions (the Data health list itself is live)
    "data-health-fixes-weekly": {
        "task": "app.services.data_health.suggest_all",
        "schedule": crontab(day_of_week=1, hour=14, minute=30),
    },
    # Weekly brief: Monday, after the property watchdog (14:00) and data-quality fixes (14:30)
    "weekly-brief": {
        "task": "app.services.weekly_brief.publish_all",
        "schedule": crontab(day_of_week=1, hour=15, minute=0),
    },
    "reconcile-monthly": {
        "task": "app.services.reconciliation.reconcile_all",
        "schedule": crontab(day_of_month=20, hour=14, minute=0),
    },
    # Morning refresh of every linked account: 12:00 UTC is 6 AM in Chicago in winter, 7 AM in
    # summer. Then the net-worth snapshot on the fresh numbers; the categorizer follows at 13:30.
    "sync-transactions-daily": {
        "task": "app.services.sync.sync_all_items",
        "schedule": crontab(hour=12, minute=0),
    },
    "sync-snaptrade-connections-daily": {
        "task": "app.services.snaptrade_sync.sync_all_snaptrade_connections",
        "schedule": crontab(hour=12, minute=15),
    },
    "net-worth-snapshot-daily": {
        "task": "app.services.networth.take_snapshot_all",
        "schedule": crontab(hour=12, minute=45),
    },
    # Event bus: re-send events that were missed (worker or Redis down at the time)
    "agent-events-sweep": {
        "task": "app.services.events.sweep_events",
        "schedule": crontab(minute="*/10"),
    },
    "refresh-property-valuations-weekly": {
        "task": "app.services.property.refresh_valuations",
        "schedule": crontab(hour=8, minute=0, day_of_week=1),
    },
    "refresh-investment-prices": {
        "task": "app.services.price_refresh.refresh_investment_prices",
        "schedule": crontab(minute="*/5"),  # every 5 min; task handles per-household interval check
    },
    # ── WhatsApp notifications ──────────────────
    "send-daily-summary": {
        "task": "app.services.notifications.send_daily_summary",
        "schedule": crontab(hour=8, minute=0),
    },
    "check-budget-alerts": {
        "task": "app.services.notifications.check_budget_alerts",
        "schedule": crontab(hour=9, minute=0),
    },
    "check-bill-reminders": {
        "task": "app.services.notifications.check_bill_reminders",
        "schedule": crontab(hour=9, minute=5),
    },
    "check-account-health": {
        "task": "app.services.notifications.check_account_health",
        "schedule": crontab(hour=9, minute=10),  # Daily at 09:10 UTC
    },
    "send-monthly-report": {
        "task": "app.services.notifications.send_monthly_report",
        "schedule": crontab(hour=8, minute=30, day_of_month=1),  # 1st of month 08:30 UTC
    },
    "check-gmail-alerts": {
        "task": "app.services.gmail_watch.check_gmail_alerts",
        "schedule": crontab(hour=9, minute=15),
    },
    # ── AI Financial Picture ────────────────────
    "generate-financial-pictures": {
        "task": "app.services.financial_picture.generate_all_financial_pictures",
        "schedule": crontab(hour=7, minute=15),  # Daily at 07:15 UTC (after net-worth snapshot)
    },
}

# Explicitly include task modules so the worker registers them on startup.
# autodiscover_tasks() only looks for a "tasks.py" file, which we don't use.
celery_app.conf.include = [
    "app.services.price_refresh",
    "app.services.sync",
    "app.services.plaid_sync",
    "app.services.snaptrade_sync",
    "app.services.networth",
    "app.services.property",
    "app.services.notifications",
    "app.services.gmail_watch",
    "app.services.financial_picture",
    "app.services.receipt_tasks",
    "app.services.document_intake",
    "app.services.reconciliation",
    "app.services.categorizer",
    "app.services.tax_watcher",
    "app.services.property_watchdog",
    "app.services.data_health",
    "app.services.weekly_brief",
    "app.services.events",
]
