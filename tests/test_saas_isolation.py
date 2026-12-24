from pathlib import Path
"""Small local regression tests for the new SaaS authorization boundary."""
import os
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")
os.environ.setdefault("SECRET_KEY", "test-only-secret")

from io import BytesIO
import unittest
from datetime import date, timedelta
import re
import json
import hmac
import hashlib
import time
from unittest.mock import MagicMock, patch
from flask_login import login_user
from werkzeug.datastructures import FileStorage, MultiDict
import app as portal


class FakeMultipartStorage:
    def __init__(self):
        self.multipart = {}
        self.objects = {}
        self.prefixes = {}

    def start_multipart(self, key, content_type):
        self.multipart["fake-upload"] = {"key": key, "content_type": content_type, "parts": []}
        return "fake-upload"

    def list_multipart_parts(self, key, upload_id):
        upload = self.multipart.get(upload_id)
        return list(upload["parts"]) if upload and upload["key"] == key else []

    def signed_upload_part(self, key, upload_id, part_number):
        return "https://r2-upload.test/part"

    def complete_multipart(self, key, upload_id, parts):
        self.objects[key] = sum(part["Size"] for part in parts)
        self.prefixes[key] = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom"
        self.multipart.pop(upload_id, None)

    def read_prefix(self, key, size=32):
        return self.prefixes.get(key, b"")[:size]

    def object_size(self, key):
        return self.objects[key]

    def abort_multipart(self, key, upload_id):
        self.multipart.pop(upload_id, None)

    def delete(self, key):
        self.objects.pop(key, None)


class TenantIsolationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        portal.app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        with portal.app.app_context():
            portal.db.create_all()
            company_a = portal.Company(name="Tenant A", status="active", storage_limit_bytes=1000)
            company_b = portal.Company(name="Tenant B", status="active", storage_limit_bytes=1000)
            user_a = portal.User(username="tenant-a", name="A", is_admin=True, active=True)
            user_b = portal.User(username="tenant-b", name="B", is_admin=True, active=True)
            employee = portal.User(username="tenant-a-employee", name="A employee", is_admin=False, active=True)
            user_a.set_password("test-password-123"); user_b.set_password("test-password-123")
            employee.set_password("test-password-123")
            portal.db.session.add_all([company_a, company_b, user_a, user_b, employee]); portal.db.session.flush()
            portal.db.session.add_all([
                portal.CompanyMembership(company_id=company_a.id, user_id=user_a.id, role="company_admin", status="active"),
                portal.CompanyMembership(company_id=company_b.id, user_id=user_b.id, role="company_admin", status="active"),
                portal.CompanyMembership(company_id=company_a.id, user_id=employee.id, role="employee", status="active"),
                portal.Flight(company_id=company_a.id, flight_id="A-FLIGHT", date=date(2026, 10, 19), direction="W-E", title="Tenant A flight", filename="a.mp4", original_filename="a.mp4", uploaded_by=user_a.id, project="A project"),
                portal.Flight(company_id=company_b.id, flight_id="B-FLIGHT", date=date(2026, 10, 19), direction="W-E", title="Tenant B flight", filename="b.mp4", original_filename="b.mp4", uploaded_by=user_b.id, project="B project"),
                portal.Flight(company_id=company_a.id, flight_id="A-SECRET", date=date(2026, 10, 19), direction="W-E", title="Unassigned A project", filename="a-secret.mp4", original_filename="a-secret.mp4", uploaded_by=user_a.id, project="Unassigned project"),
                portal.ProjectAccess(company_id=company_b.id, project="B project", code="BBBB", allow_media=False,
                                     allow_flight_scans=False, allow_walkthrough=False),
                portal.ProjectFile(company_id=company_b.id, date=date(2026, 10, 19), name="Private doc", filename="private.pdf", uploaded_by=user_b.id, project="B project", file_size=12),
                portal.ProjectAssignment(company_id=company_a.id, user_id=employee.id, project="A project"),
                portal.SubscriptionPlan(name="Basic", description="Core plan", active=True, custom_pricing=False),
                portal.SubscriptionPlan(name="Enterprise", description="Custom plan", active=True, custom_pricing=True),
            ])
            portal.db.session.commit()
            cls.user_a_id, cls.user_b_id, cls.employee_id = user_a.id, user_b.id, employee.id
            cls.company_a_id, cls.company_b_id = company_a.id, company_b.id
            # Flight row ids depend on what earlier test modules created, so look them up.
            cls.flight_ids = {row.flight_id: row.id for row in portal.Flight.query.filter(
                portal.Flight.company_id.in_([company_a.id, company_b.id])).all()}
            portal.db.session.commit()

    def test_api_and_direct_object_reads_are_company_scoped(self):
        client = portal.app.test_client()
        with client.session_transaction() as state:
            state["_user_id"] = str(self.user_a_id); state["_fresh"] = True
        response = client.get("/api/flights")
        self.assertEqual(response.status_code, 200)
        self.assertEqual({row["title"] for row in response.get_json()["flights"]}, {"Tenant A flight", "Unassigned A project"})
        self.assertEqual(client.get(f"/flight/{self.flight_ids['B-FLIGHT']}").status_code, 404)

    def test_uploaded_files_are_not_exposed_by_the_public_static_route(self):
        path = portal.UPLOAD_DIR / "private-static-route-regression.txt"
        path.write_text("private test fixture", encoding="utf-8")
        try:
            response = portal.app.test_client().get("/static/uploads/private-static-route-regression.txt")
            self.assertEqual(response.status_code, 404)
        finally:
            path.unlink(missing_ok=True)

    def test_sandbox_is_visible_and_accessible_only_to_platform_owner(self):
        client = portal.app.test_client()
        with client.session_transaction() as state:
            state["_user_id"] = str(self.user_a_id); state["_fresh"] = True

        company_admin_page = client.get("/admin")
        self.assertEqual(company_admin_page.status_code, 200)
        self.assertNotIn(b'fieldview-sandbox', company_admin_page.data)
        self.assertEqual(client.get("/admin/fieldview-sandbox").status_code, 403)

        with portal.app.app_context():
            portal.db.session.get(portal.User, self.user_a_id).platform_owner = True
            portal.db.session.commit()
        try:
            owner_page = client.get("/admin")
            self.assertEqual(owner_page.status_code, 200)
            self.assertIn(b'fieldview-sandbox', owner_page.data)
            self.assertEqual(client.get("/admin/fieldview-sandbox").status_code, 200)
        finally:
            with portal.app.app_context():
                portal.db.session.get(portal.User, self.user_a_id).platform_owner = False
                portal.db.session.commit()

    def test_state_changing_post_requires_csrf_token(self):
        response = portal.app.test_client().post("/register", data={
            "company_name": "CSRF regression", "email": "csrf@example.test",
        })
        self.assertEqual(response.status_code, 400)

    def test_map_default_uses_known_proxy_geography_and_safe_fallback(self):
        with portal.app.test_request_context("/admin/upload", headers={
                "CF-IPLatitude": "40.71", "CF-IPLongitude": "-74.01"}):
            self.assertEqual(portal.request_geo_center(), (40.71, -74.01))
        with portal.app.test_request_context("/admin/upload"):
            self.assertEqual(portal.request_geo_center(), (39.8283, -98.5795))
        client = portal.app.test_client()
        with client.session_transaction() as state:
            state["_user_id"] = str(self.user_a_id); state["_fresh"] = True
        response = client.get("/admin/site-capture?map_project=A+project", headers={
            "CF-IPLatitude": "40.71", "CF-IPLongitude": "-74.01",
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'data-center-lat="40.71"', response.data)
        self.assertIn(b'data-center-lng="-74.01"', response.data)

    def test_weekly_project_code_rotation_emails_before_changing_code(self):
        access_id = None
        with portal.app.app_context():
            access = portal.ProjectAccess(
                company_id=self.company_a_id, project="Weekly code regression", code="WEEK",
                share_token="weekly-code-regression-token", allow_media=True,
                client_emails="client@example.test", code_email_message_id="<prior@example.test>",
                last_code_email_at=portal.now_utc() - timedelta(days=8),
            )
            portal.db.session.add(access)
            portal.db.session.commit()
            access_id = access.id
        try:
            with patch.object(portal, "send_project_access_code_email", return_value="<next@example.test>") as send:
                result = portal.app.test_cli_runner().invoke(args=["rotate-project-access-codes"])
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertIn("Weekly project codes emailed: 1;", result.output)
            send.assert_called_once()
            self.assertEqual(send.call_args.kwargs["previous_message_id"], "<prior@example.test>")
            with portal.app.app_context():
                rotated = portal.db.session.get(portal.ProjectAccess, access_id)
                self.assertNotEqual(rotated.code, "WEEK")
                self.assertEqual(rotated.code_email_message_id, "<next@example.test>")
                self.assertIsNotNone(rotated.last_code_email_at)
                rotated.code = "WEEK"
                rotated.code_email_message_id = "<next@example.test>"
                rotated.last_code_email_at = portal.now_utc() - timedelta(days=8)
                portal.db.session.commit()
            with patch.object(portal, "send_project_access_code_email", return_value=""):
                result = portal.app.test_cli_runner().invoke(args=["rotate-project-access-codes"])
            self.assertEqual(result.exit_code, 0, result.output)
            with portal.app.app_context():
                unchanged = portal.db.session.get(portal.ProjectAccess, access_id)
                self.assertEqual(unchanged.code, "WEEK")
                self.assertEqual(unchanged.code_email_message_id, "<next@example.test>")
        finally:
            with portal.app.app_context():
                row = portal.db.session.get(portal.ProjectAccess, access_id)
                if row:
                    portal.db.session.delete(row)
                    portal.db.session.commit()

    def test_login_attempts_are_rate_limited(self):
        remote_addr = f"192.0.2.{(time.time_ns() % 253) + 1}"
        client = portal.app.test_client()
        page = client.get("/login", environ_base={"REMOTE_ADDR": remote_addr})
        self.assertIn(b"Sign in \xc2\xb7 Capture IV", page.data)
        self.assertIn(b"Capture Intelligence Visualized", page.data)
        self.assertNotIn(b"Construction Flight Archive", page.data)
        csrf = re.search(rb'name="_csrf" value="([^\"]+)"', page.data).group(1).decode()
        for _ in range(15):
            response = client.post("/login", data={
                "_csrf": csrf, "username": "not-a-real-account", "password": "invalid-password",
            }, environ_base={"REMOTE_ADDR": remote_addr})
            self.assertEqual(response.status_code, 200)
        limited = client.post("/login", data={
            "_csrf": csrf, "username": "not-a-real-account", "password": "invalid-password",
        }, environ_base={"REMOTE_ADDR": remote_addr})
        self.assertEqual(limited.status_code, 429)
        subject_hash = hashlib.sha256((portal.app.config["SECRET_KEY"] + remote_addr).encode()).hexdigest()
        with portal.app.app_context():
            portal.RateLimitEvent.query.filter_by(route="login", subject_hash=subject_hash).delete()
            portal.db.session.commit()

    def test_expired_rate_limit_events_are_pruned_without_dropping_recent_attempts(self):
        previous_cleanup = portal._last_rate_limit_cleanup
        # Force the prune to be due regardless of host uptime. The throttle
        # compares time.monotonic() (seconds since boot) against this sentinel,
        # so a bare 0 only makes a prune due once the host has been up an hour.
        portal._last_rate_limit_cleanup = time.monotonic() - 3601
        with portal.app.app_context():
            portal.db.session.add(portal.RateLimitEvent(
                route="login", subject_hash="expired-rate-limit-fixture",
                created_at=portal.now_utc() - timedelta(hours=2),
            ))
            portal.db.session.commit()
        remote_addr = f"198.51.100.{(time.time_ns() % 253) + 1}"
        client = portal.app.test_client()
        page = client.get("/login", environ_base={"REMOTE_ADDR": remote_addr})
        csrf = re.search(rb'name="_csrf" value="([^\"]+)"', page.data).group(1).decode()
        attempt = client.post("/login", data={
            "_csrf": csrf, "username": "not-a-real-account", "password": "invalid-password",
        }, environ_base={"REMOTE_ADDR": remote_addr})
        self.assertEqual(attempt.status_code, 200)
        with portal.app.app_context():
            self.assertEqual(portal.RateLimitEvent.query.filter_by(
                route="login", subject_hash="expired-rate-limit-fixture").count(), 0)
            subject_hash = hashlib.sha256((portal.app.config["SECRET_KEY"] + remote_addr).encode()).hexdigest()
            self.assertEqual(portal.RateLimitEvent.query.filter_by(
                route="login", subject_hash=subject_hash).count(), 1)
            portal.RateLimitEvent.query.filter_by(route="login", subject_hash=subject_hash).delete()
            portal.db.session.commit()
        portal._last_rate_limit_cleanup = previous_cleanup

    def _restore_storage_limit(self, company_id, limit):
        with portal.app.app_context():
            portal.db.session.get(portal.Company, company_id).storage_limit_bytes = limit
            portal.db.session.commit()

    def test_site_image_bounds_are_saved_for_editor_and_viewer(self):
        client = portal.app.test_client()
        with client.session_transaction() as state:
            state["_user_id"] = str(self.user_a_id); state["_fresh"] = True
        page = client.get("/admin/site-capture?map_project=A%20project")
        csrf = re.search(rb'name="_csrf" value="([^"]+)"', page.data).group(1).decode()
        bounds = [[40.27, -76.89], [40.28, -76.88]]
        saved = client.post("/admin/projects/site-image-bounds", json={"project": "A project", "bounds": bounds},
                            headers={"X-CSRF-Token": csrf})
        self.assertEqual(saved.status_code, 200, saved.get_data(as_text=True))
        bad = client.post("/admin/projects/site-image-bounds", json={"project": "A project", "bounds": [[41, 0], [40, 1]]},
                          headers={"X-CSRF-Token": csrf})
        self.assertEqual(bad.status_code, 400)
        with portal.app.app_context():
            setup = portal.ProjectSiteSetup.query.filter_by(project="A project").first()
            self.assertEqual(json.loads(setup.image_bounds_json), bounds)
        page = client.get("/admin/site-capture?map_project=A%20project")
        self.assertIn(b'data-image-bounds="[[40.27, -76.89], [40.28, -76.88]]"', page.data)

    def test_site_capture_actions_return_to_the_site_capture_map(self):
        client = portal.app.test_client()
        with client.session_transaction() as state:
            state["_user_id"] = str(self.user_a_id); state["_fresh"] = True
        page = client.get("/admin/site-capture?map_project=A%20project")
        csrf = re.search(rb'name="_csrf" value="([^"]+)"', page.data).group(1).decode()
        base = "/admin/site-capture?map_project=A+project&map_date=2026-10-19"
        route = {"_csrf": csrf, "project": "A project", "date": "2026-10-19", "name": "Redirect check",
                 "direction": "Custom path", "points": "[[40.27, -76.89], [40.28, -76.88]]"}
        saved = client.post("/admin/projects/paths", data=route)
        self.assertEqual(saved.status_code, 302, saved.get_data(as_text=True))
        self.assertEqual(saved.headers["Location"], base + "#videos")
        overview = client.post("/admin/projects/paths", data={**route, "return_to": "overview"})
        self.assertEqual(overview.headers["Location"], base + "#overview")
        setup = client.post("/admin/projects/site-setup", data={"_csrf": csrf, "project": "A project", "module": "map"})
        self.assertEqual(setup.headers["Location"], "/admin/site-capture?map_project=A+project#videos")
        with portal.app.app_context():
            path_ids = [p.id for p in portal.ProjectFlightPath.query.filter_by(project="A project", name="Redirect check")]
        for path_id in path_ids:
            deleted = client.post(f"/admin/projects/paths/{path_id}/delete", data={"_csrf": csrf})
            self.assertEqual(deleted.headers["Location"], base + "#videos")
        with patch.object(portal, "save_upload", return_value=None):
            batch = client.post("/admin/upload-batch", data={
                "_csrf": csrf, "date": "2026-10-19", "project": "A project", "return_to": "uploads",
                "directions": ["W-E"], "titles": ["Redirect check"],
                "videos": (BytesIO(b"\x00\x00\x00\x18ftypmp42"), "redirect.mp4"),
            }, content_type="multipart/form-data")
        self.assertEqual(batch.headers["Location"], base + "#uploads")

    def test_route_video_r2_upload_accepts_route_directions(self):
        """Site capture sends spelled-out route directions; they map to the stored short codes."""
        storage = FakeMultipartStorage()
        client = portal.app.test_client()
        with client.session_transaction() as state:
            state["_user_id"] = str(self.user_a_id); state["_fresh"] = True
        with patch.dict(os.environ, {"STORAGE_BACKEND": "r2"}):
            page = client.get("/admin/upload", follow_redirects=True)
        csrf = re.search(rb'name="_csrf" value="([^"]+)"', page.data).group(1).decode()
        payload = {"filename": "route-pass.mp4", "size": 2048, "lastModified": 1760918400000,
                   "project": "A project", "date": "2026-10-19", "direction": "North → South", "title": "Route pass"}
        with portal.app.app_context():
            company_id = portal.CompanyMembership.query.filter_by(user_id=self.user_a_id).one().company_id
            company = portal.db.session.get(portal.Company, company_id)
            old_limit, company.storage_limit_bytes = company.storage_limit_bytes, 1024 * 1024
            portal.db.session.commit()
        self.addCleanup(self._restore_storage_limit, company_id, old_limit)
        with patch.dict(os.environ, {"STORAGE_BACKEND": "r2"}), patch.object(portal, "R2Storage", return_value=storage):
            start = client.post("/admin/r2-upload/start", json=payload, headers={"X-CSRF-Token": csrf})
        self.assertEqual(start.status_code, 200, start.get_data(as_text=True))
        with portal.app.app_context():
            transfer = portal.db.session.get(portal.UploadTransfer, start.get_json()["uploadId"])
            self.assertEqual(transfer.direction, "N-S")
        self.assertEqual(portal.normalize_direction("Custom path"), "Custom")
        self.assertEqual(portal.normalize_direction("W-E"), "W-E")

    def test_r2_multipart_upload_resumes_enforces_quota_and_is_tenant_scoped(self):
        storage = FakeMultipartStorage()
        payload = {"filename": "site-flight.mp4", "size": 2048, "lastModified": 1760918400000,
                   "project": "A project", "date": "2026-10-19", "direction": "W-E",
                   "title": "Site flight", "tags": ["weekly"]}
        admin_client = portal.app.test_client()
        with admin_client.session_transaction() as state:
            state["_user_id"] = str(self.user_a_id); state["_fresh"] = True
        with patch.dict(os.environ, {"STORAGE_BACKEND": "r2"}):
            page = admin_client.get("/admin/upload", follow_redirects=True)
        self.assertIn(b'data-r2-multipart="true"', page.data)
        self.assertIn(b"r2-upload.js", page.data)
        csrf = re.search(rb'name="_csrf" value="([^"]+)"', page.data).group(1).decode()
        with portal.app.app_context():
            company_id = portal.CompanyMembership.query.filter_by(user_id=self.user_a_id).one().company_id
            company = portal.db.session.get(portal.Company, company_id)
            old_storage_limit = company.storage_limit_bytes
            company.storage_limit_bytes = 1024 * 1024
            portal.db.session.commit()
        with patch.dict(os.environ, {"STORAGE_BACKEND": "r2"}), patch.object(portal, "R2Storage", return_value=storage):
            start = admin_client.post("/admin/r2-upload/start", json=payload, headers={"X-CSRF-Token": csrf})
            self.assertEqual(start.status_code, 200, start.get_data(as_text=True))
            transfer_id = start.get_json()["uploadId"]
            key = storage.multipart["fake-upload"]["key"]
            storage.multipart["fake-upload"]["parts"] = [{"PartNumber": 1, "ETag": '"part-etag"', "Size": 2048}]

            resumed = admin_client.post("/admin/r2-upload/start", json=payload, headers={"X-CSRF-Token": csrf})
            self.assertEqual(resumed.get_json()["uploadId"], transfer_id)
            self.assertEqual(resumed.get_json()["uploadedParts"], [{"partNumber": 1, "size": 2048}])
            oversized = dict(payload, filename="oversized.mp4", size=2 * 1024 * 1024)
            rejected = admin_client.post("/admin/r2-upload/start", json=oversized, headers={"X-CSRF-Token": csrf})
            self.assertEqual(rejected.status_code, 413)

            part_url = admin_client.post(f"/admin/r2-upload/{transfer_id}/part-url", json={"partNumber": 1},
                                         headers={"X-CSRF-Token": csrf})
            self.assertEqual(part_url.status_code, 200)
            self.assertEqual(part_url.get_json()["url"], "https://r2-upload.test/part")
            completed = admin_client.post(f"/admin/r2-upload/{transfer_id}/complete", json={},
                                          headers={"X-CSRF-Token": csrf})
            self.assertEqual(completed.status_code, 200, completed.get_data(as_text=True))
            duplicate = admin_client.post(f"/admin/r2-upload/{transfer_id}/complete", json={},
                                          headers={"X-CSRF-Token": csrf})
            self.assertTrue(duplicate.get_json()["duplicate"])

            other_client = portal.app.test_client()
            with other_client.session_transaction() as state:
                state["_user_id"] = str(self.user_b_id); state["_fresh"] = True
            other_page = other_client.get("/admin/upload", follow_redirects=True)
            other_csrf = re.search(rb'name="_csrf" value="([^"]+)"', other_page.data).group(1).decode()
            denied = other_client.post(f"/admin/r2-upload/{transfer_id}/part-url", json={"partNumber": 1},
                                       headers={"X-CSRF-Token": other_csrf})
            self.assertEqual(denied.status_code, 404)

        with portal.app.app_context():
            flight = portal.db.session.get(portal.Flight, completed.get_json()["id"])
            transfer = portal.db.session.get(portal.UploadTransfer, transfer_id)
            self.assertEqual(flight.company_id, company_id)
            self.assertEqual(flight.filename, "r2__" + key)
            self.assertEqual(transfer.status, "completed")
            portal.db.session.delete(flight)
            portal.db.session.delete(transfer)
            portal.db.session.get(portal.Company, company_id).storage_limit_bytes = old_storage_limit
            portal.db.session.commit()

    def test_r2_backend_stores_company_document_privately(self):
        class FakeFileStorage:
            def __init__(self):
                self.uploads = []
                self.objects = set()

            def upload_file(self, path, key, content_type):
                self.uploads.append((str(path), os.path.exists(path), key, content_type))
                self.objects.add(key)

            def signed_download(self, key, filename, content_type, download, expires=300):
                self.download = (key, filename, content_type, download, expires)
                return "https://private-storage.example/signed-document"

            def delete(self, key):
                self.objects.discard(key)

        storage = FakeFileStorage()
        client = portal.app.test_client()
        with client.session_transaction() as state:
            state["_user_id"] = str(self.user_a_id); state["_fresh"] = True
        page = client.get("/admin")
        csrf = re.search(rb'name="_csrf" value="([^\"]+)"', page.data).group(1).decode()
        with portal.app.app_context():
            company_id = portal.CompanyMembership.query.filter_by(user_id=self.user_a_id).one().company_id
        with patch.dict(os.environ, {"STORAGE_BACKEND": "r2"}), patch.object(portal, "R2Storage", return_value=storage):
            response = client.post("/admin/document", data={
                "_csrf": csrf, "date": "2026-10-19", "name": "Private cloud document",
                "project": "A project", "file": (BytesIO(b"%PDF-1.4 private document bytes"), "site-report.pdf"),
            }, content_type="multipart/form-data")
            self.assertEqual(response.status_code, 302)
            self.assertEqual(len(storage.uploads), 1)
            temporary_path, existed_during_transfer, key, content_type = storage.uploads[0]
            self.assertTrue(existed_during_transfer)
            self.assertTrue(key.startswith(f"companies/{company_id}/"), key)
            self.assertEqual(content_type, "application/pdf")
            self.assertFalse(os.path.exists(temporary_path))
            with portal.app.app_context():
                document = portal.ProjectFile.query.filter_by(name="Private cloud document").one()
                filename = document.filename
                self.assertTrue(portal.is_r2_filename(filename))
            streamed = client.get(f"/files/{filename}")
            self.assertEqual(streamed.status_code, 302)
            self.assertEqual(streamed.headers["Location"], "https://private-storage.example/signed-document")
            self.assertEqual(storage.download[0], key)
            with portal.app.app_context():
                portal.db.session.delete(portal.ProjectFile.query.filter_by(filename=filename).one())
                portal.db.session.commit()
                portal.delete_stored_file(filename)
        self.assertFalse(storage.objects)

    def test_existing_batch_upload_screen_reports_progress_and_can_retry(self):
        client = portal.app.test_client()
        with client.session_transaction() as state:
            state["_user_id"] = str(self.user_a_id); state["_fresh"] = True
        response = client.get("/admin/upload", follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        # Admins land on Site capture's upload section, which reports progress and errors.
        self.assertIn(b"id=\"footage-form\"", response.data)
        self.assertIn(b"id=\"batchUploadProgress\"", response.data)
        self.assertIn(b"id=\"batchUploadError\"", response.data)
        self.assertIn("onprogress", (Path(portal.app.static_folder) / "site-capture.js").read_text())
        with patch.dict(os.environ, {"STORAGE_BACKEND": "r2"}):
            capture = client.get("/admin/site-capture")
        self.assertEqual(capture.status_code, 200)
        self.assertIn(b'data-r2-multipart="true"', capture.data)
        self.assertIn(b"r2-upload.js", capture.data)

    def test_company_admin_invites_employee_to_set_their_own_password(self):
        admin_client = portal.app.test_client()
        with admin_client.session_transaction() as state:
            state["_user_id"] = str(self.user_a_id); state["_fresh"] = True
        page = admin_client.get("/admin")
        csrf = re.search(rb'name="_csrf" value="([^"]+)"', page.data).group(1).decode()
        created = admin_client.post("/admin/users/create", data={
            "_csrf": csrf, "email": "new.employee@example.test", "name": "New Employee",
            "projects": ["A project"],
        })
        self.assertEqual(created.status_code, 302)
        admin_page = admin_client.get(created.location)
        self.assertIn(b"Invite pending", admin_page.data)
        invite_url = re.search(rb'href="(http://localhost/employee/setup/[^"]+)"', admin_page.data).group(1).decode()

        employee_client = portal.app.test_client()
        with portal.app.app_context():
            company_id = portal.CompanyMembership.query.filter_by(user_id=self.user_a_id).one().company_id
            limited_plan = portal.SubscriptionPlan(name="No employee accounts fixture", active=True,
                custom_pricing=False, features_json=json.dumps(["documents"]))
            portal.db.session.add(limited_plan); portal.db.session.flush()
            limited_subscription = portal.CompanySubscription(company_id=company_id,
                plan_id=limited_plan.id, status="active")
            portal.db.session.add(limited_subscription); portal.db.session.commit()
            limited_plan_id, limited_subscription_id = limited_plan.id, limited_subscription.id
        blocked_invite = employee_client.get(invite_url)
        self.assertEqual(blocked_invite.status_code, 302)
        with portal.app.app_context():
            pending_user = portal.User.query.filter_by(email="new.employee@example.test").one()
            pending_membership = portal.CompanyMembership.query.filter_by(user_id=pending_user.id).one()
            self.assertEqual(pending_membership.status, "pending")
            portal.db.session.delete(portal.db.session.get(portal.CompanySubscription, limited_subscription_id))
            portal.db.session.delete(portal.db.session.get(portal.SubscriptionPlan, limited_plan_id))
            portal.db.session.commit()
        invite = employee_client.get(invite_url)
        self.assertEqual(invite.status_code, 200)
        csrf = re.search(rb'name="_csrf" value="([^"]+)"', invite.data).group(1).decode()
        completed = employee_client.post(invite_url, data={
            "_csrf": csrf, "password": "employee-password-123", "confirm_password": "employee-password-123",
            "accept_policies": "yes",
        })
        self.assertEqual(completed.status_code, 302)
        self.assertTrue(completed.location.endswith("/login"))
        with portal.app.app_context():
            employee = portal.User.query.filter_by(email="new.employee@example.test").one()
            membership = portal.CompanyMembership.query.filter_by(user_id=employee.id).one()
            self.assertTrue(employee.email_verified)
            self.assertTrue(employee.active)
            self.assertEqual(membership.status, "active")
            self.assertEqual({row.project for row in portal.ProjectAssignment.query.filter_by(user_id=employee.id).all()}, {"A project"})
        self.assertNotEqual(employee_client.get(invite_url).status_code, 200)
        login_page = employee_client.get("/login")
        csrf = re.search(rb'name="_csrf" value="([^"]+)"', login_page.data).group(1).decode()
        login = employee_client.post("/login", data={
            "_csrf": csrf, "username": "new.employee@example.test", "password": "employee-password-123",
        })
        self.assertEqual(login.status_code, 302)
        visible_flights = employee_client.get("/api/flights").get_json()["flights"]
        self.assertEqual({row["project"] for row in visible_flights}, {"A project"})

    def test_admin_picks_viewer_tabs_without_breaking_the_link(self):
        admin = portal.app.test_client()
        with admin.session_transaction() as s:
            s["_user_id"] = str(self.user_a_id); s["_fresh"] = True; s["_csrf"] = "t"
        base = {"_csrf": "t", "project": "A project", "access_keyword": "TabsCode", "tabs_form": "1"}
        admin.post("/admin/projects/access", data={**base, "allow_flight_scans": "on", "allow_media": "on",
                                                   "allow_walkthrough": "on"})
        with portal.app.app_context():
            access = portal.ProjectAccess.query.filter_by(project="A project", company_id=self.company_a_id).one()
            token = access.share_token
        # Only the tabs change: same link, Media hidden from the client.
        resp = admin.post("/admin/projects/access", data={**base, "allow_flight_scans": "on"})
        self.assertEqual(resp.status_code, 302)
        with portal.app.app_context():
            access = portal.ProjectAccess.query.filter_by(project="A project", company_id=self.company_a_id).one()
            self.assertEqual(access.share_token, token)
            self.assertEqual((access.allow_flight_scans, access.allow_media, access.allow_walkthrough), (True, False, False))
        viewer = portal.app.test_client()
        with viewer.session_transaction() as s:
            s["_csrf"] = "t"
        viewer.post(f"/share/{token}", data={"_csrf": "t", "code": "tabscode", "next_tab": "map"})
        page = viewer.get(f"/share/{token}?tab=map")
        self.assertEqual(page.status_code, 200)
        self.assertNotIn(b">Media</a>", page.data)
        self.assertIn(b"A project", page.data)
        self.assertEqual(viewer.get(f"/share/{token}?tab=media").status_code, 302)
        # No tabs ticked is refused.
        admin.post("/admin/projects/access", data=base)
        with portal.app.app_context():
            self.assertTrue(portal.ProjectAccess.query.filter_by(project="A project", company_id=self.company_a_id).one().allow_flight_scans)

    def test_viewer_tabs_default_to_flight_scans(self):
        client = portal.app.test_client()
        with portal.app.app_context():
            access = portal.ProjectAccess.query.filter_by(code="BBBB").one()
            token = access.share_token
        legacy = client.get("/project/BBBB?tab=media")
        self.assertEqual(legacy.status_code, 302)
        self.assertIn(f"/share/{token}", legacy.headers["Location"])
        challenge = client.get(legacy.headers["Location"])
        self.assertEqual(challenge.status_code, 200)
        self.assertIn(b"Enter the access code", challenge.data)
        self.assertNotIn(b"B  B  B  B", challenge.data)
        csrf = re.search(rb'name="_csrf" value="([^"]+)"', challenge.data).group(1).decode()
        denied = client.post(f"/share/{token}?tab=media", data={"_csrf": csrf, "code": "ABCD", "next_tab": "media"})
        self.assertEqual(denied.status_code, 200)
        self.assertIn(b"code was not recognized", denied.data)
        csrf = re.search(rb'name="_csrf" value="([^"]+)"', denied.data).group(1).decode()
        unlocked = client.post(f"/share/{token}?tab=media", data={"_csrf": csrf, "code": "BBBB", "next_tab": "media"})
        self.assertEqual(unlocked.status_code, 302)
        self.assertIn("tab=media", unlocked.headers["Location"])
        media_denied = client.get(unlocked.headers["Location"])
        self.assertEqual(media_denied.status_code, 403)
        self.assertEqual(client.get("/files/private.pdf").status_code, 403)

    def test_viewer_links_expire_and_can_be_revoked(self):
        with portal.app.app_context():
            expired = portal.ProjectAccess(project="Expired project", code="OLD1", company_id=self.company_a_id,
                expires_at=portal.now_utc() - portal.timedelta(seconds=1))
            portal.db.session.add(expired); portal.db.session.commit()
        client = portal.app.test_client()
        with client.session_transaction() as state:
            state["_user_id"] = str(self.user_a_id); state["_fresh"] = True
        page = client.get("/admin")
        csrf = re.search(rb'name="_csrf" value="([^"]+)"', page.data).group(1).decode()
        expiration = (portal.now_utc() + portal.timedelta(days=1)).date().isoformat()
        response = client.post("/admin/projects/access", data={
            "_csrf": csrf, "project": "A project", "expires_on": expiration,
            "allow_media": "on", "access_keyword": "HARBORVIEW",
        })
        self.assertEqual(response.status_code, 302)
        with portal.app.app_context():
            access = portal.ProjectAccess.query.filter_by(project="A project", company_id=self.company_a_id).one()
            access_id, access_code = access.id, access.code
            self.assertEqual(access.expires_at.date().isoformat(), expiration)
            self.assertTrue(access.allow_media)
        legacy = client.get(f"/project/{access_code}")
        self.assertEqual(legacy.status_code, 302)
        with portal.app.app_context():
            token = portal.ProjectAccess.query.filter_by(id=access_id).one().share_token
        challenge = client.get(f"/share/{token}")
        self.assertEqual(challenge.status_code, 200)
        csrf = re.search(rb'name="_csrf" value="([^"]+)"', challenge.data).group(1).decode()
        unlocked = client.post(f"/share/{token}", data={"_csrf": csrf,
                                                        "code": "HARBORVIEW", "next_tab": "map"})
        self.assertEqual(unlocked.status_code, 302)
        media_redirect = client.get(unlocked.headers["Location"])
        self.assertEqual(media_redirect.status_code, 200)
        self.assertEqual(client.get("/project/OLD1").status_code, 404)
        page = client.get("/admin")
        csrf = re.search(rb'name="_csrf" value="([^"]+)"', page.data).group(1).decode()
        self.assertIn(b"Revoke code", page.data)
        response = client.post(f"/admin/projects/access/{access_id}/revoke", data={"_csrf": csrf})
        self.assertEqual(response.status_code, 302)
        with portal.app.app_context():
            self.assertIsNotNone(portal.db.session.get(portal.ProjectAccess, access_id).revoked_at)
        self.assertEqual(client.get(f"/project/{access_code}").status_code, 404)

    def test_share_gate_offers_both_access_code_and_google(self):
        # Every share gate shows the two ways in the admin kept: an access-code
        # box (link + code) and "Continue with Google" for an allow-listed email.
        with portal.app.app_context():
            access = portal.ProjectAccess.query.filter_by(project="A project", company_id=self.company_a_id).first()
            if not access:
                access = portal.ProjectAccess(project="A project", code="EML1", company_id=self.company_a_id)
                portal.db.session.add(access)
            access.allow_media = True
            access.access_keyword = "HarborPass"
            access.client_emails = "allowed@example.test"
            access.access_mode = "code"
            access.code_attempts = 0
            access.revoked_at = None
            access.expires_at = None
            portal.db.session.commit()
            token = access.share_token
        client = portal.app.test_client()
        with client.session_transaction() as state:
            state["_csrf"] = "t"
        # Google configured + an allow-list present => the gate shows BOTH options,
        # and never the removed email/keyword fields.
        with patch.object(portal, "google_oauth_enabled", return_value=True):
            gate = client.get(f"/share/{token}")
        self.assertEqual(gate.status_code, 200)
        self.assertIn(b'name="code"', gate.data)
        self.assertIn(b"Continue with Google", gate.data)
        self.assertNotIn(b'name="email"', gate.data)
        self.assertNotIn(b'name="keyword"', gate.data)
        # A wrong code never opens the viewer; the correct code (case-insensitive) does.
        self.assertEqual(client.post(f"/share/{token}", data={"_csrf": "t", "code": "nope"}).status_code, 200)
        self.assertNotIn(b"PROJECT MEDIA", client.get(f"/share/{token}").data)
        ok = client.post(f"/share/{token}", data={"_csrf": "t", "code": "harborpass", "next_tab": "map"})
        self.assertEqual(ok.status_code, 302)
        self.assertEqual(client.get(ok.headers["Location"]).status_code, 200)
        # No allow-list => the Google button is hidden even when Google is configured.
        with portal.app.app_context():
            solo = portal.ProjectAccess.query.filter_by(project="A project", company_id=self.company_a_id).one()
            solo.client_emails = ""
            portal.db.session.commit()
            token2 = solo.share_token
        plain = portal.app.test_client()
        with plain.session_transaction() as s:
            s["_csrf"] = "t"
        with patch.object(portal, "google_oauth_enabled", return_value=True):
            body = plain.get(f"/share/{token2}").data
        self.assertIn(b'name="code"', body)
        self.assertNotIn(b"Continue with Google", body)

    def test_team_email_at_the_share_gate_redirects_to_sign_in(self):
        with portal.app.app_context():
            access = portal.ProjectAccess.query.filter_by(project="A project", company_id=self.company_a_id).first()
            if not access:
                access = portal.ProjectAccess(project="A project", code="EML1", company_id=self.company_a_id)
                portal.db.session.add(access)
            access.allow_media = True
            access.access_keyword = "HarborPass"
            access.client_emails = ""
            access.code_attempts = 0
            access.revoked_at = None
            access.expires_at = None
            portal.db.session.commit()
            token = access.share_token
        client = portal.app.test_client()
        with client.session_transaction() as s:
            s["_csrf"] = "t"
        # The gate shows one consolidated "Project team sign in", not a separate top link.
        gate = client.get(f"/share/{token}")
        self.assertIn(b"Project team sign in", gate.data)
        self.assertNotIn(b"access-login", gate.data)
        # The email hint shows on the live /share gate (where the redirect works) but
        # not on the bare "/" homepage (4-letter box, no email routing).
        self.assertIn(b"access-team-hint", gate.data)
        self.assertNotIn(b"access-team-hint", client.get("/").data)
        # Typing an account email (not a client code) routes a team member to sign-in
        # and never counts as a failed code attempt.
        resp = client.post(f"/share/{token}", data={"_csrf": "t", "code": "tenant-a@example.test"})
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/login", resp.headers["Location"])
        self.assertNotIn(b"PROJECT MEDIA", client.get(f"/share/{token}").data)
        with portal.app.app_context():
            self.assertEqual(portal.ProjectAccess.query.filter_by(share_token=token).one().code_attempts, 0)
        # Even after the link locks on bad codes, an email still reaches sign-in.
        with portal.app.app_context():
            locked = portal.ProjectAccess.query.filter_by(share_token=token).one()
            locked.code_attempts = 5
            portal.db.session.commit()
        after_lock = client.post(f"/share/{token}", data={"_csrf": "t", "code": "lead@company.test"})
        self.assertEqual(after_lock.status_code, 302)
        self.assertIn("/login", after_lock.headers["Location"])
        # The locked gate has no code box, so the "enter your email above" hint is hidden.
        self.assertNotIn(b"access-team-hint", client.get(f"/share/{token}").data)

    def test_google_sign_in_grants_access_only_to_allow_listed_accounts(self):
        with portal.app.app_context():
            # Reuse the shared "A project" access row (unique per company) so the
            # test is independent of which other test created it first.
            access = portal.ProjectAccess.query.filter_by(project="A project", company_id=self.company_a_id).first()
            if not access:
                access = portal.ProjectAccess(project="A project", code="GGL1", company_id=self.company_a_id)
                portal.db.session.add(access)
            access.allow_media = True
            access.access_keyword = "HarborPass"
            access.client_emails = "client@harborstreet.com"
            access.revoked_at = None
            access.expires_at = None
            portal.db.session.commit()
            token = access.share_token
        # An allow-listed, verified Google account unlocks the viewer with no keyword or code.
        client = portal.app.test_client()
        with client.session_transaction() as s:
            s["google_share_state"] = "st"; s["google_share_token"] = token; s["google_share_tab"] = "map"
        with patch.object(portal, "google_oauth_enabled", return_value=True), \
                patch.object(portal, "_google_verified_email", return_value="client@harborstreet.com"):
            ok = client.get("/share/google/callback?state=st&code=abc")
        self.assertEqual(ok.status_code, 302)
        self.assertIn(f"/share/{token}", ok.headers["Location"])
        self.assertEqual(client.get(f"/share/{token}?tab=map").status_code, 200)
        # A Google account that is not on the allow-list is refused.
        other = portal.app.test_client()
        with other.session_transaction() as s:
            s["google_share_state"] = "st2"; s["google_share_token"] = token
        with patch.object(portal, "google_oauth_enabled", return_value=True), \
                patch.object(portal, "_google_verified_email", return_value="stranger@gmail.com"):
            denied = other.get("/share/google/callback?state=st2&code=abc")
        self.assertEqual(denied.status_code, 302)
        self.assertNotIn(b"PROJECT MEDIA", other.get(f"/share/{token}").data)
        # A missing/forged state is rejected before any token exchange.
        with patch.object(portal, "google_oauth_enabled", return_value=True):
            self.assertEqual(portal.app.test_client().get("/share/google/callback?state=x&code=abc").status_code, 400)

    def test_email_unsubscribe_opts_out_and_recurring_email_respects_it(self):
        with portal.app.app_context():
            token = portal._email_optout_token("client@harborstreet.com")
        client = portal.app.test_client()
        with client.session_transaction() as s:
            s["_csrf"] = "t"
        # GET shows a confirmation page and does NOT opt out yet (avoids scanner clicks).
        self.assertEqual(client.get(f"/email/unsubscribe/{token}").status_code, 200)
        with portal.app.app_context():
            self.assertFalse(portal.email_opted_out("client@harborstreet.com"))
        # POST records the opt-out; a tampered token is rejected.
        self.assertEqual(client.post(f"/email/unsubscribe/{token}", data={"_csrf": "t"}).status_code, 200)
        self.assertEqual(client.get("/email/unsubscribe/6465.bad").status_code, 404)
        with portal.app.app_context():
            self.assertTrue(portal.email_opted_out("client@harborstreet.com"))

        sent = []

        class FakeSMTP:
            def __init__(self, *a, **k): pass
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def starttls(self): pass
            def login(self, *a): pass
            def send_message(self, m): sent.append(m)

        class FakeAccess:
            project = "A project"
            share_token = "tok-optout"

        with portal.app.app_context(), \
                patch.dict(portal.os.environ, {"SMTP_HOST": "smtp.example.test"}), \
                patch.object(portal.smtplib, "SMTP", FakeSMTP):
            portal.send_project_access_code_email(
                FakeAccess(), ["client@harborstreet.com", "pm@harborstreet.com"], "WXYZ")
        # The opted-out recipient is skipped; the other gets an unsubscribe option.
        self.assertEqual([m["To"] for m in sent], ["pm@harborstreet.com"])
        self.assertIn("Opt out here", sent[0].get_content())
        self.assertTrue(sent[0]["List-Unsubscribe"])
        # Account email also carries the footer + header, per recipient.
        account_sent = []

        class FakeSMTP2(FakeSMTP):
            def send_message(self, m): account_sent.append(m)

        with portal.app.app_context(), \
                patch.dict(portal.os.environ, {"SMTP_HOST": "smtp.example.test"}), \
                patch.object(portal.smtplib, "SMTP", FakeSMTP2):
            self.assertTrue(portal.send_account_email("new@example.test", "Verify", "Confirm your email."))
        self.assertIn("Opt out here", account_sent[0].get_content())
        self.assertTrue(account_sent[0]["List-Unsubscribe"])

    def test_sharing_emails_new_clients_an_invite_with_link_and_code(self):
        sent = []

        class FakeSMTP:
            def __init__(self, *a, **k): pass
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def starttls(self): pass
            def login(self, *a): pass
            def send_message(self, m): sent.append(m)

        client = portal.app.test_client()
        with client.session_transaction() as s:
            s["_user_id"] = str(self.user_a_id); s["_fresh"] = True; s["_csrf"] = "t"
        with patch.dict(portal.os.environ, {"SMTP_HOST": "smtp.example.test"}), \
                patch.object(portal.smtplib, "SMTP", FakeSMTP):
            resp = client.post("/admin/projects/access", data={"_csrf": "t", "project": "A project",
                "access_keyword": "HarborKey", "client_emails": "brandnew@example.test", "allow_media": "on"})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual([m["To"] for m in sent], ["brandnew@example.test"])
        body = sent[0].get_content()
        self.assertIn("HarborKey", body)
        self.assertIn("/share/", body)
        # Re-saving with the same allow-list does not re-invite the existing client.
        sent.clear()
        with patch.dict(portal.os.environ, {"SMTP_HOST": "smtp.example.test"}), \
                patch.object(portal.smtplib, "SMTP", FakeSMTP):
            client.post("/admin/projects/access", data={"_csrf": "t", "project": "A project",
                "access_keyword": "HarborKey2", "client_emails": "brandnew@example.test", "allow_media": "on"})
        self.assertEqual(sent, [])

    def test_link_code_share_grants_with_code_and_locks_the_link_after_five_tries(self):
        admin = portal.app.test_client()
        with admin.session_transaction() as s:
            s["_user_id"] = str(self.user_a_id); s["_fresh"] = True; s["_csrf"] = "t"
        resp = admin.post("/admin/projects/access", data={"_csrf": "t", "project": "A project",
            "access_mode": "code", "access_keyword": "OpenSesame", "allow_media": "on"})
        self.assertEqual(resp.status_code, 302)
        with portal.app.app_context():
            access = portal.ProjectAccess.query.filter_by(project="A project", company_id=self.company_a_id).one()
            token = access.share_token
            self.assertEqual(access.access_mode, "code")
            self.assertIsNotNone(access.expires_at)  # link+code shares default to an expiry

        v = portal.app.test_client()
        with v.session_transaction() as s:
            s["_csrf"] = "t"
        gate = v.get(f"/share/{token}")
        self.assertEqual(gate.status_code, 200)
        self.assertIn(b'name="code"', gate.data)
        self.assertNotIn(b'name="email"', gate.data)
        # Five wrong codes lock the whole link.
        for _ in range(5):
            self.assertEqual(v.post(f"/share/{token}", data={"_csrf": "t", "code": "nope"}).status_code, 200)
        # Even the correct code is now refused, and the viewer never renders.
        self.assertEqual(v.post(f"/share/{token}", data={"_csrf": "t", "code": "OpenSesame"}).status_code, 200)
        self.assertNotIn(b"PROJECT MEDIA", v.get(f"/share/{token}").data)
        with portal.app.app_context():
            self.assertGreaterEqual(portal.ProjectAccess.query.filter_by(share_token=token).one().code_attempts, 5)
        # Re-saving reissues a fresh link and resets the counter; the code then works (case-insensitive).
        admin.post("/admin/projects/access", data={"_csrf": "t", "project": "A project",
            "access_mode": "code", "access_keyword": "OpenSesame", "allow_media": "on"})
        with portal.app.app_context():
            fresh = portal.ProjectAccess.query.filter_by(project="A project", company_id=self.company_a_id).one()
            token2 = fresh.share_token
            self.assertEqual(fresh.code_attempts, 0)
        v2 = portal.app.test_client()
        with v2.session_transaction() as s:
            s["_csrf"] = "t"
        ok = v2.post(f"/share/{token2}", data={"_csrf": "t", "code": "opensesame", "next_tab": "map"})
        self.assertEqual(ok.status_code, 302)
        self.assertEqual(v2.get(f"/share/{token2}?tab=map").status_code, 200)

    def test_project_assigned_employee_can_manage_shares_only_for_their_projects(self):
        client = portal.app.test_client()
        with client.session_transaction() as state:
            state["_user_id"] = str(self.employee_id); state["_fresh"] = True; state["_csrf"] = "t"
        granted = client.post("/admin/projects/access", data={
            "_csrf": "t", "project": "A project", "access_keyword": "TeamKey1", "allow_media": "on"})
        self.assertEqual(granted.status_code, 302)
        with portal.app.app_context():
            self.assertEqual(portal.ProjectAccess.query.filter_by(
                project="A project", company_id=self.company_a_id).one().access_keyword, "TeamKey1")
        # The employee is not assigned to "Unassigned project", so it is refused.
        denied = client.post("/admin/projects/access", data={
            "_csrf": "t", "project": "Unassigned project", "access_keyword": "NopeKey1", "allow_media": "on"})
        self.assertEqual(denied.status_code, 403)

    def test_employee_is_limited_to_assigned_projects(self):
        client = portal.app.test_client()
        with client.session_transaction() as state:
            state["_user_id"] = str(self.employee_id); state["_fresh"] = True
        response = client.get("/api/flights")
        self.assertEqual([row["title"] for row in response.get_json()["flights"]], ["Tenant A flight"])
        self.assertEqual(client.get(f"/flight/{self.flight_ids['A-SECRET']}").status_code, 404)
        dashboard = client.get("/dashboard")
        self.assertIn(b"Upload media", dashboard.data)
        upload_page = client.get("/admin/upload")
        self.assertEqual(upload_page.status_code, 200)
        self.assertIn(b"A project", upload_page.data)
        self.assertNotIn(b"Unassigned project", upload_page.data)
        csrf = re.search(rb'name="_csrf" value="([^"]+)"', upload_page.data).group(1).decode()

        denied = client.post("/admin/upload-batch", data={
            "_csrf": csrf,
            "date": "2026-10-19", "project": "Unassigned project",
            "directions": ["W-E"], "titles": ["Forbidden upload"],
            "videos": (BytesIO(b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom"), "forbidden.mp4"),
        }, content_type="multipart/form-data")
        self.assertEqual(denied.status_code, 403)

        with patch.object(portal, "save_upload", return_value=(
                "employee-upload-test.mp4", 5, "employee-upload-test-checksum", "employee.mp4", None)), \
                patch.object(portal, "complete_storage_reservation"):
            uploaded = client.post("/admin/upload-batch", data={
                "_csrf": csrf,
                "date": "2026-10-19", "project": "A project",
                "directions": ["W-E"], "titles": ["Employee upload"],
                "videos": (BytesIO(b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom"), "employee.mp4"),
            }, content_type="multipart/form-data")
        self.assertEqual(uploaded.status_code, 302)
        with portal.app.app_context():
            record = portal.Flight.query.filter_by(flight_id="20261019-WE-employee").one()
            self.assertEqual(record.project, "A project")
            self.assertEqual(record.uploaded_by, self.employee_id)
            portal.db.session.delete(record)
            portal.db.session.commit()

    def test_project_limit_counts_setup_and_photo_only_projects(self):
        with portal.app.app_context():
            company = portal.Company(name="Project quota fixture", status="active", project_limit=1)
            portal.db.session.add(company)
            portal.db.session.flush()
            company_id = company.id
            portal.db.session.add_all([
                portal.ProjectSiteSetup(company_id=company_id, project="Setup only project"),
                portal.ProjectPhotoAnnotation(company_id=company_id, project="Photo only project", data='{"areas":[],"pins":[]}'),
            ])
            portal.db.session.flush()
            self.assertEqual(portal.company_project_names(company_id), {"Setup only project", "Photo only project"})
            with patch.object(portal, "current_company_id", return_value=company_id):
                self.assertTrue(portal.project_capacity_available("Setup only project"))
                self.assertFalse(portal.project_capacity_available("New project"))
            portal.db.session.rollback()

    def test_public_authorized_r2_flight_gets_only_short_lived_signed_url(self):
        with portal.app.app_context():
            flight = portal.Flight(company_id=self.company_b_id, flight_id="B-R2-FLIGHT", date=date(2026, 10, 19),
                                   direction="W-E", title="Private cloud flight",
                                   filename=f"r2__companies/{self.company_b_id}/cloud.mp4", original_filename="cloud.mp4",
                                   uploaded_by=self.user_b_id, project="B project")
            portal.db.session.add(flight); portal.db.session.commit()
        client = portal.app.test_client()
        with client.session_transaction() as state:
            state["viewer_code"] = "BBBB"
        class FakeStorage:
            def signed_download(self, key, filename, content_type, download, expires=300):
                self.args = (key, filename, content_type, download, expires)
                return "https://private.example/signed-object"
        fake = FakeStorage()
        with patch.object(portal, "R2Storage", return_value=fake):
            response = client.get(f"/files/r2__companies/{self.company_b_id}/cloud.mp4")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "https://private.example/signed-object")
        self.assertEqual(fake.args[0], f"companies/{self.company_b_id}/cloud.mp4")
        self.assertEqual(fake.args[1], "cloud.mp4")
        self.assertEqual(fake.args[4], 300)

    def test_public_cannot_access_other_tenant_r2_file_even_when_key_is_known(self):
        client = portal.app.test_client()
        with client.session_transaction() as state:
            state["viewer_code"] = "BBBB"
        with patch.object(portal, "R2Storage") as storage:
            response = client.get(f"/files/r2__companies/{self.company_a_id}/not-shared.mp4")
        self.assertEqual(response.status_code, 403)
        storage.assert_not_called()

    def test_workspace_storage_usage_includes_site_and_photo_references(self):
        with portal.app.app_context():
            before, projects_before = portal.aggregate_company_storage([self.company_a_id, self.company_b_id])
            portal.db.session.add_all([
                portal.ProjectSiteMap(company_id=self.company_a_id, project="A project", filename="site-map.png",
                                      original_filename="site-map.png", file_size=75),
                portal.ProjectPhotoReference(company_id=self.company_a_id, project="A project", filename="photo-ref.png",
                                             original_filename="photo-ref.png", file_size=25),
            ])
            portal.db.session.commit()
            self.assertEqual(portal.company_storage_bytes(self.company_a_id), before[self.company_a_id] + 100)
            totals, by_project = portal.aggregate_company_storage([self.company_a_id, self.company_b_id])
            self.assertEqual(totals[self.company_a_id], before[self.company_a_id] + 100)
            self.assertEqual(by_project[self.company_a_id]["A project"], projects_before[self.company_a_id].get("A project", 0) + 100)
            self.assertEqual(totals[self.company_b_id], before[self.company_b_id])
            portal.ProjectSiteMap.query.filter_by(company_id=self.company_a_id, project="A project", filename="site-map.png").delete()
            portal.ProjectPhotoReference.query.filter_by(company_id=self.company_a_id, project="A project", filename="photo-ref.png").delete()
            portal.db.session.commit()

    def test_clients_can_view_site_map_pinned_photos_and_download_project_media(self):
        project, pin_id = "Pinned photo regression", "photo-pin-test-001"
        code = "PHTX"
        with portal.app.app_context():
            portal.db.session.add_all([
                portal.ProjectPhotoAnnotation(company_id=self.company_a_id, project=project,
                    data=json.dumps({"areas": [], "pins": [{"id": pin_id, "x": 315, "y": 220,
                        "label": "North facade", "area": "Building A"}]})),
                portal.ProjectSiteMap(company_id=self.company_a_id, project=project, filename="pinned-site-reference.png",
                    original_filename="site-reference.png", file_size=0),
                portal.ProjectSiteSetup(company_id=self.company_a_id, project=project, module="image",
                    center_lat=40.2744, center_lng=-76.8871, zoom=16),
                portal.ProjectAccess(company_id=self.company_a_id, project=project, code=code, allow_media=True),
            ])
            portal.db.session.commit()
            token = portal.ProjectAccess.query.filter_by(company_id=self.company_a_id, project=project).one().share_token

        client = portal.app.test_client()
        with client.session_transaction() as state:
            state["_user_id"] = str(self.user_a_id); state["_fresh"] = True
        capture_page = client.get(f"/admin/upload?map_project={project}", follow_redirects=True)
        csrf = re.search(rb'name="_csrf" value="([^\"]+)"', capture_page.data).group(1).decode()
        uploads = MultiDict([
            ("_csrf", csrf), ("project", project), ("pin_id", pin_id),
            ("photos", (BytesIO(b"\xff\xd8\xff\xe0\x00\x10JFIF\x00test"), "north-1.jpg")),
            ("photos", (BytesIO(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"), "north-2.png")),
        ])
        stored = [
            ("pinned-photo-one.jpg", 9, "sha-one", "north-1.jpg", None),
            ("pinned-photo-two.png", 9, "sha-two", "north-2.png", None),
        ]
        photo_paths = [portal.UPLOAD_DIR / name for name in ("pinned-photo-one.jpg", "pinned-photo-two.png")]
        for path in photo_paths:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"test image fixture")
        with patch.object(portal, "save_upload", side_effect=stored), \
                patch.object(portal, "complete_storage_reservation"):
            uploaded = client.post("/admin/projects/photo-pin-photos", data=uploads,
                                   content_type="multipart/form-data")
        self.assertEqual(uploaded.status_code, 200, uploaded.get_data(as_text=True))
        self.assertEqual(len(uploaded.get_json()["photos"]), 2)
        with portal.app.app_context():
            photos = portal.ProjectPinnedPhoto.query.filter_by(company_id=self.company_a_id, project=project).all()
            self.assertEqual({photo.pin_id for photo in photos}, {pin_id})
            self.assertEqual(portal.company_storage_bytes(self.company_a_id), 18)

        viewer = portal.app.test_client()
        challenge = viewer.get(f"/share/{token}?tab=map")
        viewer_csrf = re.search(rb'name="_csrf" value="([^\"]+)"', challenge.data).group(1).decode()
        unlock = viewer.post(f"/share/{token}?tab=map", data={
            "_csrf": viewer_csrf, "code": code, "next_tab": "map",
        })
        self.assertEqual(unlock.status_code, 302, unlock.get_data(as_text=True))
        page = viewer.get(unlock.headers["Location"])
        if page.status_code == 302:
            page = viewer.get(page.headers["Location"])
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"Flight Scans", page.data)
        # Pinned site photos now render as map pins (the separate Photos tab was retired).
        self.assertIn(b"North facade", page.data)
        self.assertIn(b"/files/pinned-photo-one.jpg", page.data)
        self.assertEqual(viewer.get(f"/share/{token}?tab=map").status_code, 200)
        photo_file = viewer.get("/files/pinned-photo-one.jpg")
        self.assertEqual(photo_file.status_code, 200)
        photo_file.close()

        foreign_viewer = portal.app.test_client()
        with foreign_viewer.session_transaction() as state:
            state["viewer_code"] = "BBBB"
        self.assertEqual(foreign_viewer.get("/files/pinned-photo-one.jpg").status_code, 403)

        with portal.app.app_context():
            for model in (portal.ProjectPinnedPhoto, portal.ProjectPhotoAnnotation,
                          portal.ProjectSiteMap, portal.ProjectSiteSetup, portal.ProjectAccess):
                model.query.filter_by(project=project, company_id=self.company_a_id).delete(synchronize_session=False)
            portal.db.session.commit()
        for path in photo_paths:
            path.unlink(missing_ok=True)

    def test_platform_owner_can_create_nonbillable_footage_only_demo(self):
        client = portal.app.test_client()
        with portal.app.app_context():
            owner = portal.User(username="demo-owner-test", name="Owner", platform_owner=True,
                                active=True, email_verified=True)
            owner.set_password("demo-owner-test-password")
            portal.db.session.add(owner)
            portal.db.session.commit()
            owner_id = owner.id
        with client.session_transaction() as state:
            state["_user_id"] = str(owner_id)
            state["_fresh"] = True
        owner_page = client.get("/owner")
        self.assertEqual(owner_page.status_code, 200)
        csrf = re.search(rb'name="_csrf" value="([^\"]+)"', owner_page.data).group(1).decode()
        with patch.object(portal, "send_account_email", return_value=True) as send_email:
            response = client.post("/owner/demo-workspace/create", data={
                "_csrf": csrf,
                "company_name": "Clark Construction Test Demo",
                "project_name": "York Data Center Test",
                "admin_email": "demo-admin@example.test",
            })
        self.assertEqual(response.status_code, 302)
        send_email.assert_called_once()
        result_page = client.get(response.headers["Location"])
        self.assertIn(b"Demo workspace is ready", result_page.data)
        self.assertIn(b"demo-admin@example.test", result_page.data)
        with portal.app.app_context():
            company = portal.Company.query.filter_by(name="Clark Construction Test Demo").one()
            subscription = portal.CompanySubscription.query.filter_by(company_id=company.id).one()
            access = portal.ProjectAccess.query.filter_by(company_id=company.id).one()
            membership = portal.CompanyMembership.query.filter_by(company_id=company.id).one()
            self.assertTrue(company.is_demo)
            self.assertEqual(company.status, "active")
            self.assertEqual(subscription.status, "trialing")
            self.assertFalse(subscription.stripe_customer_id)
            self.assertIsNone(subscription.stripe_subscription_id)
            self.assertEqual(access.project, "York Data Center Test")
            self.assertTrue(access.allow_media)
            self.assertFalse(access.allow_documents)
            self.assertFalse(access.allow_overview)
            self.assertGreater(access.expires_at, portal.now_utc() + portal.timedelta(days=6))
            self.assertEqual(membership.role, "company_admin")
            self.assertEqual(membership.status, "pending")
            code, company_id = access.code, company.id

        visitor = portal.app.test_client()
        landing = visitor.get("/login")
        visitor_csrf = re.search(rb'name="_csrf" value="([^\"]+)"', landing.data).group(1).decode()
        unlocked = visitor.post("/", data={"_csrf": visitor_csrf, "code": code})
        self.assertEqual(unlocked.status_code, 302)
        viewer_page = visitor.get(unlocked.headers["Location"])
        self.assertEqual(viewer_page.status_code, 200)
        self.assertIn(b"Flight Scans", viewer_page.data)
        self.assertNotIn(b"Documents", viewer_page.data)

        with portal.app.app_context():
            portal.db.session.add(portal.ProjectFile(company_id=company_id,
                date=date(2026, 10, 26), name="Private document", filename="demo-private.pdf",
                uploaded_by=owner_id, project="York Data Center Test", file_size=1))
            portal.db.session.commit()
        self.assertEqual(visitor.get("/files/demo-private.pdf").status_code, 403)
        with portal.app.app_context():
            owner_csrf = re.search(rb'name="_csrf" value="([^\"]+)"', client.get("/owner").data).group(1).decode()
        deleted = client.post(f"/owner/companies/{company_id}/delete-demo", data={"_csrf": owner_csrf})
        self.assertEqual(deleted.status_code, 302)
        with portal.app.app_context():
            demo_plan = portal.SubscriptionPlan.query.filter_by(name="Demo - Non-billable").first()
            if demo_plan:
                portal.db.session.delete(demo_plan)
                portal.AuditLog.query.filter_by(user_id=owner_id).update(
                    {"user_id": None}, synchronize_session=False)
                portal.db.session.delete(portal.db.session.get(portal.User, owner_id))
                portal.db.session.commit()

    def test_platform_owner_storage_metrics_render(self):
        with portal.app.app_context():
            user = portal.db.session.get(portal.User, self.user_a_id)
            user.platform_owner = True
            portal.db.session.add(portal.ProjectFile(
                company_id=self.company_a_id, date=date(2026, 10, 19), name="Near quota plan", filename="quota-plan.pdf",
                original_filename="quota-plan.pdf", uploaded_by=self.user_a_id, project="A project", file_size=900))
            portal.db.session.commit()
        client = portal.app.test_client()
        with client.session_transaction() as state:
            state["_user_id"] = str(self.user_a_id); state["_fresh"] = True
        with patch.dict(portal.os.environ, {
            "STRIPE_SECRET_KEY": "sk_test_secret_not_for_display",
            "STRIPE_WEBHOOK_SECRET": "whsec_secret_not_for_display",
            "SMTP_HOST": "smtp.example.test",
        }):
            response = client.get("/owner")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Service readiness", response.data)
        self.assertIn(b"Stripe test billing", response.data)
        self.assertIn(b"Email delivery", response.data)
        self.assertIn(b"Enterprise request routing", response.data)
        self.assertIn(b"Saved for owner review", response.data)
        self.assertIn(b"Local SQLite", response.data)
        self.assertNotIn(b"sk_test_secret_not_for_display", response.data)
        self.assertNotIn(b"whsec_secret_not_for_display", response.data)
        self.assertIn(b"Tracked storage", response.data)
        self.assertIn(b"Project usage", response.data)
        self.assertIn(b"A project", response.data)
        self.assertIn(b"Approaching 90% storage limit", response.data)
        self.assertIn(b"GB remaining", response.data)
        private_recipient = "private-owner-inbox@example.test"
        with patch.dict(portal.os.environ, {"SMTP_HOST": "smtp.example.test"}), \
                patch.object(portal, "ENTERPRISE_INQUIRY_EMAIL", private_recipient):
            configured = client.get("/owner")
        self.assertEqual(configured.status_code, 200)
        self.assertIn(b"Private routing configured", configured.data)
        self.assertNotIn(private_recipient.encode(), configured.data)
        with portal.app.app_context():
            user = portal.db.session.get(portal.User, self.user_a_id)
            user.platform_owner = False
            portal.ProjectFile.query.filter_by(filename="quota-plan.pdf").delete()
            portal.db.session.commit()

    def test_plan_features_are_configurable_and_enforced_on_admin_and_api_routes(self):
        with portal.app.app_context():
            plan = portal.SubscriptionPlan.query.filter_by(name="Basic").one()
            original_features = list(plan.feature_keys)
            company_id = portal.CompanyMembership.query.filter_by(user_id=self.user_a_id).one().company_id
            subscription = portal.CompanySubscription(company_id=company_id, plan_id=plan.id, status="active")
            restricted = portal.SubscriptionPlan(name="Documents only route test", description="", active=True,
                custom_pricing=False, features_json=json.dumps(["documents"]))
            owner = portal.db.session.get(portal.User, self.user_a_id)
            owner.platform_owner = True
            portal.db.session.add_all([subscription, restricted])
            portal.db.session.commit()
            subscription_id, plan_id, restricted_id = subscription.id, plan.id, restricted.id
        client = portal.app.test_client()
        with client.session_transaction() as state:
            state["_user_id"] = str(self.user_a_id); state["_fresh"] = True
        owner_page = client.get("/owner")
        self.assertEqual(owner_page.status_code, 200, owner_page.headers.get("Location"))
        self.assertIn(b"Fixed Basic limits", owner_page.data)
        csrf = re.search(rb'name="_csrf" value="([^"]+)"', owner_page.data).group(1).decode()
        saved_plan = client.post(f"/owner/plans/{plan_id}", data={
            "_csrf": csrf, "monthly_amount_cents": "39900", "stripe_monthly_price_id": "",
            "annual_amount_cents": "", "stripe_annual_price_id": "",
        })
        self.assertEqual(saved_plan.status_code, 302)
        with portal.app.app_context():
            subscription = portal.db.session.get(portal.CompanySubscription, subscription_id)
            subscription.plan_id = restricted_id
            portal.db.session.commit()
        admin_page = client.get("/admin")
        csrf = re.search(rb'name="_csrf" value="([^"]+)"', admin_page.data).group(1).decode()
        self.assertEqual(client.get("/api/flights").status_code, 403)
        self.assertEqual(client.get("/admin/upload").status_code, 403)
        self.assertEqual(client.get("/admin/site-capture").status_code, 403)
        self.assertEqual(client.post("/admin/users/create", data={"_csrf": csrf}).status_code, 403)
        employee_client = portal.app.test_client()
        with employee_client.session_transaction() as state:
            state["_user_id"] = str(self.employee_id); state["_fresh"] = True
        employee_response = employee_client.get("/dashboard")
        self.assertEqual(employee_response.status_code, 302)
        self.assertIn("/login", employee_response.headers["Location"])
        with portal.app.test_request_context("/"):
            from flask_login import login_user
            login_user(portal.db.session.get(portal.User, self.user_a_id))
            self.assertTrue(portal.company_feature_enabled("documents", company_id))
            self.assertFalse(portal.company_feature_enabled("photos", company_id))
        with portal.app.app_context():
            portal.db.session.delete(portal.db.session.get(portal.CompanySubscription, subscription_id))
            portal.db.session.delete(portal.db.session.get(portal.SubscriptionPlan, restricted_id))
            portal.db.session.get(portal.User, self.user_a_id).platform_owner = False
            self.assertEqual(portal.db.session.get(portal.SubscriptionPlan, plan_id).feature_keys, original_features)
            portal.db.session.commit()

    def test_documents_only_plan_shows_documents_across_dates_without_flight_archive(self):
        with portal.app.app_context():
            company_id = portal.CompanyMembership.query.filter_by(user_id=self.user_b_id).one().company_id
            plan = portal.SubscriptionPlan(
                name="Documents only test", description="", active=True,
                custom_pricing=False, features_json=json.dumps(["documents"]),
            )
            portal.db.session.add(plan); portal.db.session.flush()
            subscription = portal.CompanySubscription(company_id=company_id, plan_id=plan.id, status="active")
            first = portal.ProjectFile(company_id=company_id, date=date(2026, 10, 10),
                name="Older document", filename="older-documents-only-test.pdf", uploaded_by=self.user_b_id,
                project="B project", file_size=12)
            second = portal.ProjectFile(company_id=company_id, date=date(2026, 10, 19),
                name="Recent document", filename="recent-documents-only-test.pdf", uploaded_by=self.user_b_id,
                project="B project", file_size=18, tags='["doc-only-tag"]')
            hidden_flight = portal.Flight(company_id=company_id, flight_id="HIDDEN-FEATURE-FLIGHT",
                date=date(2026, 10, 19), direction="W-E", title="Hidden feature flight",
                filename="hidden-feature-flight.mp4", original_filename="hidden-feature-flight.mp4",
                uploaded_by=self.user_b_id, project="Flight-only project", tags='["flight-only-tag"]')
            portal.db.session.add_all([subscription, first, second, hidden_flight]); portal.db.session.commit()
            subscription_id, plan_id = subscription.id, plan.id
            file_ids = [first.id, second.id]
            flight_id = hidden_flight.id
        client = portal.app.test_client()
        with client.session_transaction() as state:
            state["_user_id"] = str(self.user_b_id); state["_fresh"] = True
        response = client.get("/dashboard")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Project documents", response.data)
        self.assertIn(b"Older document", response.data)
        self.assertIn(b"Recent document", response.data)
        self.assertNotIn(b"Flight archive", response.data)
        self.assertEqual(client.get("/api/tags").get_json(), ["doc-only-tag"])
        self.assertEqual(client.get("/api/projects").get_json(), ["B project"])
        stats = client.get("/api/stats").get_json()
        self.assertEqual(stats["flights"], 0)
        self.assertEqual(stats["documents"], 3)  # includes the pre-existing tenant document
        self.assertEqual(stats["projects"], 1)
        with portal.app.app_context():
            portal.db.session.delete(portal.db.session.get(portal.CompanySubscription, subscription_id))
            for file_id in file_ids:
                portal.db.session.delete(portal.db.session.get(portal.ProjectFile, file_id))
            portal.db.session.delete(portal.db.session.get(portal.Flight, flight_id))
            portal.db.session.delete(portal.db.session.get(portal.SubscriptionPlan, plan_id))
            portal.db.session.commit()

    def test_platform_owner_can_override_per_company_limits(self):
        with portal.app.app_context():
            owner = portal.db.session.get(portal.User, self.user_a_id)
            owner.platform_owner = True
            plan = portal.SubscriptionPlan(name="Limit Override Fixture", storage_limit_bytes=10 * 1024**3,
                                           project_limit=5, employee_limit=8)
            portal.db.session.add(plan)
            portal.db.session.flush()
            company = portal.Company(name="Limit Override Test", status="active", storage_limit_bytes=10 * 1024**3)
            portal.db.session.add(company)
            portal.db.session.flush()
            subscription = portal.CompanySubscription(company_id=company.id, plan_id=plan.id, status="active")
            portal.db.session.add(subscription)
            portal.db.session.commit()
            company_id, subscription_id, plan_id = company.id, subscription.id, plan.id
        client = portal.app.test_client()
        with client.session_transaction() as state:
            state["_user_id"] = str(self.user_a_id); state["_fresh"] = True
        page = client.get("/owner")
        csrf = re.search(rb'name="_csrf" value="([^\"]+)"', page.data).group(1).decode()
        response = client.post(f"/owner/companies/{company_id}/limits", data={
            "_csrf": csrf, "project_limit": "14", "employee_limit": "25", "storage_gb": "60",
        })
        self.assertEqual(response.status_code, 302)
        with portal.app.app_context():
            company = portal.db.session.get(portal.Company, company_id)
            self.assertEqual(company.project_limit, 14)
            self.assertEqual(company.employee_limit, 25)
            self.assertEqual(portal.company_storage_limit_bytes(company), 60 * 1024**3)
        response = client.post(f"/owner/companies/{company_id}/limits", data={
            "_csrf": csrf, "project_limit": "", "employee_limit": "", "storage_gb": "",
        })
        self.assertEqual(response.status_code, 302)
        with portal.app.app_context():
            company = portal.db.session.get(portal.Company, company_id)
            self.assertIsNone(company.project_limit)
            self.assertIsNone(company.employee_limit)
            self.assertIsNone(company.storage_limit_override_bytes)
            self.assertEqual(portal.company_storage_limit_bytes(company), 10 * 1024**3)
            portal.db.session.delete(portal.db.session.get(portal.CompanySubscription, subscription_id))
            portal.db.session.delete(company)
            portal.db.session.delete(portal.db.session.get(portal.SubscriptionPlan, plan_id))
            portal.db.session.get(portal.User, self.user_a_id).platform_owner = False
            portal.db.session.commit()

    def test_owner_can_manually_create_pending_enterprise_workspace(self):
        with portal.app.app_context():
            owner = portal.db.session.get(portal.User, self.user_a_id)
            owner.platform_owner = True
            portal.db.session.commit()
        client = portal.app.test_client()
        with client.session_transaction() as state:
            state["_user_id"] = str(self.user_a_id); state["_fresh"] = True
        owner_page = client.get("/owner")
        csrf = re.search(rb'name="_csrf" value="([^"]+)"', owner_page.data).group(1).decode()
        with patch.object(portal, "send_account_email", return_value=False), patch.dict(portal.os.environ, {"APP_ENV": "development", "SMTP_HOST": ""}):
            response = client.post("/owner/companies/create", data={
                "_csrf": csrf,
                "company_name": "Manual Enterprise", "contact_name": "Jordan Admin",
                "email": "jordan-admin@example.test", "custom_amount_cents": "24000",
                "billing_interval": "annual", "stripe_price_id": "price_manual123",
                "project_limit": "12", "employee_limit": "40", "storage_gb": "750",
            })
        self.assertEqual(response.status_code, 302)
        owner_page = client.get("/owner")
        self.assertIn(b"Create an Enterprise workspace", owner_page.data)
        self.assertIn(b"local setup link", owner_page.data)
        with portal.app.app_context():
            user = portal.User.query.filter_by(email="jordan-admin@example.test").one()
            membership = portal.CompanyMembership.query.filter_by(user_id=user.id).one()
            company = portal.db.session.get(portal.Company, membership.company_id)
            subscription = portal.CompanySubscription.query.filter_by(company_id=company.id).one()
            self.assertFalse(user.active)
            self.assertEqual(company.status, "pending")
            self.assertEqual(membership.status, "pending")
            self.assertEqual(subscription.status, "pending")
            self.assertEqual(subscription.custom_amount_cents, 24000)
            self.assertEqual(company.storage_limit_bytes, 750 * 1024**3)
            company_id, user_id = company.id, user.id
            old_token = portal.EmailActionToken.query.filter_by(user_id=user.id, purpose="enterprise_setup").one()
            old_token_id = old_token.id
        with patch.object(portal, "send_account_email", return_value=True), patch.dict(portal.os.environ, {"APP_ENV": "production"}):
            response = client.post(f"/owner/companies/{company_id}/resend-invite", data={"_csrf": csrf})
        self.assertEqual(response.status_code, 302)
        with portal.app.app_context():
            old_token = portal.db.session.get(portal.EmailActionToken, old_token_id)
            new_token = (portal.EmailActionToken.query.filter_by(user_id=user_id, purpose="enterprise_setup")
                         .order_by(portal.EmailActionToken.id.desc()).first())
            self.assertIsNotNone(old_token.used_at)
            self.assertIsNone(new_token.used_at)
            self.assertEqual(portal.db.session.get(portal.Company, company_id).status, "pending")
            portal.db.session.delete(subscription)
            portal.db.session.delete(membership)
            portal.db.session.delete(company)
            portal.EmailActionToken.query.filter_by(user_id=user_id).delete()
            portal.db.session.delete(user)
            portal.db.session.commit()
            portal.db.session.get(portal.User, self.user_a_id).platform_owner = False
            portal.db.session.commit()

    def test_app_root_sends_visitors_to_the_marketing_homepage(self):
        response = portal.app.test_client().get("/")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"].rstrip("/"), portal.app.config["MARKETING_SITE_URL"].rstrip("/"))
        terms = portal.app.test_client().get("/legal/terms").get_data(as_text=True)
        self.assertIn(f'class="legal-brand" href="{portal.app.config["MARKETING_SITE_URL"]}/"', terms)

    def test_uploads_must_match_their_file_type(self):
        ok = portal.upload_signature_ok
        self.assertTrue(ok("pdf", b"%PDF-1.7 ..."))
        self.assertTrue(ok("mp4", b"\x00\x00\x00\x18ftypmp42"))
        self.assertTrue(ok("jpg", b"\xff\xd8\xff\xe0JFIF"))
        self.assertTrue(ok("docx", b"PK\x03\x04rest"))
        self.assertTrue(ok("csv", b"date,flight\n2025-10-24,F-031\n"))
        self.assertTrue(ok("txt", "\ufeffSite notes".encode("utf-16")))
        # Disguised or suspicious files are blocked.
        self.assertFalse(ok("pdf", b"MZ\x90\x00 windows executable"))
        self.assertFalse(ok("jpg", b"<html><script>alert(1)</script>"))
        self.assertFalse(ok("mp4", b"#!/bin/sh\nrm -rf /"))
        self.assertFalse(ok("txt", b"notes <script>alert(1)</script>"))
        self.assertFalse(ok("csv", b"a,b\n<svg onload=alert(1)>"))
        self.assertFalse(ok("txt", b"\x7fELF\x02\x01\x01\x00"))
        self.assertFalse(ok("exe", b"MZ"))
        with self.assertRaisesRegex(ValueError, "does not match its .pdf type"):
            with portal.app.test_request_context():
                portal.save_upload(FileStorage(stream=BytesIO(b"<html>fake</html>"), filename="report.pdf"))

    def test_security_headers_and_clean_project_names(self):
        response = portal.app.test_client().get("/login")
        self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(response.headers["X-Frame-Options"], "DENY")
        self.assertIn("frame-ancestors 'none'", response.headers["Content-Security-Policy"])
        self.assertEqual(portal.clean_line("Site A\r\nBcc: x@evil.test\x00", 160), "Site A Bcc: x@evil.test")
        self.assertEqual(portal.clean_line("  Tower  Two  ", 160), "Tower  Two")

    def test_annual_billing_is_hidden_and_rejected_until_enabled(self):
        client = portal.app.test_client()
        with patch.dict(os.environ, {"ANNUAL_BILLING_ENABLED": ""}):
            page = client.get("/register?plan=basic")
            self.assertNotIn(b'value="annual"', page.data)
            self.assertIn(b'value="monthly"', page.data)
            token = re.search(rb'name="_csrf" value="([^"]+)"', page.data).group(1).decode()
            with portal.app.app_context():
                plan_id = portal.SubscriptionPlan.query.filter_by(name="Basic").first().id
            forced = client.post("/register", data={
                "_csrf": token, "company_name": "Annual Co", "email": "annual-hidden@example.test",
                "password": "test-password-123", "confirm_password": "test-password-123",
                "plan_id": str(plan_id), "billing_interval": "annual", "accept_policies": "yes"})
            self.assertEqual(forced.status_code, 400)
            self.assertIn(b"Annual billing isn&#39;t available right now", forced.data)
            with portal.app.app_context():
                self.assertIsNone(portal.User.query.filter_by(email="annual-hidden@example.test").first())
        with patch.dict(os.environ, {"ANNUAL_BILLING_ENABLED": "1"}):
            self.assertIn(b'value="annual"', client.get("/register?plan=basic").data)

    def test_signup_code_verifies_on_the_same_screen_and_goes_to_checkout(self):
        client = portal.app.test_client()
        page = client.get("/register?plan=basic")
        csrf = re.search(rb'name="_csrf" value="([^"]+)"', page.data).group(1).decode()
        with portal.app.app_context():
            plan_id = portal.SubscriptionPlan.query.filter_by(name="Basic").first().id
        data = {"_csrf": csrf, "company_name": "Code Co", "email": "code@example.test",
                "password": "test-password-123", "confirm_password": "test-password-123",
                "plan_id": str(plan_id), "billing_interval": "monthly", "accept_policies": "yes"}
        with patch.object(portal, "send_account_email", return_value=True) as send_mail:
            response = client.post("/register", data=data)
        self.assertEqual(response.status_code, 201)
        self.assertIn(b'name="code"', response.data)
        body = send_mail.call_args.args[2]
        code = re.search(r"code is: (\d{6})", body).group(1)
        self.assertIn("/verify-email/", body)
        wrong = "000000" if code != "000000" else "111111"
        bad = client.post("/verify-code", data={"_csrf": csrf, "code": wrong, "email": "code@example.test"})
        self.assertEqual(bad.status_code, 400)
        self.assertIn(b"incorrect", bad.data)
        ok = client.post("/verify-code", data={"_csrf": csrf, "code": code, "email": "code@example.test"})
        self.assertEqual(ok.status_code, 302)
        self.assertIn("/account/checkout/", ok.headers["Location"])
        with portal.app.app_context():
            user = portal.User.query.filter_by(email="code@example.test").one()
            self.assertTrue(user.email_verified)
            self.assertFalse(user.active)
            membership = portal.CompanyMembership.query.filter_by(user_id=user.id).one()
            self.assertEqual(membership.status, "verified_pending_billing")
        # The code works once; another browser without the sign-up session can't use it.
        other = portal.app.test_client()
        with other.session_transaction() as state:
            state["_csrf"] = "t"
        self.assertEqual(other.post("/verify-code", data={"_csrf": "t", "code": code}).status_code, 400)

    def test_signup_code_screen_goes_straight_to_stripe_with_renewal_consent(self):
        client = portal.app.test_client()
        page = client.get("/register?plan=basic")
        csrf = re.search(rb'name="_csrf" value="([^"]+)"', page.data).group(1).decode()
        with portal.app.app_context():
            plan = portal.SubscriptionPlan.query.filter_by(name="Basic").first()
            plan_id, old_price = plan.id, plan.stripe_monthly_price_id
            plan.stripe_monthly_price_id = "price_live_signup_fixture"; portal.db.session.commit()
        self.addCleanup(self._restore_monthly_price, plan_id, old_price)
        data = {"_csrf": csrf, "company_name": "Fast Co", "email": "fast@example.test",
                "password": "test-password-123", "confirm_password": "test-password-123",
                "plan_id": str(plan_id), "billing_interval": "monthly", "accept_policies": "yes"}
        stripe_response = MagicMock()
        stripe_response.__enter__.return_value.read.return_value = json.dumps(
            {"url": "https://checkout.stripe.test/signup-fixture"}).encode()
        with patch.dict(portal.app.config, {"APP_ENV": "production", "PUBLIC_APP_URL": "https://platform.example.test"}), \
                patch.dict(portal.os.environ, {"STRIPE_SECRET_KEY": "sk_live_local-fixture"}), \
                patch.object(portal, "send_account_email", return_value=True) as send_mail, \
                patch.object(portal, "urlopen", return_value=stripe_response) as stripe_api:
            screen = client.post("/register", data=data)
            self.assertIn(b'name="accept_billing_terms"', screen.data)
            self.assertIn(b"Automatic renewal:", screen.data)
            code = re.search(r"code is: (\d{6})", send_mail.call_args.args[2]).group(1)
            step = client.post("/verify-code", data={"_csrf": csrf, "code": code, "accept_billing_terms": "yes"})
            self.assertEqual(step.status_code, 307)
            paid = client.post(step.headers["Location"], data={"_csrf": csrf, "code": code, "accept_billing_terms": "yes"})
        self.assertEqual(paid.status_code, 303)
        self.assertEqual(paid.location, "https://checkout.stripe.test/signup-fixture")
        self.assertTrue(stripe_api.called)
        with portal.app.app_context():
            user = portal.User.query.filter_by(email="fast@example.test").one()
            self.assertTrue(user.email_verified)
            self.assertFalse(user.active)
            consent = portal.AuditLog.query.filter_by(user_id=user.id, action="billing_terms_accepted").one()
            self.assertTrue(json.loads(consent.detail)["automatic_renewal"])

    def _restore_monthly_price(self, plan_id, price):
        with portal.app.app_context():
            portal.db.session.get(portal.SubscriptionPlan, plan_id).stripe_monthly_price_id = price
            portal.db.session.commit()

    def test_unpaid_account_checkout_page_loads_styles_without_signing_out(self):
        with portal.app.app_context():
            plan = portal.SubscriptionPlan.query.filter_by(name="Basic").first()
            company = portal.Company(name="Unpaid Co", status="pending", storage_limit_bytes=plan.storage_limit_bytes)
            user = portal.User(username="unpaid@example.test", email="unpaid@example.test", email_verified=True,
                               name="Unpaid", active=False)
            user.set_password("test-password-123")
            portal.db.session.add_all([company, user]); portal.db.session.flush()
            portal.db.session.add(portal.CompanyMembership(company_id=company.id, user_id=user.id,
                                                           role="company_admin", status="verified_pending_billing"))
            subscription = portal.CompanySubscription(company_id=company.id, plan_id=plan.id, status="pending",
                                                      billing_interval="monthly")
            portal.db.session.add(subscription); portal.db.session.commit()
            subscription_id = subscription.id
        client = portal.app.test_client()
        page = client.get("/login")
        csrf = re.search(rb'name="_csrf" value="([^"]+)"', page.data).group(1).decode()
        signed_in = client.post("/login", data={"_csrf": csrf, "username": "unpaid@example.test",
                                                 "password": "test-password-123"})
        self.assertIn(f"/account/checkout/{subscription_id}", signed_in.headers["Location"])
        review = client.get(f"/account/checkout/{subscription_id}")
        self.assertEqual(review.status_code, 200)
        styles = re.findall(rb'href="(/static/[^"?]+\.css)', review.data)
        self.assertTrue(styles)
        for path in styles:
            self.assertEqual(client.get(path.decode()).status_code, 200, path)
        self.assertEqual(client.get("/legal/terms").status_code, 200)
        # Still signed in: the checkout page opens again instead of the login page.
        self.assertEqual(client.get(f"/account/checkout/{subscription_id}").status_code, 200)
        # Everything else in the workspace stays closed until payment.
        self.assertEqual(client.get("/dashboard").status_code, 302)

    def test_public_live_demo_opens_without_a_code_and_stays_read_only(self):
        import tempfile
        client = portal.app.test_client()
        missing = client.get("/demo")
        self.assertEqual(missing.status_code, 302)
        self.assertIn("/login", missing.headers["Location"])
        self.addCleanup(self._cleanup_demo_files)
        with tempfile.TemporaryDirectory() as assets:
            Path(assets, "demo-site.jpg").write_bytes(b"\xff\xd8\xff\xe0 demo image")
            for stem in ("north", "westeast", "overhead"):
                for number in (1, 2, 3):
                    Path(assets, f"demo-{stem}-{number}.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42 demo")
            runner = portal.app.test_cli_runner()
            first = runner.invoke(args=["seed-public-demo", "--source", assets])
            self.assertEqual(first.exit_code, 0, first.output)
            again = runner.invoke(args=["seed-public-demo", "--source", assets])
            self.assertIn("already exists", again.output)
            rebuilt = runner.invoke(args=["seed-public-demo", "--source", assets, "--reset"])
            self.assertEqual(rebuilt.exit_code, 0, rebuilt.output)
        with portal.app.app_context():
            company = portal.Company.query.filter_by(name=portal.PUBLIC_DEMO_COMPANY).one()
            self.assertTrue(company.is_demo)
            self.assertEqual(portal.Flight.query.filter_by(company_id=company.id).count(), 9)
            self.assertEqual(portal.ProjectFlightPath.query.filter_by(company_id=company.id).count(), 9)
            self.assertEqual(portal.ProjectUtilityLine.query.filter_by(company_id=company.id).count(),
                             len(portal.PUBLIC_DEMO_UTILITIES))
            self.assertEqual(portal.ProjectAccess.query.filter_by(company_id=company.id).count(), 1)
            other_token = portal.ProjectAccess.query.filter_by(code="BBBB").one().share_token
        opened = client.get("/demo")
        self.assertEqual(opened.status_code, 302)
        self.assertIn("/share/", opened.headers["Location"])
        self.assertIn("date=2026-11-20", opened.headers["Location"])
        page = client.get(opened.headers["Location"])
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"Live demo", page.data)
        self.assertIn(b"/demo", page.data)                 # share box hands out the demo link
        self.assertNotIn(b'id="share-code"', page.data)    # never the project's access code
        # The demo grants nothing else: no workspace pages and no other company's share.
        self.assertEqual(client.get("/dashboard").status_code, 302)
        other = client.get(f"/share/{other_token}?tab=map")
        self.assertEqual(other.status_code, 200)
        self.assertIn(b'name="code"', other.data)

    def _seed_demo(self, assets, *extra):
        Path(assets, "demo-site.jpg").write_bytes(b"\xff\xd8\xff\xe0 demo image")
        for stem in ("north", "westeast", "overhead"):
            for number in (1, 2, 3):
                Path(assets, f"demo-{stem}-{number}.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42 demo")
        return portal.app.test_cli_runner().invoke(args=["seed-public-demo", "--source", assets, *extra])

    def _cleanup_demo_files(self):
        """Remove the live demo completely (rows, files, account) so tests stay independent."""
        with portal.app.app_context():
            for company in portal.Company.query.filter_by(name=portal.PUBLIC_DEMO_COMPANY).all():
                for model in (portal.ProjectFlightPath, portal.Flight, portal.ProjectSiteMap, portal.ProjectUtilityLine,
                              portal.ProjectSiteSetup, portal.ProjectAccess, portal.CompanySubscription,
                              portal.CompanyMembership):
                    for row in model.query.filter_by(company_id=company.id).all():
                        if getattr(row, "filename", None):
                            portal.delete_stored_file(row.filename)
                        portal.db.session.delete(row)
                portal.db.session.flush()
                portal.db.session.delete(company)
            portal.User.query.filter_by(username=portal.PUBLIC_DEMO_OWNER_EMAIL).delete()
            portal.db.session.commit()

    def test_live_demo_videos_load_for_signed_in_visitors_too(self):
        import tempfile
        with tempfile.TemporaryDirectory() as assets:
            self.assertEqual(self._seed_demo(assets).exit_code, 0)
        self.addCleanup(self._cleanup_demo_files)
        with portal.app.app_context():
            company = portal.public_demo_company()
            demo_file = portal.Flight.query.filter_by(company_id=company.id).first().filename
            site_file = portal.ProjectSiteMap.query.filter_by(company_id=company.id).first().filename
        client = portal.app.test_client()
        with client.session_transaction() as state:
            state["_user_id"] = str(self.user_a_id); state["_fresh"] = True
        self.assertEqual(client.get(f"/files/{demo_file}").status_code, 404)  # not theirs, no share open
        page = client.get(client.get("/demo").headers["Location"])
        self.assertIn(b"Live demo", page.data)
        resp = client.get(f"/files/{demo_file}")
        self.assertEqual(resp.status_code, 200, resp.data[:300])
        self.assertEqual(client.get(f"/files/{site_file}").status_code, 200)

    def test_live_demo_asks_before_closing_another_open_share(self):
        import tempfile
        with tempfile.TemporaryDirectory() as assets:
            self.assertEqual(self._seed_demo(assets).exit_code, 0)
        self.addCleanup(self._cleanup_demo_files)
        with portal.app.app_context():
            other = portal.ProjectAccess.query.filter_by(code="BBBB").one()
            previous = other.allow_flight_scans
            other.allow_flight_scans = True; portal.db.session.commit()
            token = other.share_token
        self.addCleanup(self._set_bbbb_flight_scans, previous)
        client = portal.app.test_client()
        with client.session_transaction() as state:
            state["viewer_code"] = "BBBB"; state["viewer_token"] = token; state["_csrf"] = "t"
        ask = client.get("/demo")
        self.assertEqual(ask.status_code, 200)
        self.assertIn(b"Open the live demo?", ask.data)
        with client.session_transaction() as state:
            self.assertEqual(state["viewer_token"], token)        # nothing changed yet
        self.assertEqual(client.post("/demo", data={}).status_code, 400)  # no CSRF token, no switch
        switched = client.post("/demo", data={"_csrf": "t"})
        self.assertEqual(switched.status_code, 302)
        with client.session_transaction() as state:
            self.assertNotEqual(state["viewer_token"], token)

    def test_failed_live_demo_refresh_keeps_the_current_demo(self):
        import tempfile
        with tempfile.TemporaryDirectory() as assets:
            self.assertEqual(self._seed_demo(assets).exit_code, 0)
            self.addCleanup(self._cleanup_demo_files)
            with portal.app.app_context():
                company = portal.public_demo_company()
                before = sorted(f.filename for f in portal.Flight.query.filter_by(company_id=company.id))
                token = portal.public_demo_access().share_token
            uploads_before = set(portal.UPLOAD_DIR.iterdir())
            with patch.object(portal, "_store_public_demo_file",
                              side_effect=[("demo-x.jpg", 1, "a"), ("demo-y.mp4", 1, "b"), OSError("upload failed")]), \
                    patch.object(portal, "delete_stored_file") as removed:
                failed = portal.app.test_cli_runner().invoke(
                    args=["seed-public-demo", "--source", assets, "--reset"])
            self.assertNotEqual(failed.exit_code, 0)
            self.assertEqual(sorted(c.args[0] for c in removed.call_args_list), ["demo-x.jpg", "demo-y.mp4"])
        with portal.app.app_context():
            company = portal.public_demo_company()
            self.assertEqual(sorted(f.filename for f in portal.Flight.query.filter_by(company_id=company.id)), before)
            self.assertEqual(portal.public_demo_access().share_token, token)
        self.assertEqual(set(portal.UPLOAD_DIR.iterdir()), uploads_before)
        self.assertEqual(portal.app.test_client().get("/demo").status_code, 302)

    def _set_bbbb_flight_scans(self, value):
        with portal.app.app_context():
            portal.ProjectAccess.query.filter_by(code="BBBB").one().allow_flight_scans = value
            portal.db.session.commit()

    def test_live_demo_name_is_reserved_for_owner_demo_workspaces(self):
        with portal.app.app_context():
            owner = portal.User(username="reserved-name-owner", name="Owner", platform_owner=True,
                                active=True, email_verified=True)
            owner.set_password("test-password-123")
            portal.db.session.add(owner); portal.db.session.commit()
            owner_id = owner.id
        client = portal.app.test_client()
        with client.session_transaction() as state:
            state["_user_id"] = str(owner_id); state["_fresh"] = True; state["_csrf"] = "t"
        client.post("/owner/demo-workspace/create", data={"_csrf": "t", "company_name": portal.PUBLIC_DEMO_COMPANY,
                    "project_name": "Prospect", "admin_email": "prospect@example.test"})
        with portal.app.app_context():
            self.assertEqual(portal.Company.query.filter_by(name=portal.PUBLIC_DEMO_COMPANY).count(), 0)
        # Control: the same owner can create a demo workspace under any other name.
        client.post("/owner/demo-workspace/create", data={"_csrf": "t", "company_name": "Prospect Builders",
                    "project_name": "Prospect", "admin_email": "prospect@example.test"})
        with portal.app.app_context():
            self.assertEqual(portal.Company.query.filter_by(name="Prospect Builders").count(), 1)

    def test_public_demo_seed_never_takes_over_a_real_company(self):
        self._cleanup_demo_files()
        with portal.app.app_context():
            portal.db.session.add(portal.Company(name=portal.PUBLIC_DEMO_COMPANY, status="active", is_demo=False))
            portal.db.session.commit()
        result = portal.app.test_cli_runner().invoke(args=["seed-public-demo", "--source", "/nonexistent", "--reset"])
        self.assertNotEqual(result.exit_code, 0)
        self.assertIn("isn't the seeded live demo", result.output)
        self.assertIn("/login", portal.app.test_client().get("/demo").headers["Location"])
        with portal.app.app_context():
            portal.Company.query.filter_by(name=portal.PUBLIC_DEMO_COMPANY).delete()
            portal.db.session.commit()

    def _utility_client(self, user_id):
        client = portal.app.test_client()
        with client.session_transaction() as state:
            state["_user_id"] = str(user_id); state["_fresh"] = True; state["_csrf"] = "t"
        return client

    def _clear_utilities(self):
        with portal.app.app_context():
            portal.ProjectUtilityLine.query.delete(); portal.db.session.commit()

    def test_utility_lines_save_edit_delete_and_show_to_clients(self):
        self.addCleanup(self._clear_utilities)
        admin = self._utility_client(self.user_a_id)
        ajax = {"X-Requested-With": "XMLHttpRequest"}
        bad = admin.post("/admin/projects/utilities", headers=ajax, data={"_csrf": "t", "project": "A project",
                         "utility_type": "water", "points": "[[40.1,-76.1]]"})
        self.assertEqual(bad.status_code, 400)
        made = admin.post("/admin/projects/utilities", headers=ajax, data={"_csrf": "t", "project": "A project",
                          "utility_type": "water", "label": "8in DI main", "points": "[[40.1,-76.1],[40.2,-76.2],[999,0]]"})
        self.assertEqual(made.status_code, 200, made.data)
        line = made.get_json()["utilities"][0]
        self.assertEqual((line["type"], line["label"], len(line["points"])), ("water", "8in DI main", 2))
        edited = admin.post("/admin/projects/utilities", headers=ajax, data={"_csrf": "t", "project": "A project",
                            "id": line["id"], "utility_type": "gas", "label": "Gas", "points": "[[40.1,-76.1],[40.3,-76.3],[40.4,-76.4]]"})
        self.assertEqual(edited.get_json()["utilities"][0]["type"], "gas")
        self.assertEqual(len(edited.get_json()["utilities"]), 1)
        page = admin.get("/admin/site-capture?map_project=A%20project")
        self.assertIn(b'id="utility-editor"', page.data)
        # Another company can neither see, edit nor delete it.
        other = self._utility_client(self.user_b_id)
        self.assertEqual(other.post(f"/admin/projects/utilities/{line['id']}/delete", headers=ajax,
                                    data={"_csrf": "t", "project": "A project"}).status_code, 404)
        self.assertEqual(other.post("/admin/projects/utilities", headers=ajax, data={"_csrf": "t", "project": "A project",
                         "id": line["id"], "utility_type": "gas", "points": "[[1,1],[2,2]]"}).status_code, 400)
        # Clients of the project see it in the viewer, with the Utilities toggle.
        with portal.app.app_context():
            access = portal.ProjectAccess.query.filter_by(company_id=self.company_a_id, project="A project").first()
            created = access is None
            if created:
                access = portal.ProjectAccess(company_id=self.company_a_id, project="A project", code="UTIL",
                                              share_token="utility-share-token", access_keyword="utilkey")
                portal.db.session.add(access)
            access.allow_media = access.allow_flight_scans = True
            access.revoked_at, access.expires_at = None, None
            b_line = portal.ProjectUtilityLine(company_id=self.company_b_id, project="A project", utility_type="electric",
                                               label="Tenant B secret", points="[[1,1],[2,2]]")
            portal.db.session.add(b_line); portal.db.session.commit()
            code, token = access.code, access.share_token
        if created:
            self.addCleanup(lambda: self._drop_access("UTIL"))
        viewer = portal.app.test_client()
        with viewer.session_transaction() as state:
            state["viewer_code"] = code; state["viewer_token"] = token
        shown = viewer.get(f"/share/{token}?tab=map")
        self.assertEqual(shown.status_code, 200)
        self.assertIn(b'id="viewer-utility-toggle"', shown.data)
        self.assertIn(b'"label": "Gas"', shown.data)
        self.assertNotIn(b"Tenant B secret", shown.data)
        gone = admin.post(f"/admin/projects/utilities/{line['id']}/delete", headers=ajax, data={"_csrf": "t", "project": "A project"})
        self.assertEqual(gone.get_json()["utilities"], [])

    def _drop_access(self, code):
        with portal.app.app_context():
            portal.ProjectAccess.query.filter_by(code=code).delete(); portal.db.session.commit()

    def test_utility_lines_import_from_kml_and_geojson(self):
        self.addCleanup(self._clear_utilities)
        admin = self._utility_client(self.user_a_id)
        ajax = {"X-Requested-With": "XMLHttpRequest"}
        kml = (b'<?xml version="1.0"?><kml xmlns="http://www.opengis.net/kml/2.2"><Document><Folder><name>Sanitary sewer</name>'
               b'<Placemark><name>SS-1</name><LineString><coordinates>-76.1,40.1,0 -76.2,40.2,0</coordinates></LineString></Placemark>'
               b'</Folder><Placemark><name>Fiber run</name><LineString><coordinates>-76.3,40.3 -76.4,40.4</coordinates></LineString></Placemark></Document></kml>')
        done = admin.post("/admin/projects/utilities/import", headers=ajax, content_type="multipart/form-data",
                          data={"_csrf": "t", "project": "A project", "utility_type": "other", "file": (BytesIO(kml), "site.kml")})
        self.assertEqual(done.status_code, 200, done.data)
        kinds = sorted((u["type"], u["label"]) for u in done.get_json()["utilities"])
        self.assertEqual(kinds, [("sewer", "SS-1"), ("telecom", "Fiber run")])
        self.assertEqual(done.get_json()["utilities"][0]["points"][0], [40.1, -76.1])
        geo = json.dumps({"type": "FeatureCollection", "features": [
            {"type": "Feature", "properties": {"name": "Main", "type": "water"},
             "geometry": {"type": "MultiLineString", "coordinates": [[[-76.1, 40.1], [-76.2, 40.2]], [[-76.3, 40.3], [-76.4, 40.4]]]}},
            {"type": "Feature", "properties": {"name": "Pole"}, "geometry": {"type": "Point", "coordinates": [-76, 40]}}]}).encode()
        done = admin.post("/admin/projects/utilities/import", headers=ajax, content_type="multipart/form-data",
                          data={"_csrf": "t", "project": "A project", "utility_type": "electric", "file": (BytesIO(geo), "lines.geojson")})
        self.assertEqual(done.status_code, 200, done.data)
        self.assertEqual(sum(1 for u in done.get_json()["utilities"] if u["type"] == "water"), 2)
        evil = b'<?xml version="1.0"?><!DOCTYPE kml [<!ENTITY x SYSTEM "file:///etc/passwd">]><kml><Placemark><name>&x;</name></Placemark></kml>'
        refused = admin.post("/admin/projects/utilities/import", headers=ajax, content_type="multipart/form-data",
                             data={"_csrf": "t", "project": "A project", "file": (BytesIO(evil), "bad.kml")})
        self.assertEqual(refused.status_code, 400)
        for payload, name in ((b"not json", "x.geojson"), (b"hello", "x.txt"), (b'{"type":"Point","coordinates":[1,2]}', "p.json")):
            self.assertEqual(admin.post("/admin/projects/utilities/import", headers=ajax, content_type="multipart/form-data",
                             data={"_csrf": "t", "project": "A project", "file": (BytesIO(payload), name)}).status_code, 400, name)
        self.assertEqual(admin.post("/admin/projects/utilities/import", headers=ajax, content_type="multipart/form-data",
                         data={"_csrf": "t", "project": "B project", "file": (BytesIO(geo), "l.geojson")}).status_code, 400)

    def test_utility_import_type_guessing_and_bad_geometry(self):
        guess = portal.guess_utility_type
        self.assertEqual(guess("Electric", "Water main"), "electric")       # folder wins, any case
        self.assertEqual(guess("", "Parkview Commons line"), "")            # no false matches on parts of words
        self.assertEqual(guess("", "Vegas Plaza"), "")
        self.assertEqual(guess("", "York Data Center feed"), "")
        self.assertEqual(guess("Sanitary sewer", ""), "sewer")
        kml = (b'<?xml version="1.0"?><kml xmlns="http://www.opengis.net/kml/2.2"><Document><name>Vegas Commons utilities</name>'
               b'<Placemark><name>Line 1</name><LineString><coordinates>-76.1,40.1 -76.2,40.2</coordinates></LineString></Placemark>'
               b'</Document></kml>')
        self.assertEqual(portal.parse_utility_file("a.kml", kml, "other")[0][0], "other")  # document title isn't a hint
        for geometry in ({"type": "LineString", "coordinates": None}, {"type": "MultiPolygon", "coordinates": [5]},
                         {"type": "Polygon", "coordinates": [None]}, {"type": "LineString", "coordinates": [[1, "x"], "y"]}):
            with self.assertRaises(ValueError):
                portal.parse_utility_file("a.geojson", json.dumps({"type": "Feature", "geometry": geometry}).encode(), "water")
        with self.assertRaises(ValueError):
            portal.parse_utility_file("a.geojson", b"[1, 2, 3]", "water")

    def test_signup_code_locks_after_five_wrong_tries(self):
        client = portal.app.test_client()
        page = client.get("/register?plan=basic")
        csrf = re.search(rb'name="_csrf" value="([^"]+)"', page.data).group(1).decode()
        with portal.app.app_context():
            plan_id = portal.SubscriptionPlan.query.filter_by(name="Basic").first().id
        data = {"_csrf": csrf, "company_name": "Lock Co", "email": "lock@example.test",
                "password": "test-password-123", "confirm_password": "test-password-123",
                "plan_id": str(plan_id), "billing_interval": "monthly", "accept_policies": "yes"}
        with patch.object(portal, "send_account_email", return_value=True) as send_mail:
            client.post("/register", data=data)
        code = re.search(r"code is: (\d{6})", send_mail.call_args.args[2]).group(1)
        wrong = "000000" if code != "000000" else "111111"
        for _ in range(5):
            client.post("/verify-code", data={"_csrf": csrf, "code": wrong})
        late = client.post("/verify-code", data={"_csrf": csrf, "code": code})
        self.assertEqual(late.status_code, 400)
        with patch.object(portal, "send_account_email", return_value=True) as send_mail:
            client.post("/verify-code/resend", data={"_csrf": csrf})
        fresh = re.search(r"code is: (\d{6})", send_mail.call_args.args[2]).group(1)
        with portal.app.app_context():
            portal.RateLimitEvent.query.filter_by(route="verify-code-user").delete(); portal.db.session.commit()
        self.assertEqual(client.post("/verify-code", data={"_csrf": csrf, "code": fresh}).status_code, 302)

    def test_registration_remains_pending_without_stripe_confirmation(self):
        client = portal.app.test_client()
        page = client.get("/register?plan=basic")
        token = re.search(rb'name="_csrf" value="([^"]+)"', page.data).group(1).decode()
        with portal.app.app_context():
            plan_id = portal.SubscriptionPlan.query.filter_by(name="Basic").first().id
        registration_data = {
            "_csrf": token, "company_name": "Pending Co", "first_name": "Pat", "last_name": "Example",
            "email": "pat@example.test", "password": "test-password-123", "confirm_password": "test-password-123",
            "plan_id": str(plan_id), "billing_interval": "monthly", "accept_policies": "yes",
        }
        without_consent = dict(registration_data)
        without_consent.pop("accept_policies")
        rejected = client.post("/register", data=without_consent)
        self.assertEqual(rejected.status_code, 400)
        response = client.post("/register", data=registration_data)
        self.assertEqual(response.status_code, 201)
        # A duplicate signup must not reveal that the email is already registered:
        # it returns the same pending response as a new signup and creates nothing
        # (verified by the company/subscription counts below).
        duplicate = client.post("/register", data=registration_data)
        self.assertEqual(duplicate.status_code, 201)
        with portal.app.app_context():
            user = portal.User.query.filter_by(email="pat@example.test").first()
            membership = portal.CompanyMembership.query.filter_by(user_id=user.id).first()
            subscription = portal.CompanySubscription.query.filter_by(company_id=membership.company_id).first()
            self.assertEqual(portal.Company.query.filter_by(name="Pending Co").count(), 1)
            self.assertEqual(portal.CompanySubscription.query.filter_by(company_id=membership.company_id).count(), 1)
            self.assertFalse(user.active)
            self.assertEqual(membership.status, "pending")
            self.assertEqual(subscription.status, "pending")
            consent = portal.AuditLog.query.filter_by(user_id=user.id, action="account_terms_accepted").one()
            consent_detail = json.loads(consent.detail)
            self.assertEqual(consent_detail["terms_version"], portal.ACCOUNT_TERMS_VERSION)
            self.assertEqual(consent_detail["privacy_notice_version"], portal.PRIVACY_NOTICE_VERSION)
            subscription.stripe_price_id_override = "price_live_mode_fixture"
            portal.db.session.commit()
            subscription_id = subscription.id
        verify_url = re.search(rb'href="(http://localhost/verify-email/[^"]+)"', response.data).group(1).decode()
        self.assertEqual(client.get(verify_url).status_code, 302)
        live_checkout_response = MagicMock()
        live_checkout_response.__enter__.return_value.read.return_value = json.dumps(
            {"url": "https://checkout.stripe.test/live-mode-fixture"}).encode()
        with patch.dict(portal.app.config, {"APP_ENV": "production",
                                            "PUBLIC_APP_URL": "https://platform.example.test"}), \
                patch.dict(portal.os.environ, {"STRIPE_SECRET_KEY": "sk_live_local-fixture"}), \
                patch.object(portal, "urlopen", return_value=live_checkout_response) as stripe_api:
            review = client.get(f"/account/checkout/{subscription_id}")
            self.assertEqual(review.status_code, 200)
            self.assertIn(b"Cancellation stops the next renewal", review.data)
            review_csrf = re.search(rb'name="_csrf" value="([^"]+)"', review.data).group(1).decode()
            live_checkout = client.post(f"/account/checkout/{subscription_id}", data={
                "_csrf": review_csrf, "accept_billing_terms": "yes"})
        self.assertEqual(live_checkout.status_code, 303, live_checkout.location)
        self.assertEqual(live_checkout.location, "https://checkout.stripe.test/live-mode-fixture")
        self.assertTrue(stripe_api.called)
        stripe_payload = stripe_api.call_args.args[0].data
        self.assertIn(b"success_url=https%3A%2F%2Fplatform.example.test%2Faccount%2Fcheckout-pending", stripe_payload)
        self.assertIn(b"cancel_url=https%3A%2F%2Fplatform.example.test%2Fregister", stripe_payload)
        with portal.app.app_context():
            user = portal.User.query.filter_by(email="pat@example.test").first()
            self.assertTrue(user.email_verified)
            self.assertFalse(user.active)

    def test_project_less_tenant_models_scope_for_employees_without_error(self):
        # StorageReservation is a TENANT_MODEL with no `project` column. The
        # employee (non-admin) tenant filter must scope it by company only; adding
        # the project predicate raised AttributeError and 500'd employee requests
        # (e.g. the upload quota-reservation path).
        with portal.app.test_request_context("/"):
            login_user(portal.db.session.get(portal.User, self.employee_id))
            reservations = portal.StorageReservation.query.all()
        self.assertEqual(reservations, [])

    def test_password_reset_response_does_not_reveal_if_email_exists(self):
        client = portal.app.test_client()
        page = client.get("/forgot-password")
        csrf = re.search(rb'name="_csrf" value="([^"]+)"', page.data).group(1).decode()
        with portal.app.app_context():
            user = portal.User(username="known-reset@example.test", email="known-reset@example.test",
                               name="Known Reset", active=True)
            user.set_password("existing-password-123")
            portal.db.session.add(user)
            portal.db.session.commit()
        with patch.object(portal, "send_account_email", return_value=True):
            known = client.post("/forgot-password", data={"_csrf": csrf, "email": "known-reset@example.test"})
            unknown = client.post("/forgot-password", data={"_csrf": csrf, "email": "nobody@example.test"})
        self.assertEqual(known.status_code, 200)
        self.assertEqual(unknown.status_code, 200)
        self.assertEqual(known.data, unknown.data)

    def test_verification_resend_rotates_token_without_revealing_account_existence(self):
        with portal.app.app_context():
            company = portal.Company(name="Unverified Co", status="pending")
            user = portal.User(username="resend@example.test", email="resend@example.test",
                               name="Resend User", email_verified=False, active=False)
            user.set_password("test-password-123")
            portal.db.session.add_all([company, user]); portal.db.session.flush()
            membership = portal.CompanyMembership(company_id=company.id, user_id=user.id,
                role="company_admin", status="pending")
            old_token = portal.EmailActionToken(user_id=user.id,
                token_hash=hashlib.sha256(b"old-verification-token").hexdigest(),
                purpose="verify_email", expires_at=portal.now_utc() + timedelta(hours=1))
            portal.db.session.add_all([membership, old_token]); portal.db.session.commit()
            user_id, old_token_id = user.id, old_token.id

        client = portal.app.test_client()
        page = client.get("/resend-verification")
        csrf = re.search(rb'name="_csrf" value="([^"]+)"', page.data).group(1).decode()
        with patch.dict(portal.os.environ, {"APP_ENV": "production", "SMTP_HOST": ""}), \
                patch.object(portal, "send_account_email", return_value=False) as send_mail:
            known = client.post("/resend-verification", data={"_csrf": csrf, "email": "resend@example.test"})
            unknown = client.post("/resend-verification", data={"_csrf": csrf, "email": "unknown@example.test"})
        self.assertEqual(known.status_code, 200)
        self.assertEqual(known.data, unknown.data)
        send_mail.assert_called_once()
        body = send_mail.call_args.args[2]
        token = re.search(r"/verify-email/([^\s]+)", body).group(1)
        with portal.app.app_context():
            old_token = portal.db.session.get(portal.EmailActionToken, old_token_id)
            new_token = portal.EmailActionToken.query.filter_by(user_id=user_id,
                purpose="verify_email", used_at=None).one()
            self.assertIsNotNone(old_token.used_at)
            self.assertEqual(new_token.token_hash, hashlib.sha256(token.encode()).hexdigest())
        self.assertEqual(client.get(f"/verify-email/{token}").status_code, 302)
        with portal.app.app_context():
            user = portal.db.session.get(portal.User, user_id)
            self.assertTrue(user.email_verified)
            self.assertFalse(user.active)

    def test_password_reset_token_is_hashed_expires_and_can_only_be_used_once(self):
        with portal.app.app_context():
            user = portal.User(username="reset-user@example.test", email="reset-user@example.test",
                               name="Reset User", active=True)
            user.set_password("before-reset-password")
            portal.db.session.add(user)
            portal.db.session.commit()
            user_id = user.id
        client = portal.app.test_client()
        page = client.get("/forgot-password")
        csrf = re.search(rb'name="_csrf" value="([^"]+)"', page.data).group(1).decode()
        with patch.object(portal, "send_account_email", return_value=True) as send_mail:
            response = client.post("/forgot-password", data={"_csrf": csrf, "email": "reset-user@example.test"})
        self.assertEqual(response.status_code, 200)
        body = send_mail.call_args.args[2]
        reset_url = re.search(r"https?://[^\s]+/reset-password/([^\s]+)", body).group(0)
        token = reset_url.rsplit("/", 1)[-1]
        with portal.app.app_context():
            stored = portal.EmailActionToken.query.filter_by(user_id=user_id, purpose="reset_password").one()
            self.assertEqual(stored.token_hash, hashlib.sha256(token.encode()).hexdigest())
            self.assertNotEqual(stored.token_hash, token)

        reset_client = portal.app.test_client()
        reset_page = reset_client.get(f"/reset-password/{token}")
        reset_csrf = re.search(rb'name="_csrf" value="([^"]+)"', reset_page.data).group(1).decode()
        reset = reset_client.post(f"/reset-password/{token}", data={
            "_csrf": reset_csrf,
            "password": "new-secure-password-123", "confirm_password": "new-secure-password-123"})
        self.assertEqual(reset.status_code, 302)
        with portal.app.app_context():
            self.assertTrue(portal.db.session.get(portal.User, user_id).check_password("new-secure-password-123"))
            self.assertIsNotNone(portal.EmailActionToken.query.filter_by(
                user_id=user_id, purpose="reset_password").one().used_at)
        replay = reset_client.post(f"/reset-password/{token}", data={
            "_csrf": reset_csrf,
            "password": "another-secure-password-123", "confirm_password": "another-secure-password-123"})
        self.assertEqual(replay.status_code, 302)
        with portal.app.app_context():
            self.assertTrue(portal.db.session.get(portal.User, user_id).check_password("new-secure-password-123"))

        with portal.app.app_context():
            expired_raw = "expired-reset-token"
            portal.db.session.add(portal.EmailActionToken(
                user_id=user_id, token_hash=hashlib.sha256(expired_raw.encode()).hexdigest(),
                purpose="reset_password", expires_at=portal.now_utc() - timedelta(seconds=1)))
            portal.db.session.commit()
        expired = client.get(f"/reset-password/{expired_raw}")
        self.assertEqual(expired.status_code, 302)

    def test_billing_grace_uses_first_failure_time_and_keeps_workspace_data(self):
        with portal.app.app_context():
            now = portal.now_utc()
            company = portal.Company(name="Grace Period Test", status="active", storage_limit_bytes=1000)
            user = portal.User(username="grace-period@example.test", email="grace-period@example.test",
                               name="Grace Period", active=True, is_admin=True, email_verified=True)
            user.set_password("grace-period-password-123")
            portal.db.session.add_all([company, user])
            portal.db.session.flush()
            membership = portal.CompanyMembership(company_id=company.id, user_id=user.id,
                                                  role="company_admin", status="active")
            subscription = portal.CompanySubscription(
                company_id=company.id, status="past_due", billing_interval="monthly",
                past_due_since=now - timedelta(days=6), updated_at=now,
            )
            flight = portal.Flight(
                company_id=company.id, flight_id="GRACE-KEEP", date=date(2026, 10, 19),
                direction="W-E", title="Retained during billing pause", filename="grace-retained.mp4",
                original_filename="grace-retained.mp4", uploaded_by=user.id, project="Grace site", file_size=25,
            )
            portal.db.session.add_all([membership, subscription, flight])
            portal.db.session.commit()
            company_id, user_id, flight_id, subscription_id = company.id, user.id, flight.id, subscription.id

        client = portal.app.test_client()
        with client.session_transaction() as state:
            state["_user_id"] = str(user_id)
            state["_fresh"] = True
        with patch.dict(portal.os.environ, {"BILLING_GRACE_DAYS": "7"}):
            within_grace = client.get("/dashboard")
            self.assertEqual(within_grace.status_code, 200)
            self.assertIn(b"WORKSPACE BILLING", within_grace.data)
            self.assertIn(b"Past Due", within_grace.data)
            self.assertIn(b"Payment grace period ends", within_grace.data)
            with portal.app.app_context():
                subscription = portal.db.session.get(portal.CompanySubscription, subscription_id)
                subscription.past_due_since = portal.now_utc() - timedelta(days=8)
                subscription.updated_at = portal.now_utc()
                portal.db.session.commit()
            after_grace = client.get("/dashboard")
        self.assertEqual(after_grace.status_code, 302)
        self.assertIn("/account/retrieve", after_grace.headers["Location"])
        with portal.app.app_context():
            self.assertEqual(portal.db.session.get(portal.Company, company_id).status, "billing_suspended")
            self.assertIsNotNone(portal.db.session.get(portal.Flight, flight_id))
            portal.db.session.delete(portal.db.session.get(portal.Flight, flight_id))
            portal.db.session.delete(portal.db.session.get(portal.CompanySubscription, subscription_id))
            portal.CompanyMembership.query.filter_by(company_id=company_id).delete()
            portal.db.session.delete(portal.db.session.get(portal.Company, company_id))
            portal.db.session.delete(portal.db.session.get(portal.User, user_id))
            portal.db.session.commit()

    def test_local_upload_reservations_prevent_concurrent_quota_overrun(self):
        with portal.app.app_context():
            company = portal.Company(name="Concurrent Upload Test", status="active", storage_limit_bytes=1000)
            user = portal.User(username="concurrent-upload@example.test", email="concurrent-upload@example.test",
                               name="Concurrent Upload", active=True, is_admin=True, email_verified=True)
            user.set_password("concurrent-upload-password")
            portal.db.session.add_all([company, user])
            portal.db.session.flush()
            membership = portal.CompanyMembership(company_id=company.id, user_id=user.id,
                                                  role="company_admin", status="active")
            transfer = portal.UploadTransfer(
                id="pending-cloud-reservation-test", company_id=company.id, user_id=user.id,
                fingerprint="cloud-reservation-test", project="A project", date=date(2026, 10, 19),
                direction="W-E", title="Pending R2 file", original_filename="pending.mp4",
                file_size=400, content_type="video/mp4", object_key="companies/test/pending.mp4",
                status="uploading", expires_at=portal.now_utc() + timedelta(hours=1),
            )
            portal.db.session.add_all([membership, transfer])
            portal.db.session.commit()
            company_id, user_id = company.id, user.id

        uploaded = None
        with patch.dict(portal.os.environ, {"STORAGE_BACKEND": "local"}), portal.app.test_request_context("/admin/upload"):
            login_user(portal.db.session.get(portal.User, user_id))
            uploaded = portal.save_upload(FileStorage(stream=BytesIO(b"\x00\x00\x00\x18ftyp" + b"a" * 492), filename="large.mp4"))
            self.assertEqual(uploaded[1], 500)
            self.assertIsNotNone(uploaded[4])
            with self.assertRaisesRegex(ValueError, "storage allowance"):
                portal.save_upload(FileStorage(stream=BytesIO(b"\x00\x00\x00\x18ftyp" + b"b" * 192), filename="overflow.mp4"))
            reservation = portal.StorageReservation.query.filter_by(id=uploaded[4], company_id=company_id).one()
            self.assertEqual(reservation.file_size, 500)
            portal.release_storage_reservation(uploaded[4])
            self.assertEqual(portal.StorageReservation.query.filter_by(company_id=company_id).count(), 0)

        with portal.app.app_context():
            portal.delete_stored_file(uploaded[0])
            membership = portal.CompanyMembership.query.filter_by(company_id=company_id).one()
            portal.UploadTransfer.query.filter_by(id="pending-cloud-reservation-test").delete()
            portal.db.session.delete(membership)
            portal.db.session.delete(portal.db.session.get(portal.Company, company_id))
            portal.db.session.delete(portal.db.session.get(portal.User, user_id))
            portal.db.session.commit()

    def test_local_video_upload_commits_file_and_releases_quota_reservation(self):
        client = portal.app.test_client()
        with client.session_transaction() as state:
            state["_user_id"] = str(self.user_a_id)
            state["_fresh"] = True
        page = client.get("/admin/upload", follow_redirects=True)
        csrf = re.search(rb'name="_csrf" value="([^"]+)"', page.data).group(1).decode()
        with patch.dict(os.environ, {"STORAGE_BACKEND": "local"}):
            response = client.post("/admin/upload", data={
                "_csrf": csrf, "date": "2026-10-19", "flight_id": "LOCAL-RESERVATION-TEST",
                "direction": "W-E", "title": "Local reservation test", "project": "A project",
                "video": (BytesIO(b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom"), "reservation-test.mp4"),
            }, content_type="multipart/form-data")
        self.assertEqual(response.status_code, 302)
        with portal.app.app_context():
            flight = portal.Flight.query.filter_by(flight_id="LOCAL-RESERVATION-TEST").one()
            company_id = portal.CompanyMembership.query.filter_by(user_id=self.user_a_id).one().company_id
            saved_path = portal.UPLOAD_DIR / flight.filename
            self.assertTrue(saved_path.exists())
            self.assertEqual(portal.StorageReservation.query.filter_by(company_id=company_id).count(), 0)
            portal.delete_stored_file(flight.filename)
            portal.db.session.delete(flight)
            portal.db.session.commit()

    def test_enterprise_request_is_emailed_privately_and_saved_for_owner(self):
        client = portal.app.test_client()
        page = client.get("/enterprise/request")
        csrf = re.search(rb'name="_csrf" value="([^"]+)"', page.data).group(1).decode()
        request_data = {
            "_csrf": csrf, "company_name": "Private Inquiry Co", "contact_name": "Jordan Example",
            "email": "jordan@example.test", "phone": "555-0100", "estimated_projects": "12",
            "estimated_users": "30", "estimated_storage": "2 TB", "comments": "Need a private workspace.",
        }
        with patch.object(portal, "ENTERPRISE_INQUIRY_EMAIL", "enterprise-test@example.test"), \
                patch.object(portal, "send_account_email", return_value=True) as send_mail:
            response = client.post("/enterprise/request", data=request_data)
        self.assertEqual(response.status_code, 201)
        self.assertIn(b"Our team has been notified", response.data)
        self.assertNotIn(b"enterprise-test@example.test", response.data)
        send_mail.assert_called_once()
        recipient, subject, body = send_mail.call_args.args
        self.assertEqual(recipient, "enterprise-test@example.test")
        self.assertIn("New Capture IV Enterprise pricing request", subject)
        for value in ("Private Inquiry Co", "jordan@example.test", "555-0100", "2 TB", "Need a private workspace."):
            self.assertIn(value, body)
        with portal.app.app_context():
            saved = portal.EnterpriseRequest.query.filter_by(company_name="Private Inquiry Co").one()
            self.assertEqual(saved.email, "jordan@example.test")

    def test_enterprise_request_without_private_inbox_is_still_saved_for_owner(self):
        client = portal.app.test_client()
        page = client.get("/enterprise/request")
        csrf = re.search(rb'name="_csrf" value="([^"]+)"', page.data).group(1).decode()
        request_data = {
            "_csrf": csrf, "company_name": "Saved Inquiry Co", "contact_name": "Jordan Example",
            "email": "jordan@example.test", "phone": "", "estimated_projects": "",
            "estimated_users": "", "estimated_storage": "", "comments": "",
        }
        with patch.object(portal, "ENTERPRISE_INQUIRY_EMAIL", ""), \
                patch.object(portal, "send_account_email") as send_mail:
            response = client.post("/enterprise/request", data=request_data)
        self.assertEqual(response.status_code, 201)
        self.assertIn(b"saved in our system", response.data)
        send_mail.assert_not_called()
        with portal.app.app_context():
            self.assertTrue(portal.EnterpriseRequest.query.filter_by(company_name="Saved Inquiry Co").first())

    def test_enterprise_approval_setup_and_payment_gate(self):
        with portal.app.app_context():
            portal.db.session.add(portal.EnterpriseRequest(
                company_name="Enterprise Co", contact_name="Taylor Admin", email="taylor-enterprise@example.test",
                estimated_projects="8", estimated_users="15", estimated_storage="500 GB"))
            portal.db.session.commit()
            request_id = portal.EnterpriseRequest.query.filter_by(email="taylor-enterprise@example.test").first().id
            owner = portal.db.session.get(portal.User, self.user_a_id)
            owner.platform_owner = True
            portal.db.session.commit()
        client = portal.app.test_client()
        with client.session_transaction() as state:
            state["_user_id"] = str(self.user_a_id); state["_fresh"] = True
        page = client.get("/owner")
        csrf = re.search(rb'name="_csrf" value="([^"]+)"', page.data).group(1).decode()
        with patch.object(portal, "send_account_email", return_value=False), patch.dict(portal.os.environ, {"APP_ENV": "development", "SMTP_HOST": ""}):
            response = client.post(f"/owner/enterprise/{request_id}/provision", data={
                "_csrf": csrf, "custom_amount_cents": "12500", "billing_interval": "monthly",
                "stripe_price_id": "price_enterprise123", "project_limit": "8",
                "employee_limit": "15", "storage_gb": "500",
            })
        self.assertEqual(response.status_code, 302)
        owner_page = client.get("/owner")
        local_link = re.search(rb'href="(http://localhost/enterprise/setup/[^\"]+)"', owner_page.data)
        self.assertIsNotNone(local_link, owner_page.data.decode()[-3000:])
        setup_url = local_link.group(1).decode()
        setup = client.get(setup_url)
        setup_csrf = re.search(rb'name="_csrf" value="([^"]+)"', setup.data).group(1).decode()
        response = client.post(setup_url, data={
            "_csrf": setup_csrf, "password": "enterprise-password-123", "confirm_password": "enterprise-password-123",
            "accept_policies": "yes",
        })
        self.assertEqual(response.status_code, 302)
        self.assertIn("/account/checkout/", response.location)
        with portal.app.app_context():
            enterprise_user = portal.User.query.filter_by(email="taylor-enterprise@example.test").first()
            membership = portal.CompanyMembership.query.filter_by(user_id=enterprise_user.id).first()
            company = portal.db.session.get(portal.Company, membership.company_id)
            subscription = portal.CompanySubscription.query.filter_by(company_id=company.id).first()
            request_row = portal.db.session.get(portal.EnterpriseRequest, request_id)
            self.assertTrue(enterprise_user.email_verified)
            self.assertFalse(enterprise_user.active)
            self.assertEqual(membership.status, "verified_pending_billing")
            self.assertEqual(company.status, "pending")
            self.assertEqual(company.project_limit, 8)
            self.assertEqual(company.employee_limit, 15)
            self.assertEqual(company.storage_limit_bytes, 500 * 1024**3)
            self.assertEqual(subscription.stripe_price_id_override, "price_enterprise123")
            self.assertEqual(subscription.custom_amount_cents, 12500)
            self.assertEqual(request_row.status, "awaiting_payment")
            # Enterprise keeps its custom annual terms and configured price ID;
            # the Basic-only annual-price gate must not block it.
            subscription.billing_interval = "annual"
            portal.db.session.commit()
            subscription_id = subscription.id
            self.assertTrue(enterprise_user.check_password("enterprise-password-123"))
        returning_client = portal.app.test_client()
        login_page = returning_client.get("/login")
        login_csrf = re.search(rb'name="_csrf" value="([^"]+)"', login_page.data).group(1).decode()
        login = returning_client.post("/login", data={"_csrf": login_csrf,
            "username": "taylor-enterprise@example.test", "password": "enterprise-password-123"})
        self.assertEqual(login.status_code, 302)
        self.assertIn(f"/account/checkout/{subscription_id}", login.location)
        checkout_response = MagicMock()
        checkout_response.__enter__.return_value.read.return_value = json.dumps(
            {"url": "https://checkout.stripe.test/session-1"}).encode()
        with patch.dict(portal.os.environ, {"STRIPE_SECRET_KEY": "sk_test_checkout"}), \
                patch.object(portal, "urlopen", return_value=checkout_response) as stripe_api:
            review = returning_client.get(login.location)
            self.assertEqual(review.status_code, 200)
            self.assertIn(b"Annual", review.data)
            review_csrf = re.search(rb'name="_csrf" value="([^"]+)"', review.data).group(1).decode()
            checkout_form = {"_csrf": review_csrf, "accept_billing_terms": "yes"}
            resumed_checkout = returning_client.post(login.location, data=checkout_form)
            retry_checkout = returning_client.post(login.location, data=checkout_form)
        self.assertEqual(resumed_checkout.status_code, 303)
        self.assertEqual(resumed_checkout.location, "https://checkout.stripe.test/session-1")
        self.assertEqual(retry_checkout.location, resumed_checkout.location)
        self.assertEqual(stripe_api.call_count, 2)
        first_request = stripe_api.call_args_list[0].args[0]
        retry_request = stripe_api.call_args_list[1].args[0]
        self.assertEqual(first_request.get_header("Idempotency-key"),
                         f"constructiv-checkout-subscription-{subscription_id}")
        self.assertEqual(retry_request.get_header("Idempotency-key"),
                         first_request.get_header("Idempotency-key"))
        confirmation = returning_client.get("/account/checkout-pending")
        self.assertEqual(confirmation.status_code, 200)
        self.assertIn(b"verified Stripe webhook", confirmation.data)
        with portal.app.app_context():
            self.assertFalse(portal.db.session.get(portal.User, enterprise_user.id).active)
        with patch.dict(portal.os.environ, {"STRIPE_SECRET_KEY": "sk_test_enterprise",
                                            "STRIPE_WEBHOOK_SECRET": "whsec_enterprise"}):
            event = {"id": "evt_enterprise_paid", "type": "checkout.session.completed",
                     "created": int(time.time()), "data": {"object": {
                         "metadata": {"subscription_id": str(subscription_id)},
                         "status": "complete", "payment_status": "paid",
                         "subscription": "sub_enterprise", "customer": "cus_enterprise"}}}
            raw = json.dumps(event).encode()
            timestamp = str(int(time.time()))
            digest = hmac.new(b"whsec_enterprise", timestamp.encode() + b"." + raw, hashlib.sha256).hexdigest()
            paid = portal.app.test_client().post("/api/billing/stripe-webhook", data=raw,
                headers={"Content-Type": "application/json", "Stripe-Signature": f"t={timestamp},v1={digest}"})
        self.assertEqual(paid.status_code, 200, paid.get_data(as_text=True))
        with patch.object(portal, "urlopen") as stripe_api:
            completed_checkout = returning_client.get(login.location)
        self.assertEqual(completed_checkout.status_code, 302)
        self.assertEqual(completed_checkout.location, "/dashboard")
        stripe_api.assert_not_called()
        with portal.app.app_context():
            enterprise_user = portal.User.query.filter_by(email="taylor-enterprise@example.test").first()
            membership = portal.CompanyMembership.query.filter_by(user_id=enterprise_user.id).first()
            company = portal.db.session.get(portal.Company, membership.company_id)
            subscription = portal.CompanySubscription.query.filter_by(company_id=company.id).first()
            self.assertTrue(enterprise_user.active)
            self.assertEqual(membership.status, "active")
            self.assertEqual(company.status, "active")
            self.assertEqual(subscription.status, "active")
            self.assertEqual(company.storage_limit_bytes, 500 * 1024**3)
            request_row = portal.EnterpriseRequest.query.filter_by(company_id=company.id).first()
            self.assertEqual(request_row.status, "active")

    def test_signed_stripe_test_webhook_activates_paid_signup_once(self):
        with portal.app.app_context():
            company = portal.Company(name="Webhook Co", status="pending", storage_limit_bytes=0)
            user = portal.User(username="webhook@example.test", email="webhook@example.test", name="Web Hook", email_verified=True, is_admin=False, active=False)
            user.set_password("test-password-123")
            portal.db.session.add_all([company, user]); portal.db.session.flush()
            membership = portal.CompanyMembership(company_id=company.id, user_id=user.id, role="company_admin", status="verified_pending_billing")
            plan = portal.SubscriptionPlan.query.filter_by(name="Basic").first()
            subscription = portal.CompanySubscription(company_id=company.id, plan_id=plan.id, status="pending")
            portal.db.session.add_all([membership, subscription]); portal.db.session.commit()
            subscription_id, user_id, company_id = subscription.id, user.id, company.id

        old_key = os.environ.get("STRIPE_SECRET_KEY")
        old_webhook = os.environ.get("STRIPE_WEBHOOK_SECRET")
        os.environ["STRIPE_SECRET_KEY"] = "sk_test_local_only"
        os.environ["STRIPE_WEBHOOK_SECRET"] = "whsec_local_only"
        try:
            payload = {"id": "evt_local_paid", "type": "checkout.session.completed", "created": int(time.time()),
                       "data": {"object": {"metadata": {"subscription_id": str(subscription_id)},
                                           "status": "complete", "payment_status": "paid",
                                           "subscription": "sub_local", "customer": "cus_local"}}}
            raw = json.dumps(payload).encode()
            timestamp = str(int(time.time()))
            signature = hmac.new(b"whsec_local_only", timestamp.encode() + b"." + raw, hashlib.sha256).hexdigest()
            client = portal.app.test_client()
            response = client.post("/api/billing/stripe-webhook", data=raw,
                                   headers={"Content-Type": "application/json", "Stripe-Signature": f"t={timestamp},v1={signature}"})
            self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
            duplicate = client.post("/api/billing/stripe-webhook", data=raw,
                                    headers={"Content-Type": "application/json", "Stripe-Signature": f"t={timestamp},v1={signature}"})
            self.assertTrue(duplicate.get_json()["duplicate"])
            with portal.app.app_context():
                user = portal.db.session.get(portal.User, user_id)
                company = portal.db.session.get(portal.Company, company_id)
                subscription = portal.db.session.get(portal.CompanySubscription, subscription_id)
                self.assertTrue(user.active)
                self.assertTrue(user.is_admin)
                self.assertEqual(company.status, "active")
                self.assertEqual(subscription.status, "active")

            def send_event(event_id, event_type, created, obj):
                event_payload = {"id": event_id, "type": event_type, "created": created, "data": {"object": obj}}
                event_raw = json.dumps(event_payload).encode()
                signed_at = str(int(time.time()))
                digest = hmac.new(b"whsec_local_only", signed_at.encode() + b"." + event_raw, hashlib.sha256).hexdigest()
                return client.post("/api/billing/stripe-webhook", data=event_raw,
                    headers={"Content-Type": "application/json", "Stripe-Signature": f"t={signed_at},v1={digest}"})

            first_failure_at = int(time.time()) + 1
            failed = send_event("evt_local_failed", "invoice.payment_failed", first_failure_at,
                                {"subscription": "sub_local", "status": "open", "paid": False})
            self.assertEqual(failed.status_code, 200, failed.get_data(as_text=True))
            with portal.app.app_context():
                subscription = portal.db.session.get(portal.CompanySubscription, subscription_id)
                self.assertEqual(subscription.status, "past_due")
                self.assertEqual(subscription.past_due_since, portal.datetime.utcfromtimestamp(first_failure_at))

            repeated_failure = send_event("evt_local_failed_retry", "invoice.payment_failed", first_failure_at + 1,
                                          {"subscription": "sub_local", "status": "open", "paid": False})
            self.assertEqual(repeated_failure.status_code, 200, repeated_failure.get_data(as_text=True))
            with portal.app.app_context():
                self.assertEqual(portal.db.session.get(portal.CompanySubscription, subscription_id).past_due_since,
                                 portal.datetime.utcfromtimestamp(first_failure_at))

            recovered = send_event("evt_local_recovered", "invoice.payment_succeeded", int(time.time()) + 2,
                                   {"subscription": "sub_local", "status": "paid", "paid": True})
            self.assertEqual(recovered.status_code, 200, recovered.get_data(as_text=True))
            with portal.app.app_context():
                user = portal.db.session.get(portal.User, user_id)
                company = portal.db.session.get(portal.Company, company_id)
                subscription = portal.db.session.get(portal.CompanySubscription, subscription_id)
                membership = portal.CompanyMembership.query.filter_by(user_id=user_id).one()
                self.assertTrue(user.active)
                self.assertEqual(membership.status, "active")
                self.assertEqual(company.status, "active")
                self.assertEqual(subscription.status, "active")
                self.assertIsNone(subscription.past_due_since)

                # A later renewal must not override an explicit Platform Owner suspension.
                company.status = "suspended"
                user.active = False
                membership.status = "suspended"
                portal.db.session.commit()
            owner_suspension = send_event("evt_local_owner_suspended", "customer.subscription.updated", int(time.time()) + 3,
                                          {"id": "sub_local", "status": "active"})
            self.assertEqual(owner_suspension.status_code, 200, owner_suspension.get_data(as_text=True))
            with portal.app.app_context():
                self.assertEqual(portal.db.session.get(portal.Company, company_id).status, "suspended")
                self.assertFalse(portal.db.session.get(portal.User, user_id).active)
        finally:
            if old_key is None: os.environ.pop("STRIPE_SECRET_KEY", None)
            else: os.environ["STRIPE_SECRET_KEY"] = old_key
            if old_webhook is None: os.environ.pop("STRIPE_WEBHOOK_SECRET", None)
            else: os.environ["STRIPE_WEBHOOK_SECRET"] = old_webhook

    def test_subscription_price_changes_sync_plan_interval_and_storage(self):
        with portal.app.app_context():
            basic = portal.SubscriptionPlan.query.filter_by(name="Basic").one()
            original_basic = (basic.stripe_monthly_price_id, basic.stripe_annual_price_id, basic.storage_limit_bytes)
            basic.stripe_monthly_price_id = "price_basic_monthly_sync_test"
            basic.storage_limit_bytes = 1024**3
            pro = portal.SubscriptionPlan(name="Portal Upgrade Test", active=True, custom_pricing=False,
                stripe_monthly_price_id="price_pro_monthly_sync_test",
                stripe_annual_price_id="price_pro_annual_sync_test", project_limit=20,
                employee_limit=50, storage_limit_bytes=5 * 1024**3)
            company = portal.Company(name="Portal Sync Test", status="active", storage_limit_bytes=0)
            portal.db.session.add_all([pro, company]); portal.db.session.flush()
            subscription = portal.CompanySubscription(company_id=company.id, plan_id=basic.id, status="active",
                billing_interval="monthly", stripe_subscription_id="sub_portal_sync_test")
            portal.db.session.add(subscription); portal.db.session.commit()
            company_id, subscription_id, pro_id, basic_id = company.id, subscription.id, pro.id, basic.id

        old_key, old_secret = os.environ.get("STRIPE_SECRET_KEY"), os.environ.get("STRIPE_WEBHOOK_SECRET")
        os.environ["STRIPE_SECRET_KEY"], os.environ["STRIPE_WEBHOOK_SECRET"] = "sk_test_sync", "whsec_sync"
        client = portal.app.test_client()

        def send(event_id, created, price_id, interval):
            event = {"id": event_id, "type": "customer.subscription.updated", "created": created,
                     "data": {"object": {"id": "sub_portal_sync_test", "customer": "cus_portal_sync_test",
                         "status": "active", "current_period_end": int(time.time()) + 86400,
                         "items": {"data": [{"price": {"id": price_id,
                             "recurring": {"interval": interval}}}]}}}}
            raw = json.dumps(event).encode()
            timestamp = str(int(time.time()))
            signature = hmac.new(b"whsec_sync", timestamp.encode() + b"." + raw, hashlib.sha256).hexdigest()
            return client.post("/api/billing/stripe-webhook", data=raw,
                headers={"Content-Type": "application/json", "Stripe-Signature": f"t={timestamp},v1={signature}"})

        try:
            now = int(time.time())
            upgraded = send("evt_portal_upgrade_sync", now + 20, "price_pro_annual_sync_test", "year")
            self.assertEqual(upgraded.status_code, 200, upgraded.get_data(as_text=True))
            with portal.app.app_context():
                subscription = portal.db.session.get(portal.CompanySubscription, subscription_id)
                company = portal.db.session.get(portal.Company, company_id)
                self.assertEqual(subscription.plan_id, pro_id)
                self.assertEqual(subscription.billing_interval, "annual")
                self.assertEqual(company.storage_limit_bytes, 5 * 1024**3)
                self.assertIsNotNone(subscription.current_period_end)

            # An older portal event delivered later must not roll the account back.
            stale = send("evt_portal_stale_sync", now + 19, "price_basic_monthly_sync_test", "month")
            self.assertEqual(stale.status_code, 200, stale.get_data(as_text=True))
            with portal.app.app_context():
                self.assertEqual(portal.db.session.get(portal.CompanySubscription, subscription_id).plan_id, pro_id)

            downgraded = send("evt_portal_downgrade_sync", now + 21, "price_basic_monthly_sync_test", "month")
            self.assertEqual(downgraded.status_code, 200, downgraded.get_data(as_text=True))
            with portal.app.app_context():
                subscription = portal.db.session.get(portal.CompanySubscription, subscription_id)
                company = portal.db.session.get(portal.Company, company_id)
                self.assertEqual(subscription.plan_id, basic_id)
                self.assertEqual(subscription.billing_interval, "monthly")
                self.assertEqual(company.storage_limit_bytes, 1024**3)
        finally:
            if old_key is None: os.environ.pop("STRIPE_SECRET_KEY", None)
            else: os.environ["STRIPE_SECRET_KEY"] = old_key
            if old_secret is None: os.environ.pop("STRIPE_WEBHOOK_SECRET", None)
            else: os.environ["STRIPE_WEBHOOK_SECRET"] = old_secret
            with portal.app.app_context():
                for event_id in ("evt_portal_upgrade_sync", "evt_portal_stale_sync", "evt_portal_downgrade_sync"):
                    event = portal.StripeEvent.query.filter_by(event_id=event_id).first()
                    if event: portal.db.session.delete(event)
                subscription = portal.db.session.get(portal.CompanySubscription, subscription_id)
                company = portal.db.session.get(portal.Company, company_id)
                pro = portal.db.session.get(portal.SubscriptionPlan, pro_id)
                if subscription: portal.db.session.delete(subscription)
                if company: portal.db.session.delete(company)
                if pro: portal.db.session.delete(pro)
                basic = portal.db.session.get(portal.SubscriptionPlan, basic_id)
                basic.stripe_monthly_price_id, basic.stripe_annual_price_id, basic.storage_limit_bytes = original_basic
                portal.db.session.commit()

    def test_verified_resubscription_restores_billing_suspended_company(self):
        with portal.app.app_context():
            plan = portal.SubscriptionPlan.query.filter_by(name="Basic").one()
            company = portal.Company(name="Billing Resume Test", status="active", storage_limit_bytes=0)
            portal.db.session.add(company); portal.db.session.flush()
            subscription = portal.CompanySubscription(company_id=company.id, plan_id=plan.id, status="active",
                stripe_subscription_id="sub_billing_resume_test")
            portal.db.session.add(subscription); portal.db.session.commit()
            company_id, subscription_id = company.id, subscription.id

        old_key, old_secret = os.environ.get("STRIPE_SECRET_KEY"), os.environ.get("STRIPE_WEBHOOK_SECRET")
        os.environ["STRIPE_SECRET_KEY"], os.environ["STRIPE_WEBHOOK_SECRET"] = "sk_test_resume", "whsec_resume"
        client = portal.app.test_client()

        def send(event_id, event_type, created, obj):
            raw = json.dumps({"id": event_id, "type": event_type, "created": created,
                              "data": {"object": obj}}).encode()
            timestamp = str(int(time.time()))
            signature = hmac.new(b"whsec_resume", timestamp.encode() + b"." + raw, hashlib.sha256).hexdigest()
            return client.post("/api/billing/stripe-webhook", data=raw,
                headers={"Content-Type": "application/json", "Stripe-Signature": f"t={timestamp},v1={signature}"})

        try:
            now = int(time.time())
            canceled = send("evt_billing_resume_cancel", "customer.subscription.deleted", now + 30,
                            {"id": "sub_billing_resume_test", "status": "canceled",
                             "current_period_end": now - 10})
            self.assertEqual(canceled.status_code, 200, canceled.get_data(as_text=True))
            with portal.app.app_context():
                self.assertEqual(portal.db.session.get(portal.Company, company_id).status, "billing_suspended")

            renewed = send("evt_billing_resume_paid", "customer.subscription.updated", now + 31,
                           {"id": "sub_billing_resume_test", "status": "active",
                            "current_period_end": now + 86400})
            self.assertEqual(renewed.status_code, 200, renewed.get_data(as_text=True))
            with portal.app.app_context():
                company = portal.db.session.get(portal.Company, company_id)
                subscription = portal.db.session.get(portal.CompanySubscription, subscription_id)
                self.assertEqual(company.status, "active")
                self.assertEqual(subscription.status, "active")
        finally:
            if old_key is None: os.environ.pop("STRIPE_SECRET_KEY", None)
            else: os.environ["STRIPE_SECRET_KEY"] = old_key
            if old_secret is None: os.environ.pop("STRIPE_WEBHOOK_SECRET", None)
            else: os.environ["STRIPE_WEBHOOK_SECRET"] = old_secret
            with portal.app.app_context():
                for event_id in ("evt_billing_resume_cancel", "evt_billing_resume_paid"):
                    event = portal.StripeEvent.query.filter_by(event_id=event_id).first()
                    if event: portal.db.session.delete(event)
                subscription = portal.db.session.get(portal.CompanySubscription, subscription_id)
                company = portal.db.session.get(portal.Company, company_id)
                if subscription: portal.db.session.delete(subscription)
                if company: portal.db.session.delete(company)
                portal.db.session.commit()

    def test_scheduled_cancellation_keeps_access_until_paid_through_and_preserves_files(self):
        with portal.app.app_context():
            plan = portal.SubscriptionPlan.query.filter_by(name="Basic").one()
            company = portal.Company(name="Scheduled Cancellation Test", status="active", storage_limit_bytes=0)
            user = portal.User(username="scheduled-cancel@example.test", email="scheduled-cancel@example.test",
                               name="Scheduled Cancel", active=True, is_admin=True, email_verified=True)
            user.set_password("scheduled-cancel-password")
            portal.db.session.add_all([company, user]); portal.db.session.flush()
            membership = portal.CompanyMembership(company_id=company.id, user_id=user.id,
                                                  role="company_admin", status="active")
            flight = portal.Flight(company_id=company.id, flight_id="SCHEDULED-CANCEL-FLIGHT",
                date=date(2026, 10, 19), direction="W-E", title="Retain after cancellation",
                filename="scheduled-cancel.mp4", original_filename="scheduled-cancel.mp4",
                uploaded_by=user.id, project="Cancellation project")
            subscription = portal.CompanySubscription(company_id=company.id, plan_id=plan.id, status="active",
                stripe_subscription_id="sub_scheduled_cancel_test")
            portal.db.session.add_all([membership, flight, subscription]); portal.db.session.commit()
            company_id, user_id, flight_id, subscription_id = company.id, user.id, flight.id, subscription.id

        old_key, old_secret = os.environ.get("STRIPE_SECRET_KEY"), os.environ.get("STRIPE_WEBHOOK_SECRET")
        os.environ["STRIPE_SECRET_KEY"], os.environ["STRIPE_WEBHOOK_SECRET"] = "sk_test_schedule", "whsec_schedule"
        client = portal.app.test_client()
        with client.session_transaction() as state:
            state["_user_id"] = str(user_id); state["_fresh"] = True

        def send(event_id, event_type, created, obj):
            raw = json.dumps({"id": event_id, "type": event_type, "created": created,
                              "data": {"object": obj}}).encode()
            timestamp = str(int(time.time()))
            signature = hmac.new(b"whsec_schedule", timestamp.encode() + b"." + raw, hashlib.sha256).hexdigest()
            return client.post("/api/billing/stripe-webhook", data=raw,
                headers={"Content-Type": "application/json", "Stripe-Signature": f"t={timestamp},v1={signature}"})

        try:
            now = int(time.time())
            future_end = now + 86400
            scheduled = send("evt_scheduled_cancel", "customer.subscription.updated", now + 1,
                {"id": "sub_scheduled_cancel_test", "status": "active", "cancel_at_period_end": True,
                 "current_period_end": future_end})
            self.assertEqual(scheduled.status_code, 200, scheduled.get_data(as_text=True))
            dashboard = client.get("/dashboard")
            self.assertEqual(dashboard.status_code, 200)
            self.assertIn(b"Canceling", dashboard.data)
            self.assertIn(b"Access through", dashboard.data)
            with portal.app.app_context():
                self.assertEqual(portal.db.session.get(portal.Company, company_id).status, "active")
                subscription = portal.db.session.get(portal.CompanySubscription, subscription_id)
                self.assertEqual(subscription.status, "active")
                self.assertTrue(subscription.cancel_at_period_end)
                self.assertEqual(subscription.current_period_end, portal.datetime.utcfromtimestamp(future_end))

            ended = send("evt_scheduled_cancel_end", "customer.subscription.deleted", now + 2,
                {"id": "sub_scheduled_cancel_test", "status": "canceled", "current_period_end": now - 1})
            self.assertEqual(ended.status_code, 200, ended.get_data(as_text=True))
            denied = client.get("/dashboard")
            self.assertEqual(denied.status_code, 302)
            self.assertIn("/account/retrieve", denied.headers["Location"])
            with portal.app.app_context():
                self.assertEqual(portal.db.session.get(portal.Company, company_id).status, "billing_suspended")
                self.assertIsNotNone(portal.db.session.get(portal.Flight, flight_id))
        finally:
            if old_key is None: os.environ.pop("STRIPE_SECRET_KEY", None)
            else: os.environ["STRIPE_SECRET_KEY"] = old_key
            if old_secret is None: os.environ.pop("STRIPE_WEBHOOK_SECRET", None)
            else: os.environ["STRIPE_WEBHOOK_SECRET"] = old_secret
            with portal.app.app_context():
                for event_id in ("evt_scheduled_cancel", "evt_scheduled_cancel_end"):
                    event = portal.StripeEvent.query.filter_by(event_id=event_id).first()
                    if event: portal.db.session.delete(event)
                flight = portal.db.session.get(portal.Flight, flight_id)
                membership = portal.CompanyMembership.query.filter_by(company_id=company_id).first()
                subscription = portal.db.session.get(portal.CompanySubscription, subscription_id)
                company = portal.db.session.get(portal.Company, company_id)
                user = portal.db.session.get(portal.User, user_id)
                for row in (flight, membership, subscription, company, user):
                    if row: portal.db.session.delete(row)
                portal.db.session.commit()

    def test_annual_refund_is_reviewed_and_never_automatically_cancels_subscription(self):
        with portal.app.app_context():
            plan = portal.SubscriptionPlan.query.filter_by(name="Basic").one()
            company = portal.Company(name="Annual Refund Review Test", status="active")
            user = portal.User(username="annual-review@example.test", email="annual-review@example.test",
                               name="Annual Review", active=True, is_admin=True, email_verified=True)
            owner = portal.User(username="annual-review-owner", name="Review Owner", active=True,
                                is_admin=True, platform_owner=True)
            user.set_password("annual-review-password-123")
            owner.set_password("annual-review-owner-password-123")
            portal.db.session.add_all([company, user, owner]); portal.db.session.flush()
            portal.db.session.add(portal.CompanyMembership(company_id=company.id, user_id=user.id,
                role="company_admin", status="active"))
            portal.db.session.add(portal.CompanyMembership(company_id=company.id, user_id=owner.id,
                role="employee", status="active"))
            subscription = portal.CompanySubscription(company_id=company.id, plan_id=plan.id,
                status="active", billing_interval="annual", custom_amount_cents=120000,
                stripe_subscription_id="sub_annual_review", current_period_start=portal.now_utc(),
                current_period_end=portal.now_utc() + timedelta(days=300))
            flight = portal.Flight(company_id=company.id, flight_id="ANNUAL-REVIEW-FLIGHT",
                date=date(2026, 10, 19), direction="W-E", title="Keep this project data",
                filename="annual-review.mp4", original_filename="annual-review.mp4",
                uploaded_by=user.id, project="Annual review project", file_size=42)
            portal.db.session.add_all([subscription, flight]); portal.db.session.commit()
            company_id, user_id, owner_id = company.id, user.id, owner.id
            subscription_id, flight_id = subscription.id, flight.id

        client = portal.app.test_client()
        with client.session_transaction() as state:
            state["_user_id"] = str(user_id); state["_fresh"] = True
        invoice_details = {"id": "in_annual_review", "amount_paid": 120000,
            "payment_intent": {"id": "pi_annual_review"},
            "lines": {"data": [{"period": {"start": 1792454400, "end": 1818374400}}]}}
        with patch.dict(portal.os.environ, {"STRIPE_SECRET_KEY": "sk_test_annual_review"}), \
                patch.object(portal, "stripe_request", return_value={"latest_invoice": invoice_details}) as customer_stripe:
            page = client.get("/account/billing/refund-request")
            self.assertEqual(page.status_code, 200)
            refund_csrf = re.search(rb'name="_csrf" value="([^"]+)"', page.data).group(1).decode()
            submitted = client.post("/account/billing/refund-request", data={
                "_csrf": refund_csrf, "reason": "Project completed early",
                "comments": "Please review the unused annual period."})
        self.assertEqual(submitted.status_code, 302)
        self.assertEqual(customer_stripe.call_count, 1)
        self.assertEqual(customer_stripe.call_args.args[0], "GET")
        with portal.app.app_context():
            review = portal.AnnualRefundRequest.query.filter_by(company_id=company_id).one()
            refund_id, idempotency_key = review.id, review.idempotency_key
            self.assertEqual(review.status, "Submitted")
            self.assertEqual(review.original_amount_cents, 120000)
            self.assertEqual(review.stripe_payment_intent_id, "pi_annual_review")
            subscription = portal.db.session.get(portal.CompanySubscription, subscription_id)
            self.assertEqual(subscription.status, "active")
            self.assertFalse(subscription.cancel_at_period_end)

        owner_client = portal.app.test_client()
        owner_login_page = owner_client.get("/login")
        owner_login_csrf = re.search(rb'name="_csrf" value="([^"]+)"', owner_login_page.data).group(1).decode()
        owner_login = owner_client.post("/login", data={"_csrf": owner_login_csrf,
            "username": "annual-review-owner", "password": "annual-review-owner-password-123"})
        self.assertEqual(owner_login.status_code, 302)
        owner_page = owner_client.get("/owner")
        self.assertEqual(owner_page.status_code, 200, owner_page.headers.get("Location"))
        with owner_client.session_transaction() as state:
            owner_csrf = state["_csrf"]
        with patch.object(portal, "stripe_request", return_value={
                "id": "re_annual_review", "status": "succeeded", "amount": 30000,
                "created": int(time.time())}) as refund_stripe:
            decision = owner_client.post(f"/owner/refunds/{refund_id}", data={
                "_csrf": owner_csrf,
                "action": "approve_partial", "approved_amount_cents": "30000",
                "decision_explanation": "Approve the unused period after manual review.",
                "agreed_termination_date": ""})
        self.assertEqual(decision.status_code, 302)
        refund_stripe.assert_called_once()
        self.assertEqual(refund_stripe.call_args.args[:2], ("POST", "refunds"))
        self.assertEqual(refund_stripe.call_args.kwargs["idempotency_key"], idempotency_key)
        with portal.app.app_context():
            review = portal.db.session.get(portal.AnnualRefundRequest, refund_id)
            subscription = portal.db.session.get(portal.CompanySubscription, subscription_id)
            company = portal.db.session.get(portal.Company, company_id)
            self.assertEqual(review.status, "Completed")
            self.assertEqual(review.approved_amount_cents, 30000)
            self.assertEqual(subscription.status, "active")
            self.assertFalse(subscription.cancel_at_period_end)
            self.assertEqual(company.status, "active")
            self.assertIsNotNone(portal.db.session.get(portal.Flight, flight_id))
            portal.db.session.delete(review)
            portal.db.session.delete(portal.db.session.get(portal.Flight, flight_id))
            portal.db.session.delete(subscription)
            portal.CompanyMembership.query.filter_by(company_id=company_id).delete()
            portal.db.session.delete(company)
            portal.db.session.delete(portal.db.session.get(portal.User, user_id))
            portal.db.session.delete(portal.db.session.get(portal.User, owner_id))
            portal.db.session.commit()


if __name__ == "__main__":
    unittest.main()

