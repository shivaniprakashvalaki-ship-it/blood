"""Public pages, donor search, dashboard redirect, notifications, profile reports."""
from flask import Blueprint, flash, g, redirect, render_template, request, url_for

from bc_db import commit, q_all, q_one, q_val, run
from bc_services import eligibility, find_matching_donors
from bc_utils import (
    BLOOD_GROUPS, INDIAN_STATES, RADII, clean, is_safe_url, login_required, now_str, parse_coords,
    parse_int, valid_pin,
)

bp = Blueprint("main", __name__)

REPORT_REASONS = ["Fake or suspicious profile", "Asking for money / selling blood", "Harassment or abuse",
                  "Wrong or misleading information", "Other"]


@bp.get("/")
def home():
    stats = {
        "donors": q_val("SELECT COUNT(*) FROM donor_profiles d JOIN users u ON u.id=d.user_id "
                        "WHERE d.status='active' AND u.is_active=1"),
        "fulfilled": q_val("SELECT COUNT(*) FROM blood_requests WHERE status='fulfilled'"),
        "active": q_val("SELECT COUNT(*) FROM blood_requests WHERE status IN "
                        "('submitted','searching','donors_notified','response_received','coordinating')"),
    }
    return render_template("home.html", stats=stats)


@bp.get("/about")
def about():
    return render_template("about.html")


@bp.get("/contact")
def contact():
    return render_template("contact.html")


@bp.get("/dashboard")
@login_required
def dashboard():
    role = g.user["role"]
    if role == "admin":
        return redirect(url_for("admin.dashboard"))
    if role == "donor":
        return redirect(url_for("donor.dashboard"))
    return redirect(url_for("requests.dashboard"))


@bp.get("/search")
def search():
    a = request.args
    form = {k: a.get(k, "").strip() for k in
            ("blood_group", "state", "city", "area", "pincode", "radius", "lat", "lon", "compatible")}
    form["available"] = a.get("available", "yes")
    searched = bool(form["blood_group"])
    errors, notes, results = [], [], []
    if searched:
        if form["blood_group"] not in BLOOD_GROUPS:
            errors.append("Select a valid blood group.")
        if form["state"] and form["state"] not in INDIAN_STATES:
            errors.append("Select a valid state.")
        if form["pincode"] and not valid_pin(form["pincode"]):
            errors.append("Enter a valid 6-digit PIN code.")  # edge case: invalid PIN
        radius = parse_int(form["radius"], 1, 500) if form["radius"] else None
        if radius is not None and radius not in RADII:
            radius = None
        lat, lon = parse_coords(form["lat"], form["lon"])
        if radius and lat is None and g.user and g.user["latitude"] is not None and not (form["city"] or form["pincode"]):
            lat, lon = g.user["latitude"], g.user["longitude"]
            notes.append("Distances are measured from your saved profile location.")
        if radius and lat is None:
            notes.append("Distance filter ignored: share your location (button below) to search by radius. "
                         "Showing matches for the city / PIN you entered instead.")
            radius = None
        if not errors and not (form["state"] or form["city"] or form["pincode"] or (radius and lat is not None)):
            errors.append("Provide at least a state, city, PIN code or use your location.")
        if not errors:
            found = find_matching_donors(
                form["blood_group"], state=form["state"] or None, city=form["city"] or None,
                area=form["area"] or None, pincode=form["pincode"] or None, lat=lat, lon=lon,
                radius_km=radius, include_compatible=form["compatible"] == "1",
                available_only=form["available"] != "all", limit=50)
            for donor, dist in found:
                results.append({
                    "code": donor["donor_code"], "blood_group": donor["blood_group"], "area": donor["area"],
                    "city": donor["city"], "available": bool(donor["available"]), "distance": dist,
                    "screening": eligibility(donor)[1],
                })
    # Guests only get a count: donor details are never exposed publicly (privacy).
    return render_template("search.html", form=form, searched=searched, errors=errors, notes=notes,
                           results=results if g.user else [], count=len(results), guest=g.user is None)


@bp.get("/notifications")
@login_required
def notifications():
    items = q_all("SELECT * FROM notifications WHERE user_id=? ORDER BY id DESC LIMIT 100", (g.user["id"],))
    run("UPDATE notifications SET is_read=1 WHERE user_id=? AND is_read=0", (g.user["id"],))
    commit()
    return render_template("notifications.html", items=items)


@bp.post("/report")
@login_required
def report():
    code = clean(request.form.get("donor_code"), 20)
    reason = clean(request.form.get("reason"), 100)
    details = clean(request.form.get("details"), 500)
    target = q_one("SELECT user_id FROM donor_profiles WHERE donor_code=?", (code,))
    if reason not in REPORT_REASONS:
        flash("Choose a valid reason.", "danger")
    elif not target or target["user_id"] == g.user["id"]:
        flash("That profile cannot be reported.", "danger")
    else:
        run("INSERT INTO reports (reporter_id, reported_user_id, reason, details, created_at) VALUES (?,?,?,?,?)",
            (g.user["id"], target["user_id"], reason, details, now_str()))
        commit()
        flash("Thank you. Our administrators will review this report.", "success")
    nxt = request.form.get("next")
    return redirect(nxt if nxt and is_safe_url(nxt) else url_for("main.search"))
