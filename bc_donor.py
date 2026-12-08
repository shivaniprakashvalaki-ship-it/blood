"""Donor role: profile, availability, incoming requests, accept / reject / withdraw, history."""
from datetime import timedelta

from flask import Blueprint, flash, g, redirect, render_template, request, url_for

from bc_db import commit, q_all, q_one, run
from bc_services import create_notification, eligibility, recompute_status
from bc_utils import (
    ACTIVE_STATUSES, BLOOD_GROUPS, INDIAN_STATES, clean, normalize_phone, now_local, now_str, parse_coords,
    parse_date, roles_required, age_from_dob, MIN_DONOR_AGE, MAX_DONOR_AGE, flash_errors, parse_dt,
)

bp = Blueprint("donor", __name__, url_prefix="/donor")


def _profile():
    return q_one("SELECT * FROM donor_profiles WHERE user_id=?", (g.user["id"],))


@bp.get("/")
@roles_required("donor")
def dashboard():
    profile = _profile()
    if not profile:
        flash("Complete your donor profile so you can receive matching requests.", "info")
        return redirect(url_for("donor.profile"))
    base = ("SELECT dr.*, r.request_code, r.blood_group, r.units, r.hospital_name, r.city, r.required_at, "
            "r.emergency_level, r.status AS request_status FROM donor_responses dr "
            "JOIN blood_requests r ON r.id=dr.request_id WHERE dr.donor_id=? ")
    placeholders = ",".join("?" * len(ACTIVE_STATUSES))
    incoming = q_all(base + f"AND dr.status IN ('notified','timeout') AND r.status IN ({placeholders}) "
                     "ORDER BY r.emergency_level='urgent' DESC, r.required_at", (profile["id"], *ACTIVE_STATUSES))
    accepted = q_all(base + "AND dr.status IN ('accepted','selected') ORDER BY r.required_at DESC LIMIT 20", (profile["id"],))
    rejected = q_all(base + "AND dr.status='rejected' ORDER BY dr.responded_at DESC LIMIT 20", (profile["id"],))
    history = q_all("SELECT * FROM donation_history WHERE donor_id=? ORDER BY donated_on DESC LIMIT 5", (profile["id"],))
    notes = q_all("SELECT * FROM notifications WHERE user_id=? ORDER BY id DESC LIMIT 5", (g.user["id"],))
    ok, reason = eligibility(profile)
    return render_template("donor_dashboard.html", profile=profile, incoming=incoming, accepted=accepted,
                           rejected=rejected, history=history, notes=notes, eligible=ok, eligibility_reason=reason)


@bp.route("/profile", methods=["GET", "POST"])
@roles_required("donor")
def profile():
    existing = _profile()
    u = g.user
    if request.method == "POST":
        f = request.form
        errors = []
        bg = f.get("blood_group", "")
        dob = parse_date(f.get("date_of_birth"))
        gender = f.get("gender", "")
        last = parse_date(f.get("last_donation_date")) if f.get("last_donation_date") else None
        phone = normalize_phone(f.get("phone"))
        state, city = clean(f.get("state"), 60), clean(f.get("city"), 80)
        area, pin = clean(f.get("area"), 100), clean(f.get("pincode"), 6)
        lat, lon = parse_coords(f.get("latitude"), f.get("longitude"))
        today = now_local().date()
        if bg not in BLOOD_GROUPS:
            errors.append("Select a valid blood group.")  # BR-02
        if not dob:
            errors.append("Date of birth is required.")
        else:
            age = age_from_dob(dob, today)
            if age < MIN_DONOR_AGE or age > MAX_DONOR_AGE:
                errors.append(f"Donors must be between {MIN_DONOR_AGE} and {MAX_DONOR_AGE} years old.")
        if gender not in ("", "male", "female", "other"):
            errors.append("Invalid gender value.")
        if f.get("last_donation_date") and (not last or last > today):
            errors.append("Last donation date must be a valid date that is not in the future.")
        if not phone:
            errors.append("Enter a valid 10-digit mobile number.")
        elif q_one("SELECT id FROM users WHERE phone=? AND id!=?", (phone, u["id"])):
            errors.append("That mobile number is used by another account.")
        if state not in INDIAN_STATES:
            errors.append("Select your state.")
        if not city or not area:
            errors.append("City and area are required.")
        from bc_utils import valid_pin
        if not valid_pin(pin):
            errors.append("Enter a valid 6-digit PIN code.")
        if existing and existing["status"] == "suspended":
            errors.append("Your donor profile is suspended. Contact an administrator.")
        if not errors:
            run("UPDATE users SET phone=?, state=?, city=?, area=?, pincode=?, latitude=?, longitude=? WHERE id=?",
                (phone, state, city, area, pin, lat, lon, u["id"]))
            available = 1 if f.get("available") == "on" else 0
            if existing:
                run("UPDATE donor_profiles SET blood_group=?, date_of_birth=?, gender=?, last_donation_date=?, "
                    "available=?, updated_at=? WHERE id=?",
                    (bg, f.get("date_of_birth"), gender, f.get("last_donation_date") or None, available, now_str(), existing["id"]))
            else:
                cur = run("INSERT INTO donor_profiles (user_id, blood_group, date_of_birth, gender, last_donation_date, "
                          "available, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
                          (u["id"], bg, f.get("date_of_birth"), gender, f.get("last_donation_date") or None,
                           available, now_str(), now_str()))
                run("UPDATE donor_profiles SET donor_code = 'BD' || printf('%06d', id) WHERE id=?", (cur.lastrowid,))
            commit()
            flash("Donor profile saved.", "success")
            return redirect(url_for("donor.dashboard"))
        flash_errors(errors)
        data = dict(f)
        data["available"] = f.get("available")
        return render_template("donor_profile.html", d=data, existing=existing)
    data = {
        "phone": u["phone"], "state": u["state"], "city": u["city"], "area": u["area"], "pincode": u["pincode"],
        "latitude": u["latitude"] if u["latitude"] is not None else "", "longitude": u["longitude"] if u["longitude"] is not None else "",
        "blood_group": existing["blood_group"] if existing else "",
        "date_of_birth": existing["date_of_birth"] if existing else "",
        "gender": (existing["gender"] or "") if existing else "",
        "last_donation_date": (existing["last_donation_date"] or "") if existing else "",
        "available": "on" if (not existing or existing["available"]) else "",
    }
    return render_template("donor_profile.html", d=data, existing=existing)


@bp.post("/availability")
@roles_required("donor")
def availability():
    profile = _profile()
    if not profile:
        return redirect(url_for("donor.profile"))
    if profile["status"] != "active":
        flash("Your profile is suspended; you cannot change availability.", "danger")
    else:
        new = 0 if profile["available"] else 1
        run("UPDATE donor_profiles SET available=?, updated_at=? WHERE id=?", (new, now_str(), profile["id"]))
        commit()
        flash("You are now marked as " + ("available." if new else "unavailable."), "success")
    return redirect(url_for("donor.dashboard"))


@bp.get("/requests/<int:rid>")
@roles_required("donor")
def request_detail(rid):
    profile = _profile()
    resp = profile and q_one("SELECT * FROM donor_responses WHERE request_id=? AND donor_id=?", (rid, profile["id"]))
    if not resp:
        from flask import abort
        abort(404)
    req = q_one("SELECT * FROM blood_requests WHERE id=?", (rid,))
    reveal = resp["status"] in ("accepted", "selected", "donated")
    conflict = _conflicts(profile["id"], req)
    ok, reason = eligibility(profile)
    return render_template("donor_request.html", req=req, resp=resp, reveal=reveal, conflict=conflict,
                           eligible=ok, eligibility_reason=reason, profile=profile)


def _conflicts(donor_id, req):
    """BR-14: other accepted requests within 24 h of this one."""
    when = parse_dt(req["required_at"])
    if not when:
        return []
    lo, hi = (when - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S"), (when + timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
    return q_all(
        "SELECT r.request_code, r.hospital_name, r.required_at FROM donor_responses dr "
        "JOIN blood_requests r ON r.id=dr.request_id WHERE dr.donor_id=? AND dr.status IN ('accepted','selected') "
        "AND dr.request_id != ? AND r.status IN ('submitted','searching','donors_notified','response_received','coordinating') "
        "AND r.required_at BETWEEN ? AND ?", (donor_id, req["id"], lo, hi))


@bp.post("/requests/<int:rid>/respond")
@roles_required("donor")
def respond(rid):
    profile = _profile()
    resp = profile and q_one("SELECT * FROM donor_responses WHERE request_id=? AND donor_id=?", (rid, profile["id"]))
    if not resp:
        from flask import abort
        abort(404)
    req = q_one("SELECT * FROM blood_requests WHERE id=?", (rid,))
    action = request.form.get("action")
    back = redirect(url_for("donor.request_detail", rid=rid))
    me = g.user["full_name"]

    if action in ("accept", "reject") and req["status"] not in ACTIVE_STATUSES:
        flash("This request is closed and can no longer receive responses.", "warning")  # BR-08
        return back
    if action == "accept":
        ok, reason = eligibility(profile)
        if resp["status"] not in ("notified", "timeout"):
            flash("You have already responded to this request.", "warning")
        elif profile["status"] != "active" or not profile["available"]:
            flash("Mark yourself as available before accepting requests.", "warning")
        elif not ok:
            flash("You cannot accept right now: " + reason + ".", "warning")
        elif _conflicts(profile["id"], req) and request.form.get("confirm_conflict") != "on":
            flash("You have another accepted request around the same time. Tick the confirmation box if you can still donate.", "warning")
        else:
            run("UPDATE donor_responses SET status='accepted', responded_at=? WHERE id=?", (now_str(), resp["id"]))
            recompute_status(rid)
            create_notification(req["created_by"], f"A donor accepted {req['request_code']}",
                                f"{profile['donor_code']} has accepted your request. Open it to view contact details and coordinate with the hospital.",
                                url_for("requests.detail", rid=rid), email=True)
            commit()
            flash("Thank you! You accepted this request. Coordinate with the hospital; final eligibility is decided by medical staff.", "success")
    elif action == "reject":
        if resp["status"] not in ("notified", "timeout"):
            flash("You have already responded to this request.", "warning")
        else:
            run("UPDATE donor_responses SET status='rejected', responded_at=? WHERE id=?", (now_str(), resp["id"]))
            recompute_status(rid)
            create_notification(req["created_by"], f"A donor declined {req['request_code']}",
                                f"{profile['donor_code']} is unable to donate for this request.", url_for("requests.detail", rid=rid))
            commit()
            flash("You declined this request.", "info")
    elif action == "withdraw":
        if resp["status"] not in ("accepted", "selected") or req["status"] not in ACTIVE_STATUSES:
            flash("Nothing to withdraw.", "warning")
        else:
            run("UPDATE donor_responses SET status='withdrawn', responded_at=? WHERE id=?", (now_str(), resp["id"]))
            recompute_status(rid)
            create_notification(req["created_by"], f"A donor withdrew from {req['request_code']}",
                                f"{profile['donor_code']} can no longer donate. Consider expanding the search radius.",
                                url_for("requests.detail", rid=rid), email=True)
            commit()
            flash("You withdrew from this request. The requester has been notified.", "info")
    else:
        flash("Unknown action.", "danger")
    return back


@bp.get("/requests")
@roles_required("donor")
def requests_list():
    profile = _profile()
    if not profile:
        return redirect(url_for("donor.profile"))
    rows = q_all("SELECT dr.status, dr.notified_at, r.id AS rid, r.request_code, r.blood_group, r.units, r.hospital_name, "
                 "r.city, r.required_at, r.emergency_level, r.status AS request_status FROM donor_responses dr "
                 "JOIN blood_requests r ON r.id=dr.request_id WHERE dr.donor_id=? ORDER BY dr.id DESC LIMIT 100", (profile["id"],))
    return render_template("donor_requests.html", rows=rows)


@bp.get("/history")
@roles_required("donor")
def history():
    profile = _profile()
    if not profile:
        return redirect(url_for("donor.profile"))
    rows = q_all("SELECT * FROM donation_history WHERE donor_id=? ORDER BY donated_on DESC", (profile["id"],))
    return render_template("donor_history.html", rows=rows)
