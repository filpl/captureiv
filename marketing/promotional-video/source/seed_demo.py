"""Seed a LOCAL Capture IV database with the sample project used in the promo recording.

Uses the app's own models for the company/flight rows (as `flask seed-public-demo` does) and the
app's real HTTP endpoints (Flask test client) for every walkthrough, scan, photo and media upload,
so each file goes through the same validation and processing as a user upload.

Usage (from a checkout of the app, with DATABASE_URL pointing at a scratch SQLite file):
    python seed_demo.py <data_dir> <site_photos_dir>
Never run against production.
"""
import json
import os
import sys
from datetime import date, datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path

assert "sqlite" in os.environ.get("DATABASE_URL", ""), "Local SQLite only"
DATA, PHOTOS = Path(sys.argv[1]), Path(sys.argv[2])
sys.path.insert(0, os.getcwd())
import app as portal  # noqa: E402

portal.app.config.update(SCAN_CONVERT_SYNC=True)
db = portal.db
COMPANY, PROJECT = "Harbor Construction Group", "Harbor Street Offices"
ADMIN_EMAIL, ADMIN_PASSWORD = "jordan@harbor.example", "Promo-Recording-2026"
CENTER = (40.27440, -76.88710)
HALF_LAT, HALF_LNG = 0.00118, 0.00210   # ~260 m x 360 m around the site
SOUTH, NORTH = CENTER[0] - HALF_LAT, CENTER[0] + HALF_LAT
WEST, EAST = CENTER[1] - HALF_LNG, CENTER[1] + HALF_LNG
FLIGHT_DATES = (date(2026, 11, 6), date(2026, 11, 20), date(2026, 12, 4))
ROUTES = (  # name, label, direction, code, clip, points (image fractions)
    ("North elevation sweep", "N1", "West → East", "W-E", "clip-north.mp4",
     [(0.18, 0.22), (0.40, 0.18), (0.62, 0.20), (0.84, 0.24)]),
    ("Overhead progress orbit", "O2", "Custom path", "Custom", "clip-overhead.mp4",
     [(0.36, 0.36), (0.64, 0.34), (0.70, 0.64), (0.40, 0.70), (0.30, 0.50), (0.36, 0.36)]),
    ("East façade pass", "E3", "South → North", "S-N", "clip-westeast.mp4",
     [(0.86, 0.82), (0.88, 0.58), (0.86, 0.34)]),
)
UTILITIES = (
    ("electric", "Primary 13.2 kV · underground", [(0.04, 0.12), (0.62, 0.12), (0.96, 0.18), (0.96, 0.9)]),
    ("water", "Water main · 8\" DI", [(0.02, 0.76), (0.30, 0.76), (0.30, 0.88), (0.98, 0.88)]),
    ("sewer", "Sanitary sewer · 10\" PVC", [(0.08, 0.95), (0.55, 0.95), (0.98, 0.97)]),
    ("gas", "Gas service · 2\" PE", [(0.07, 0.04), (0.07, 0.45), (0.20, 0.52)]),
    ("telecom", "Fibre / telecom duct", [(0.25, 0.26), (0.92, 0.26)]),
    ("storm", "Storm drain · 12\" RCP", [(0.16, 0.15), (0.16, 0.90)]),
)
to_latlng = lambda x, y: [round(NORTH - y * (NORTH - SOUTH), 6), round(WEST + x * (EAST - WEST), 6)]


def ok(response, what):
    if response.status_code >= 400:
        raise SystemExit(f"{what} failed: {response.status_code} {response.get_data(as_text=True)[:400]}")
    return response


with portal.app.app_context():
    portal.init_db()
    if portal.Company.query.filter_by(name=COMPANY).first():
        raise SystemExit("Already seeded")
    plan = portal.SubscriptionPlan(name="Promo Professional", monthly_amount_cents=0, project_limit=50,
                                   employee_limit=50, storage_limit_bytes=50 * 1024 ** 3, active=False,
                                   custom_pricing=True,
                                   features_json=json.dumps(list(portal.DEFAULT_PLAN_FEATURES)))
    company = portal.Company(name=COMPANY, status="active", storage_limit_bytes=50 * 1024 ** 3,
                             service_drone=True, service_walkthrough=True)
    admin = portal.User(username=ADMIN_EMAIL, email=ADMIN_EMAIL, name="Jordan Lee", is_admin=True,
                        active=True, email_verified=True)
    admin.set_password(ADMIN_PASSWORD)
    db.session.add_all([plan, company, admin]); db.session.flush()
    db.session.add_all([
        portal.CompanyMembership(company_id=company.id, user_id=admin.id, role="company_admin", status="active"),
        portal.CompanySubscription(company_id=company.id, plan_id=plan.id, status="active",
                                   billing_interval="annual", current_period_start=portal.now_utc(),
                                   current_period_end=portal.now_utc() + timedelta(days=300)),
    ])
    db.session.commit()
    cid, uid = company.id, admin.id

    # --- drone flights, site image, routes, utilities (same shape as seed-public-demo)
    store = lambda path, original: portal._store_public_demo_file(cid, path, original)
    filename, size, _ = store(PHOTOS / "construction-aerial.jpg", "harbor-street-orthomosaic.jpg")
    db.session.add(portal.ProjectSiteMap(company_id=cid, project=PROJECT, filename=filename,
                                         original_filename="harbor-street-orthomosaic.jpg", file_size=size))
    db.session.add(portal.ProjectSiteSetup(company_id=cid, project=PROJECT, module="image", center_lat=CENTER[0],
                                           center_lng=CENTER[1], zoom=17, locked=True,
                                           address="Harbor Street, Harrisburg, PA",
                                           boundary_name="Harbor Street Offices site",
                                           boundary_json=json.dumps([to_latlng(x, y) for x, y in
                                                                     ((0.1, 0.08), (0.92, 0.08), (0.94, 0.92), (0.08, 0.92))]),
                                           image_bounds_json=json.dumps([[SOUTH, WEST], [NORTH, EAST]])))
    for flown in FLIGHT_DATES:
        for name, label, direction, code, clip, points in ROUTES:
            original = f"{Path(clip).stem.replace('clip-', '')}-{flown:%Y%m%d}.mp4"
            filename, size, checksum = store(DATA / clip, original)
            flight = portal.Flight(company_id=cid, flight_id=f"HSO-{flown:%Y%m%d}-{label}", date=flown, direction=code,
                                   title=name, filename=filename, original_filename=original, file_size=size,
                                   uploaded_by=uid, project=PROJECT, area="Harbor Street Offices",
                                   tags=json.dumps(["Progress", f"Week {flown.isocalendar()[1]}"]),
                                   checksum_sha256=checksum, status="ready", duration="0:08",
                                   drone="DJI Mavic 3 Enterprise", pilot="Jordan Lee")
            db.session.add(flight); db.session.flush()
            db.session.add(portal.ProjectFlightPath(company_id=cid, project=PROJECT, date=flown, name=name, label=label,
                                                    direction=direction, flight_id=flight.id,
                                                    points=json.dumps([to_latlng(x, y) for x, y in points])))
    for kind, label, points in UTILITIES:
        db.session.add(portal.ProjectUtilityLine(company_id=cid, project=PROJECT, utility_type=kind, label=label,
                                                 points=json.dumps([to_latlng(x, y) for x, y in points])))
    db.session.add(portal.ProjectAccess(company_id=cid, project=PROJECT, code="HSO4", access_mode="code",
                                        access_keyword="harbor-preview", allow_overview=True, allow_media=True,
                                        allow_flight_scans=True, allow_walkthrough=True, allow_documents=False,
                                        client_emails="owner@harbor-client.example"))
    db.session.add(portal.ProjectAssignment(company_id=cid, user_id=uid, project=PROJECT))
    db.session.commit()

client = portal.app.test_client()
with client.session_transaction() as state:
    state["_user_id"] = str(uid); state["_fresh"] = True; state["_csrf"] = "promo-csrf"
H = {"X-CSRF-Token": "promo-csrf"}
post = lambda path, headers=None, **kw: client.post(path, headers={**H, **(headers or {})}, **kw)
form = lambda **kw: {"_csrf": "promo-csrf", **kw}

# --- site walkthrough: Level 1 drawing, 3D model, two capture walks with 360° images
sheet = ok(post("/walkthrough/api/sheets", content_type="multipart/form-data", data={
    "project": PROJECT, "floor": "Level 1", "name": "A-101 Floor plan",
    "file": (open(DATA / "A-101-level-1-floor-plan.png", "rb"), "A-101-level-1-floor-plan.png")}), "sheet").json["id"]
model = ok(post("/walkthrough/api/models", content_type="multipart/form-data", data={
    "project": PROJECT, "floor": "", "name": "Building model · structure + MEP",
    "file": (open(DATA / "harbor-street-offices.glb", "rb"), "harbor-street-offices.glb")}), "model").json["id"]
# drawing geometry (see gen_assets.floor_plan): 60 px/m, 260 px margin, image 4180 x 1999
IMG_W, IMG_H = 48 * 60 + 1300 + 1, 24 * 60 + 560
fx = lambda m: (260 + m * 60) / IMG_W
fy = lambda m: (260 + m * 60) / IMG_H
walks = [
    ("Framing progress walk", "2026-11-13", "#f59e0b",
     [(3, 7.2, "Lobby entry"), (10, 7.6, "Lobby 101"), (16.8, 11.2, "Corridor west"), (24, 7.4, "Open office"),
      (32.8, 11.2, "Corridor east"), (40, 7.6, "Tenant 103"), (42, 21, "Unit 106")]),
    ("Drywall progress walk", "2026-12-04", "#3b82f6",
     [(3, 6.4, "Lobby entry"), (8, 6.6, "Lobby 101"), (20, 6.6, "Open office west"), (35, 6.6, "Tenant 103"),
      (22, 11.6, "Corridor"), (44, 20.6, "Unit 106")]),
]
for name, day, color, points in walks:
    sid = ok(post("/walkthrough/api/sessions", json={"sheet_id": sheet, "date": day, "color": color, "name": name}),
             "session").json["id"]
    for i, (x, y, label) in enumerate(points):
        pid = ok(post("/walkthrough/api/points", json={"session_id": sid, "x": fx(x), "y": fy(y), "label": label}),
                 "point").json["id"]
        # place the point in the 3D model too (model is Y-up, x east, z south, metres)
        ok(post(f"/walkthrough/api/points/{pid}", json={"model_id": model, "m": [x, 1.6, y]}), "3d point")
        pano = DATA / f"pano-{(i % 5) + 1}.jpg"
        ok(post(f"/walkthrough/api/points/{pid}/media", content_type="multipart/form-data",
                data={"kind": "pano", "captured_at": f"{day}T10:{10 + i:02d}:00",
                      "files": [(open(pano, "rb"), f"360-{label.lower().replace(' ', '-')}.jpg")]}), "pano")
        if i in (1, 3):
            photo = PHOTOS / ("service-walkthrough.jpg" if i == 1 else "service-photo.jpg")
            ok(post(f"/walkthrough/api/points/{pid}/media", content_type="multipart/form-data",
                    data={"kind": "auto", "files": [(open(photo, "rb"), f"photo-{label.lower().replace(' ', '-')}.jpg")]}),
               "photo")

# --- laser scan (converted synchronously: web point cloud, map overlay, thumbnail)
ok(post("/admin/projects/scans/upload", content_type="multipart/form-data", data=form(
    project=PROJECT, date="2026-12-04", name="Level 1-4 structure scan",
    file=(open(DATA / "harbor-street-scan.las", "rb"), "harbor-street-scan.las"))), "scan")

# --- mapped progress photos
ok(post("/admin/projects/photo-reference", content_type="multipart/form-data", data=form(
    project=PROJECT, photo_reference=(open(PHOTOS / "service-drone-aerial.jpg", "rb"), "site-reference.jpg"))), "photo ref")
pins = [("p_tower_crane_core01", 620, 150, "Core walls · Level 4", "North block"),
        ("p_east_facade_glaz02", 790, 300, "East façade glazing", "North block"),
        ("p_laydown_yard_mat03", 300, 470, "Laydown yard · rebar", "Site logistics"),
        ("p_level2_slab_pour04", 470, 260, "Level 2 slab pour", "North block")]
areas = [{"label": "North block", "points": [[420, 90], [900, 90], [900, 400], [420, 400]]},
         {"label": "Site logistics", "points": [[120, 400], [520, 400], [520, 600], [120, 600]]}]
ok(post("/admin/projects/photo-annotations", json={"project": PROJECT, "annotations": {
    "areas": areas, "pins": [{"id": i, "x": x, "y": y, "label": l, "area": a} for i, x, y, l, a in pins]}}), "pins")
pin_photos = {"p_tower_crane_core01": ["client-progress.jpg", "service-drone.jpg"],
              "p_east_facade_glaz02": ["client-team-real.jpg"],
              "p_laydown_yard_mat03": ["hero-workers.jpg"],
              "p_level2_slab_pour04": ["client-team-outside.jpg", "service-video.jpg"]}
for pin_id, files in pin_photos.items():
    ok(post("/admin/projects/photo-pin-photos", content_type="multipart/form-data", data=form(
        project=PROJECT, pin_id=pin_id, photos=[(open(PHOTOS / f, "rb"), f) for f in files])), "pin photos")

# --- media library videos
for clip, title, tags in (("clip-progress.mp4", "Level 2 deck walk", "Progress, Week 49"),
                          ("clip-crew.mp4", "Crew safety briefing", "Safety, Week 49"),
                          ("clip-north.mp4", "North elevation sweep", "Drone, Facade, Week 49"),
                          ("clip-overhead.mp4", "Overhead progress orbit", "Drone, Progress, Week 47")):
    ok(post("/media/upload", content_type="multipart/form-data", headers={"Accept": "application/json"},
            data=form(project=PROJECT, title=title, tags=tags, file=(open(DATA / clip, "rb"), clip))), "media")

with portal.app.app_context():
    access = portal.ProjectAccess.query.filter_by(company_id=cid, project=PROJECT).one()
    scan = portal.ProjectScan.query.filter_by(company_id=cid).one()
    print(json.dumps({"share_token": access.share_token, "code": access.code, "keyword": access.access_keyword,
                      "scan_status": scan.status, "scan_error": scan.error, "scan_id": scan.id,
                      "sheet": sheet, "model": model}))
