"""Admin-only pages and APIs: team, audit log, backups."""

from flask import Blueprint, jsonify, render_template, request, send_file

from core import auth, backup, db

bp = Blueprint("admin", __name__)


@bp.route("/team")
def page_team():
    return render_template("team.html", active="team")


@bp.route("/audit")
def page_audit():
    return render_template("audit.html", active="audit")


# ------------------------------------------------------------------- users
@bp.route("/api/users", methods=["GET", "POST"])
def api_users():
    if request.method == "GET":
        return jsonify(auth.list_users())
    d = request.get_json(silent=True) or {}
    try:
        uid = auth.create_user(d.get("email", ""), d.get("password", ""), d.get("role", "member"), d.get("name", ""))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify(auth.get_user(uid)), 201


@bp.route("/api/users/<int:uid>", methods=["PATCH"])
def api_user_update(uid):
    d = request.get_json(silent=True) or {}
    try:
        auth.update_user(uid, role=d.get("role"), active=d.get("active"), password=d.get("password"),
                         name=d.get("name"))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify(auth.get_user(uid))


# --------------------------------------------------------------------- audit
@bp.route("/api/audit")
def api_audit():
    q, actor = request.args.get("q", ""), request.args.get("actor", "")
    cond, params = [], []
    if q:
        cond.append("(action LIKE ? OR detail LIKE ?)"); params += [f"%{q}%"] * 2
    if actor:
        cond.append("actor = ?"); params.append(actor)
    where = (" WHERE " + " AND ".join(cond)) if cond else ""
    with db.connect() as conn:
        rows = [dict(r) for r in conn.execute(
            f"SELECT id, action, detail, actor, created_at FROM audit_log{where} ORDER BY id DESC LIMIT 500", params)]
        actors = [r["actor"] for r in conn.execute("SELECT DISTINCT actor FROM audit_log WHERE COALESCE(actor,'')!=''")]
    return jsonify({"items": rows, "actors": actors})


# ------------------------------------------------------------------- backups
@bp.route("/api/backups", methods=["GET", "POST"])
def api_backups():
    if request.method == "POST":
        return jsonify(backup.create_backup("manual")), 201
    return jsonify(backup.list_backups())


@bp.route("/api/backups/<name>")
def api_backup_download(name):
    p = backup.path_for(name)
    if not p:
        return jsonify({"error": "not found"}), 404
    db.audit("backup_download", name)
    return send_file(p, as_attachment=True, download_name=name)
