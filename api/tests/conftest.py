"""Test setup.

Database tests run against TEST_DATABASE_URL (a separate `myfintech_test` database that
scripts/test-remote.sh creates and migrates). Each test runs inside a transaction that is rolled
back, so tests never see each other's rows. Without TEST_DATABASE_URL, database tests are skipped
and only the pure tests run.
"""

import os
import uuid
from datetime import date
from decimal import Decimal

import pytest

TEST_DB = os.environ.get("TEST_DATABASE_URL", "")
if TEST_DB:
    # Never let a test touch real data: everything must point at the test database
    assert TEST_DB.rsplit("/", 1)[-1].endswith("_test"), "TEST_DATABASE_URL must be a *_test database"
    os.environ["DATABASE_URL"] = TEST_DB

import app.main  # noqa: E402,F401  (registers every model)

needs_db = pytest.mark.skipif(not TEST_DB, reason="TEST_DATABASE_URL not set")


@pytest.fixture
async def db():
    if not TEST_DB:
        pytest.skip("TEST_DATABASE_URL not set")
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from sqlalchemy.pool import NullPool

    engine = create_async_engine(TEST_DB, poolclass=NullPool)
    async with engine.connect() as conn:
        trans = await conn.begin()
        session = AsyncSession(bind=conn, expire_on_commit=False, join_transaction_mode="create_savepoint")
        try:
            yield session
        finally:
            await session.close()
            await trans.rollback()
    await engine.dispose()


# ─── Factories ───────────────────────────────────────────────────────────────

class Make:
    """Small builders for test rows. Each flushes, so ids are set."""

    def __init__(self, db):
        self.db = db

    async def _add(self, obj):
        self.db.add(obj)
        await self.db.flush()
        return obj

    async def household(self):
        from app.models.user import Household
        return await self._add(Household(name=f"Test {uuid.uuid4().hex[:6]}"))

    async def user(self, hh, name="Alex Test"):
        from app.models.user import User
        return await self._add(User(household_id=hh.id, email=f"{uuid.uuid4().hex[:8]}@test.local",
                                    hashed_password="x", full_name=name, role="owner", is_active=True))

    async def property(self, hh, address="12 Test St", managed=False, price=200000):
        from app.models.property import Property
        return await self._add(Property(household_id=hh.id, address=address, is_property_managed=managed,
                                        purchase_price=Decimal(price), purchase_date=None))

    async def unit(self, prop, label="1"):
        from app.models.rental import Unit
        return await self._add(Unit(property_id=prop.id, unit_label=label, is_rentable=True))

    async def tenant(self, hh, name="Pat Renter"):
        from app.models.rental import Tenant
        return await self._add(Tenant(household_id=hh.id, name=name))

    async def lease(self, unit, tenant, start, end=None, rent=1500, status="active", deposit=None):
        from app.models.rental import Lease
        return await self._add(Lease(unit_id=unit.id, tenant_id=tenant.id, lease_start=start, lease_end=end,
                                     monthly_rent=Decimal(rent), status=status,
                                     deposit=Decimal(deposit) if deposit else None))

    async def account(self, hh, name="Checking", type_="depository"):
        from app.models.account import Account
        return await self._add(Account(household_id=hh.id, name=name, type=type_, is_manual=True))

    async def transaction(self, hh, account, name, amount, on: date, category=None):
        from datetime import datetime, timezone

        from app.models.account import Transaction
        return await self._add(Transaction(household_id=hh.id, account_id=account.id, name=name,
                                           amount=Decimal(str(amount)), plaid_category=category,
                                           date=datetime(on.year, on.month, on.day, tzinfo=timezone.utc)))


@pytest.fixture
def make(db):
    return Make(db)


@pytest.fixture(autouse=True)
def sent_events(monkeypatch):
    """Never hand events to the real worker from a test; record them instead."""
    from app.services import events

    sent = []
    monkeypatch.setattr(events, "_send", lambda event_id, countdown=0: sent.append((event_id, countdown)))
    return sent
