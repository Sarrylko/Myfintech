"""The morning order of scheduled jobs (times are UTC; Chicago is UTC-6 in winter, UTC-5 in summer)."""

from app.worker import celery_app

S = celery_app.conf.beat_schedule


def _minutes(name: str) -> int:
    c = S[name]["schedule"]
    (hour,), (minute,) = c.hour, c.minute
    return hour * 60 + minute


def test_accounts_refresh_in_the_morning():
    # 12:00 UTC = 6 AM CST / 7 AM CDT
    assert _minutes("sync-transactions-daily") == 12 * 60


def test_morning_order():
    assert (_minutes("sync-transactions-daily") < _minutes("sync-snaptrade-connections-daily")
            < _minutes("net-worth-snapshot-daily") < _minutes("categorize-daily"))
