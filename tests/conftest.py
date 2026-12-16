import os
import tempfile

_tmp = tempfile.mkdtemp(prefix="leadgen_test_")
os.environ["LEADGEN_DATA_DIR"] = _tmp          # must be set before core.* imports
os.environ["API_KEY"] = "test-key"
os.environ["VERIFY_EMAIL_DNS"] = "0"           # no network in tests
os.environ["ALLOW_PRIVATE_WEBHOOKS"] = "1"

import pytest  # noqa: E402

from core import db  # noqa: E402


@pytest.fixture(autouse=True)
def clean_db():
    db.init_db()
    with db.connect() as c:
        for t in ("lead_sources", "contacts", "exports_log", "suppression", "rejects",
                  "audit_log", "schedules", "leads", "batches", "jobs", "search_log", "dup_events"):
            c.execute(f"DELETE FROM {t}")
        c.execute("DELETE FROM campaigns WHERE id > 1")
        c.execute("DELETE FROM users")
    yield


@pytest.fixture
def client():
    """Test client that authenticates with the service API key (like a script would)."""
    from app import app
    c = app.test_client()
    c.environ_base["HTTP_X_API_KEY"] = "test-key"
    return c


@pytest.fixture
def anon():
    from app import app
    return app.test_client()


H = {"X-API-Key": "test-key"}


def lead(**kw):
    base = dict(place_id="p1", business_name="Acme Plumbing", category="plumber", locality="Pune",
                country="India", phone="", website="", email="", source="google_maps", batch_id="b")
    base.update(kw)
    return base
