"""Registration, login/logout, email verification, password reset, account settings."""
import sqlite3
from datetime import timedelta

from flask import Blueprint, current_app, flash, g, redirect, render_template, request, session, url_for
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from werkzeug.security import check_password_hash, generate_password_hash

import bc_db
from bc_db import commit, q_one, q_val, rollback, run
from bc_services import delete_account, send_email
from bc_utils import (
    INDIAN_STATES, ROLES_PUBLIC, clean, flash_errors, is_safe_url, login_required, normalize_phone,
    now_local, now_str, password_problem, valid_email, valid_pin, DT_FMT,
)

bp = Blueprint("auth", __name__)

MAX_FAILS = 5
LOCK_MINUTES = 15


def _serializer(salt):
    return URLSafeTimedSerializer(current_app.config["SECRET_KEY"], salt=salt)


def _after_login_url(user):
    return url_for("main.dashboard")


def _start_session(user_id):
    session.clear()  # prevents session fixation; a fresh CSRF token is minted on next render
    session["uid"] = user_id


def _locked(key):
    since = (now_local() - timedelta(minutes=LOCK_MINUTES)).strftime(DT_FMT)
    run("DELETE FROM login_attempts WHERE created_at < ?", (since,))
    return q_val("SELECT COUNT(*) FROM login_attempts WHERE key=? AND created_at >= ?", (key, since)) >= MAX_FAILS


def _send_verification(user):
    token = _serializer("email-verify").dumps({"id": user["id"], "e": user["email"]})
    link = url_for("auth.verify_email", token=token, _external=True)
    send_email(user["email"], "Verify your BloodConnect email",
               f"Hello {user['full_name']},\n\nPlease confirm your email address:\n{link}\n\n"
               "This link expires in 3 days. If you did not register, ignore this email.")


@bp.route("/register", methods=["GET", "POST"])
def register():
    if g.user:
        return redirect(url_for("main.dashboard"))
    form = request.form if request.method == "POST" else {"role": request.args.get("role", "")}
    errors = []
    if request.method == "POST":
        name = clean(form.get("full_name"), 120)
        email = clean(form.get("email"), 254).lower()
        phone = normalize_phone(form.get("phone"))
        pw, pw2 = form.get("password", ""), form.get("confirm_password", "")
        role = form.get("role", "")
        state, city = clean(form.get("state"), 60), clean(form.get("city"), 80)
        area, pin = clean(form.get("area"), 100), clean(form.get("pincode"), 6)

        if len(name) < 2:
            errors.append("Full name is required.")
        if not valid_email(email):
            errors.append("Enter a valid email address.")
        if not phone:
            errors.append("Enter a valid 10-digit Indian mobile number.")
        problem = password_problem(pw)
        if problem:
            errors.append(problem)
        if pw != pw2:
            errors.append("Passwords do not match.")
        if role not in ROLES_PUBLIC:
            errors.append("Choose a valid role.")
        if state not in INDIAN_STATES:
            errors.append("Select your state.")
        if not city:
            errors.append("City is required.")
        if not area:
            errors.append("Area is required.")
        if not valid_pin(pin):
            errors.append("Enter a valid 6-digit PIN code.")
        if form.get("consent") != "on":
            errors.append("You must consent to the storage of your information to register.")
        if not errors and q_one("SELECT id FROM users WHERE email=? OR phone=?", (email, phone)):
            errors.append("An account with this email or mobile number already exists.")  # BR-01

        if not errors:
            verified = 0 if current_app.config["REQUIRE_EMAIL_VERIFICATION"] else 1
            try:
                cur = run(
                    "INSERT INTO users (full_name,email,phone,password_hash,role,state,city,area,pincode,"
                    "email_verified,consent_at,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (name, email, phone, generate_password_hash(pw), role, state, city, area, pin,
                     verified, now_str(), now_str()))
                commit()
            except sqlite3.IntegrityError:
                rollback()
                errors.append("An account with this email or mobile number already exists.")
            else:
                user = q_one("SELECT * FROM users WHERE id=?", (cur.lastrowid,))
                _start_session(user["id"])
                if not verified:
                    _send_verification(user)
                    flash("Account created. Please verify your email using the link we sent.", "info")
                    return redirect(url_for("auth.verify_pending"))
                flash("Welcome to BloodConnect! Your account has been created.", "success")
                if role == "donor":
                    return redirect(url_for("donor.profile"))
                if role == "hospital":
                    return redirect(url_for("requests.hospital_profile"))
                return redirect(url_for("main.dashboard"))
        flash_errors(errors)
    return render_template("register.html", form=form)


@bp.route("/login", methods=["GET", "POST"])
def login():
    if g.user:
        return redirect(url_for("main.dashboard"))
    if request.method == "POST":
        email = clean(request.form.get("email"), 254).lower()
        password = request.form.get("password", "")
        key = f"{request.remote_addr}|{email}"
        if _locked(key):
            commit()
            flash(f"Too many failed attempts. Try again in {LOCK_MINUTES} minutes.", "danger")
        else:
            user = q_one("SELECT * FROM users WHERE email=?", (email,))
            if user and check_password_hash(user["password_hash"], password):
                if not user["is_active"]:
                    flash("This account has been suspended or closed. Please contact support.", "danger")
                else:
                    run("DELETE FROM login_attempts WHERE key=?", (key,))
                    run("UPDATE users SET last_login=? WHERE id=?", (now_str(), user["id"]))
                    commit()
                    _start_session(user["id"])
                    nxt = request.args.get("next")
                    return redirect(nxt if nxt and is_safe_url(nxt) else _after_login_url(user))
            else:
                run("INSERT INTO login_attempts (key, created_at) VALUES (?,?)", (key, now_str()))
                commit()
                flash("Invalid email or password.", "danger")
    return render_template("login.html")


@bp.post("/logout")
def logout():
    session.clear()
    flash("You have been logged out.", "info")
    return redirect(url_for("main.home"))


@bp.get("/verify/<token>")
def verify_email(token):
    try:
        data = _serializer("email-verify").loads(token, max_age=3 * 24 * 3600)
    except SignatureExpired:
        flash("That verification link has expired. Log in and request a new one.", "warning")
        return redirect(url_for("auth.login"))
    except BadSignature:
        flash("That verification link is invalid.", "danger")
        return redirect(url_for("auth.login"))
    user = q_one("SELECT id, email FROM users WHERE id=?", (data.get("id"),))
    if not user or user["email"] != data.get("e"):
        flash("That verification link is invalid.", "danger")
        return redirect(url_for("auth.login"))
    run("UPDATE users SET email_verified=1 WHERE id=?", (user["id"],))
    commit()
    flash("Email verified. Thank you!", "success")
    return redirect(url_for("main.dashboard") if g.user else url_for("auth.login"))


@bp.get("/verify-pending")
@login_required
def verify_pending():
    if g.user["email_verified"]:
        return redirect(url_for("main.dashboard"))
    return render_template("verify_pending.html")


@bp.post("/resend-verification")
@login_required
def resend_verification():
    if not g.user["email_verified"]:
        _send_verification(g.user)
        flash("Verification email sent.", "info")
    return redirect(url_for("auth.verify_pending"))


@bp.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    if request.method == "POST":
        email = clean(request.form.get("email"), 254).lower()
        user = q_one("SELECT * FROM users WHERE email=? AND is_active=1", (email,))
        if user:
            token = _serializer("pw-reset").dumps({"id": user["id"], "h": user["password_hash"][-16:]})
            link = url_for("auth.reset_password", token=token, _external=True)
            send_email(user["email"], "Reset your BloodConnect password",
                       f"Hello {user['full_name']},\n\nReset your password using this link (valid for 1 hour):\n{link}\n\n"
                       "If you did not request this, ignore this email.")
        # same response whether or not the account exists (no account enumeration)
        flash("If that email is registered, a password reset link has been sent.", "info")
        return redirect(url_for("auth.login"))
    return render_template("forgot_password.html")


@bp.route("/reset-password/<token>", methods=["GET", "POST"])
def reset_password(token):
    try:
        data = _serializer("pw-reset").loads(token, max_age=3600)
    except (SignatureExpired, BadSignature):
        flash("That reset link is invalid or has expired.", "danger")
        return redirect(url_for("auth.forgot_password"))
    user = q_one("SELECT * FROM users WHERE id=? AND is_active=1", (data.get("id"),))
    if not user or user["password_hash"][-16:] != data.get("h"):  # token is single-use
        flash("That reset link is invalid or has already been used.", "danger")
        return redirect(url_for("auth.forgot_password"))
    if request.method == "POST":
        pw, pw2 = request.form.get("password", ""), request.form.get("confirm_password", "")
        problem = password_problem(pw)
        if problem:
            flash(problem, "danger")
        elif pw != pw2:
            flash("Passwords do not match.", "danger")
        else:
            run("UPDATE users SET password_hash=? WHERE id=?", (generate_password_hash(pw), user["id"]))
            commit()
            flash("Password updated. Please log in.", "success")
            return redirect(url_for("auth.login"))
    return render_template("reset_password.html", token=token)


@bp.route("/account", methods=["GET", "POST"])
@login_required
def account():
    if request.method == "POST":
        action = request.form.get("action")
        user = q_one("SELECT * FROM users WHERE id=?", (g.user["id"],))
        current = request.form.get("current_password", "")
        if not check_password_hash(user["password_hash"], current):
            flash("Current password is incorrect.", "danger")
        elif action == "change_password":
            pw, pw2 = request.form.get("password", ""), request.form.get("confirm_password", "")
            problem = password_problem(pw)
            if problem:
                flash(problem, "danger")
            elif pw != pw2:
                flash("New passwords do not match.", "danger")
            else:
                run("UPDATE users SET password_hash=? WHERE id=?", (generate_password_hash(pw), user["id"]))
                commit()
                flash("Password changed.", "success")
        elif action == "delete_account":
            if user["role"] == "admin":
                flash("Administrator accounts cannot be self-deleted.", "danger")
            elif request.form.get("confirm") != "DELETE":
                flash("Type DELETE to confirm account deletion.", "danger")
            else:
                delete_account(user["id"])
                session.clear()
                flash("Your account and personal data have been deleted.", "info")
                return redirect(url_for("main.home"))
        return redirect(url_for("auth.account"))
    return render_template("account.html")
