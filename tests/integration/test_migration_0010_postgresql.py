from __future__ import annotations

import os
import subprocess
import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from shop_bot.core.exceptions import PaymentEventUnavailable
from shop_bot.domain.entities.subscription import SubscriptionPeriod
from shop_bot.domain.services.subscription_access import calculate_access
from shop_bot.infrastructure.persistence.repositories.payments import PaymentRepository
from shop_bot.infrastructure.persistence.sqlalchemy.schema import assert_schema_at_head


ROOT = Path(__file__).resolve().parents[2]
DATABASE_ENV = "PROJECTVPN_MIGRATION_0010_TEST_DATABASE_URL"
DATABASE_URL = os.getenv(DATABASE_ENV)

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.postgresql,
    pytest.mark.skipif(
        not DATABASE_URL,
        reason=f"set {DATABASE_ENV} to a disposable PostgreSQL 15+ database",
    ),
]


def _asyncpg_url(raw_url: str) -> URL:
    url = make_url(raw_url)
    if url.drivername in {"postgres", "postgresql"}:
        return url.set(drivername="postgresql+asyncpg")
    if url.drivername != "postgresql+asyncpg":
        raise ValueError(f"{DATABASE_ENV} must use PostgreSQL/asyncpg")
    return url


def _migrate(
    revision: str, database_url: str, *, action: str = "upgrade", expect_expiry_guard: bool = False,
    expect_delivery_guard: bool = False, guard: str | None = None,
) -> None:
    environment = os.environ.copy()
    environment["DATABASE_URL"] = database_url
    result = subprocess.run(
        [sys.executable, "-m", "alembic", action, revision],
        cwd=ROOT,
        env=environment,
        check=not (expect_expiry_guard or expect_delivery_guard or guard),
        stderr=subprocess.PIPE if expect_expiry_guard or expect_delivery_guard or guard else None,
        text=True,
    )
    if guard:
        assert result.returncode != 0 and guard in result.stderr
    if expect_delivery_guard:
        assert result.returncode != 0
        assert "Cannot downgrade 0013: expiry delivery history would be lost" in result.stderr
    if expect_expiry_guard:
        assert result.returncode != 0
        assert "Cannot downgrade 0012: VPN expiry history would be lost" in result.stderr


def _sqlstate(error: DBAPIError) -> str | None:
    return getattr(error.orig, "sqlstate", None) or getattr(
        error.orig, "sql_state", None
    )


@asynccontextmanager
async def _migration_database(*, clean: bool = False):
    assert DATABASE_URL is not None
    target = _asyncpg_url(DATABASE_URL)
    # A dedicated second database is provisioned in CI. With a single local test
    # DSN run the same two paths consecutively, resetting only that test schema.
    if clean and os.getenv("PROJECTVPN_CLEAN_TEST_DATABASE_URL"):
        reference = _asyncpg_url(os.environ["PROJECTVPN_CLEAN_TEST_DATABASE_URL"])
        if (reference.host, reference.port) != (target.host, target.port) or reference.database == target.database:
            raise ValueError("The empty reference must be a separate database on the test server")
        if reference.database not in {"projectvpn_clean", "projectvpn_clean_test"}:
            raise ValueError("Use the disposable projectvpn_clean database")
        target = reference
    database_url = target.render_as_string(hide_password=False)
    engine = create_async_engine(database_url, isolation_level="AUTOCOMMIT")

    try:
        async with engine.connect() as connection:
            version = int(await connection.scalar(text("SHOW server_version_num")))
            assert version >= 150000
            await connection.execute(text("DROP SCHEMA IF EXISTS public CASCADE"))
            await connection.execute(text("CREATE SCHEMA public AUTHORIZATION CURRENT_USER"))

        yield engine, database_url
    finally:
        async with engine.connect() as connection:
            await connection.execute(text("DROP SCHEMA IF EXISTS public CASCADE"))
            await connection.execute(text("CREATE SCHEMA public AUTHORIZATION CURRENT_USER"))
        await engine.dispose()


async def test_real_postgresql_0010_rolling_upgrade_contract() -> None:
    async with _migration_database() as (engine, database_url):
        _migrate("20260820_0006", database_url)
        async with engine.connect() as connection:
            await connection.execute(text("""
                INSERT INTO nodes (node_key, display_name, api_base_url)
                VALUES ('unseen', 'Unseen', 'https://first.example.test'),
                       ('known', 'Known', 'https://second.example.test')
            """))
            await connection.execute(text("""
                INSERT INTO node_status (node_id, health_status, agent_version)
                SELECT node_id, 'online', 'original' FROM nodes WHERE node_key = 'known'
            """))

        _migrate("20260906_0008", database_url)
        values = dict(
            payment_order_id=None, payment_attempt_id=None, event_type="payment.failed",
            event_key="rolling", status="received", payload={}, occurred_at=datetime.now(UTC),
        )
        async with engine.connect() as connection:
            payments = PaymentRepository(connection)
            first = await payments.create_payment_event(provider="one", **values)
            assert first == await payments.create_payment_event(provider="one", **values)
            with pytest.raises(PaymentEventUnavailable):
                await payments.create_payment_event(provider="two", **values)

        _migrate("20260906_0009", database_url)
        async with engine.connect() as connection:
            second = await PaymentRepository(connection).create_payment_event(provider="two", **values)
            assert first["payment_event_id"] != second["payment_event_id"]

        async with engine.connect() as connection:
            before_id = int(
                await connection.scalar(
                    text(
                        """
                        INSERT INTO outbox_events (
                            event_name, aggregate_type, aggregate_id, status, payload
                        ) VALUES (
                            'legacy_before_0010', 'vpn_configuration', 7, 'pending',
                            '{"phase":"before"}'::jsonb
                        )
                        RETURNING outbox_event_id
                        """
                    )
                )
            )
            assert await connection.scalar(
                text(
                    "SELECT count(*) FROM audit_events "
                    "WHERE legacy_outbox_event_id = :legacy_id"
                ),
                {"legacy_id": before_id},
            ) == 0

        _migrate("20260913_0010", database_url)

        async with engine.connect() as connection:
            catch_up_payload = await connection.scalar(
                text(
                    "SELECT payload FROM audit_events "
                    "WHERE legacy_outbox_event_id = :legacy_id"
                ),
                {"legacy_id": before_id},
            )
            assert catch_up_payload == {"phase": "before"}

            after_id = int(
                await connection.scalar(
                    text(
                        """
                        INSERT INTO outbox_events (
                            event_name, aggregate_type, aggregate_id, status, payload
                        ) VALUES (
                            'legacy_after_0010', 'vpn_configuration', 8, 'pending',
                            '{"phase":"after"}'::jsonb
                        )
                        RETURNING outbox_event_id
                        """
                    )
                )
            )
            mirrored_payload = await connection.scalar(
                text(
                    "SELECT payload FROM audit_events "
                    "WHERE legacy_outbox_event_id = :legacy_id"
                ),
                {"legacy_id": after_id},
            )
            assert mirrored_payload == {"phase": "after"}

            assert await connection.scalar(
                text("SELECT to_regclass('public.outbox_events')")
            ) == "outbox_events"
            assert await connection.scalar(
                text("SELECT version_num FROM alembic_version")
            ) == "20260913_0010"
            index_definitions = list(
                (
                    await connection.execute(
                        text(
                            "SELECT indexdef FROM pg_indexes "
                            "WHERE schemaname = 'public' AND tablename = 'audit_events'"
                        )
                    )
                ).scalars()
            )
            assert any(
                "(aggregate_type, aggregate_id, created_at DESC)" in definition
                for definition in index_definitions
            )
            assert any(
                "(event_name, created_at DESC)" in definition
                for definition in index_definitions
            )

        with pytest.raises(DBAPIError) as update_error:
            async with engine.connect() as connection:
                await connection.execute(
                    text(
                        "UPDATE audit_events SET event_name = 'mutated' "
                        "WHERE legacy_outbox_event_id = :legacy_id"
                    ),
                    {"legacy_id": before_id},
                )
        assert _sqlstate(update_error.value) == "55000"

        with pytest.raises(DBAPIError) as delete_error:
            async with engine.connect() as connection:
                await connection.execute(
                    text(
                        "DELETE FROM audit_events "
                        "WHERE legacy_outbox_event_id = :legacy_id"
                    ),
                    {"legacy_id": before_id},
                )
        assert _sqlstate(delete_error.value) == "55000"

        _migrate("20261212_0011", database_url)
        async with engine.connect() as connection:
            rows = await connection.execute(text("""
                SELECT node_key, health_status, agent_version, node_status.last_checked_at
                FROM nodes JOIN node_status USING (node_id) ORDER BY node_key
            """))
            assert rows.all() == [
                ("known", "online", "original", None),
                ("unseen", "unknown", None, None),
            ]

        # Later revisions must preserve the audit rows written around 0010.
        _migrate("head", database_url)
        async with engine.connect() as connection:
            assert await connection.scalar(
                text(
                    "SELECT count(*) FROM audit_events "
                    "WHERE legacy_outbox_event_id IN (:before_id, :after_id)"
                ),
                {"before_id": before_id, "after_id": after_id},
            ) == 2


async def _seed_before_0012(conn: AsyncConnection, now: datetime) -> dict[str, datetime | None]:
    # The nearest boundary is a day away, so the Alembic subprocess sees the same window.
    intervals = {
        "chain": [(-3, 5, True), (-1, 1, True), (2, 8, True), (8, 10, True), (11, 12, True)],
        "refund": [(-2, 3, True), (3, 6, False), (6, 9, True)],
        "gap": [(-5, -1, True), (1, 4, True)],
        "empty": [],
        "paused": [(-1, 3, True)],
        "revoked": [(-1, 5, True)],
        "issuing": [(-1, 5, True)],
        "long": [(i, i + 1, True) for i in range(-200, 1050)],
    }
    await conn.execute(text("INSERT INTO tariffs (tariff_name) VALUES ('month')"))
    await conn.execute(text("INSERT INTO servers (server_name, host) VALUES ('test', 'test.invalid')"))
    await conn.execute(text("""
        INSERT INTO server_endpoints (server_id, protocol, port) VALUES (1, 'vless', 443)
    """))
    await conn.execute(text("INSERT INTO users (name_or_nick) VALUES (:name)"),
                       [{"name": name} for name in intervals])
    await conn.execute(text("""
        INSERT INTO subscriptions (user_id, tariff_id, status)
        SELECT user_id, 1, CASE WHEN name_or_nick = 'paused' THEN 'paused' ELSE 'active' END
        FROM users
    """))
    await conn.execute(text("""
        INSERT INTO vpn_configurations (
            subscription_id, server_endpoint_id, client_uuid, display_name, generation,
            status, desired_state
        )
        SELECT subscription_id, 1, gen_random_uuid(), name_or_nick, 3,
               CASE name_or_nick WHEN 'revoked' THEN 'revoked' WHEN 'issuing' THEN 'provisioning'
                    ELSE 'active' END,
               CASE WHEN name_or_nick = 'revoked' THEN 'revoked' ELSE 'active' END
        FROM subscriptions JOIN users USING (user_id)
    """))
    expected = {}
    subscriptions = await conn.execute(text("""
        SELECT subscription_id, name_or_nick, status FROM subscriptions JOIN users USING (user_id)
    """))
    for sid, name, status in subscriptions:
        periods = [
            SubscriptionPeriod(
                id=None, subscription_id=sid, starts_at=now + timedelta(days=start),
                expires_at=now + timedelta(days=end), is_paid=paid, created_at=now - timedelta(days=201),
            )
            for start, end, paid in intervals[name]
        ]
        if periods:
            await conn.execute(text("""
                INSERT INTO subscription_periods (
                    subscription_id, starts_at, expires_at, is_paid, created_at
                ) VALUES (:sid, :start, :end, :paid, :created)
            """), [
                dict(sid=sid, start=p.starts_at, end=p.expires_at, paid=p.is_paid, created=p.created_at)
                for p in periods
            ])
        access = calculate_access(now=now, status=status, periods=periods)
        expected[name] = None if name == "revoked" else access.access_until

    # Financial provenance, a completed issuance with a stale date and its audit must survive.
    for query in (
        """INSERT INTO payment_orders (user_id, tariff_id, provider, status, amount_minor,
               currency, requested_period_days, idempotency_key)
           SELECT user_id, 1, 'dummy', 'paid', 9900, 'RUB', 3, 'renewal'
           FROM users WHERE name_or_nick = 'refund'""",
        """INSERT INTO provider_transactions (payment_order_id, provider, transaction_type,
               provider_transaction_key, transaction_status, amount_minor, currency)
           VALUES (1, 'dummy', 'refund', 'refund-1', 'succeeded', 9900, 'RUB')""",
        "UPDATE subscription_periods SET payment_order_id = 1 WHERE NOT is_paid",
        """INSERT INTO panel_provision_tasks (vpn_configuration_id, subscription_id, vpn_generation,
               status, idempotency_key, payload, completed_at)
           SELECT vpn_configuration_id, subscription_id, generation, 'succeeded', 'issuance',
                  '{"expiryTime": 1}', now()
           FROM vpn_configurations WHERE display_name = 'chain'""",
        """INSERT INTO audit_events (event_name, aggregate_type, aggregate_id, payload)
           VALUES ('refunded', 'payment_order', 1, '{}')""",
    ):
        await conn.execute(text(query))
    return expected


async def _legacy_rows(conn: AsyncConnection) -> dict:
    return {
        table: (await conn.execute(text(f"SELECT * FROM {table} ORDER BY 1"))).all()
        for table in (
            "vpn_configurations", "subscriptions", "subscription_periods", "payment_orders",
            "payment_attempts", "provider_transactions", "panel_provision_tasks", "audit_events",
        )
    }


async def _schema_contract(conn: AsyncConnection) -> list:
    return (await conn.execute(text("""
        SELECT 'column', table_name, column_name,
               concat_ws('|', ordinal_position, udt_name, is_nullable, is_identity, identity_generation,
                         column_default, character_maximum_length, numeric_precision, numeric_scale)
        FROM information_schema.columns WHERE table_schema = 'public'
        UNION ALL
        SELECT 'index', tablename, indexname, indexdef FROM pg_indexes WHERE schemaname = 'public'
        UNION ALL
        SELECT 'constraint', c.relname, k.conname, pg_get_constraintdef(k.oid)
        FROM pg_constraint k JOIN pg_class c ON c.oid = k.conrelid
        WHERE c.relnamespace = 'public'::regnamespace
        UNION ALL
        SELECT 'trigger', c.relname, t.tgname, pg_get_triggerdef(t.oid)
        FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid
        WHERE c.relnamespace = 'public'::regnamespace AND NOT t.tgisinternal
        ORDER BY 1, 2, 3, 4
    """))).all()


async def test_clean_and_0011_upgrade_keep_paid_access_refunds_and_pending_work() -> None:
    async with _migration_database(clean=True) as (engine, database_url):
        _migrate("head", database_url)
        await assert_schema_at_head(engine)
        async with engine.connect() as conn:
            reference = await _schema_contract(conn)
            assert all(not rows for rows in (await _legacy_rows(conn)).values())
        _migrate("head", database_url)
        async with engine.connect() as conn:
            assert await _schema_contract(conn) == reference
            assert all(not rows for rows in (await _legacy_rows(conn)).values())

    async with _migration_database() as (engine, database_url):
        _migrate("20261212_0011", database_url)
        async with engine.connect() as conn:
            expected = await _seed_before_0012(conn, await conn.scalar(text("SELECT now()")))
            await conn.execute(text("""
                INSERT INTO panel_provision_tasks (vpn_configuration_id, subscription_id, vpn_generation,
                                                    status, idempotency_key)
                SELECT vpn_configuration_id, subscription_id, generation, 'pending', 'pending-before-upgrade'
                FROM vpn_configurations WHERE display_name = 'issuing'
            """))
            await conn.execute(text("""
                INSERT INTO payment_orders (user_id, tariff_id, provider, status, amount_minor,
                                            currency, requested_period_days, idempotency_key)
                SELECT user_id, 1, 'yookassa', 'pending', 9900, 'RUB', 30, 'pending-before-upgrade'
                FROM users WHERE name_or_nick = 'chain'
            """))
            await conn.execute(text("""
                INSERT INTO payment_attempts (payment_order_id, provider, status, provider_payment_id)
                SELECT payment_order_id, provider, 'pending', 'fixture-invoice'
                FROM payment_orders WHERE idempotency_key = 'pending-before-upgrade'
            """))
            before = await _legacy_rows(conn)
            assert all(before.values())
            assert len(before["panel_provision_tasks"]) == len(before["payment_orders"]) == 2

        checks = None
        for _ in range(2):
            _migrate("head", database_url)
            await assert_schema_at_head(engine)
            async with engine.connect() as conn:
                assert await _schema_contract(conn) == reference
                assert await _legacy_rows(conn) == before
                await _check_expiry_backfill(conn, expected)
                scheduled = (await conn.execute(text("""
                    SELECT c.*, a.provider_payment_id FROM payment_checks c
                    JOIN payment_attempts a USING (payment_order_id, payment_attempt_id)
                """))).mappings().all()
                assert len(scheduled) == 1 and scheduled[0]["status"] == "waiting"
                assert scheduled[0]["provider_payment_id"] == "fixture-invoice"
                if checks is not None:
                    assert scheduled == checks
                checks = scheduled


async def _expiry_contract(conn: AsyncConnection) -> list:
    rows = await conn.execute(text("""
        SELECT indexname, indexdef FROM pg_indexes
        WHERE schemaname = 'public'
          AND tablename IN ('vpn_expiry_states', 'vpn_expiry_tasks', 'node_tasks')
        UNION ALL
        SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint
        WHERE conrelid IN ('vpn_expiry_states'::regclass, 'vpn_expiry_tasks'::regclass)
        ORDER BY 1
    """))
    return rows.all()


async def _check_expiry_backfill(conn: AsyncConnection, expected: dict) -> None:
    result = await conn.execute(text("""
        SELECT v.display_name, s.* FROM vpn_configurations v
        JOIN vpn_expiry_states s USING (vpn_configuration_id)
    """))
    states = {row["display_name"]: row for row in result.mappings()}
    assert states.keys() == expected.keys()
    for name, until in expected.items():
        state = states[name]
        assert state["desired_expires_at"] == until, name
        assert state["status"] == ("unknown" if until else "no_access"), name
        assert state["observed_at"] is state["observed_expires_at"] is state["last_error"] is None
        assert state["expiry_revision"] == 0
        assert state["server_endpoint_id"] == 1
        assert state["vpn_generation"] == 3
    assert await conn.scalar(text("SELECT count(*) FROM vpn_expiry_tasks")) == 0


async def _check_expiry_indexes(conn: AsyncConnection, tmp_path: Path) -> None:
    await conn.execute(text("""
        INSERT INTO vpn_expiry_tasks (
            vpn_configuration_id, server_endpoint_id, vpn_generation, expiry_revision,
            desired_expires_at, event_key, idempotency_key, status, attempts,
            next_retry_at, lease_token, lease_expires_at, completed_at
        )
        SELECT vpn_configuration_id, s.server_endpoint_id, vpn_generation, i,
               desired_expires_at, 'event-' || i, 'operation-' || i,
               CASE i % 10 WHEN 0 THEN 'pending' WHEN 1 THEN 'in_progress' ELSE 'succeeded' END,
               1, now() - i * interval '1 second',
               CASE WHEN i % 10 = 1 THEN gen_random_uuid() END,
               CASE WHEN i % 10 = 1 THEN now() - i * interval '1 second' END,
               CASE WHEN i % 10 > 1 THEN now() END
        FROM vpn_expiry_states s JOIN vpn_configurations USING (vpn_configuration_id)
        CROSS JOIN generate_series(1, 10000) AS i WHERE display_name = 'chain'
    """))
    await conn.execute(text("ANALYZE vpn_expiry_tasks"))
    for status, column, index in (
        ("pending", "next_retry_at", "idx_vpn_expiry_tasks_due"),
        ("in_progress", "lease_expires_at", "idx_vpn_expiry_tasks_stale"),
    ):
        result = await conn.execute(text(f"""
            EXPLAIN (ANALYZE, BUFFERS)
            SELECT vpn_expiry_task_id FROM vpn_expiry_tasks
            WHERE status = '{status}' AND {column} <= now()
            ORDER BY {column}, vpn_expiry_task_id LIMIT 20
        """))
        plan = "\n".join(result.scalars())
        (tmp_path / f"{index}.txt").write_text(plan, encoding="utf-8")
        assert index in plan, plan

    for assignment, sqlstate in (
        ("expiry_revision = 2", "23505"),
        ("event_key = 'event-2'", "23505"),
        ("idempotency_key = 'operation-2'", "23505"),
        ("lease_token = NULL", "23514"),
        ("attempts = -1", "23514"),
        ("vpn_configuration_id = -1", "23503"),
    ):
        with pytest.raises(DBAPIError) as error:
            await conn.execute(text(f"""
                UPDATE vpn_expiry_tasks SET {assignment} WHERE event_key = 'event-1'
            """))
        assert _sqlstate(error.value) == sqlstate, assignment


async def test_real_postgresql_0012_expiry_upgrade_and_rollback(tmp_path: Path) -> None:
    async with _migration_database() as (engine, database_url):
        _migrate("head", database_url)
        _migrate("head", database_url)
        await assert_schema_at_head(engine)
        async with engine.connect() as conn:
            clean_contract = await _expiry_contract(conn)
            assert "uq_node_tasks_vpn_operation_generation" in dict(clean_contract)
            await _check_expiry_backfill(conn, {})

        _migrate("20261212_0011", database_url, action="downgrade")
        async with engine.connect() as conn:
            now = await conn.scalar(text("SELECT CURRENT_TIMESTAMP"))
            expected = await _seed_before_0012(conn, now)
            legacy = await _legacy_rows(conn)

        _migrate("head", database_url)
        async with engine.connect() as conn:
            assert await _expiry_contract(conn) == clean_contract
            await _check_expiry_backfill(conn, expected)

        # The old executable requires 0011. Rolling back unmodified backfill must be safe.
        _migrate("20261212_0011", database_url, action="downgrade")
        async with engine.connect() as conn:
            assert await conn.scalar(text("SELECT version_num FROM alembic_version")) == "20261212_0011"
            for table in ("vpn_expiry_tasks", "vpn_expiry_states"):
                assert await conn.scalar(text("SELECT to_regclass(:name)"), {"name": table}) is None
            assert await _legacy_rows(conn) == legacy

        _migrate("head", database_url)
        scripts = ScriptDirectory.from_config(Config(str(ROOT / "alembic.ini")))
        backfill = scripts.get_revision("20261212_0012").module.backfill_expiry_states
        async with engine.connect() as conn:
            await _check_expiry_backfill(conn, expected)
            with pytest.raises(DBAPIError) as error:
                await conn.execute(text("UPDATE vpn_expiry_states SET observed_at = now()"))
            assert _sqlstate(error.value) == "23514"

            # Replay a partial batch from its checkpoint, then repeat the whole backfill.
            await conn.execute(text("DELETE FROM vpn_expiry_states WHERE vpn_configuration_id > 2"))
            inserted = await conn.run_sync(backfill, as_of=now, batch_size=2, after_id=2)
            assert inserted == len(expected) - 2
            await _check_expiry_backfill(conn, expected)
            await conn.execute(text("""
                UPDATE vpn_expiry_states SET status = 'confirmed', observed_at = now(),
                       observed_expires_at = desired_expires_at, expiry_revision = 7
                WHERE desired_expires_at IS NOT NULL
            """))
            snapshot = text("SELECT * FROM vpn_expiry_states ORDER BY vpn_configuration_id")
            newer = (await conn.execute(snapshot)).all()
            assert await conn.run_sync(backfill, as_of=now + timedelta(days=30), batch_size=2) == 0
            assert (await conn.execute(snapshot)).all() == newer

        _migrate("head", database_url)
        _migrate("20261212_0011", database_url, action="downgrade", expect_expiry_guard=True)
        async with engine.connect() as conn:
            assert (await conn.execute(snapshot)).all() == newer
            assert await conn.scalar(text("SELECT count(*) FROM vpn_expiry_tasks")) == 0

            # Verify the independent task guard with only pristine states remaining.
            await conn.execute(text("DELETE FROM vpn_expiry_states WHERE expiry_revision > 0"))
            await conn.run_sync(backfill, as_of=now)
            await _check_expiry_backfill(conn, expected)
            await _check_expiry_indexes(conn, tmp_path)

        _migrate("20261212_0011", database_url, action="downgrade", expect_expiry_guard=True)
        await assert_schema_at_head(engine)
        async with engine.connect() as conn:
            assert await conn.scalar(text("SELECT count(*) FROM vpn_expiry_tasks")) == 10_000
            assert await _legacy_rows(conn) == legacy


async def test_real_postgresql_0013_preserves_paid_microseconds_on_upgrade_and_refuses_loss() -> None:
    async with _migration_database() as (engine, database_url):
        _migrate("20261212_0011", database_url)
        async with engine.connect() as conn:
            now = (await conn.scalar(text("SELECT CURRENT_TIMESTAMP"))).replace(microsecond=123987)
            expected = await _seed_before_0012(conn, now)
        _migrate("20261212_0012", database_url)
        async with engine.connect() as conn:
            await conn.execute(text("""
                UPDATE vpn_expiry_states SET status = 'mismatch', observed_at = now(),
                       observed_expires_at = date_trunc('milliseconds', desired_expires_at)
                WHERE desired_expires_at IS NOT NULL
            """))
        _migrate("20261212_0013", database_url)
        async with engine.connect() as conn:
            rows = (await conn.execute(text("""
                SELECT display_name, e.status, desired_expires_at, observed_expires_at
                FROM vpn_expiry_states e JOIN vpn_configurations USING (vpn_configuration_id)
                WHERE desired_expires_at IS NOT NULL
            """))).all()
            assert rows
            for name, status, target, observed in rows:
                assert status == "recheck" and target == expected[name]
                assert observed == target.replace(microsecond=123000)
            await conn.execute(text("""
                UPDATE vpn_expiry_states SET status = 'confirmed' WHERE status = 'recheck'
            """))
            with pytest.raises(DBAPIError) as error:
                await conn.execute(text("""
                    UPDATE vpn_expiry_states SET observed_expires_at = observed_expires_at - interval '1 millisecond'
                    WHERE status = 'confirmed'
                """))
            assert _sqlstate(error.value) == "23514"
        _migrate("20261212_0012", database_url, action="downgrade", expect_delivery_guard=True)
        async with engine.connect() as conn:
            assert await conn.scalar(text("SELECT version_num FROM alembic_version")) == "20261212_0013"
            assert await conn.scalar(text("SELECT count(*) FROM vpn_expiry_states WHERE status='confirmed'")) == len(rows)


async def test_0014_rollback_discards_only_sweep_progress_and_preserves_delivery() -> None:
    async with _migration_database() as (engine, database_url):
        _migrate("20261212_0011", database_url)
        async with engine.connect() as conn:
            now = await conn.scalar(text("SELECT CURRENT_TIMESTAMP"))
            await _seed_before_0012(conn, now)
        _migrate("20261212_0014", database_url)
        snapshot = text("SELECT * FROM vpn_expiry_states ORDER BY vpn_configuration_id")
        delivery = text("SELECT * FROM vpn_expiry_tasks ORDER BY vpn_expiry_task_id")
        async with engine.connect() as conn:
            await conn.execute(text("""
                INSERT INTO vpn_expiry_scan(scan_id, after_id, window_start, reads, repairs)
                VALUES (1, 17, now(), 12, 2)
            """))
            await conn.execute(text("""
                UPDATE vpn_expiry_states SET status = 'pending', expiry_revision = 1
                WHERE desired_expires_at IS NOT NULL
            """))
            await conn.execute(text("""
                INSERT INTO vpn_expiry_tasks (
                    vpn_configuration_id, server_endpoint_id, vpn_generation, expiry_revision,
                    desired_expires_at, event_key, idempotency_key, next_retry_at
                ) SELECT vpn_configuration_id, server_endpoint_id, vpn_generation, expiry_revision,
                         desired_expires_at, 'payment:' || vpn_configuration_id,
                         'expiry:' || vpn_configuration_id || ':' || vpn_generation || ':' || expiry_revision, now()
                  FROM vpn_expiry_states WHERE status = 'pending'
            """))
            states = (await conn.execute(snapshot)).all()
            tasks = (await conn.execute(delivery)).all()
            assert states and tasks
        _migrate("20261212_0013", database_url, action="downgrade")
        async with engine.connect() as conn:
            assert await conn.scalar(text("SELECT to_regclass('vpn_expiry_scan')")) is None
            assert (await conn.execute(snapshot)).all() == states
            assert (await conn.execute(delivery)).all() == tasks
        _migrate("20261212_0014", database_url)
        async with engine.connect() as conn:
            assert await conn.scalar(text("SELECT version_num FROM alembic_version")) == "20261212_0014"
        _migrate("head", database_url)
        await assert_schema_at_head(engine)
        async with engine.connect() as conn:
            assert await conn.scalar(text("SELECT count(*) FROM vpn_expiry_scan")) == 0
            assert (await conn.execute(snapshot)).all() == states
            assert (await conn.execute(delivery)).all() == tasks


async def test_0015_effects_survive_roundtrip_and_ambiguous_history_is_preserved() -> None:
    async with _migration_database() as (engine, database_url):
        _migrate("20261212_0014", database_url)
        async with engine.connect() as conn:
            for stmt in (
                "INSERT INTO users (name_or_nick) VALUES ('customer')",
                "INSERT INTO tariffs (tariff_name) VALUES ('month')",
                """INSERT INTO payment_orders (user_id,tariff_id,provider,status,amount_minor,
                       currency,requested_period_days,idempotency_key)
                   VALUES (1,1,'yookassa','paid',1000,'RUB',30,'order')""",
                """INSERT INTO payment_attempts (payment_order_id,provider,status,provider_payment_id)
                   VALUES (1,'yookassa','paid','original')""",
                """INSERT INTO provider_transactions
                   (payment_order_id,payment_attempt_id,provider,transaction_type,provider_transaction_key,
                    transaction_status,amount_minor,currency,payload) VALUES
                   (1,1,'yookassa','payment_paid','payment-1','paid',1000,'RUB','{}'),
                   (1,1,'yookassa','refund_succeeded','refund-a','succeeded',100,'RUB',
                    '{"object":{"id":"a"}}'),
                   (1,1,'yookassa','refund_succeeded','refund-b','succeeded',200,'RUB',
                    '{"provider_refund_id":"b"}'),
                   (1,1,'yookassa','refund_succeeded','yookassa:refund:c:succeeded','succeeded',300,'RUB','{}')""",
            ):
                await conn.exec_driver_sql(stmt)
        for iteration in range(2):
            _migrate("20261212_0015", database_url)
            async with engine.connect() as conn:
                assert set(await conn.scalars(text("SELECT operation_id FROM payment_effects"))) == {
                    "original", "a", "b", "c",
                }
                assert await conn.scalar(text("SELECT count(*) FROM payment_cases")) == 0
            _migrate("20261212_0014", database_url, action="downgrade")
        async with engine.connect() as conn:
            await conn.exec_driver_sql("""
                INSERT INTO provider_transactions
                (payment_order_id,payment_attempt_id,provider,transaction_type,provider_transaction_key,
                 transaction_status,amount_minor,currency,payload) VALUES
                (1,1,'yookassa','refund_succeeded','duplicate','succeeded',100,'RUB','{"object":{"id":"a"}}'),
                (1,1,'yookassa','refund_succeeded','unknown','succeeded',100,'RUB','{}')
            """)
        _migrate("20261212_0015", database_url)
        async with engine.connect() as conn:
            assert await conn.scalar(text("SELECT count(*) FROM provider_transactions")) == 6
            assert await conn.scalar(text("SELECT count(*) FROM payment_effects")) == 4
            assert await conn.scalar(text("SELECT count(*) FROM payment_cases WHERE kind='legacy_operation'")) == 2
            assert await PaymentRepository(conn).sum_provider_transactions(
                payment_order_id=1, provider="yookassa", transaction_type="refund_succeeded",
                transaction_status="succeeded", payment_attempt_id=1,
            ) == 600
        _migrate("20261212_0014", database_url, action="downgrade", guard="Cannot downgrade 0015")


async def test_0016_schedules_only_latest_open_attempt_and_guards_history() -> None:
    async with _migration_database() as (engine, database_url):
        _migrate("20261212_0015", database_url)
        async with engine.connect() as conn:
            for stmt in (
                "INSERT INTO users (name_or_nick) VALUES ('customer')",
                "INSERT INTO tariffs (tariff_name) VALUES ('month')",
                """INSERT INTO payment_orders (user_id,tariff_id,provider,status,amount_minor,
                       currency,requested_period_days,idempotency_key)
                   VALUES (1,1,'yookassa','pending',1000,'RUB',30,'waiting'),
                          (1,1,'yookassa','paid',1000,'RUB',30,'done')""",
                """INSERT INTO payment_attempts (payment_order_id,provider,status,provider_payment_id)
                   VALUES (1,'yookassa','failed',NULL),(1,'yookassa','pending','p1'),(2,'yookassa','paid','p2')""",
            ):
                await conn.exec_driver_sql(stmt)
        _migrate("20261212_0016", database_url)
        async with engine.connect() as conn:
            rows = await conn.execute(text("SELECT payment_order_id,payment_attempt_id,status FROM payment_checks"))
            assert rows.all() == [(1, 2, "waiting")]
        _migrate("20261212_0015", database_url, action="downgrade")
        _migrate("20261212_0016", database_url)
        async with engine.connect() as conn:
            await conn.exec_driver_sql("UPDATE payment_checks SET attempts=1,last_checked_at=now()")
        _migrate("20261212_0015", database_url, action="downgrade", guard="Cannot downgrade 0016")


async def test_0017_to_0019_roundtrips_and_guards_for_staff_and_ledger_history() -> None:
    async with _migration_database() as (engine, database_url):
        _migrate("20261212_0016", database_url)
        for version in (17, 18, 19, 20, 21, 22):
            _migrate(f"20261212_00{version}", database_url)
            _migrate(f"20261212_00{version-1}", database_url, action="downgrade")
            _migrate(f"20261212_00{version}", database_url)
        await assert_schema_at_head(engine)
        async with engine.connect() as conn:
            await conn.exec_driver_sql("""
                INSERT INTO payment_reports(period_start,period_end,generated_at,totals,findings)
                VALUES (now()-interval '1 day',now(),now(),'[]',0)
            """)
        _migrate("20261212_0018", database_url, action="downgrade", guard="Cannot downgrade 0019")
        async with engine.connect() as conn:
            assert await conn.scalar(text("SELECT count(*) FROM payment_reports")) == 1
            await conn.exec_driver_sql("DELETE FROM payment_reports")
        _migrate("20261212_0018", database_url, action="downgrade")
        async with engine.connect() as conn:
            await conn.exec_driver_sql("""
                INSERT INTO payment_refund_scans(provider,next_scan_at,window_start,window_end,page_cursor)
                VALUES ('yookassa',now(),now()-interval '1 day',now(),'page2')
            """)
        _migrate("20261212_0017", database_url, action="downgrade", guard="Cannot downgrade 0018")
        async with engine.connect() as conn:
            assert await conn.scalar(text("SELECT page_cursor FROM payment_refund_scans")) == "page2"
            await conn.exec_driver_sql("DELETE FROM payment_refund_scans")
        _migrate("20261212_0017", database_url, action="downgrade")
        async with engine.connect() as conn:
            for stmt in (
                "INSERT INTO users (name_or_nick) VALUES ('customer')",
                "INSERT INTO tariffs (tariff_name) VALUES ('month')",
                """INSERT INTO payment_orders (user_id,tariff_id,provider,status,amount_minor,
                       currency,requested_period_days,idempotency_key)
                   VALUES (1,1,'yookassa','pending',1000,'RUB',30,'waiting')""",
                """INSERT INTO payment_attempts (payment_order_id,provider,status,provider_payment_id)
                   VALUES (1,'yookassa','pending','p1')""",
                """INSERT INTO payment_checks(payment_order_id,payment_attempt_id,started_at,next_check_at)
                   VALUES (1,1,now(),now())""",
                """INSERT INTO payment_check_requests(payment_order_id,request_id,requested_at)
                   VALUES (1,gen_random_uuid(),now())""",
            ):
                await conn.exec_driver_sql(stmt)
        _migrate("20261212_0016", database_url, action="downgrade", guard="Cannot downgrade 0017")
        _migrate("head", database_url)
        async with engine.connect() as conn:
            assert await conn.scalar(text("SELECT count(*) FROM payment_check_requests")) == 1
