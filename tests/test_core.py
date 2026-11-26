import pytest

from core import config, db, dedup, ingest, scoring, security
from core.normalize import canonical_domain, normalize_name, normalize_phone
from core.schema import validate_lead
from core.verify import verify_email
from tests.conftest import lead


def test_ssrf_blocks_private_and_bad_schemes():
    for u in ("http://127.0.0.1", "http://localhost", "http://169.254.169.254/", "file:///etc/passwd",
              "ftp://example.com", "http://10.0.0.5", "http://[::1]/"):
        assert not security.is_safe_url(u), u


def test_host_matches_exact_suffix():
    assert security.host_matches("https://dir.indiamart.com/x", ("indiamart.com",))
    assert not security.host_matches("https://evilindiamart.com/x", ("indiamart.com",))
    assert not security.host_matches("https://indiamart.com.evil.io/", ("indiamart.com",))


def test_normalize():
    assert normalize_name("Sharma Electricals Pvt. Ltd.") == "sharma electricals"
    assert canonical_domain("https://www.Shop.Example.com/x?y=1") in ("example.com", "shop.example.com")
    assert canonical_domain("") == ""
    assert normalize_phone("098765 43210", "India") in ("+919876543210", "")  # "" if lib missing


def test_email_verification_syntax_and_roles():
    assert verify_email("nope", False) == "invalid"
    assert verify_email("a@mailinator.com", False) == "disposable"
    assert verify_email("info@acme.in", False) == "role"
    assert verify_email("raj@gmail.com", False) == "free"
    assert verify_email("raj@acme.in", False) == "valid"
    assert verify_email("", False) == ""


def test_scoring_handles_missing_values_and_social_domains():
    s = scoring.calculate_lead_score({"rating": None, "user_ratings_total": None}, "X", [], False)
    assert s == config.SCORE_NO_WEBSITE
    social = scoring.calculate_lead_score({"website": "https://facebook.com/acme"}, "X", [], False)
    assert social == config.SCORE_SOCIAL_MEDIA_ONLY
    # lookalike domain is NOT social-only
    assert scoring.calculate_lead_score({"website": "https://notfacebook.com.au"}, "X", [], False) == 0
    assert scoring.qualify(100) == "Hot" and scoring.qualify(0) == "Cold"


def test_schema_rejects_bad_rows_and_quarantines():
    ok, err = validate_lead(lead())
    assert ok and err is None
    bad, err = validate_lead(lead(business_name="", rating=9))
    assert bad is None and err
    with db.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM rejects").fetchone()[0] == 1


def test_ingest_dedups_across_sources_by_domain():
    a, act1 = ingest.ingest_lead(lead(place_id="g1", website="https://www.acme.in", phone=""))
    b, act2 = ingest.ingest_lead(lead(place_id="osm:1", source="openstreetmap",
                                      business_name="ACME Plumbers", website="http://acme.in/contact",
                                      email="info@acme.in"))
    assert act1 == "inserted" and act2 == "merged" and a == b
    row = db.get_lead_by_id(a)
    assert row["email"] == "info@acme.in"           # filled from the merged source
    with db.connect() as c:
        assert c.execute("SELECT COUNT(*) FROM lead_sources WHERE lead_id=?", (a,)).fetchone()[0] == 2


def test_ingest_dedups_by_phone_and_fuzzy_name():
    pytest.importorskip("phonenumbers")
    a, _ = ingest.ingest_lead(lead(place_id="g1", phone="+91 98765 43210"))
    b, act = ingest.ingest_lead(lead(place_id="osm:2", business_name="Other Name", phone="098765 43210"))
    assert act == "merged" and a == b
    c, act = ingest.ingest_lead(lead(place_id="g9", business_name="Zed Traders Pvt Ltd", locality="Delhi"))
    d, act = ingest.ingest_lead(lead(place_id="osm:9", business_name="Zed Traders", locality="Delhi"))
    assert act == "merged" and c == d


def test_upsert_does_not_clobber_good_data_with_blanks():
    ingest.ingest_lead(lead(place_id="g1", phone="+919876543210", rating=4.5, reviews=10, website="https://a.in"))
    ingest.ingest_lead(lead(place_id="g1", phone="", rating=None, reviews=None, website=""))
    r = db.get_lead_by_place_id("g1")
    assert r["phone"] == "+919876543210" and r["rating"] == 4.5 and r["website"] == "https://a.in"


def test_status_validation():
    lid, _ = ingest.ingest_lead(lead())
    with pytest.raises(ValueError):
        db.set_call_status(lid, "bogus")
    db.set_call_status(lid, "called", "note")
    db.set_call_status(lid, "interested")           # no notes -> preserved
    assert db.get_lead_by_id(lid)["call_notes"] == "note"


def test_suppression_and_gdpr():
    ingest.ingest_lead(lead(place_id="a", email="x@acme.in", website="https://acme.in"))
    ingest.ingest_lead(lead(place_id="b", business_name="Other", locality="Goa", email="y@other.in",
                            website="https://other.in"))
    db.add_suppression("domain", "other.in")
    names = [r["business_name"] for r in db.export_rows()]
    assert names == ["Acme Plumbing"]
    assert db.gdpr_delete(email="x@acme.in") == 1
    assert db.export_rows(include_do_not_contact=True)[0]["business_name"] == "Other"
    assert db.add_suppression("email", "x@acme.in") is False  # already suppressed by GDPR delete


def test_pagination():
    for i in range(7):
        ingest.ingest_lead(lead(place_id=f"p{i}", business_name=f"Biz {i}", locality=f"City{i}"))
    rows, total = db.query_leads(page=2, limit=3)
    assert total == 7 and len(rows) == 3
    assert db.query_leads(q="Biz 5")[1] == 1


def test_dedup_find_match_none_for_unrelated():
    assert dedup.find_match("", "", "Nothing", "Nowhere") == 0


def test_overpass_query_name_fallback_only_for_unmapped_categories():
    from core import osm_source
    bbox = (1, 2, 3, 4)
    mapped = osm_source._build_overpass_query("Car wash", bbox)
    assert '"amenity"="car_wash"' in mapped and '"name"~' not in mapped
    unmapped = osm_source._build_overpass_query("Wedding planner!", bbox)
    assert '"name"~"wedding planner"' in unmapped
