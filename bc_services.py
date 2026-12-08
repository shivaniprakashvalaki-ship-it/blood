"""Business logic: eligibility screening, donor matching, notifications, request state rules."""
import logging
import secrets
import smtplib
import threading
import time
from datetime import timedelta
from email.message import EmailMessage

from flask import current_app, url_for
from werkzeug.security import generate_password_hash

import bc_db
from bc_db import commit, q_all, q_one, q_val, run
from bc_utils import (
    ACTIVE_STATUSES, BLOOD_GROUPS, COMPATIBLE_DONORS, MAX_DONOR_AGE, MIN_DONOR_AGE,
    REQ_CANCELLED, REQ_COORD, REQ_EXPIRED, REQ_NOTIFIED, REQ_RESPONSE, REQ_SEARCHING,
    REQ_SUBMITTED, age_from_dob, escape_like, haversine_km, now_local, now_str, parse_date,
)

log = logging.getLogger("bloodconnect")


# ------------------------------------------------------------------- email
def _send_email(app, to, subject, body):
    server = app.config.get("MAIL_SERVER")
    if not server:
        app.logger.info("EMAIL (MAIL_SERVER not set, not sent) to=%s subject=%s\n%s", to, subject, body)
        return
    try:
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = app.config["MAIL_FROM"]
        msg["To"] = to
        msg.set_content(body)
        with smtplib.SMTP(server, app.config["MAIL_PORT"], timeout=10) as smtp:
            if app.config["MAIL_USE_TLS"]:
                smtp.starttls()
            if app.config["MAIL_USERNAME"]:
                smtp.login(app.config["MAIL_USERNAME"], app.config["MAIL_PASSWORD"])
            smtp.send_message(msg)
    except Exception:  # never let a mail failure break a request
        app.logger.exception("Email sending failed (to=%s)", to)


def send_email(to, subject, body):
    app = current_app._get_current_object()
    if app.config.get("TESTING") or not app.config.get("MAIL_SERVER"):
        _send_email(app, to, subject, body)
        return
    threading.Thread(target=_send_email, args=(app, to, subject, body), daemon=True).start()


def create_notification(user_id, title, message, link=None, email=False):
    """Insert an in-site notification (caller commits). Optionally email the user too."""
    run(
        "INSERT INTO notifications (user_id, title, message, link, created_at) VALUES (?,?,?,?,?)",
        (user_id, title, message, link, now_str()),
    )
    if email:
        user = q_one("SELECT email FROM users WHERE id=? AND is_active=1", (user_id,))
        if user:
            full = link and (current_app.config.get("SITE_URL", "").rstrip("/") + link)
            send_email(user["email"], "BloodConnect: " + title, message + ("\n\nOpen: " + full if full else ""))


def log_admin(admin_id, action, target=""):
    run("INSERT INTO admin_logs (admin_id, action, target, created_at) VALUES (?,?,?,?)",
        (admin_id, action, target, now_str()))


# -------------------------------------------------------------- eligibility
def eligibility(profile, today=None):
    """Basic screening INDICATOR only. Final eligibility is decided by qualified medical staff."""
    today = today or now_local().date()
    dob = parse_date(profile.get("date_of_birth"))
    if not dob:
        return False, "Date of birth missing"
    age = age_from_dob(dob, today)
    if age < MIN_DONOR_AGE or age > MAX_DONOR_AGE:
        return False, f"Age {age} is outside the {MIN_DONOR_AGE}-{MAX_DONOR_AGE} screening range"
    last = parse_date(profile.get("last_donation_date"))
    if last:
        gap = 90 if profile.get("gender") == "male" else 120
        days = (today - last).days
        if days < gap:
            return False, f"Last donation {days} days ago; minimum interval {gap} days"
    return True, "Passed basic screening indicators"


# ----------------------------------------------------------------- matching
def find_matching_donors(blood_group, state=None, city=None, area=None, pincode=None,
                         lat=None, lon=None, radius_km=None, include_compatible=False,
                         available_only=True, exclude_user_id=None, limit=200):
    """Return [(donor_row_dict, distance_km_or_None)] sorted nearest first.

    Always excludes suspended/inactive/unverified donors and donors failing the
    basic screening indicators (BR-03). Unavailable donors are excluded unless
    available_only=False (search page only - they are never notified, BR-04).
    """
    if blood_group not in BLOOD_GROUPS:
        return []
    groups = COMPATIBLE_DONORS[blood_group] if include_compatible else [blood_group]
    sql = (
        "SELECT d.*, u.city, u.area, u.state, u.pincode, u.latitude, u.longitude "
        "FROM donor_profiles d JOIN users u ON u.id = d.user_id "
        "WHERE d.status='active' AND u.is_active=1 AND u.email_verified=1 AND u.role='donor' "
        "AND d.blood_group IN (%s)" % ",".join("?" * len(groups))
    )
    args = list(groups)
    if available_only:
        sql += " AND d.available=1"
    if exclude_user_id:
        sql += " AND u.id != ?"
        args.append(exclude_user_id)
    use_geo = lat is not None and lon is not None and bool(radius_km)
    if state:
        sql += " AND LOWER(u.state)=?"
        args.append(state.lower())
    if not use_geo:
        if city:
            sql += " AND LOWER(u.city)=?"
            args.append(city.lower())
        if area:
            sql += " AND u.area LIKE ? ESCAPE '\\'"
            args.append("%" + escape_like(area) + "%")
        if pincode:
            sql += " AND u.pincode=?"
            args.append(pincode)
    sql += " LIMIT 5000"

    results = []
    for row in q_all(sql, args):
        ok, _ = eligibility(row)
        if not ok:
            continue
        dist = None
        if use_geo:
            if row["latitude"] is not None and row["longitude"] is not None:
                dist = haversine_km(lat, lon, row["latitude"], row["longitude"])
                if dist > radius_km:
                    continue
            elif not (city and row["city"] and row["city"].lower() == city.lower()):
                continue  # no coordinates and not in the same city: cannot prove it is nearby
        results.append((row, dist))
    results.sort(key=lambda r: (r[1] is None, r[1] if r[1] is not None else 0, r[0]["id"]))
    return results[:limit]


def notify_matching_donors(req):
    """Create 'notified' responses + notifications for matching donors not yet contacted.

    Returns the number of NEW donors notified. Sending a notification does NOT mean
    the donor is available - they must explicitly accept (BR-07).
    """
    radius = req["search_radius_km"]
    kwargs = {"blood_group": req["blood_group"], "include_compatible": bool(req["include_compatible"]),
              "exclude_user_id": req["created_by"]}
    if req["latitude"] is not None and req["longitude"] is not None:
        kwargs.update(lat=req["latitude"], lon=req["longitude"], radius_km=radius, city=req["city"])
    elif radius <= 10:
        kwargs.update(city=req["city"])  # no coordinates: same city only
    else:
        kwargs.update(state=req["state"])  # no coordinates: widen to the whole state
    matches = find_matching_donors(limit=500, **kwargs)

    existing = {r["donor_id"] for r in q_all("SELECT donor_id FROM donor_responses WHERE request_id=?", (req["id"],))}
    room = max(0, current_app.config["MAX_DONORS_PER_REQUEST"] - len(existing))
    urgent = req["emergency_level"] == "urgent"
    title = ("URGENT blood request: " if urgent else "Blood request: ") + req["blood_group"]
    message = (f"{req['units']} unit(s) of {req['blood_group']} needed at {req['hospital_name']}, "
               f"{req['city']} by {req['required_at'][:16]}. Open the request to accept or decline. "
               "Please accept only if you are available and believe you are fit to donate; final "
               "eligibility is decided by the hospital's medical staff.")
    count = 0
    for donor, _dist in matches:
        if count >= room:
            break
        if donor["id"] in existing:
            continue
        run("INSERT INTO donor_responses (request_id, donor_id, status, notified_at) VALUES (?,?,?,?)",
            (req["id"], donor["id"], "notified", now_str()))
        create_notification(donor["user_id"], title, message,
                            url_for("donor.request_detail", rid=req["id"]), email=True)
        count += 1
    recompute_status(req["id"])
    return count


# ------------------------------------------------------------ state machine
def recompute_status(request_id):
    """Derive the in-progress status from donor responses. Never touches closed requests."""
    req = q_one("SELECT status FROM blood_requests WHERE id=?", (request_id,))
    if not req or req["status"] not in ACTIVE_STATUSES:
        return
    counts = {r["status"]: r["n"] for r in q_all(
        "SELECT status, COUNT(*) AS n FROM donor_responses WHERE request_id=? GROUP BY status", (request_id,))}
    total = sum(counts.values())
    if counts.get("selected"):
        new = REQ_COORD
    elif counts.get("accepted"):
        new = REQ_RESPONSE
    elif total:
        new = REQ_NOTIFIED
    else:
        new = REQ_SEARCHING
    if new != req["status"]:
        run("UPDATE blood_requests SET status=?, updated_at=? WHERE id=?", (new, now_str(), request_id))


_last_refresh = 0.0


def refresh_states(force=False):
    """Time out silent donors and expire overdue requests. Throttled to once a minute per process."""
    global _last_refresh
    if not force and time.time() - _last_refresh < 60:
        return
    _last_refresh = time.time()
    cfg = current_app.config
    now = now_local()
    resp_cut = (now - timedelta(hours=cfg["RESPONSE_TIMEOUT_HOURS"])).strftime("%Y-%m-%d %H:%M:%S")
    req_cut = (now - timedelta(hours=cfg["REQUEST_EXPIRY_GRACE_HOURS"])).strftime("%Y-%m-%d %H:%M:%S")
    run("UPDATE donor_responses SET status='timeout' WHERE status='notified' AND notified_at < ?", (resp_cut,))
    placeholders = ",".join("?" * len(ACTIVE_STATUSES))
    run(f"UPDATE blood_requests SET status=?, closed_at=?, updated_at=? "
        f"WHERE status IN ({placeholders}) AND required_at < ?",
        (REQ_EXPIRED, now_str(), now_str(), *ACTIVE_STATUSES, req_cut))
    commit()


def close_request(req, new_status, notify_text=None):
    """Close a request (cancelled/expired/unable/fulfilled) and tell involved donors."""
    run("UPDATE blood_requests SET status=?, closed_at=?, updated_at=? WHERE id=?",
        (new_status, now_str(), now_str(), req["id"]))
    if notify_text:
        for r in q_all("SELECT d.user_id FROM donor_responses dr JOIN donor_profiles d ON d.id=dr.donor_id "
                       "WHERE dr.request_id=? AND dr.status IN ('notified','accepted','selected')", (req["id"],)):
            create_notification(r["user_id"], "Request update: " + req["request_code"], notify_text,
                                url_for("donor.request_detail", rid=req["id"]))


def can_confirm_fulfilment(user, req):
    """BR-11: only a verified hospital (the request's own, or one whose name matches) or an admin."""
    if user["role"] == "admin":
        return True
    if user["role"] != "hospital":
        return False
    hosp = q_one("SELECT * FROM hospitals WHERE user_id=? AND status='verified'", (user["id"],))
    if not hosp:
        return False
    return req["created_by"] == user["id"] or hosp["name"].strip().lower() == req["hospital_name"].strip().lower()


# ----------------------------------------------------------- account removal
def delete_account(user_id):
    """Right-to-erasure: remove personal data, keep an anonymised shell row for referential integrity."""
    for req in q_all("SELECT * FROM blood_requests WHERE created_by=? AND status IN (%s)" %
                     ",".join("?" * len(ACTIVE_STATUSES)), (user_id, *ACTIVE_STATUSES)):
        close_request(req, REQ_CANCELLED, "The requester closed their account; this request was cancelled.")
    run("UPDATE blood_requests SET patient_name='Removed', contact_number='0000000000', notes=NULL WHERE created_by=?", (user_id,))
    profile = q_one("SELECT id FROM donor_profiles WHERE user_id=?", (user_id,))
    affected = []
    if profile:
        affected = [r["request_id"] for r in q_all("SELECT request_id FROM donor_responses WHERE donor_id=?", (profile["id"],))]
    run("DELETE FROM donor_profiles WHERE user_id=?", (user_id,))  # cascades responses + history
    hosp = q_one("SELECT licence_doc_path FROM hospitals WHERE user_id=?", (user_id,))
    run("DELETE FROM hospitals WHERE user_id=?", (user_id,))
    run("DELETE FROM notifications WHERE user_id=?", (user_id,))
    run("UPDATE users SET full_name='Deleted user', email=?, phone=?, password_hash=?, state=NULL, city=NULL, "
        "area=NULL, pincode=NULL, latitude=NULL, longitude=NULL, is_active=0, email_verified=0 WHERE id=?",
        (f"deleted-{user_id}@deleted.invalid", f"del{user_id}", generate_password_hash(secrets.token_urlsafe(32)), user_id))
    for rid in set(affected):
        recompute_status(rid)
    commit()
    if hosp and hosp["licence_doc_path"]:
        import bc_storage  # best effort, after the database work is safely committed
        bc_storage.delete(hosp["licence_doc_path"])
