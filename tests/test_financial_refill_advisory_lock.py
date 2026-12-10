"""Cross-process advisory lock for Monthly Budget refills (needs Postgres)."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import time

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.services import financial_autorefresh as autorefresh

PG_URL = os.getenv("TEST_POSTGRES_URL")

pytestmark = pytest.mark.skipif(not PG_URL, reason="TEST_POSTGRES_URL not set")


def test_refill_waits_for_lock_held_by_another_process() -> None:
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            textwrap.dedent(
                f"""
                import sys, time
                from sqlalchemy import create_engine
                from sqlalchemy.orm import sessionmaker
                from app.services.financial_autorefresh import exclusive_refill
                db = sessionmaker(bind=create_engine({PG_URL!r}))()
                with exclusive_refill(db):
                    print("held", flush=True)
                    time.sleep(3)
                """
            ),
        ],
        stdout=subprocess.PIPE,
        text=True,
        cwd=os.path.dirname(os.path.dirname(__file__)),
    )
    try:
        assert holder.stdout.readline().strip() == "held"
        db = sessionmaker(bind=create_engine(PG_URL))()

        with pytest.raises(TimeoutError):
            with autorefresh.exclusive_refill(db, timeout_seconds=0.5):
                pass

        started = time.monotonic()
        with autorefresh.exclusive_refill(db, timeout_seconds=30):
            waited = time.monotonic() - started
        assert waited > 0.5
        db.close()
    finally:
        holder.wait(timeout=30)
