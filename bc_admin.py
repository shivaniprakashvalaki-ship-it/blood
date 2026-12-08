"""Administrator console: statistics, users, hospital verification, requests, reports, logs."""
from flask import Blueprint, abort, flash, g, redirect, render_template, request, url_for

from bc_db import commit, q_all, q_one, q_val, run
from bc_services import close_request, create_notification, log_admin
from bc_utils import ACTIVE_STATUSES, REQ_CANCELLED, clean, escape_like, is_safe_url, now_str, parse_int, roles_required

bp = Blueprint("admin", __name__, url_prefix="/admin")
PER_PAGE = 25


def _page(total):
    page = parse_int(request.args.get("page"), 1, 10**6) or 1
    pages = max(1, -(-total // PER_PAGE))
    page = min(page, pages)
    return page, pages, (page - 1) * PER_PAGE


@bp.get("/")
@roles_required("admin")
def dashboard():
    ph = ",".join("?" * len(ACTIVE_STATUSES))
    s = {
        "users": q_val("SELECT COUNT(*) FROM users WHERE role!='admin' AND email NOT LIKE 'deleted-%'"),
        "donors": q_val("SELECT COUNT(*) FROM users WHERE role='donor' AND is_active=1"),
        "requesters": q_val("SELECT COUNT(*) FROM users WHERE role='requester' AND is_active=1"),
        "hospitals_verified": q_val("SELECT COUNT(*) FROM hospitals WHERE status='verified'"),
        "hospitals_pending": q_val("SELECT COUNT(*) FROM hospitals WHERE status='pending'"),
        "active_requests": q_val(f"SELECT COUNT(*) FROM blood_requests WHERE status IN ({ph})", ACTIVE_STATUSES),
        "completed": q_val("SELECT COUNT(*) FROM blood_requests WHERE status='fulfilled'"),
        "suspended": q_val("SELECT COUNT(*) FROM users WHERE is_active=0 AND email NOT LIKE 'deleted-%'"),
        "open_reports": q_val("SELECT COUNT(*) FROM reports WHERE status='open'"),
    }
    recent = q_all("SELECT * FROM blood_requests ORDER BY id DESC LIMIT 8")
    return render_template("admin_dashboard.html", s=s, recent=recent)


@bp.get("/users")
@roles_required("admin")
def users():
    q = clean(request.args.get("q"), 80)
    role = request.args.get("role", "")
    where, args = ["email NOT LIKE 'deleted-%'"], []
    if q:
        where.append("(full_name LIKE ? ESCAPE '\\' OR email LIKE ? ESCAPE '\\' OR phone LIKE ? ESCAPE '\\' OR city LIKE ? ESCAPE '\\')")
        args += ["%" + escape_like(q) + "%"] * 4
    if role in ("donor", "requester", "hospital", "admin"):
        where.append("role=?")
        args.append(role)
    clause = " AND ".join(where)
    total = q_val(f"SELECT COUNT(*) FROM users WHERE {clause}", args)
    page, pages, offset = _page(total)
    rows = q_all(f"SELECT id, full_name, email, phone, role, city, state, is_active, created_at FROM users WHERE {clause} "
                 "ORDER BY id DESC LIMIT ? OFFSET ?", (*args, PER_PAGE, offset))
    return render_template("admin_users.html", rows=rows, q=q, role=role, page=page, pages=pages, total=total)


@bp.post("/users/<int:uid>/toggle")
@roles_required("admin")
def toggle_user(uid):
    user = q_one("SELECT * FROM users WHERE id=?", (uid,))
    if not user:
        abort(404)
    if user["role"] == "admin":
        flash("Administrator accounts cannot be suspended here.", "danger")
    else:
        new = 0 if user["is_active"] else 1
        run("UPDATE users SET is_active=? WHERE id=?", (new, uid))
        run("UPDATE donor_profiles SET status=? WHERE user_id=?", ("active" if new else "suspended", uid))
        if not new:  # a suspended requester's open requests stop receiving responses
            for req in q_all("SELECT * FROM blood_requests WHERE created_by=? AND status IN (%s)" % ",".join("?" * len(ACTIVE_STATUSES)),
                             (uid, *ACTIVE_STATUSES)):
                close_request(req, REQ_CANCELLED, "This request was cancelled by an administrator.")
        log_admin(g.user["id"], "activated user" if new else "suspended user", f"user #{uid} {user['email']}")
        commit()
        flash("Account " + ("reactivated." if new else "suspended."), "success")
    ref = request.referrer
    return redirect(ref if ref and is_safe_url(ref) else url_for("admin.users"))


@bp.get("/hospitals")
@roles_required("admin")
def hospitals():
    status = request.args.get("status", "pending")
    if status not in ("pending", "verified", "rejected", "all"):
        status = "pending"
    where, args = ("", ()) if status == "all" else ("WHERE h.status=?", (status,))
    rows = q_all(f"SELECT h.*, u.email, u.full_name FROM hospitals h JOIN users u ON u.id=h.user_id {where} ORDER BY h.id DESC LIMIT 200", args)
    return render_template("admin_hospitals.html", rows=rows, status=status)


@bp.post("/hospitals/<int:hid>/review")
@roles_required("admin")
def review_hospital(hid):
    h = q_one("SELECT * FROM hospitals WHERE id=?", (hid,))
    if not h:
        abort(404)
    action = request.form.get("action")
    if action == "approve":
        run("UPDATE hospitals SET status='verified', verified_at=?, rejection_reason=NULL WHERE id=?", (now_str(), hid))
        create_notification(h["user_id"], "Hospital account verified", "You can now submit blood requests.", url_for("requests.new"), email=True)
        log_admin(g.user["id"], "verified hospital", f"{h['name']} (#{hid})")
        flash("Hospital verified.", "success")
    elif action == "reject":
        reason = clean(request.form.get("reason"), 255) or "Details could not be verified."
        run("UPDATE hospitals SET status='rejected', verified_at=NULL, rejection_reason=? WHERE id=?", (reason, hid))
        create_notification(h["user_id"], "Hospital verification rejected", reason, url_for("requests.hospital_profile"), email=True)
        log_admin(g.user["id"], "rejected hospital", f"{h['name']} (#{hid}): {reason}")
        flash("Hospital rejected.", "info")
    else:
        flash("Unknown action.", "danger")
    commit()
    return redirect(url_for("admin.hospitals"))


@bp.get("/requests")
@roles_required("admin")
def requests_list():
    status = request.args.get("status", "")
    where, args = ("WHERE r.status=?", (status,)) if status else ("", ())
    total = q_val(f"SELECT COUNT(*) FROM blood_requests r {where}", args)
    page, pages, offset = _page(total)
    rows = q_all(f"SELECT r.*, u.email AS owner_email, (SELECT COUNT(*) FROM donor_responses WHERE request_id=r.id AND status IN ('accepted','selected')) AS accepted_n "
                 f"FROM blood_requests r JOIN users u ON u.id=r.created_by {where} ORDER BY r.id DESC LIMIT ? OFFSET ?", (*args, PER_PAGE, offset))
    return render_template("admin_requests.html", rows=rows, status=status, page=page, pages=pages, total=total)


@bp.get("/reports")
@roles_required("admin")
def reports():
    rows = q_all("SELECT rp.*, ru.email AS reported_email, ru.full_name AS reported_name, rr.email AS reporter_email, "
                 "(SELECT donor_code FROM donor_profiles WHERE user_id=rp.reported_user_id) AS donor_code "
                 "FROM reports rp JOIN users ru ON ru.id=rp.reported_user_id JOIN users rr ON rr.id=rp.reporter_id "
                 "ORDER BY rp.status='open' DESC, rp.id DESC LIMIT 200")
    return render_template("admin_reports.html", rows=rows)


@bp.post("/reports/<int:rid>/resolve")
@roles_required("admin")
def resolve_report(rid):
    rp = q_one("SELECT * FROM reports WHERE id=?", (rid,))
    if not rp:
        abort(404)
    action = request.form.get("action")
    if action in ("resolved", "dismissed"):
        run("UPDATE reports SET status=?, resolved_by=?, resolved_at=? WHERE id=?", (action, g.user["id"], now_str(), rid))
        log_admin(g.user["id"], f"report {action}", f"report #{rid}")
        commit()
        flash("Report updated.", "success")
    return redirect(url_for("admin.reports"))


@bp.get("/logs")
@roles_required("admin")
def logs():
    rows = q_all("SELECT l.*, u.email FROM admin_logs l LEFT JOIN users u ON u.id=l.admin_id ORDER BY l.id DESC LIMIT 200")
    return render_template("admin_logs.html", rows=rows)
