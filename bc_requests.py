"""Requester + hospital roles: blood requests, tracking, donor selection, fulfilment, hospital profile."""
from datetime import timedelta

from flask import Blueprint, abort, flash, g, redirect, render_template, request, url_for

import bc_storage
from bc_db import commit, q_all, q_one, q_val, run
from bc_services import (
    can_confirm_fulfilment, close_request, create_notification, notify_matching_donors, recompute_status,
)
from bc_utils import (
    ACTIVE_STATUSES, BLOOD_GROUPS, INDIAN_STATES, RADII, REQ_FULFILLED, REQ_CANCELLED, REQ_SUBMITTED, REQ_UNABLE,
    clean, flash_errors, normalize_phone, now_local, now_str, parse_coords, parse_dt, parse_int, roles_required,
    valid_pin,
)

bp = Blueprint("requests", __name__)


def _hospital():
    return q_one("SELECT * FROM hospitals WHERE user_id=?", (g.user["id"],))


def _load_request(rid, owner_only=True):
    req = q_one("SELECT * FROM blood_requests WHERE id=?", (rid,))
    if not req:
        abort(404)
    is_owner = req["created_by"] == g.user["id"]
    is_admin = g.user["role"] == "admin"
    can_confirm = can_confirm_fulfilment(g.user, req)
    if owner_only:
        if not (is_owner or is_admin):
            abort(404)  # do not reveal that the request exists
    elif not (is_owner or is_admin or can_confirm):
        abort(404)
    return req, is_owner, is_admin, can_confirm


@bp.get("/requests")
@roles_required("requester", "hospital", "admin")
def dashboard():
    if g.user["role"] == "admin":
        return redirect(url_for("admin.requests_list"))
    uid = g.user["id"]
    rows = q_all(
        "SELECT r.*, (SELECT COUNT(*) FROM donor_responses WHERE request_id=r.id AND status IN ('accepted','selected')) AS accepted_n, "
        "(SELECT COUNT(*) FROM donor_responses WHERE request_id=r.id) AS notified_n "
        "FROM blood_requests r WHERE r.created_by=? ORDER BY r.id DESC LIMIT 200", (uid,))
    ph = ",".join("?" * len(ACTIVE_STATUSES))
    stats = {
        "active": sum(1 for r in rows if r["status"] in ACTIVE_STATUSES),
        "fulfilled": sum(1 for r in rows if r["status"] == REQ_FULFILLED),
        "closed_other": sum(1 for r in rows if r["status"] in ("cancelled", "expired", "unable")),
        "total": len(rows),
    }
    hospital = _hospital() if g.user["role"] == "hospital" else None
    to_confirm = []
    if hospital and hospital["status"] == "verified":
        to_confirm = q_all(
            f"SELECT * FROM blood_requests WHERE status IN ({ph}) AND created_by != ? AND LOWER(hospital_name)=? "
            "ORDER BY required_at LIMIT 50", (*ACTIVE_STATUSES, uid, hospital["name"].strip().lower()))
    return render_template("requester_dashboard.html", rows=rows, stats=stats, hospital=hospital, to_confirm=to_confirm)


# ------------------------------------------------------------------ create
@bp.route("/requests/new", methods=["GET", "POST"])
@roles_required("requester", "hospital")
def new():
    hospital = _hospital() if g.user["role"] == "hospital" else None
    if g.user["role"] == "hospital" and (not hospital or hospital["status"] != "verified"):
        flash("Hospital accounts must be verified by an administrator before submitting requests.", "warning")
        return redirect(url_for("requests.hospital_profile"))
    u = g.user
    if request.method == "GET":
        a = request.args
        form = {
            "blood_group": a.get("blood_group", ""), "state": a.get("state") or (hospital["state"] if hospital else u["state"]) or "",
            "city": a.get("city") or (hospital["city"] if hospital else u["city"]) or "",
            "pincode": a.get("pincode") or (hospital["pincode"] if hospital else u["pincode"]) or "",
            "hospital_name": hospital["name"] if hospital else "", "hospital_address": hospital["address"] if hospital else "",
            "contact_number": hospital["contact_phone"] if hospital else u["phone"], "units": "1",
            "emergency_level": "urgent", "search_radius_km": "10", "latitude": "", "longitude": "", "notes": "",
            "patient_name": "", "required_at": "", "include_compatible": "",
        }
        return render_template("request_form.html", form=form, hospital=hospital)

    f = request.form
    errors = []
    patient = clean(f.get("patient_name"), 120)
    bg = f.get("blood_group", "")
    units = parse_int(f.get("units"), 1, 10)
    h_name = hospital["name"] if hospital else clean(f.get("hospital_name"), 160)
    h_addr = clean(f.get("hospital_address"), 255)
    state, city, pin = clean(f.get("state"), 60), clean(f.get("city"), 80), clean(f.get("pincode"), 6)
    when = parse_dt(f.get("required_at"))
    contact = normalize_phone(f.get("contact_number"))
    level = f.get("emergency_level", "")
    radius = parse_int(f.get("search_radius_km"), 1, 500)
    notes = clean(f.get("notes"), 500)
    lat, lon = parse_coords(f.get("latitude"), f.get("longitude"))
    now = now_local()

    if len(patient) < 2:
        errors.append("Patient name is required.")
    if bg not in BLOOD_GROUPS:
        errors.append("Select a valid blood group.")
    if units is None:
        errors.append("Units required must be between 1 and 10.")
    if len(h_name) < 2:
        errors.append("Hospital name is required.")
    if len(h_addr) < 5:
        errors.append("Hospital address is required.")
    if state not in INDIAN_STATES:
        errors.append("Select a valid state.")
    if not city:
        errors.append("City is required.")
    if not valid_pin(pin):
        errors.append("Enter a valid 6-digit PIN code.")
    if not when:
        errors.append("Required date and time is invalid.")
    elif when < now - timedelta(minutes=5):
        errors.append("Required date/time cannot be in the past.")
    elif when > now + timedelta(days=30):
        errors.append("Required date/time must be within the next 30 days.")
    if not contact:
        errors.append("Enter a valid 10-digit contact number.")
    if level not in ("normal", "urgent"):
        errors.append("Select an emergency level.")
    if radius not in RADII:
        errors.append("Select a valid search radius.")
    if not errors:
        dup = q_one(
            "SELECT id, request_code FROM blood_requests WHERE created_by=? AND LOWER(patient_name)=? AND blood_group=? "
            "AND LOWER(hospital_name)=? AND status IN (%s)" % ",".join("?" * len(ACTIVE_STATUSES)),
            (u["id"], patient.lower(), bg, h_name.lower(), *ACTIVE_STATUSES))
        if dup:  # BR-09
            flash(f"You already have an active request ({dup['request_code']}) for this patient, blood group and hospital.", "warning")
            return redirect(url_for("requests.detail", rid=dup["id"]))
    if errors:
        flash_errors(errors)
        return render_template("request_form.html", form=f, hospital=hospital)

    cur = run(
        "INSERT INTO blood_requests (created_by, patient_name, blood_group, units, hospital_name, hospital_address, city, "
        "state, pincode, latitude, longitude, required_at, contact_number, emergency_level, notes, status, "
        "search_radius_km, include_compatible, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (u["id"], patient, bg, units, h_name, h_addr, city, state, pin, lat, lon, when.strftime("%Y-%m-%d %H:%M:%S"),
         contact, level, notes, REQ_SUBMITTED, radius, 1 if f.get("include_compatible") == "on" else 0, now_str(), now_str()))
    rid = cur.lastrowid
    run("UPDATE blood_requests SET request_code='BR-' || printf('%06d', id) WHERE id=?", (rid,))
    req = q_one("SELECT * FROM blood_requests WHERE id=?", (rid,))
    n = notify_matching_donors(req)
    commit()
    if n:
        flash(f"Request {req['request_code']} submitted. {n} matching donor(s) were notified - none are confirmed until they accept.", "success")
    else:
        flash(f"Request {req['request_code']} submitted, but no matching available donors were found. "
              "Expand the search radius below or contact your nearest licensed blood bank immediately.", "warning")
    return redirect(url_for("requests.detail", rid=rid))


# ------------------------------------------------------------------ detail
@bp.get("/requests/<int:rid>")
@roles_required("requester", "hospital", "admin")
def detail(rid):
    req, is_owner, is_admin, can_confirm = _load_request(rid, owner_only=False)
    responses = q_all(
        "SELECT dr.*, d.donor_code, d.blood_group AS donor_group, u.full_name, u.phone, u.area, u.city "
        "FROM donor_responses dr JOIN donor_profiles d ON d.id=dr.donor_id JOIN users u ON u.id=d.user_id "
        "WHERE dr.request_id=? ORDER BY CASE dr.status WHEN 'selected' THEN 0 WHEN 'accepted' THEN 1 WHEN 'notified' THEN 2 ELSE 3 END, dr.id",
        (rid,))
    # Privacy (BR-13): contact details only for donors who explicitly accepted.
    for r in responses:
        if r["status"] not in ("accepted", "selected", "donated"):
            r["full_name"] = r["phone"] = None
    active = req["status"] in ACTIVE_STATUSES
    next_radius = next((x for x in RADII if x > req["search_radius_km"]), None)
    return render_template("request_detail.html", req=req, responses=responses, is_owner=is_owner, is_admin=is_admin,
                           can_confirm=can_confirm and active, can_manage=(is_owner or is_admin) and active,
                           next_radius=next_radius,
                           creator=q_one("SELECT full_name, phone FROM users WHERE id=?", (req["created_by"],)))


@bp.post("/requests/<int:rid>/cancel")
@roles_required("requester", "hospital", "admin")
def cancel(rid):
    req, *_ = _load_request(rid)
    if req["status"] not in ACTIVE_STATUSES:
        flash("This request is already closed.", "warning")
    else:
        close_request(req, REQ_CANCELLED, "The requester cancelled this request. No further action is needed.")
        commit()
        flash("Request cancelled. Notified donors have been informed.", "info")
    return redirect(url_for("requests.detail", rid=rid))


@bp.post("/requests/<int:rid>/unable")
@roles_required("requester", "hospital", "admin")
def unable(rid):
    req, *_ = _load_request(rid)
    if req["status"] not in ACTIVE_STATUSES:
        flash("This request is already closed.", "warning")
    else:
        close_request(req, REQ_UNABLE, "This request was closed as unable to fulfil. Thank you for your willingness to help.")
        commit()
        flash("Request marked as unable to fulfil.", "info")
    return redirect(url_for("requests.detail", rid=rid))


@bp.post("/requests/<int:rid>/expand")
@roles_required("requester", "hospital", "admin")
def expand(rid):
    req, *_ = _load_request(rid)
    new_radius = parse_int(request.form.get("radius"), 1, 500)
    if req["status"] not in ACTIVE_STATUSES:
        flash("This request is closed.", "warning")
    elif new_radius not in RADII or new_radius <= req["search_radius_km"]:
        flash("Choose a wider radius than the current one.", "warning")
    else:
        run("UPDATE blood_requests SET search_radius_km=?, updated_at=? WHERE id=?", (new_radius, now_str(), rid))
        req["search_radius_km"] = new_radius
        n = notify_matching_donors(req)
        commit()
        if n:
            flash(f"Search widened to {new_radius} km. {n} additional donor(s) notified.", "success")
        else:
            msg = f"Search widened to {new_radius} km but no additional available donors were found."
            if req["latitude"] is None and new_radius <= 10:
                msg += " (No location was captured, so matching is by city; widening to 20 km+ searches the whole state.)"
            flash(msg, "warning")
    return redirect(url_for("requests.detail", rid=rid))


@bp.post("/requests/<int:rid>/select/<int:resp_id>")
@roles_required("requester", "hospital", "admin")
def select_donor(rid, resp_id):
    req, *_ = _load_request(rid)
    resp = q_one("SELECT dr.*, d.user_id FROM donor_responses dr JOIN donor_profiles d ON d.id=dr.donor_id "
                 "WHERE dr.id=? AND dr.request_id=?", (resp_id, rid))
    if not resp:
        abort(404)
    if req["status"] not in ACTIVE_STATUSES:
        flash("This request is closed.", "warning")
    elif resp["status"] != "accepted":
        flash("Only donors who accepted can be selected.", "warning")
    else:
        run("UPDATE donor_responses SET status='selected' WHERE id=?", (resp_id,))
        recompute_status(rid)
        create_notification(resp["user_id"], f"You were selected for {req['request_code']}",
                            "Please coordinate with the hospital and bring valid ID. Final eligibility is decided by medical staff.",
                            url_for("donor.request_detail", rid=rid), email=True)
        commit()
        flash("Donor selected. Coordinate with them and the hospital.", "success")
    return redirect(url_for("requests.detail", rid=rid))


@bp.post("/requests/<int:rid>/fulfil")
@roles_required("hospital", "admin")
def fulfil(rid):
    req, _o, _a, can_confirm = _load_request(rid, owner_only=False)
    if not can_confirm:
        abort(403)  # BR-11: only hospital/admin may confirm
    if req["status"] not in ACTIVE_STATUSES:
        flash("This request is already closed.", "warning")
        return redirect(url_for("requests.detail", rid=rid))
    ids = []
    for raw in request.form.getlist("donated"):
        n = parse_int(raw, 1, 10**9)
        if n:
            ids.append(n)
    today = now_local().strftime("%Y-%m-%d")
    donated = 0
    for resp_id in ids:
        resp = q_one("SELECT dr.*, d.user_id FROM donor_responses dr JOIN donor_profiles d ON d.id=dr.donor_id "
                     "WHERE dr.id=? AND dr.request_id=? AND dr.status IN ('accepted','selected')", (resp_id, rid))
        if not resp:
            continue
        run("UPDATE donor_responses SET status='donated', responded_at=? WHERE id=?", (now_str(), resp_id))
        run("INSERT INTO donation_history (donor_id, request_id, donated_on, hospital_name, confirmed_by) VALUES (?,?,?,?,?)",
            (resp["donor_id"], rid, today, req["hospital_name"], g.user["id"]))
        run("UPDATE donor_profiles SET last_donation_date=?, updated_at=? WHERE id=?", (today, now_str(), resp["donor_id"]))
        create_notification(resp["user_id"], "Donation recorded - thank you!",
                            f"{req['hospital_name']} confirmed your donation for {req['request_code']}.",
                            url_for("donor.history"))
        donated += 1
    run("UPDATE blood_requests SET fulfilled_by=? WHERE id=?", (g.user["id"], rid))
    close_request(req, REQ_FULFILLED, "This request has been fulfilled. Thank you!")
    create_notification(req["created_by"], f"Request {req['request_code']} fulfilled",
                        f"{req['hospital_name']} confirmed fulfilment.", url_for("requests.detail", rid=rid), email=True)
    commit()
    flash(f"Request marked as fulfilled ({donated} donation(s) recorded).", "success")
    return redirect(url_for("requests.detail", rid=rid))


# ---------------------------------------------------------------- hospital
@bp.route("/hospital/profile", methods=["GET", "POST"])
@roles_required("hospital")
def hospital_profile():
    existing = _hospital()
    if request.method == "POST":
        f = request.form
        name, reg = clean(f.get("name"), 160), clean(f.get("registration_number"), 60)
        addr, city, state = clean(f.get("address"), 255), clean(f.get("city"), 80), clean(f.get("state"), 60)
        pin, phone = clean(f.get("pincode"), 6), normalize_phone(f.get("contact_phone"))
        errors = []
        if len(name) < 3:
            errors.append("Hospital / blood bank name is required.")
        if len(reg) < 3:
            errors.append("Registration / licence number is required for verification.")
        if len(addr) < 5:
            errors.append("Address is required.")
        if not city:
            errors.append("City is required.")
        if state not in INDIAN_STATES:
            errors.append("Select a valid state.")
        if not valid_pin(pin):
            errors.append("Enter a valid 6-digit PIN code.")
        if not phone:
            errors.append("Enter a valid 10-digit contact number.")
        doc = request.files.get("licence_doc")
        doc_name = doc_bytes = None
        if doc and doc.filename:
            doc_name = doc.filename
            doc_bytes = doc.read(bc_storage.MAX_BYTES + 1)
            _mime, doc_err = bc_storage.validate_upload(doc_name, doc_bytes)
            if doc_err:
                errors.append(doc_err)
        if errors:
            flash_errors(errors)
            return render_template("hospital_profile.html", h=f, existing=existing)
        reset_done = False
        if existing:
            hid = existing["id"]
            changed = name.lower() != existing["name"].lower() or reg != existing["registration_number"]
            run("UPDATE hospitals SET name=?, registration_number=?, address=?, city=?, state=?, pincode=?, contact_phone=? WHERE id=?",
                (name, reg, addr, city, state, pin, phone, hid))
            if changed and existing["status"] != "pending":
                run("UPDATE hospitals SET status='pending', verified_at=NULL, rejection_reason=NULL WHERE id=?", (hid,))
                flash("Name/registration changed: your account must be re-verified by an administrator.", "warning")
                reset_done = True
        else:
            cur = run("INSERT INTO hospitals (user_id, name, registration_number, address, city, state, pincode, contact_phone, created_at) "
                      "VALUES (?,?,?,?,?,?,?,?,?)", (g.user["id"], name, reg, addr, city, state, pin, phone, now_str()))
            hid = cur.lastrowid
        commit()
        flash("Hospital details saved. An administrator will verify your organisation.", "success")
        if doc_bytes is not None:  # details are already saved: a storage problem must never lose them
            path, upload_err = bc_storage.upload(f"hospital-{hid}", doc_name, doc_bytes)
            if upload_err:
                flash(upload_err + " Your other details were saved; upload the document again later.", "warning")
            else:
                old = existing["licence_doc_path"] if existing else None
                run("UPDATE hospitals SET licence_doc_path=? WHERE id=?", (path, hid))
                if existing and existing["status"] != "pending" and not reset_done:
                    run("UPDATE hospitals SET status='pending', verified_at=NULL, rejection_reason=NULL WHERE id=?", (hid,))
                    flash("A new licence document was uploaded: your account must be re-verified by an administrator.", "warning")
                commit()
                if old:
                    bc_storage.delete(old)
                flash("Licence document uploaded.", "success")
        return redirect(url_for("requests.hospital_profile"))
    h = existing or {"name": "", "registration_number": "", "address": "", "city": g.user["city"] or "",
                     "state": g.user["state"] or "", "pincode": g.user["pincode"] or "", "contact_phone": g.user["phone"]}
    return render_template("hospital_profile.html", h=h, existing=existing)
