"""Optional real-PostgreSQL regression for UTC outbox timestamps.

Only SELECTs and a transaction-local timezone change; no application data writes.
"""
import os
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, text

from app.core.database import connection_options
from app.services.diagnostics.jobs import aware


@pytest.mark.skipif(not os.environ.get('AIOPS_TEST_POSTGRES_URL'), reason='PostgreSQL integration URL not supplied')
def test_postgres_utc_timestamp_roundtrip_and_outbox_admission():
    url = os.environ['AIOPS_TEST_POSTGRES_URL']
    engine = create_engine(url, connect_args=connection_options(url))
    stamp = datetime.now(timezone.utc)
    try:
        with engine.begin() as conn:
            assert conn.execute(text("SELECT current_setting('TimeZone')")).scalar_one() == 'UTC'
            stored = conn.execute(text('SELECT CAST(:stamp AS timestamp without time zone)'), {'stamp': stamp}).scalar_one()
            assert stored == stamp.replace(tzinfo=None)
            # This is the same naive -> UTC interpretation used by the dispatcher.
            assert aware(stored) <= stamp
            assert aware(stored + timedelta(minutes=15)) > stamp
            # Demonstrate why a +08 server default must not control this cast.
            conn.execute(text("SET LOCAL TIME ZONE 'Asia/Ulaanbaatar'"))
            shifted = conn.execute(text('SELECT CAST(:stamp AS timestamp without time zone)'), {'stamp': stamp}).scalar_one()
            assert shifted - stored == timedelta(hours=8)
        with engine.connect() as conn:
            assert conn.execute(text("SELECT current_setting('TimeZone')")).scalar_one() == 'UTC'
    finally:
        engine.dispose()
