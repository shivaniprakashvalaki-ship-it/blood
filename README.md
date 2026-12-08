# BloodConnect - Blood Donor Finder & Emergency Blood Request System

Flask + SQLite (standard library `sqlite3`). **Flat project: every file sits in one folder, no sub-folders.**
Roles: Donor, Requester, Hospital/Blood bank, Administrator.

## Run locally (Windows / macOS / Linux)
```
python -m venv venv
venv\Scripts\activate            # Windows      (macOS/Linux: source venv/bin/activate)
pip install -r requirements.txt
python -m flask --app app create-admin      # creates your admin login (prompts for email/password)
python app.py                                # http://127.0.0.1:5000
python tests.py                              # 29 end-to-end tests, should end with OK
```
The database file `bloodconnect.db` is created automatically on first start.

## Deploy
You MUST set `SECRET_KEY` and `APP_ENV=production` (the app refuses to start in production without a key - by design).
* **Docker / any VPS:** `docker build -t bloodconnect .` then
  `docker run -e SECRET_KEY=... -e ADMIN_EMAIL=you@x.com -e ADMIN_PASSWORD=... -v bcdata:/data -p 8000:8000 bloodconnect`
* **Render / Railway / Heroku-style:** build `pip install -r requirements.txt`, start command = the line in `Procfile`.
  **SQLite needs a persistent disk.** On free tiers with an ephemeral filesystem you WILL lose all data on every redeploy.
  Attach a disk and set `DATABASE_PATH` to a path on it.
* **PythonAnywhere:** point the WSGI file at `from app import app as application`.
* Keep to ONE server instance (SQLite). Multiple gunicorn workers on one machine are fine.
* Put it behind HTTPS (cookies are `Secure` in production).
See `.env.example` for every setting. Edit `contact.html` to add your real support contact.

## Supabase Storage (hospital licence documents)
Your project URL + publishable key are built into `bc_config.py` (override with `SUPABASE_URL` / `SUPABASE_KEY` / `SUPABASE_BUCKET`).
Hospitals can upload a licence/registration PDF, JPG or PNG (max 2 MB, real file signature checked); admins open it from the
hospital verification page. Uploads are server-side. **Nothing works until you do this once:**
1. Supabase Dashboard -> SQL Editor -> paste and run `supabase_setup.sql` (creates the `hospital-docs` bucket + upload policy).
2. Run `python -m flask --app app supabase-check` - it uploads and deletes a 1-pixel test image and tells you exactly what failed.
If storage is down or not set up, hospital details still save; only the document upload shows a warning.
Security reality: the bucket is public-read with unguessable file names, and the publishable key is public by design, so
anyone holding it can upload to that bucket (capped at 2 MB PDF/JPG/PNG by the bucket rules). Never put patient data there,
and never paste a `service_role` / secret key into code or chat. Donor and patient data stay in SQLite, not Supabase.

## Where things are
`app.py` factory/hooks/CLI | `bc_config.py` settings | `bc_db.py` schema + queries | `bc_utils.py` validators/CSRF/decorators |
`bc_services.py` matching, eligibility screening, notifications, state rules | `bc_storage.py` Supabase Storage client | `supabase_setup.sql` | `bc_auth.py`, `bc_main.py`, `bc_donor.py`,
`bc_requests.py`, `bc_admin.py` routes | `*.html` templates | `tests.py`.

## Business rules implemented (BR-xx from the requirements)
Unique accounts (01) - blood group required (02) - only active, available, screened donors are matched/notified (03,04) -
mandatory-field validation (06) - donors must explicitly accept/reject (07) - closed requests take no responses (08) -
duplicate requests blocked (09) - only admins verify hospitals (10) - fulfilment only by a verified hospital/admin, never by a
donor accepting (11) - eligibility shown as a *screening indicator only* (12) - donor phone hidden until the donor accepts (13) -
conflicting acceptances need explicit confirmation (14). Edge cases: no donors found (never claims blood is available, offers
5/10/20/50 km widening), donor timeout, withdrawal, cancellation, expiry, unverified hospital, invalid PIN, double submit.

## Honest limitations - read before showing this to a real hospital
1. **Not a medical system.** Eligibility = age 18-65 + 90/120-day donation gap. Real screening is done by medical staff.
2. **Mobile "verification" is not implemented** (needs a paid SMS/OTP provider). Email verification works if you configure SMTP
   and set `REQUIRE_EMAIL_VERIFICATION=true`. Without SMTP, emails are only written to the server log.
3. **No SMS/WhatsApp, no live maps, no in-app chat.** Contact is by phone number revealed only after acceptance.
   Distance search uses the browser's location (approximate, stored to ~100 m) and falls back to city / state matching.
4. SQLite = single machine, no horizontal scaling. Take backups: copy the `.db` file (stop writes or use `sqlite3 .backup`).
5. Bootstrap loads Bootstrap CSS/JS from a CDN, so the browser needs internet access.
6. The Supabase client was tested against a local FAKE of the Storage API, not the live service (no internet in the build sandbox). Run `supabase-check` to prove the real connection. The test suite and a real-HTTP smoke test were run on Python 3.12 / Flask 3.1. `gunicorn` and the Docker build could not be
   executed in the build sandbox (no network) - run `docker build` once yourself before relying on it.
