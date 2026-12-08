"""BloodConnect - application factory, hooks, error handlers and CLI commands.

Run locally:      python app.py
Run in production: gunicorn app:app
"""
import logging
import os

import click
from flask import Flask, g, jsonify, render_template, request, session
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import generate_password_hash

import bc_db
import bc_storage
from bc_config import Config
from bc_db import q_one, q_val
from bc_utils import (
    BLOOD_GROUPS, INDIAN_STATES, RADII, csrf_token, csrf_valid, fmt_date, fmt_dt, now_str,
    password_problem, status_badge, status_label, valid_email,
)


def create_app(overrides=None):
    app = Flask(__name__, template_folder=Config.BASE_DIR, static_folder=None)
    app.config.from_object(Config)
    if overrides:
        app.config.update(overrides)
    if not app.config.get("SECRET_KEY"):
        raise RuntimeError("SECRET_KEY environment variable is required when APP_ENV=production.")
    if app.config["TRUST_PROXY"]:
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
    logging.basicConfig(level=logging.INFO)

    # ---------------------------------------------------------------- database
    app.teardown_appcontext(bc_db.close_db)
    bc_db.init_db(app.config["DATABASE"])
    with app.app_context():
        ensure_admin(app)

    # --------------------------------------------------------------- templates
    app.jinja_env.globals.update(
        csrf_token=csrf_token, status_label=status_label, status_badge=status_badge,
        BLOOD_GROUPS=BLOOD_GROUPS, INDIAN_STATES=INDIAN_STATES, RADII=RADII, storage_url=bc_storage.object_url,
    )
    app.add_template_filter(fmt_dt, "dt")
    app.add_template_filter(fmt_date, "d")

    @app.context_processor
    def inject():
        user = g.get("user")
        unread = 0
        if user:
            unread = q_val("SELECT COUNT(*) FROM notifications WHERE user_id=? AND is_read=0", (user["id"],))
        return {"current_user": user, "unread_count": unread}

    # ------------------------------------------------------------------- hooks
    from bc_services import refresh_states

    @app.before_request
    def load_user_and_guard():
        g.user = None
        uid = session.get("uid")
        if uid:
            user = q_one("SELECT * FROM users WHERE id=?", (uid,))
            if user and user["is_active"]:
                g.user = user
            else:
                session.clear()
        if request.method in ("POST", "PUT", "PATCH", "DELETE") and not csrf_valid():
            from flask import abort
            abort(400, "Security token missing or expired. Please go back, refresh the page and try again.")
        try:
            refresh_states()
        except Exception:
            bc_db.rollback()
            app.logger.exception("refresh_states failed")
        if (g.user and app.config["REQUIRE_EMAIL_VERIFICATION"] and not g.user["email_verified"]
                and g.user["role"] != "admin"):
            allowed = request.endpoint or ""
            if not (allowed.startswith("auth.") or allowed in ("main.home", "main.about", "main.contact")):
                from flask import redirect, url_for
                return redirect(url_for("auth.verify_pending"))

    @app.after_request
    def security_headers(resp):
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        resp.headers.setdefault("Permissions-Policy", "geolocation=(self), camera=(), microphone=()")
        resp.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
            "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; img-src 'self' data:; "
            "font-src 'self' data: https://cdn.jsdelivr.net; frame-ancestors 'none'; "
            "form-action 'self'; base-uri 'self'")
        if app.config["IS_PRODUCTION"]:
            resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        if g.get("user"):
            resp.headers["Cache-Control"] = "no-store"  # personal/medical data must not be cached
        return resp

    # -------------------------------------------------------------- blueprints
    import bc_admin, bc_auth, bc_donor, bc_main, bc_requests
    for module in (bc_auth, bc_main, bc_donor, bc_requests, bc_admin):
        app.register_blueprint(module.bp)

    @app.get("/healthz")
    def healthz():  # for uptime monitors / Docker / Render health checks
        try:
            q_val("SELECT 1")
            return jsonify(status="ok")
        except Exception:
            return jsonify(status="error"), 500

    # ---------------------------------------------------------- error handlers
    def error_page(code, title, message):
        return render_template("error.html", code=code, title=title, message=message), code

    @app.errorhandler(400)
    def e400(e):
        return error_page(400, "Bad request", getattr(e, "description", None) or "The request could not be processed.")

    @app.errorhandler(403)
    def e403(e):
        return error_page(403, "Access denied", "You do not have permission to open this page.")

    @app.errorhandler(404)
    def e404(e):
        return error_page(404, "Page not found", "The page you are looking for does not exist.")

    @app.errorhandler(405)
    def e405(e):
        return error_page(405, "Method not allowed", "That action is not allowed on this page.")

    @app.errorhandler(413)
    def e413(e):
        return error_page(413, "Request too large", "The submitted data was too large.")

    @app.errorhandler(500)
    def e500(e):
        bc_db.rollback() if g.get("db") is not None else None
        return error_page(500, "Something went wrong", "An unexpected error occurred. Please try again shortly.")

    # --------------------------------------------------------------------- CLI
    @app.cli.command("create-admin")
    @click.option("--email", prompt=True)
    @click.option("--name", default="Site Administrator", show_default=True)
    @click.option("--password", prompt=True, hide_input=True, confirmation_prompt=True)
    def create_admin_cmd(email, name, password):
        """Create (or promote) an administrator account."""
        try:
            make_admin(email, name, password)
            click.echo("Administrator ready: " + email.strip().lower())
        except ValueError as exc:
            raise click.ClickException(str(exc))

    @app.cli.command("supabase-check")
    def supabase_check_cmd():
        """Verify the Supabase Storage connection (uploads, then deletes, a 1-pixel test image)."""
        if not bc_storage.enabled():
            raise click.ClickException("SUPABASE_URL / SUPABASE_KEY / SUPABASE_BUCKET are not all set.")
        click.echo(f"Project: {app.config['SUPABASE_URL']}  bucket: {app.config['SUPABASE_BUCKET']}")
        path, err = bc_storage.upload("healthcheck", "check.png", bc_storage.TINY_PNG)
        if err:
            raise click.ClickException("UPLOAD FAILED: " + err)
        click.echo("Upload OK -> " + bc_storage.object_url(path))
        click.echo("Delete OK" if bc_storage.delete(path) else
                   "Delete not permitted (add the delete policy from supabase_setup.sql if you want document erasure to work).")

    return app


def make_admin(email, name, password):
    email = (email or "").strip().lower()
    if not valid_email(email):
        raise ValueError("Invalid email address.")
    problem = password_problem(password or "")
    if problem:
        raise ValueError(problem)
    existing = q_one("SELECT id FROM users WHERE email=?", (email,))
    if existing:
        bc_db.run("UPDATE users SET role='admin', is_active=1, email_verified=1, password_hash=? WHERE id=?",
                  (generate_password_hash(password), existing["id"]))
    else:
        # Admin accounts get a placeholder, unique phone value (not used for anything).
        phone = "0%09d" % (q_val("SELECT COALESCE(MAX(id),0)+1 FROM users"))
        bc_db.run(
            "INSERT INTO users (full_name,email,phone,password_hash,role,is_active,email_verified,created_at) "
            "VALUES (?,?,?,?,?,1,1,?)",
            (name or "Site Administrator", email, phone, generate_password_hash(password), "admin", now_str()))
    bc_db.commit()


def ensure_admin(app):
    """Optional bootstrap from ADMIN_EMAIL / ADMIN_PASSWORD env vars (only if that user doesn't exist)."""
    email, password = app.config.get("ADMIN_EMAIL"), app.config.get("ADMIN_PASSWORD")
    if not email or not password:
        return
    try:
        if not q_one("SELECT id FROM users WHERE email=?", (email,)):
            make_admin(email, app.config.get("ADMIN_NAME"), password)
            app.logger.info("Bootstrap admin created: %s", email)
    except ValueError as exc:
        app.logger.warning("ADMIN_EMAIL/ADMIN_PASSWORD ignored: %s", exc)
    except Exception:
        app.logger.exception("Could not bootstrap admin")


app = create_app()

if __name__ == "__main__":
    app.run(host=os.environ.get("HOST", "127.0.0.1"), port=int(os.environ.get("PORT", 5000)),
            debug=os.environ.get("FLASK_DEBUG") == "1")
