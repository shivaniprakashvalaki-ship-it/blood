"""Constants, validators, formatting helpers, CSRF and access-control decorators."""
import hmac
import math
import re
import secrets
from datetime import date, datetime, timedelta, timezone
from functools import wraps
from urllib.parse import urljoin, urlparse

from flask import abort, flash, g, redirect, request, session, url_for

# ----------------------------------------------------------------- constants
BLOOD_GROUPS = ["A+", "A-", "B+", "B-", "AB+", "AB-", "O+", "O-"]

# recipient group -> donor groups that are commonly compatible (screening aid only)
COMPATIBLE_DONORS = {
    "A+": ["A+", "A-", "O+", "O-"],
    "A-": ["A-", "O-"],
    "B+": ["B+", "B-", "O+", "O-"],
    "B-": ["B-", "O-"],
    "AB+": ["AB+", "AB-", "A+", "A-", "B+", "B-", "O+", "O-"],
    "AB-": ["AB-", "A-", "B-", "O-"],
    "O+": ["O+", "O-"],
    "O-": ["O-"],
}

INDIAN_STATES = [
    "Andaman and Nicobar Islands", "Andhra Pradesh", "Arunachal Pradesh", "Assam", "Bihar",
    "Chandigarh", "Chhattisgarh", "Dadra and Nagar Haveli and Daman and Diu", "Delhi", "Goa",
    "Gujarat", "Haryana", "Himachal Pradesh", "Jammu and Kashmir", "Jharkhand", "Karnataka",
    "Kerala", "Ladakh", "Lakshadweep", "Madhya Pradesh", "Maharashtra", "Manipur", "Meghalaya",
    "Mizoram", "Nagaland", "Odisha", "Puducherry", "Punjab", "Rajasthan", "Sikkim", "Tamil Nadu",
    "Telangana", "Tripura", "Uttar Pradesh", "Uttarakhand", "West Bengal",
]

ROLES_PUBLIC = ("donor", "requester", "hospital")
RADII = (5, 10, 20, 50)
MIN_DONOR_AGE = 18
MAX_DONOR_AGE = 65

REQ_SUBMITTED = "submitted"
REQ_SEARCHING = "searching"
REQ_NOTIFIED = "donors_notified"
REQ_RESPONSE = "response_received"
REQ_COORD = "coordinating"
REQ_FULFILLED = "fulfilled"
REQ_CANCELLED = "cancelled"
REQ_EXPIRED = "expired"
REQ_UNABLE = "unable"
ACTIVE_STATUSES = (REQ_SUBMITTED, REQ_SEARCHING, REQ_NOTIFIED, REQ_RESPONSE, REQ_COORD)

LABELS = {
    "submitted": "Request Submitted", "searching": "Searching for Donors",
    "donors_notified": "Donors Notified", "response_received": "Donor Response Received",
    "coordinating": "Coordination in Progress", "fulfilled": "Fulfilled / Closed",
    "cancelled": "Cancelled", "expired": "Expired", "unable": "Unable to Fulfil",
    "notified": "Notified", "accepted": "Accepted", "rejected": "Rejected",
    "timeout": "No response (timed out)", "withdrawn": "Withdrawn", "selected": "Selected",
    "donated": "Donated", "pending": "Pending verification", "verified": "Verified",
    "active": "Active", "suspended": "Suspended", "open": "Open", "resolved": "Resolved",
    "dismissed": "Dismissed", "urgent": "Urgent", "normal": "Normal",
}
BADGES = {
    "submitted": "secondary", "searching": "warning", "donors_notified": "info",
    "response_received": "primary", "coordinating": "primary", "fulfilled": "success",
    "cancelled": "dark", "expired": "dark", "unable": "danger", "notified": "info",
    "accepted": "success", "rejected": "danger", "timeout": "secondary", "withdrawn": "warning",
    "selected": "primary", "donated": "success", "pending": "warning", "verified": "success",
    "active": "success", "suspended": "danger", "open": "warning", "resolved": "success",
    "dismissed": "secondary", "urgent": "danger", "normal": "secondary",
}


def status_label(value):
    return LABELS.get(value, str(value or "").replace("_", " ").title())


def status_badge(value):
    return BADGES.get(value, "secondary")


# --------------------------------------------------------------------- time
DT_FMT = "%Y-%m-%d %H:%M:%S"
IST = timezone(timedelta(minutes=330))  # India Standard Time, no DST


def now_local():
    """Naive datetime in IST. All stored timestamps use this so server TZ never matters."""
    return datetime.now(IST).replace(tzinfo=None)


def now_str():
    return now_local().strftime(DT_FMT)


def parse_dt(value):
    if not value:
        return None
    for fmt in (DT_FMT, "%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(value, fmt)
        except (ValueError, TypeError):
            continue
    return None


def parse_date(value):
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return None


def fmt_dt(value):
    dt = parse_dt(value) if isinstance(value, str) else value
    return dt.strftime("%d %b %Y, %I:%M %p") if dt else "-"


def fmt_date(value):
    d = parse_date(value) if isinstance(value, str) else value
    return d.strftime("%d %b %Y") if d else "-"


def age_from_dob(dob, today=None):
    today = today or now_local().date()
    return today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))


# --------------------------------------------------------------- validators
def clean(value, maxlen=255):
    return " ".join((value or "").split())[:maxlen]


def valid_email(value):
    return bool(value) and len(value) <= 254 and re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", value) is not None


def normalize_phone(raw):
    """Return a 10-digit Indian mobile number or None."""
    digits = re.sub(r"[\s\-()]", "", raw or "")
    if digits.startswith("+91"):
        digits = digits[3:]
    elif digits.startswith("91") and len(digits) == 12:
        digits = digits[2:]
    elif digits.startswith("0") and len(digits) == 11:
        digits = digits[1:]
    return digits if re.fullmatch(r"[6-9]\d{9}", digits) else None


def valid_pin(value):
    return bool(value) and re.fullmatch(r"[1-9]\d{5}", value) is not None


def password_problem(pw):
    if len(pw) < 8:
        return "Password must be at least 8 characters."
    if len(pw) > 128:
        return "Password must be at most 128 characters."
    if not re.search(r"[A-Za-z]", pw) or not re.search(r"\d", pw):
        return "Password must contain at least one letter and one digit."
    return None


def parse_int(value, lo, hi):
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if lo <= number <= hi else None


def parse_coords(lat, lon):
    """Return (lat, lon) rounded to ~100 m, or (None, None) if absent/invalid."""
    try:
        la, lo = float(lat), float(lon)
    except (TypeError, ValueError):
        return None, None
    if not (-90 <= la <= 90 and -180 <= lo <= 180) or math.isnan(la) or math.isnan(lo):
        return None, None
    return round(la, 3), round(lo, 3)


def haversine_km(lat1, lon1, lat2, lon2):
    r = 6371.0088
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


def escape_like(text):
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def is_safe_url(target):
    if not target:
        return False
    ref = urlparse(request.host_url)
    test = urlparse(urljoin(request.host_url, target))
    return test.scheme in ("http", "https") and ref.netloc == test.netloc


# --------------------------------------------------------------------- CSRF
def csrf_token():
    token = session.get("_csrf")
    if not token:
        token = secrets.token_urlsafe(32)
        session["_csrf"] = token
    return token


def csrf_valid():
    sent = request.form.get("csrf_token") or request.headers.get("X-CSRFToken") or ""
    expected = session.get("_csrf") or ""
    return bool(expected) and hmac.compare_digest(sent.encode("utf-8"), expected.encode("utf-8"))


# ------------------------------------------------------------- access control
def login_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if g.get("user") is None:
            flash("Please log in to continue.", "warning")
            nxt = request.full_path.rstrip("?") if request.method == "GET" else None
            return redirect(url_for("auth.login", next=nxt))
        return fn(*args, **kwargs)
    return wrapper


def roles_required(*roles):
    def decorator(fn):
        @wraps(fn)
        @login_required
        def wrapper(*args, **kwargs):
            if g.user["role"] not in roles:
                abort(403)
            return fn(*args, **kwargs)
        return wrapper
    return decorator


def flash_errors(errors):
    for message in errors:
        flash(message, "danger")
