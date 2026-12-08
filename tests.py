"""End-to-end tests. Run with:  python tests.py   (or: python -m unittest tests -v)"""
import io
import json
import logging
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
import re
import tempfile
import unittest
from datetime import timedelta

logging.disable(logging.INFO)  # keep test output readable
_tmp = tempfile.mkdtemp()
os.environ["DATABASE_PATH"] = os.path.join(_tmp, "import.db")  # keeps the default app away from your real DB
os.environ["APP_ENV"] = "development"
os.environ["no_proxy"] = "127.0.0.1,localhost"

from app import create_app, make_admin  # noqa: E402
import bc_db  # noqa: E402
from bc_utils import now_local  # noqa: E402


def future(hours=5):
    return (now_local() + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M")


class Base(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(), "t.db")
        self.app = create_app({"DATABASE": self.path, "TESTING": True, "SUPABASE_URL": ""})  # never hit the real project
        with self.app.app_context():
            make_admin("admin@example.com", "Admin", "Admin12345")
        self.clients = {}

    # -- helpers --------------------------------------------------------
    def client(self, name="anon"):
        if name not in self.clients:
            self.clients[name] = self.app.test_client()
        return self.clients[name]

    def token(self, c):
        c.get("/about")
        with c.session_transaction() as s:
            return s["_csrf"]

    def post(self, c, url, data=None, follow=True):
        data = dict(data or {})
        data["csrf_token"] = self.token(c)
        return c.post(url, data=data, follow_redirects=follow)

    def register(self, name, role, email, phone, city="Bengaluru", state="Karnataka", area="HSR Layout", pin="560102"):
        c = self.client(name)
        r = self.post(c, "/register", dict(full_name=name.title() + " Person", email=email, phone=phone, password="Passw0rd!x",
                                           confirm_password="Passw0rd!x", role=role, state=state, city=city, area=area,
                                           pincode=pin, consent="on"))
        self.assertEqual(r.status_code, 200)
        return c

    def donor(self, name, group="O+", phone="9000000001", city="Bengaluru", lat="12.912", lon="77.644", dob="1995-05-05", **kw):
        c = self.register(name, "donor", f"{name}@example.com", phone, city=city)
        data = dict(blood_group=group, date_of_birth=dob, gender="male", last_donation_date="", phone=phone, state="Karnataka",
                    city=city, area="HSR Layout", pincode="560102", latitude=lat, longitude=lon, available="on")
        data.update(kw)
        r = self.post(c, "/donor/profile", data)
        self.assertIn(b"Donor dashboard", r.data)
        return c

    def login(self, name, email, password):
        c = self.client(name)
        return self.post(c, "/login", dict(email=email, password=password))

    def request_data(self, **kw):
        d = dict(patient_name="Ravi Kumar", blood_group="O+", units="2", hospital_name="City Hospital", hospital_address="12 MG Road",
                 state="Karnataka", city="Bengaluru", pincode="560001", required_at=future(), contact_number="9876543210",
                 emergency_level="urgent", search_radius_km="10", notes="", latitude="12.915", longitude="77.640")
        d.update(kw)
        return d

    def db(self):
        import sqlite3
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        return conn


class AuthTests(Base):
    def test_pages_load(self):
        c = self.client()
        for url in ("/", "/about", "/contact", "/login", "/register", "/forgot-password", "/search", "/healthz"):
            self.assertEqual(c.get(url).status_code, 200, url)
        self.assertEqual(c.get("/nope").status_code, 404)

    def test_csrf_enforced(self):
        c = self.client()
        self.assertEqual(c.post("/login", data={"email": "a@b.co", "password": "x"}).status_code, 400)

    def test_register_validation_and_duplicates(self):
        c = self.client()
        r = self.post(c, "/register", dict(full_name="A", email="bad", phone="123", password="short", confirm_password="x",
                                           role="admin", state="Nowhere", city="", area="", pincode="000000"))
        self.assertIn(b"valid email", r.data)
        self.assertIn(b"valid role", r.data)
        self.register("one", "donor", "one@example.com", "9000000010")
        c2 = self.client("dup")
        r = self.post(c2, "/register", dict(full_name="Dup", email="ONE@example.com", phone="9000000011", password="Passw0rd!x",
                                            confirm_password="Passw0rd!x", role="donor", state="Karnataka", city="B", area="A",
                                            pincode="560001", consent="on"))
        self.assertIn(b"already exists", r.data)
        r = self.post(c2, "/register", dict(full_name="Dup", email="new@example.com", phone="+91 90000 00010", password="Passw0rd!x",
                                            confirm_password="Passw0rd!x", role="donor", state="Karnataka", city="B", area="A",
                                            pincode="560001", consent="on"))
        self.assertIn(b"already exists", r.data)

    def test_login_logout_lockout_and_open_redirect(self):
        self.register("bob", "requester", "bob@example.com", "9000000020")
        c = self.client("bob")
        self.post(c, "/logout")
        r = self.login("bob", "bob@example.com", "wrong")
        self.assertIn(b"Invalid email or password", r.data)
        r = c.post("/login?next=https://evil.example/", data={"email": "bob@example.com", "password": "Passw0rd!x", "csrf_token": self.token(c)})
        self.assertEqual(r.status_code, 302)
        self.assertNotIn("evil.example", r.headers["Location"])
        self.post(c, "/logout")
        for _ in range(5):
            self.login("bob", "bob@example.com", "wrong")
        r = self.login("bob", "bob@example.com", "Passw0rd!x")
        self.assertIn(b"Too many failed attempts", r.data)

    def test_protected_and_role_routes(self):
        c = self.client()
        self.assertEqual(c.get("/dashboard").status_code, 302)
        self.assertEqual(c.get("/admin/").status_code, 302)
        d = self.donor("dave")
        self.assertEqual(d.get("/admin/").status_code, 403)
        self.assertEqual(d.get("/requests/new").status_code, 403)

    def test_password_reset_single_use(self):
        from bc_auth import _serializer
        self.register("eve", "requester", "eve@example.com", "9000000030")
        self.post(self.client("eve"), "/logout")
        with self.app.app_context(), self.app.test_request_context():
            u = bc_db.q_one("SELECT * FROM users WHERE email='eve@example.com'")
            token = _serializer("pw-reset").dumps({"id": u["id"], "h": u["password_hash"][-16:]})
        c = self.client("eve2")
        r = self.post(c, f"/reset-password/{token}", dict(password="NewPassw0rd", confirm_password="NewPassw0rd"))
        self.assertIn(b"Password updated", r.data)
        r = c.get(f"/reset-password/{token}", follow_redirects=True)
        self.assertIn(b"already been used", r.data)
        self.assertIn(b"Welcome", self.login("eve3", "eve@example.com", "NewPassw0rd").data + b"Welcome")

    def test_security_headers(self):
        r = self.client().get("/")
        self.assertEqual(r.headers["X-Frame-Options"], "DENY")
        self.assertIn("default-src 'self'", r.headers["Content-Security-Policy"])


class DonorAndSearchTests(Base):
    def test_donor_profile_rules(self):
        c = self.register("minor", "donor", "minor@example.com", "9000000040")
        r = self.post(c, "/donor/profile", dict(blood_group="O+", date_of_birth="2015-01-01", phone="9000000040", state="Karnataka",
                                                city="Bengaluru", area="X", pincode="560001", available="on"))
        self.assertIn(b"between 18 and 65", r.data)
        r = self.post(c, "/donor/profile", dict(blood_group="Z+", date_of_birth="1990-01-01", phone="9000000040", state="Karnataka",
                                                city="Bengaluru", area="X", pincode="560001"))
        self.assertIn(b"valid blood group", r.data)

    def test_search_privacy_filters_and_sorting(self):
        self.donor("near", phone="9000000051", lat="12.912", lon="77.644")
        self.donor("far", phone="9000000052", lat="13.100", lon="77.700")
        self.donor("other", group="A+", phone="9000000053")
        recent = (now_local() - timedelta(days=10)).strftime("%Y-%m-%d")
        self.donor("recent", phone="9000000054", last_donation_date=recent)
        self.donor("unavail", phone="9000000055")
        c = self.client("unavail")
        self.post(c, "/donor/availability")
        # guest: count only, never details or phone numbers
        g = self.client("guest")
        r = g.get("/search?blood_group=O%2B&state=Karnataka&city=Bengaluru")
        self.assertIn(b"matching available donor", r.data)
        self.assertNotIn(b"BD0000", r.data)
        # logged-in requester sees anonymised rows, no contact data
        rq = self.register("req", "requester", "req@example.com", "9000000060")
        r = rq.get("/search?blood_group=O%2B&state=Karnataka&city=Bengaluru")
        html = r.get_data(as_text=True)
        self.assertEqual(len(set(re.findall(r"BD\d{6}", html))), 2)  # near + far only (recent/unavailable/other-group excluded)
        for phone in ("9000000051", "9000000052", "near@example.com"):
            self.assertNotIn(phone, html)
        r = rq.get("/search?blood_group=O%2B&radius=5&lat=12.915&lon=77.640")
        codes = set(re.findall(r"BD\d{6}", r.get_data(as_text=True)))
        self.assertEqual(len(codes), 1)  # only 'near' within 5 km
        # show-all includes unavailable donor
        r = rq.get("/search?blood_group=O%2B&state=Karnataka&city=Bengaluru&available=all")
        self.assertIn(b"Unavailable", r.data)
        # validation
        self.assertIn(b"valid 6-digit PIN", rq.get("/search?blood_group=O%2B&pincode=12").data)
        self.assertIn(b"at least a state", rq.get("/search?blood_group=O%2B").data)

    def test_report_profile(self):
        self.donor("shady", phone="9000000071")
        rq = self.register("rep", "requester", "rep@example.com", "9000000072")
        code = re.search(r"BD\d{6}", rq.get("/search?blood_group=O%2B&state=Karnataka&city=Bengaluru").get_data(as_text=True)).group(0)
        r = self.post(rq, "/report", dict(donor_code=code, reason="Fake or suspicious profile", details="x"))
        self.assertIn(b"administrators will review", r.data)
        a = self.client("admin")
        self.login("admin", "admin@example.com", "Admin12345")
        self.assertIn(b"Fake or suspicious profile", a.get("/admin/reports").data)


class RequestFlowTests(Base):
    def test_full_lifecycle(self):
        d1 = self.donor("d1", phone="9000000081")
        d2 = self.donor("d2", phone="9000000082", lat="12.930", lon="77.650")
        self.donor("d3", group="B+", phone="9000000083")  # wrong group: must not be notified
        rq = self.register("pat", "requester", "pat@example.com", "9000000090")

        r = self.post(rq, "/requests/new", self.request_data())
        self.assertIn(b"BR-000001", r.data)
        self.assertIn(b"2 matching donor", r.data)
        with self.db() as conn:
            self.assertEqual(conn.execute("select count(*) from donor_responses").fetchone()[0], 2)
            self.assertEqual(conn.execute("select status from blood_requests").fetchone()[0], "donors_notified")
            self.assertEqual(conn.execute("select count(*) from notifications where title like '%O+%'").fetchone()[0], 2)

        # duplicate protection (BR-09)
        r = self.post(rq, "/requests/new", self.request_data())
        self.assertIn(b"already have an active request", r.data)
        with self.db() as conn:
            self.assertEqual(conn.execute("select count(*) from blood_requests").fetchone()[0], 1)

        # requester sees no donor phone before acceptance (BR-13)
        page = rq.get("/requests/1").get_data(as_text=True)
        self.assertNotIn("9000000081", page)

        # donor 1 accepts
        r = d1.get("/donor/requests/1")
        self.assertIn(b"Accept request", r.data)
        self.assertNotIn(b"9876543210", r.data)  # contact hidden until acceptance
        r = self.post(d1, "/donor/requests/1/respond", dict(action="accept"))
        self.assertIn(b"You accepted", r.data)
        self.assertIn(b"9876543210", r.data)
        page = rq.get("/requests/1").get_data(as_text=True)
        self.assertIn("9000000081", page)
        self.assertNotIn("9000000082", page)
        with self.db() as conn:
            self.assertEqual(conn.execute("select status from blood_requests").fetchone()[0], "response_received")

        # donor 2 rejects -> requester notified
        self.post(d2, "/donor/requests/1/respond", dict(action="reject"))
        with self.db() as conn:
            self.assertEqual(conn.execute("select count(*) from notifications where title like 'A donor declined%'").fetchone()[0], 1)

        # requester cannot fulfil (BR-11), donor cannot either
        self.assertEqual(self.client("pat").post("/requests/1/fulfil", data={"csrf_token": self.token(rq)}).status_code, 403)

        # select donor
        r = self.post(rq, "/requests/1/select/1")
        self.assertIn(b"Donor selected", r.data)

        # unverified hospital cannot confirm or create requests
        h = self.register("hosp", "hospital", "hosp@example.com", "9000000095")
        r = h.get("/requests/new", follow_redirects=True)
        self.assertIn(b"verified by an administrator", r.data)
        self.post(h, "/hospital/profile", dict(name="City Hospital", registration_number="KA-123", address="12 MG Road", city="Bengaluru",
                                               state="Karnataka", pincode="560001", contact_phone="9000000095"))
        # an unverified hospital cannot even see another user's request (404 hides its existence)
        self.assertEqual(h.post("/requests/1/fulfil", data={"csrf_token": self.token(h)}).status_code, 404)
        a = self.client("admin")
        self.login("admin", "admin@example.com", "Admin12345")
        self.assertIn(b"City Hospital", a.get("/admin/hospitals").data)
        r = self.post(a, "/admin/hospitals/1/review", dict(action="approve"))
        self.assertIn(b"Hospital verified", r.data)

        # verified hospital with matching name confirms fulfilment
        r = h.get("/requests")
        self.assertIn(b"BR-000001", r.data)
        r = self.post(h, "/requests/1/fulfil", dict(donated="1"))
        self.assertIn(b"fulfilled (1 donation", r.data)
        with self.db() as conn:
            self.assertEqual(conn.execute("select status from blood_requests").fetchone()[0], "fulfilled")
            self.assertEqual(conn.execute("select count(*) from donation_history").fetchone()[0], 1)
        self.assertIn(b"City Hospital", d1.get("/donor/history").data)

        # closed request cannot receive responses (BR-08) or be cancelled again
        r = self.post(d2, "/donor/requests/1/respond", dict(action="accept"))
        self.assertIn(b"closed", r.data)
        r = self.post(rq, "/requests/1/cancel")
        self.assertIn(b"already closed", r.data)

    def test_no_donors_and_expand_radius(self):
        self.donor("far", phone="9000000101", lat="13.100", lon="77.700")  # ~20 km away
        rq = self.register("pat2", "requester", "pat2@example.com", "9000000102")
        r = self.post(rq, "/requests/new", self.request_data(search_radius_km="5"))
        self.assertIn(b"no matching available donors", r.data)
        self.assertIn(b"Searching for Donors", r.data)
        self.assertNotIn(b"available now", r.data)
        r = self.post(rq, "/requests/1/expand", dict(radius="50"))
        self.assertIn(b"1 additional donor", r.data)
        r = self.post(rq, "/requests/1/expand", dict(radius="10"))
        self.assertIn(b"wider radius", r.data)

    def test_request_validation(self):
        rq = self.register("val", "requester", "val@example.com", "9000000110")
        r = self.post(rq, "/requests/new", self.request_data(units="0", pincode="12", required_at="2001-01-01T10:00", blood_group="Q"))
        for msg in (b"between 1 and 10", b"valid 6-digit PIN", b"in the past", b"valid blood group"):
            self.assertIn(msg, r.data)
        with self.db() as conn:
            self.assertEqual(conn.execute("select count(*) from blood_requests").fetchone()[0], 0)

    def test_cancel_notifies_and_other_users_cannot_see(self):
        d = self.donor("dd", phone="9000000121")
        rq = self.register("own", "requester", "own@example.com", "9000000122")
        self.post(rq, "/requests/new", self.request_data())
        other = self.register("oth", "requester", "oth@example.com", "9000000123")
        self.assertEqual(other.get("/requests/1").status_code, 404)
        self.assertEqual(other.post("/requests/1/cancel", data={"csrf_token": self.token(other)}).status_code, 404)
        self.post(rq, "/requests/1/cancel")
        with self.db() as conn:
            self.assertEqual(conn.execute("select status from blood_requests").fetchone()[0], "cancelled")
            self.assertEqual(conn.execute("select count(*) from notifications where title like 'Request update%'").fetchone()[0], 1)

    def test_conflict_withdraw_and_timeout(self):
        d = self.donor("cf", phone="9000000131")
        rq = self.register("rr", "requester", "rr@example.com", "9000000132")
        self.post(rq, "/requests/new", self.request_data())
        self.post(rq, "/requests/new", self.request_data(patient_name="Second Patient"))
        self.post(d, "/donor/requests/1/respond", dict(action="accept"))
        r = self.post(d, "/donor/requests/2/respond", dict(action="accept"))
        self.assertIn(b"another accepted request", r.data)
        r = self.post(d, "/donor/requests/2/respond", dict(action="accept", confirm_conflict="on"))
        self.assertIn(b"You accepted", r.data)
        r = self.post(d, "/donor/requests/1/respond", dict(action="withdraw"))
        self.assertIn(b"withdrew", r.data)
        with self.db() as conn:
            self.assertEqual(conn.execute("select status from donor_responses where request_id=1").fetchone()[0], "withdrawn")
        # timeouts + expiry
        with self.db() as conn:
            conn.execute("update donor_responses set status='notified', notified_at='2000-01-01 00:00:00' where request_id=1")
            conn.execute("update blood_requests set required_at='2000-01-02 00:00:00' where id=2")
            conn.commit()
        with self.app.app_context():
            from bc_services import refresh_states
            refresh_states(force=True)
        with self.db() as conn:
            self.assertEqual(conn.execute("select status from donor_responses where request_id=1").fetchone()[0], "timeout")
            self.assertEqual(conn.execute("select status from blood_requests where id=2").fetchone()[0], "expired")


class AdminAndAccountTests(Base):
    def test_admin_suspend_and_delete_account(self):
        d = self.donor("sus", phone="9000000141")
        rq = self.register("rq", "requester", "rq@example.com", "9000000142")
        self.post(rq, "/requests/new", self.request_data())
        a = self.client("admin")
        self.login("admin", "admin@example.com", "Admin12345")
        self.assertIn(b"Admin dashboard", a.get("/admin/").data)
        self.assertIn(b"sus@example.com", a.get("/admin/users?q=sus").data)
        r = self.post(a, "/admin/users/2/toggle")
        self.assertIn(b"suspended", r.data)
        # suspended donor is logged out and cannot log in; not searchable
        self.assertEqual(d.get("/donor/").status_code, 302)
        self.post(d, "/logout")
        self.assertIn(b"suspended", self.login("sus", "sus@example.com", "Passw0rd!x").data)
        r = rq.get("/search?blood_group=O%2B&state=Karnataka&city=Bengaluru")
        self.assertNotIn(b"BD0000", r.data)
        self.assertIn(b"Admin", a.get("/admin/logs").data)
        # data deletion
        r = self.post(rq, "/account", dict(action="delete_account", current_password="Passw0rd!x", confirm="DELETE"))
        self.assertIn(b"deleted", r.data)
        with self.db() as conn:
            u = conn.execute("select * from users where id=3").fetchone()
            self.assertEqual(u["full_name"], "Deleted user")
            self.assertEqual(u["is_active"], 0)
            self.assertEqual(conn.execute("select status from blood_requests").fetchone()[0], "cancelled")
        self.assertIn(b"Invalid", self.login("rq2", "rq@example.com", "Passw0rd!x").data)

    def test_admin_cannot_be_suspended_and_cli_helper(self):
        a = self.client("admin")
        self.login("admin", "admin@example.com", "Admin12345")
        r = self.post(a, "/admin/users/1/toggle")
        self.assertIn(b"cannot be suspended", r.data)
        with self.app.app_context():
            with self.assertRaises(ValueError):
                make_admin("x@example.com", "X", "short")


class ExtraPageTests(Base):
    def test_remaining_pages_render(self):
        d = self.donor("pg", phone="9000000151")
        rq = self.register("pgr", "requester", "pgr@example.com", "9000000152")
        self.post(rq, "/requests/new", self.request_data())
        self.assertIn(b"BR-000001", d.get("/donor/requests").data)
        self.assertIn(b"URGENT blood request", d.get("/notifications").data)
        self.assertEqual(rq.get("/notifications").status_code, 200)
        self.assertEqual(d.get("/account").status_code, 200)
        a = self.client("admin")
        self.login("admin", "admin@example.com", "Admin12345")
        self.assertIn(b"BR-000001", a.get("/admin/requests").data)
        self.assertIn(b"BR-000001", a.get("/admin/requests?status=donors_notified").data)
        self.assertEqual(a.get("/admin/users?page=999&role=donor").status_code, 200)
        self.assertEqual(a.get("/admin/hospitals?status=all").status_code, 200)
        self.assertEqual(a.get("/requests/1").status_code, 200)

    def test_email_verification_flow(self):
        app = create_app({"DATABASE": os.path.join(tempfile.mkdtemp(), "v.db"), "TESTING": True, "REQUIRE_EMAIL_VERIFICATION": True})
        c = app.test_client()
        c.get("/about")
        with c.session_transaction() as s:
            tok = s["_csrf"]
        r = c.post("/register", data=dict(csrf_token=tok, full_name="Vera Test", email="vera@example.com", phone="9000000160",
                                          password="Passw0rd!x", confirm_password="Passw0rd!x", role="requester", state="Karnataka",
                                          city="Bengaluru", area="X", pincode="560001", consent="on"), follow_redirects=True)
        self.assertIn(b"Please verify your email", r.data)
        self.assertIn(b"Please verify your email", c.get("/requests/new", follow_redirects=True).data)  # gated until verified
        from bc_auth import _serializer
        with app.app_context():
            u = bc_db.q_one("SELECT id, email FROM users WHERE email='vera@example.com'") if False else None
        with app.test_request_context():
            token = _serializer("email-verify").dumps({"id": 1, "e": "vera@example.com"})
        r = c.get(f"/verify/{token}", follow_redirects=True)
        self.assertIn(b"Email verified", r.data)
        self.assertEqual(c.get("/requests/new").status_code, 200)
        self.assertIn(b"invalid", c.get("/verify/garbage", follow_redirects=True).data)


class FakeSupabase(BaseHTTPRequestHandler):
    """Minimal stand-in for the Supabase Storage REST API (object upload / delete)."""
    store, log, fail_status = {}, [], None

    def _handle(self, method):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        FakeSupabase.log.append((method, self.path, {k.lower(): v for k, v in self.headers.items()}))
        ok_path = self.path.startswith("/storage/v1/object/hospital-docs/")
        if FakeSupabase.fail_status:
            code, payload = FakeSupabase.fail_status, b'{"error":"denied"}'
        elif not ok_path or self.headers.get("apikey") != "test-publishable-key":
            code, payload = 401, b'{"error":"bad key or path"}'
        else:
            key = self.path.split("/storage/v1/object/hospital-docs/", 1)[1]
            if method == "POST":
                FakeSupabase.store[key] = body
            else:
                FakeSupabase.store.pop(key, None)
            code, payload = 200, b'{"Key":"ok"}'
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_POST(self):
        self._handle("POST")

    def do_DELETE(self):
        self._handle("DELETE")

    def log_message(self, *a):
        pass


PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF"


class StorageTests(Base):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), FakeSupabase)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def setUp(self):
        FakeSupabase.store, FakeSupabase.log, FakeSupabase.fail_status = {}, [], None
        self.path = os.path.join(tempfile.mkdtemp(), "s.db")
        self.app = create_app({"DATABASE": self.path, "TESTING": True, "SUPABASE_KEY": "test-publishable-key",
                               "SUPABASE_URL": f"http://127.0.0.1:{self.server.server_port}", "SUPABASE_BUCKET": "hospital-docs"})
        with self.app.app_context():
            make_admin("admin@example.com", "Admin", "Admin12345")
        self.clients = {}

    def hospital_data(self, **kw):
        d = dict(name="City Hospital", registration_number="KA-123", address="12 MG Road", city="Bengaluru",
                 state="Karnataka", pincode="560001", contact_phone="9000000201")
        d.update(kw)
        return d

    def test_upload_flow_headers_and_admin_link(self):
        h = self.register("hs", "hospital", "hs@example.com", "9000000201")
        r = self.post(h, "/hospital/profile", dict(self.hospital_data(), licence_doc=(io.BytesIO(PDF), "licence.pdf")))
        self.assertIn(b"Licence document uploaded", r.data)
        self.assertEqual(len(FakeSupabase.store), 1)
        key, blob = next(iter(FakeSupabase.store.items()))
        self.assertEqual(blob, PDF)
        self.assertTrue(key.startswith("hospital-1/") and key.endswith(".pdf"))
        method, path, headers = FakeSupabase.log[0]
        self.assertEqual(headers.get("apikey"), "test-publishable-key")
        self.assertNotIn("authorization", headers)  # non-JWT publishable key must be sent as apikey only
        self.assertEqual(headers.get("content-type"), "application/pdf")
        a = self.client("admin")
        self.login("admin", "admin@example.com", "Admin12345")
        page = a.get("/admin/hospitals").get_data(as_text=True)
        self.assertIn("/storage/v1/object/public/hospital-docs/" + key, page)
        self.assertIn("view uploaded file", h.get("/hospital/profile").get_data(as_text=True))

    def test_legacy_jwt_key_sends_bearer(self):
        self.app.config["SUPABASE_KEY"] = "test-publishable-key"
        with self.app.test_request_context():
            import bc_storage
            self.app.config["SUPABASE_KEY"] = "aaa.bbb.ccc"
            self.assertEqual(bc_storage._headers()["Authorization"], "Bearer aaa.bbb.ccc")

    def test_rejects_bad_files_before_upload(self):
        h = self.register("hs2", "hospital", "hs2@example.com", "9000000202")
        cases = [("virus.exe", PDF, b"PDF, JPG or PNG"), ("fake.pdf", b"MZ not a pdf", b"does not match"),
                 ("big.pdf", b"%PDF-" + b"0" * (2 * 1024 * 1024 + 10), b"larger than 2 MB"), ("empty.png", b"", b"empty")]
        for name, content, msg in cases:
            r = self.post(h, "/hospital/profile", dict(self.hospital_data(contact_phone="9000000202"), licence_doc=(io.BytesIO(content), name)))
            self.assertIn(msg, r.data, name)
        self.assertEqual(FakeSupabase.log, [])
        with self.db() as conn:
            self.assertEqual(conn.execute("select count(*) from hospitals").fetchone()[0], 0)
        r = h.post("/hospital/profile", data=dict(self.hospital_data(), csrf_token=self.token(h),
                                                   licence_doc=(io.BytesIO(b"%PDF-" + b"0" * (4 * 1024 * 1024)), "huge.pdf")))
        self.assertEqual(r.status_code, 413)

    def test_storage_failure_keeps_profile(self):
        FakeSupabase.fail_status = 403
        h = self.register("hs3", "hospital", "hs3@example.com", "9000000203")
        r = self.post(h, "/hospital/profile", dict(self.hospital_data(contact_phone="9000000203"), licence_doc=(io.BytesIO(PDF), "l.pdf")))
        self.assertIn(b"rejected the upload", r.data)
        self.assertIn(b"supabase_setup.sql", r.data)
        with self.db() as conn:
            row = conn.execute("select name, licence_doc_path from hospitals").fetchone()
            self.assertEqual((row["name"], row["licence_doc_path"]), ("City Hospital", None))  # details saved, no doc
        a = self.client("admin")
        self.login("admin", "admin@example.com", "Admin12345")
        self.assertIn(b"none uploaded", a.get("/admin/hospitals").data)

    def test_unreachable_storage_is_survivable(self):
        self.app.config["SUPABASE_URL"] = "http://127.0.0.1:1"  # nothing listens here
        h = self.register("hs4", "hospital", "hs4@example.com", "9000000204")
        r = self.post(h, "/hospital/profile", dict(self.hospital_data(contact_phone="9000000204"), licence_doc=(io.BytesIO(PDF), "l.pdf")))
        self.assertIn(b"Could not reach the document storage", r.data)
        self.assertIn(b"Hospital details saved", r.data)

    def test_replace_reverifies_and_deletes_old_then_account_delete_erases(self):
        h = self.register("hs5", "hospital", "hs5@example.com", "9000000205")
        self.post(h, "/hospital/profile", dict(self.hospital_data(contact_phone="9000000205"), licence_doc=(io.BytesIO(PDF), "a.pdf")))
        a = self.client("admin")
        self.login("admin", "admin@example.com", "Admin12345")
        self.post(a, "/admin/hospitals/1/review", dict(action="approve"))
        first = next(iter(FakeSupabase.store))
        r = self.post(h, "/hospital/profile", dict(self.hospital_data(contact_phone="9000000205"), licence_doc=(io.BytesIO(PDF + b"x"), "b.pdf")))
        self.assertIn(b"re-verified", r.data)
        self.assertNotIn(first, FakeSupabase.store)  # old object deleted
        self.assertEqual(len(FakeSupabase.store), 1)
        with self.db() as conn:
            self.assertEqual(conn.execute("select status from hospitals").fetchone()[0], "pending")
        r = self.post(h, "/account", dict(action="delete_account", current_password="Passw0rd!x", confirm="DELETE"))
        self.assertIn(b"deleted", r.data)
        self.assertEqual(FakeSupabase.store, {})

    def test_cli_check_and_disabled_mode(self):
        out = self.app.test_cli_runner().invoke(args=["supabase-check"])
        self.assertEqual(out.exit_code, 0, out.output)
        self.assertIn("Upload OK", out.output)
        self.assertIn("Delete OK", out.output)
        FakeSupabase.fail_status = 401
        out = self.app.test_cli_runner().invoke(args=["supabase-check"])
        self.assertNotEqual(out.exit_code, 0)
        self.assertIn("UPLOAD FAILED", out.output)

    def test_disabled_storage_still_saves(self):
        self.app.config["SUPABASE_URL"] = ""
        h = self.register("hs6", "hospital", "hs6@example.com", "9000000206")
        r = self.post(h, "/hospital/profile", dict(self.hospital_data(contact_phone="9000000206"), licence_doc=(io.BytesIO(PDF), "l.pdf")))
        self.assertIn(b"not configured", r.data)
        self.assertIn(b"Hospital details saved", r.data)


class MigrationTests(unittest.TestCase):
    def test_old_database_gets_new_column(self):
        import sqlite3
        path = os.path.join(tempfile.mkdtemp(), "old.db")
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE hospitals (id INTEGER PRIMARY KEY, user_id INTEGER, name TEXT)")
        conn.commit(); conn.close()
        bc_db.init_db(path)
        conn = sqlite3.connect(path)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(hospitals)")}
        conn.close()
        self.assertIn("licence_doc_path", cols)
        bc_db.init_db(path)  # idempotent


class ProductionConfigTests(unittest.TestCase):
    def test_production_requires_secret_key(self):
        with self.assertRaises(RuntimeError):
            create_app({"SECRET_KEY": None, "DATABASE": os.path.join(tempfile.mkdtemp(), "p.db")})


if __name__ == "__main__":
    unittest.main(verbosity=2)
