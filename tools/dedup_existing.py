"""One-off: merge duplicates already in leads.db (same logic as live ingest).
Dry-run by default; pass --apply to modify (back up data/leads.db first!).
Keeps the lowest id; fills its blanks from the duplicate; repoints contacts/sources/exports; deletes the duplicate."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core import config, db  # noqa: E402
from core.dedup import _plausible  # noqa: E402


def main(apply: bool):
    social = set(config.SOCIAL_MEDIA_DOMAINS)
    merged = 0
    with db.connect() as conn:
        leads = [dict(r) for r in conn.execute("SELECT * FROM leads ORDER BY id")]
        gone = set()
        for key in ("domain", "phone_norm"):
            groups = {}
            for l in leads:
                v = l.get(key) or ""
                if v and not (key == "domain" and v in social) and l["id"] not in gone:
                    groups.setdefault(v, []).append(l)
            for v, grp in groups.items():
                keep = grp[0]
                for dup in grp[1:]:
                    if dup["id"] in gone or not _plausible(keep, dup["business_name"], dup["locality"], strong=(key == "phone_norm")):
                        continue
                    print(f"{'MERGE' if apply else 'would merge'} #{dup['id']} {dup['business_name']!r} -> "
                          f"#{keep['id']} {keep['business_name']!r}  [{key}={v}]")
                    if apply:
                        for col in ("phone", "website", "email", "address"):
                            if not keep.get(col) and dup.get(col):
                                conn.execute(f"UPDATE leads SET {col}=? WHERE id=?", (dup[col], keep["id"]))
                                keep[col] = dup[col]
                        if dup.get("do_not_contact"):
                            conn.execute("UPDATE leads SET do_not_contact=1 WHERE id=?", (keep["id"],))
                        conn.execute("UPDATE contacts SET lead_id=? WHERE lead_id=?", (keep["id"], dup["id"]))
                        conn.execute("UPDATE OR IGNORE lead_sources SET lead_id=? WHERE lead_id=?", (keep["id"], dup["id"]))
                        conn.execute("DELETE FROM lead_sources WHERE lead_id=?", (dup["id"],))
                        conn.execute("DELETE FROM exports_log WHERE lead_id=?", (dup["id"],))
                        conn.execute("DELETE FROM leads WHERE id=?", (dup["id"],))
                    gone.add(dup["id"])
                    merged += 1
    print(f"{merged} duplicate(s) {'merged' if apply else 'found (dry run; use --apply)'}")


if __name__ == "__main__":
    main("--apply" in sys.argv)
