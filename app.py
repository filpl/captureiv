import os
import re
import json
import secrets
import hashlib
import mimetypes
import math
import sys
import time
import posixpath
from contextlib import contextmanager
from datetime import datetime, date, timedelta
from io import BytesIO
from functools import wraps
from types import SimpleNamespace
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit
from uuid import uuid4
from urllib.request import Request as URLRequest, urlopen
from urllib.error import HTTPError, URLError
import hmac
import smtplib
import click
from email.message import EmailMessage
from email.utils import make_msgid

from flask import (
    Flask, render_template, request, redirect, url_for, flash,
    send_from_directory, abort, session, jsonify, make_response, g, has_request_context, Response
)
from flask_sqlalchemy import SQLAlchemy
from flask_login import (
    LoginManager, UserMixin, login_user, logout_user, login_required,
    current_user
)
from sqlalchemy import inspect, text, or_, func, event, select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import with_loader_criteria, Session
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
from werkzeug.middleware.proxy_fix import ProxyFix
from storage import R2Storage, R2_FILENAME_PREFIX, cloud_storage_enabled, is_r2_filename, r2_object_key

BASE_DIR = Path(__file__).resolve().parent
INSTANCE_DIR = BASE_DIR / "instance"
UPLOAD_DIR = BASE_DIR / "static" / "uploads"
INSTANCE_DIR.mkdir(parents=True, exist_ok=True)
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

def load_secret_key():
    configured = os.environ.get("SECRET_KEY")
    if configured:
        return configured
    if os.environ.get("APP_ENV", "development").strip().lower() == "production":
        raise RuntimeError("Production requires a strong SECRET_KEY supplied through the environment.")
    key_file = INSTANCE_DIR / ".session-key"
    try:
        return key_file.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        key = secrets.token_hex(32)
        key_file.write_text(key, encoding="utf-8")
        key_file.chmod(0o600)
        return key


def normalize_database_url(value):
    """Normalize common managed-PostgreSQL URLs to the declared psycopg 3 driver."""
    if value.startswith("postgres://"):
        value = "postgresql://" + value[len("postgres://"):]
    if value.startswith("postgresql://"):
        value = "postgresql+psycopg://" + value[len("postgresql://"):]
    return value


def validate_production_configuration(app_env, database_url, secret_key, *, storage_backend=None,
                                     r2_configured=None, smtp_configured=None, stripe_key=None,
                                     stripe_webhook_configured=None, public_app_url=None,
                                     billing_terms_approved=None, data_retention_policy_approved=None):
    if (app_env or "development").strip().lower() != "production":
        return
    if (not secret_key or len(secret_key) < 32
            or secret_key.strip().lower() in {"replace-with-a-long-random-value", "changeme", "secret"}):
        raise RuntimeError("Production requires a strong SECRET_KEY of at least 32 characters.")
    public_app_url = os.environ.get("PUBLIC_APP_URL", "") if public_app_url is None else public_app_url
    public_url = urlsplit(public_app_url)
    if (public_url.scheme != "https" or not public_url.hostname or public_url.username
            or public_url.password or public_url.path not in {"", "/"}
            or public_url.query or public_url.fragment):
        raise RuntimeError("Production requires PUBLIC_APP_URL set to the platform's HTTPS origin.")
    if database_url.strip().lower().startswith("sqlite:"):
        raise RuntimeError("Production requires a managed database URL; SQLite is for local development only.")
    storage_backend = storage_backend or os.environ.get("STORAGE_BACKEND", "local")
    if storage_backend.strip().lower() != "r2":
        raise RuntimeError("Production requires private R2 storage; local disk is for development only.")
    if r2_configured is None:
        r2_configured = bool(
            os.environ.get("R2_BUCKET_NAME", "").strip()
            and os.environ.get("R2_ACCESS_KEY_ID", "").strip()
            and os.environ.get("R2_SECRET_ACCESS_KEY", "").strip()
            and (os.environ.get("R2_ENDPOINT_URL", "").strip()
                 or os.environ.get("R2_ACCOUNT_ID", "").strip())
        )
    if not r2_configured:
        raise RuntimeError("Production requires private R2 bucket credentials and endpoint configuration.")
    if smtp_configured is None:
        smtp_configured = bool(os.environ.get("SMTP_HOST", "").strip())
    if not smtp_configured:
        raise RuntimeError("Production requires SMTP configuration for verification and account recovery email.")
    stripe_key = os.environ.get("STRIPE_SECRET_KEY", "") if stripe_key is None else stripe_key
    if not stripe_key.startswith(("sk_live_", "rk_live_")):
        raise RuntimeError("Production requires live-mode Stripe credentials; test keys are not accepted.")
    if stripe_webhook_configured is None:
        stripe_webhook_configured = bool(os.environ.get("STRIPE_WEBHOOK_SECRET", "").strip())
    if not stripe_webhook_configured:
        raise RuntimeError("Production requires the Stripe live webhook signing secret.")
    billing_terms_approved = (os.environ.get("BILLING_TERMS_APPROVED", "0") == "1"
                              if billing_terms_approved is None else billing_terms_approved)
    data_retention_policy_approved = (
        os.environ.get("DATA_RETENTION_POLICY_APPROVED", "0") == "1"
        if data_retention_policy_approved is None else data_retention_policy_approved)
    if not billing_terms_approved:
        raise RuntimeError("Production requires owner approval of customer billing and refund terms.")
    if not data_retention_policy_approved:
        raise RuntimeError("Production requires owner approval of the data-retention policy.")


app = Flask(__name__)
app_env = os.environ.get("APP_ENV", "development").strip().lower()
database_url = os.environ.get("DATABASE_URL", "").strip() or ("sqlite:///" + str(INSTANCE_DIR / "drone_portal.db"))
database_url = normalize_database_url(database_url)
secret_key = load_secret_key()
validate_production_configuration(app_env, database_url, secret_key)
secure_cookies = app_env == "production" or os.environ.get("SESSION_COOKIE_SECURE", "0") == "1"
try:
    trusted_proxy_count = int(os.environ.get("TRUSTED_PROXY_COUNT", "1"))
except ValueError as exc:
    if app_env == "production":
        raise RuntimeError("TRUSTED_PROXY_COUNT must be an integer from 1 to 5.") from exc
    trusted_proxy_count = 1
if app_env == "production" and not 1 <= trusted_proxy_count <= 5:
    raise RuntimeError("Production TRUSTED_PROXY_COUNT must be an integer from 1 to 5.")
app.config.update(
    APP_ENV=app_env,
    TRUSTED_PROXY_COUNT=trusted_proxy_count,
    PUBLIC_APP_URL=os.environ.get("PUBLIC_APP_URL", "").strip().rstrip("/"),
    SECRET_KEY=secret_key,
    SQLALCHEMY_DATABASE_URI=database_url,
    SQLALCHEMY_TRACK_MODIFICATIONS=False,
    SQLALCHEMY_ENGINE_OPTIONS={"pool_pre_ping": True},
    MAX_CONTENT_LENGTH=int(os.environ.get("MAX_CONTENT_LENGTH", 8 * 1024 * 1024 * 1024)),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=secure_cookies,
    REMEMBER_COOKIE_HTTPONLY=True,
    REMEMBER_COOKIE_SAMESITE="Lax",
    REMEMBER_COOKIE_SECURE=secure_cookies,
    MARKETING_SITE_URL=os.environ.get("MARKETING_SITE_URL", "https://captureiv.com").strip().rstrip("/"),
    # Public media links are served from their own host (e.g. https://view.captureiv.com)
    # so viewers never share cookies or pages with the platform. Empty = same host.
    VIEWER_BASE_URL=os.environ.get("VIEWER_BASE_URL", "").strip().rstrip("/"),
    GOOGLE_MAPS_API_KEY=os.environ.get("GOOGLE_MAPS_API_KEY", "").strip(),
)
if app_env == "production":
    # Production must be reached through the configured reverse proxy. This
    # restores the client address for rate limiting and HTTPS for request URLs.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=trusted_proxy_count, x_proto=1)
ENTERPRISE_INQUIRY_EMAIL = os.environ.get("ENTERPRISE_INQUIRY_EMAIL", "").strip()
STRIPE_API_VERSION = "2026-09-30.endive"
BILLING_TERMS_VERSION = "2026-10-25"
# Bumped when the published /legal pages were first added to the app.
ACCOUNT_TERMS_VERSION = "2026-11-03"
PRIVACY_NOTICE_VERSION = "2026-11-03"


def stripe_api_key_is_valid(key=None, environment=None):
    """Allow Stripe test keys outside production and live keys only in production."""
    key = os.environ.get("STRIPE_SECRET_KEY", "") if key is None else key
    environment = app.config.get("APP_ENV", "development") if environment is None else environment
    expected_prefix = (("sk_live_", "rk_live_") if str(environment).strip().lower() == "production"
                       else ("sk_test_", "rk_test_"))
    return bool(key and key.startswith(expected_prefix))


def absolute_app_url(endpoint, **values):
    path = url_for(endpoint, **values)
    if app.config.get("APP_ENV") == "production":
        return app.config["PUBLIC_APP_URL"] + path
    return request.url_root.rstrip("/") + path

# Change these in production through environment variables.
app.config["MAX_TAGS"] = 30
app.config["MAX_TAG_LENGTH"] = 40
app.config["MAX_SEARCH_LENGTH"] = 120

DB = SQLAlchemy(app)
db = DB  # backwards-compatible alias
login_manager = LoginManager(app)
login_manager.login_view = "login"
login_manager.login_message = "Please sign in to continue."

ALLOWED_VIDEO = {"mp4", "mov", "m4v", "webm", "avi"}
ALLOWED_DOCS = {"pdf", "jpg", "jpeg", "png", "csv", "xlsx", "docx", "txt", "zip"}
DIRECTIONS = ["W-E", "S-N", "SW-N", "SW-E", "E-SW", "N-S", "E-W", "NW-SE", "NE-SW", "Custom"]
# Site capture routes use spelled-out directions; videos uploaded for a route store the short code.
ROUTE_DIRECTION_CODES = {"North → South": "N-S", "South → North": "S-N", "Northwest → Southeast": "NW-SE",
                         "Northeast → Southwest": "NE-SW", "East → West": "E-W", "West → East": "W-E",
                         "Custom path": "Custom"}


def normalize_direction(value):
    value = str(value or "").strip()
    return ROUTE_DIRECTION_CODES.get(value, value)


DIRECTION_LABELS = {"W-E": "West → East", "E-W": "East → West", "S-N": "South → North", "N-S": "North → South",
                    "SW-N": "Southwest → North", "SW-E": "Southwest → East", "E-SW": "East → Southwest",
                    "NW-SE": "Northwest → Southeast", "NE-SW": "Northeast → Southwest", "Custom": "Custom path"}
MAP_DIRECTIONS = ["N", "NE", "E", "SE", "S", "SW", "W", "NW"]


def now_utc():
    return datetime.utcnow()


class SchemaMigration(db.Model):
    """Database revision ledger; revisions are appended and never rewritten."""
    __tablename__ = "schema_migration"
    revision = db.Column(db.String(100), primary_key=True)
    applied_at = db.Column(db.DateTime, default=now_utc, nullable=False)


CURRENT_SCHEMA_REVISION = "0001_saas_foundation"
ENTERPRISE_SCHEMA_REVISION = "0002_enterprise_provisioning"
VIEWER_ACCESS_SCHEMA_REVISION = "0003_viewer_access_lifecycle"
RATE_LIMIT_INDEX_SCHEMA_REVISION = "0004_rate_limit_lookup_index"
R2_UPLOAD_SCHEMA_REVISION = "0005_r2_upload_sessions"
SHARE_TOKEN_SCHEMA_REVISION = "0006_opaque_viewer_share_links"
PAST_DUE_SCHEMA_REVISION = "0007_billing_grace_period_start"
STORAGE_RESERVATION_SCHEMA_REVISION = "0008_local_upload_quota_reservations"
COMPANY_LIMIT_OVERRIDE_SCHEMA_REVISION = "0009_company_limit_overrides"
SCHEDULED_CANCELLATION_SCHEMA_REVISION = "0010_scheduled_subscription_cancellation"
PLAN_FEATURE_SCHEMA_REVISION = "0011_subscription_plan_features"
PINNED_PHOTO_SCHEMA_REVISION = "0012_pinned_photo_assets"
SAAS_BILLING_SCHEMA_REVISION = "0013_refund_review_requests"
BASIC_PLAN_SCHEMA_REVISION = "0014_basic_plan_entitlements"
BILLING_PERIOD_START_SCHEMA_REVISION = "0015_subscription_period_start"
DEMO_WORKSPACE_SCHEMA_REVISION = "0016_nonbillable_demo_workspaces"
SITE_BOUNDARY_SCHEMA_REVISION = "0017_project_site_boundary"
SITE_BOUNDARY_NAME_SCHEMA_REVISION = "0019_project_site_boundary_name"
PROJECT_CODE_EMAIL_SCHEMA_REVISION = "0018_project_code_email_schedule"
WALKTHROUGH_SCHEMA_REVISION = "0020_site_walkthrough_service"
WALKTHROUGH_CAPTURE_SCHEMA_REVISION = "0021_walkthrough_field_capture"
SHARE_KEYWORD_SCHEMA_REVISION = "0022_share_keyword_email_gate"
EMAIL_OPTOUT_SCHEMA_REVISION = "0023_email_opt_out"
SHARE_LINK_CODE_SCHEMA_REVISION = "0024_share_link_code_mode"
MEDIA_LIBRARY_SCHEMA_REVISION = "0025_media_library"
PROJECT_SCAN_SCHEMA_REVISION = "0026_project_scans"
SITE_IMAGE_BOUNDS_SCHEMA_REVISION = "0027_site_image_bounds"
SHARE_TABS_SCHEMA_REVISION = "0028_share_tab_choices"
UTILITY_LINES_SCHEMA_REVISION = "0029_project_utility_lines"
BASIC_MONTHLY_PRICE_CENTS = 39900
BASIC_ANNUAL_PRICE_CENTS = BASIC_MONTHLY_PRICE_CENTS * 12  # $4,788: twelve months at $399, no discount.


def annual_billing_enabled():
    """Annual sign-up is hidden until ANNUAL_BILLING_ENABLED is turned on.

    Existing annual subscriptions, refund reviews and the owner console are
    unaffected; this only controls whether new customers can choose annual."""
    return os.environ.get("ANNUAL_BILLING_ENABLED", "").strip().lower() in {"1", "true", "yes", "on"}
BASIC_PROJECT_LIMIT = 1
BASIC_ACCOUNT_LIMIT = 2
BASIC_STORAGE_LIMIT_BYTES = 1_000_000_000_000  # 1 TB in decimal bytes.
OPEN_REFUND_STATUSES = ("Submitted", "Under Review", "Processing")
REFUND_STATUSES = ("Submitted", "Under Review", "Approved", "Partially Approved",
                   "Denied", "Processing", "Completed", "Failed")
PLAN_FEATURES = {
    "flight_scans": "Flight scans and video uploads",
    "site_maps": "Site maps and capture tools",
    "photos": "Mapped project photos",
    "documents": "Project documents",
    "employee_accounts": "Employee accounts",
    "viewer_links": "Public viewer links",
}
DEFAULT_PLAN_FEATURES = tuple(PLAN_FEATURES)


def migration_timestamp_type(dialect_name=None):
    """Return a timestamp type accepted by the current SQL dialect."""
    dialect_name = dialect_name or db.engine.dialect.name
    return "TIMESTAMP" if dialect_name == "postgresql" else "DATETIME"


def migration_boolean_column(default=False, dialect_name=None):
    """Build a portable additive boolean column definition."""
    dialect_name = dialect_name or db.engine.dialect.name
    default_sql = ("TRUE" if default else "FALSE") if dialect_name == "postgresql" else ("1" if default else "0")
    return f"BOOLEAN NOT NULL DEFAULT {default_sql}"


class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False, index=True)
    name = db.Column(db.String(120), nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    is_admin = db.Column(db.Boolean, default=False, nullable=False)
    active = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=now_utc, nullable=False)
    last_login_at = db.Column(db.DateTime, nullable=True)
    # SaaS identity fields are nullable/defaulted so existing local accounts remain valid.
    email = db.Column(db.String(254), unique=True, nullable=True, index=True)
    email_verified = db.Column(db.Boolean, default=True, nullable=False)
    platform_owner = db.Column(db.Boolean, default=False, nullable=False)

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)


class ProjectAccess(db.Model):
    """Private project permissions plus separate link and code credentials."""
    id = db.Column(db.Integer, primary_key=True)
    project = db.Column(db.String(160), nullable=False, index=True)
    code = db.Column(db.String(4), unique=True, nullable=False, index=True)
    share_token = db.Column(db.String(64), unique=True, nullable=True, index=True,
                            default=lambda: secrets.token_urlsafe(32))
    company_id = db.Column(db.Integer, db.ForeignKey("company.id"), nullable=True, index=True)
    allow_overview = db.Column(db.Boolean, nullable=False, default=False)
    allow_media = db.Column(db.Boolean, nullable=False, default=False)
    # Which viewer tabs a client share shows: Flight Scans map, Media (allow_media) and Site walkthrough.
    allow_flight_scans = db.Column(db.Boolean, nullable=False, default=True)
    allow_walkthrough = db.Column(db.Boolean, nullable=False, default=True)
    allow_documents = db.Column(db.Boolean, nullable=False, default=False)
    client_emails = db.Column(db.Text, nullable=False, default="")
    access_keyword = db.Column(db.String(80), nullable=False, default="")
    access_mode = db.Column(db.String(10), nullable=False, default="email")
    code_attempts = db.Column(db.Integer, nullable=False, default=0)
    code_email_message_id = db.Column(db.String(255), nullable=False, default="")
    last_code_email_at = db.Column(db.DateTime, nullable=True)
    expires_at = db.Column(db.DateTime, nullable=True)
    revoked_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=now_utc, nullable=False)
    __table_args__ = (db.UniqueConstraint("company_id", "project", name="uq_project_access_company_project"),)


class ProjectSiteMap(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    project = db.Column(db.String(160), nullable=False, index=True)
    filename = db.Column(db.String(500), unique=True, nullable=False)
    original_filename = db.Column(db.String(500), nullable=False)
    file_size = db.Column(db.BigInteger, nullable=False, default=0)
    uploaded_at = db.Column(db.DateTime, default=now_utc, nullable=False)
    company_id = db.Column(db.Integer, db.ForeignKey("company.id"), nullable=True, index=True)
    __table_args__ = (db.UniqueConstraint("company_id", "project", name="uq_project_site_map_company_project"),)


class ProjectPhotoReference(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    project = db.Column(db.String(160), nullable=False, index=True)
    filename = db.Column(db.String(500), unique=True, nullable=False)
    original_filename = db.Column(db.String(500), nullable=False)
    file_size = db.Column(db.BigInteger, nullable=False, default=0)
    uploaded_at = db.Column(db.DateTime, default=now_utc, nullable=False)
    company_id = db.Column(db.Integer, db.ForeignKey("company.id"), nullable=True, index=True)
    __table_args__ = (db.UniqueConstraint("company_id", "project", name="uq_project_photo_reference_company_project"),)


class ProjectPhotoAnnotation(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    project = db.Column(db.String(160), nullable=False, index=True)
    data = db.Column(db.Text, nullable=False, default='{"areas":[],"pins":[]}')
    updated_at = db.Column(db.DateTime, default=now_utc, onupdate=now_utc, nullable=False)
    company_id = db.Column(db.Integer, db.ForeignKey("company.id"), nullable=True, index=True)
    __table_args__ = (db.UniqueConstraint("company_id", "project", name="uq_project_photo_annotation_company_project"),)


class ProjectPinnedPhoto(db.Model):
    """Private still images attached to a mapped photo pin."""
    id = db.Column(db.Integer, primary_key=True)
    project = db.Column(db.String(160), nullable=False, index=True)
    pin_id = db.Column(db.String(64), nullable=False, index=True)
    filename = db.Column(db.String(500), unique=True, nullable=False)
    original_filename = db.Column(db.String(500), nullable=False)
    file_size = db.Column(db.BigInteger, nullable=False, default=0)
    uploaded_at = db.Column(db.DateTime, default=now_utc, nullable=False)
    company_id = db.Column(db.Integer, db.ForeignKey("company.id"), nullable=True, index=True)
    __table_args__ = (
        db.Index("ix_project_pinned_photo_company_project_pin", "company_id", "project", "pin_id"),
    )


class ProjectSiteSetup(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    project = db.Column(db.String(160), nullable=False, index=True)
    module = db.Column(db.String(20), nullable=False, default="map")
    address = db.Column(db.String(300), default="")
    center_lat = db.Column(db.Float, nullable=True)
    center_lng = db.Column(db.Float, nullable=True)
    zoom = db.Column(db.Integer, default=16)
    locked = db.Column(db.Boolean, default=True, nullable=False)
    boundary_json = db.Column(db.Text, nullable=False, default="[]")
    boundary_name = db.Column(db.String(160), nullable=False, default="")
    # Where the site image sits on the map ([[south, west], [north, east]]), shared by editor and client viewer.
    image_bounds_json = db.Column(db.Text, nullable=False, default="")
    updated_at = db.Column(db.DateTime, default=now_utc, onupdate=now_utc, nullable=False)
    company_id = db.Column(db.Integer, db.ForeignKey("company.id"), nullable=True, index=True)
    __table_args__ = (db.UniqueConstraint("company_id", "project", name="uq_project_site_setup_company_project"),)


class ProjectFlightPath(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    project = db.Column(db.String(160), nullable=False, index=True)
    date = db.Column(db.Date, nullable=False, index=True)
    name = db.Column(db.String(160), nullable=False)
    label = db.Column(db.String(64), default="")
    direction = db.Column(db.String(40), default="Custom path")
    points = db.Column(db.Text, nullable=False, default="[]")
    flight_id = db.Column(db.Integer, db.ForeignKey("flight.id"), nullable=True, index=True)
    created_at = db.Column(db.DateTime, default=now_utc, nullable=False)
    flight = db.relationship("Flight", lazy="joined")
    company_id = db.Column(db.Integer, db.ForeignKey("company.id"), nullable=True, index=True)


# Underground/site utility lines drawn or imported on Site capture and shown to clients as toggleable layers.
UTILITY_TYPES = {  # key: (label, APWA-style colour; storm uses purple to stay distinct from sanitary sewer)
    "electric": ("Electric", "#ff3b30"), "water": ("Water", "#1e90ff"), "sewer": ("Sanitary sewer", "#22c55e"),
    "gas": ("Gas", "#ffcc00"), "telecom": ("Telecom", "#ff8a00"), "storm": ("Storm drain", "#a855f7"),
    "other": ("Other", "#e5e7eb"),
}
UTILITY_MAX_POINTS = 2000
UTILITY_MAX_LINES = 500


class ProjectUtilityLine(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    project = db.Column(db.String(160), nullable=False, index=True)
    utility_type = db.Column(db.String(20), nullable=False, default="other")
    label = db.Column(db.String(160), nullable=False, default="")
    points = db.Column(db.Text, nullable=False, default="[]")
    created_at = db.Column(db.DateTime, default=now_utc, nullable=False)
    company_id = db.Column(db.Integer, db.ForeignKey("company.id"), nullable=True, index=True)


class ProjectScan(db.Model):
    """A laser scan (LAS/LAZ/E57) of a project site on one capture date. The original is kept for
    download; a converted web copy (points), a georeferenced top-down map overlay and a thumbnail are
    made in the background. file_size counts the original plus those converted copies."""
    id = db.Column(db.Integer, primary_key=True)
    project = db.Column(db.String(160), nullable=False, index=True)
    date = db.Column(db.Date, nullable=False, index=True)
    name = db.Column(db.String(160), nullable=False, default="")
    filename = db.Column(db.String(500), nullable=False)
    original_filename = db.Column(db.String(255), nullable=False, default="")
    source_size = db.Column(db.BigInteger, nullable=False, default=0)
    file_size = db.Column(db.BigInteger, nullable=False, default=0)
    status = db.Column(db.String(20), nullable=False, default="processing")
    error = db.Column(db.String(300), nullable=False, default="")
    processing_started_at = db.Column(db.DateTime, nullable=True)
    points_filename = db.Column(db.String(500), nullable=False, default="")
    overlay_filename = db.Column(db.String(500), nullable=False, default="")
    thumb_filename = db.Column(db.String(500), nullable=False, default="")
    point_count = db.Column(db.BigInteger, nullable=False, default=0)
    meta_json = db.Column(db.Text, nullable=False, default="{}")
    uploaded_by = db.Column(db.Integer, nullable=True)
    uploaded_at = db.Column(db.DateTime, default=now_utc, nullable=False)
    company_id = db.Column(db.Integer, db.ForeignKey("company.id"), nullable=True, index=True)

    @property
    def meta(self):
        try:
            value = json.loads(self.meta_json or "{}")
        except (TypeError, json.JSONDecodeError):
            return {}
        return value if isinstance(value, dict) else {}

    @property
    def overlay_bounds(self):
        bounds = (self.meta.get("geo") or {}).get("bounds")
        return bounds if self.status == "ready" and self.overlay_filename and bounds else None

    @property
    def derived_files(self):
        return [name for name in (self.points_filename, self.overlay_filename, self.thumb_filename) if name]


class ProjectMapPin(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    project = db.Column(db.String(160), nullable=False, index=True)
    label = db.Column(db.String(120), nullable=False)
    direction = db.Column(db.String(8), nullable=False)
    x_percent = db.Column(db.Float, nullable=False)
    y_percent = db.Column(db.Float, nullable=False)
    created_at = db.Column(db.DateTime, default=now_utc, nullable=False)
    company_id = db.Column(db.Integer, db.ForeignKey("company.id"), nullable=True, index=True)


class Flight(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    flight_id = db.Column(db.String(80), nullable=False, index=True)
    date = db.Column(db.Date, nullable=False, index=True)
    direction = db.Column(db.String(30), nullable=False, index=True)
    title = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text, default="")
    filename = db.Column(db.String(500), nullable=False, unique=True)
    original_filename = db.Column(db.String(500), nullable=False)
    file_size = db.Column(db.BigInteger, default=0)
    duration = db.Column(db.String(30), default="")
    uploaded_at = db.Column(db.DateTime, default=now_utc, nullable=False, index=True)
    uploaded_by = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)

    # Construction-specific metadata.
    project = db.Column(db.String(160), default="Main Project", index=True)
    area = db.Column(db.String(160), default="")
    tags = db.Column(db.Text, default="[]")  # JSON list; keeps SQLite setup simple.
    notes = db.Column(db.Text, default="")
    drone = db.Column(db.String(120), default="")
    pilot = db.Column(db.String(120), default="")
    client = db.Column(db.String(160), default="")
    captured_at = db.Column(db.DateTime, nullable=True)
    latitude = db.Column(db.Float, nullable=True)
    longitude = db.Column(db.Float, nullable=True)
    checksum_sha256 = db.Column(db.String(64), default="", index=True)
    status = db.Column(db.String(30), default="ready", nullable=False)
    view_count = db.Column(db.Integer, default=0, nullable=False)
    download_count = db.Column(db.Integer, default=0, nullable=False)
    company_id = db.Column(db.Integer, db.ForeignKey("company.id"), nullable=True, index=True)
    __table_args__ = (db.UniqueConstraint("company_id", "flight_id", name="uq_flight_company_flight_id"),)

    @property
    def tag_list(self):
        return parse_tags(self.tags)


class ProjectFile(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    date = db.Column(db.Date, nullable=False, index=True)
    name = db.Column(db.String(255), nullable=False)
    filename = db.Column(db.String(500), nullable=False, unique=True)
    category = db.Column(db.String(50), default="Document")
    uploaded_at = db.Column(db.DateTime, default=now_utc, nullable=False)
    uploaded_by = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    project = db.Column(db.String(160), default="Main Project", index=True)
    tags = db.Column(db.Text, default="[]")
    notes = db.Column(db.Text, default="")
    original_filename = db.Column(db.String(500), default="")
    file_size = db.Column(db.BigInteger, default=0)
    checksum_sha256 = db.Column(db.String(64), default="", index=True)
    download_count = db.Column(db.Integer, default=0, nullable=False)
    company_id = db.Column(db.Integer, db.ForeignKey("company.id"), nullable=True, index=True)

    @property
    def tag_list(self):
        return parse_tags(self.tags)


# --- Site walkthrough service -------------------------------------------------
# Drawings, 3D models and capture routes for the walkthrough viewer. Positions on
# a drawing are stored as fractions (0..1) of the drawing's width and height so
# they stay aligned at any zoom level or screen size.

class WalkthroughSheet(db.Model):
    """A floor plan or construction drawing (PDF page or image)."""
    id = db.Column(db.Integer, primary_key=True)
    project = db.Column(db.String(160), nullable=False, index=True)
    floor = db.Column(db.String(120), nullable=False, default="")
    name = db.Column(db.String(160), nullable=False)
    kind = db.Column(db.String(10), nullable=False, default="image")  # "pdf" or "image"
    page = db.Column(db.Integer, nullable=False, default=1)
    sort_order = db.Column(db.Integer, nullable=False, default=0)
    filename = db.Column(db.String(500), unique=True, nullable=False)
    original_filename = db.Column(db.String(500), nullable=False, default="")
    file_size = db.Column(db.BigInteger, nullable=False, default=0)
    uploaded_at = db.Column(db.DateTime, default=now_utc, nullable=False)
    company_id = db.Column(db.Integer, db.ForeignKey("company.id"), nullable=True, index=True)


class WalkthroughModel(db.Model):
    """A GLB 3D model of the site or a floor."""
    id = db.Column(db.Integer, primary_key=True)
    project = db.Column(db.String(160), nullable=False, index=True)
    floor = db.Column(db.String(120), nullable=False, default="")
    name = db.Column(db.String(160), nullable=False)
    filename = db.Column(db.String(500), unique=True, nullable=False)
    original_filename = db.Column(db.String(500), nullable=False, default="")
    file_size = db.Column(db.BigInteger, nullable=False, default=0)
    uploaded_at = db.Column(db.DateTime, default=now_utc, nullable=False)
    company_id = db.Column(db.Integer, db.ForeignKey("company.id"), nullable=True, index=True)


class WalkthroughSession(db.Model):
    """One capture walk on one drawing and date; its points form a colored route."""
    id = db.Column(db.Integer, primary_key=True)
    project = db.Column(db.String(160), nullable=False, index=True)
    sheet_id = db.Column(db.Integer, db.ForeignKey("walkthrough_sheet.id"), nullable=False, index=True)
    name = db.Column(db.String(160), nullable=False)
    capture_date = db.Column(db.Date, nullable=False, index=True)
    color = db.Column(db.String(7), nullable=False, default="#3b82f6")
    # "photo": a photo/360 shot per point. "video": one 360 video; points mark where the
    # walker was at a given number of seconds into that video.
    kind = db.Column(db.String(10), nullable=False, default="photo")
    created_at = db.Column(db.DateTime, default=now_utc, nullable=False)
    company_id = db.Column(db.Integer, db.ForeignKey("company.id"), nullable=True, index=True)


class WalkthroughPoint(db.Model):
    """A numbered capture location on a session route (optionally placed in 3D)."""
    id = db.Column(db.Integer, primary_key=True)
    project = db.Column(db.String(160), nullable=False, index=True)
    session_id = db.Column(db.Integer, db.ForeignKey("walkthrough_session.id"), nullable=False, index=True)
    seq = db.Column(db.Integer, nullable=False, default=1)
    x = db.Column(db.Float, nullable=False)
    y = db.Column(db.Float, nullable=False)
    model_id = db.Column(db.Integer, db.ForeignKey("walkthrough_model.id"), nullable=True)
    mx = db.Column(db.Float, nullable=True)
    my = db.Column(db.Float, nullable=True)
    mz = db.Column(db.Float, nullable=True)
    label = db.Column(db.String(120), nullable=False, default="")
    t = db.Column(db.Float, nullable=True)  # seconds into the session video (video walks)
    captured_at = db.Column(db.DateTime, nullable=True)  # when the walker marked this spot
    created_at = db.Column(db.DateTime, default=now_utc, nullable=False)
    company_id = db.Column(db.Integer, db.ForeignKey("company.id"), nullable=True, index=True)


class WalkthroughMedia(db.Model):
    """A 360° image, photo or video captured at a point."""
    id = db.Column(db.Integer, primary_key=True)
    project = db.Column(db.String(160), nullable=False, index=True)
    point_id = db.Column(db.Integer, db.ForeignKey("walkthrough_point.id"), nullable=False, index=True)
    kind = db.Column(db.String(10), nullable=False, default="photo")  # "pano", "photo", "video" or "walkvideo"
    captured_at = db.Column(db.DateTime, nullable=True)  # time the camera took it, when known
    filename = db.Column(db.String(500), unique=True, nullable=False)
    original_filename = db.Column(db.String(500), nullable=False, default="")
    file_size = db.Column(db.BigInteger, nullable=False, default=0)
    uploaded_at = db.Column(db.DateTime, default=now_utc, nullable=False)
    company_id = db.Column(db.Integer, db.ForeignKey("company.id"), nullable=True, index=True)


WALKTHROUGH_MODELS = (WalkthroughSheet, WalkthroughModel, WalkthroughSession, WalkthroughPoint, WalkthroughMedia)
WALKTHROUGH_FILE_MODELS = (WalkthroughSheet, WalkthroughModel, WalkthroughMedia)


class MediaVideo(db.Model):
    """A video in the company media library: labelled, tagged and filed under one project."""
    __tablename__ = "media_video"
    id = db.Column(db.Integer, primary_key=True)
    project = db.Column(db.String(160), nullable=False, index=True)
    title = db.Column(db.String(200), nullable=False, default="")
    tags = db.Column(db.Text, nullable=False, default="[]")
    filename = db.Column(db.String(500), unique=True, nullable=False)
    original_filename = db.Column(db.String(500), nullable=False, default="")
    file_size = db.Column(db.BigInteger, nullable=False, default=0)
    checksum_sha256 = db.Column(db.String(64), nullable=False, default="")
    uploaded_by = db.Column(db.Integer, nullable=True, index=True)
    uploaded_at = db.Column(db.DateTime, default=now_utc, nullable=False, index=True)
    # Cloudflare Stream copy that plays on every device ("" when Stream is not configured).
    stream_uid = db.Column(db.String(64), nullable=False, default="")
    stream_status = db.Column(db.String(20), nullable=False, default="")
    stream_host = db.Column(db.String(160), nullable=False, default="")
    stream_token = db.Column(db.Text, nullable=False, default="")
    stream_token_expires = db.Column(db.DateTime, nullable=True)
    stream_checked_at = db.Column(db.DateTime, nullable=True)
    company_id = db.Column(db.Integer, db.ForeignKey("company.id"), nullable=True, index=True)

    @property
    def tag_list(self):
        try:
            values = json.loads(self.tags or "[]")
        except (TypeError, json.JSONDecodeError):
            return []
        return [str(value) for value in values if str(value).strip()] if isinstance(values, list) else []


class MediaShare(db.Model):
    """A public link to one library video ("video") or to the whole library ("library").

    mode "open" plays for anyone with the link; "keyword" asks for a keyword first
    (stored only as a hash). projects_json limits a library link to a fixed set of
    projects (used when a team member shares); NULL means every company project.
    """
    __tablename__ = "media_share"
    id = db.Column(db.Integer, primary_key=True)
    kind = db.Column(db.String(10), nullable=False, default="video")
    video_id = db.Column(db.Integer, db.ForeignKey("media_video.id"), nullable=True, index=True)
    token = db.Column(db.String(64), unique=True, nullable=False, default=lambda: secrets.token_urlsafe(32))
    mode = db.Column(db.String(10), nullable=False, default="open")
    keyword_hash = db.Column(db.String(255), nullable=False, default="")
    projects_json = db.Column(db.Text, nullable=True)
    show_map = db.Column(db.Boolean, nullable=False, default=False)
    map_project = db.Column(db.String(160), nullable=False, default="")
    expires_at = db.Column(db.DateTime, nullable=True)
    revoked_at = db.Column(db.DateTime, nullable=True)
    view_count = db.Column(db.Integer, nullable=False, default=0)
    last_viewed_at = db.Column(db.DateTime, nullable=True)
    failed_attempts = db.Column(db.Integer, nullable=False, default=0)
    locked_until = db.Column(db.DateTime, nullable=True)
    created_by = db.Column(db.Integer, nullable=True, index=True)
    created_at = db.Column(db.DateTime, default=now_utc, nullable=False)
    company_id = db.Column(db.Integer, db.ForeignKey("company.id"), nullable=True, index=True)


# Shares come first so tenant-wide Core deletes remove them before the videos they reference.
MEDIA_MODELS = (MediaShare, MediaVideo)


class AuditLog(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True, index=True)
    action = db.Column(db.String(80), nullable=False, index=True)
    resource_type = db.Column(db.String(50), default="")
    resource_id = db.Column(db.String(80), default="")
    detail = db.Column(db.Text, default="")
    ip_address = db.Column(db.String(80), default="")
    created_at = db.Column(db.DateTime, default=now_utc, nullable=False, index=True)


class Company(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(180), nullable=False)
    status = db.Column(db.String(24), nullable=False, default="pending")
    storage_limit_bytes = db.Column(db.BigInteger, nullable=False, default=0)
    storage_limit_override_bytes = db.Column(db.BigInteger, nullable=True)
    project_limit = db.Column(db.Integer, nullable=True)
    employee_limit = db.Column(db.Integer, nullable=True)
    is_demo = db.Column(db.Boolean, nullable=False, default=False)
    # Separately granted services: drone flights (existing) and site walkthroughs.
    service_drone = db.Column(db.Boolean, nullable=False, default=True)
    service_walkthrough = db.Column(db.Boolean, nullable=False, default=False)
    created_at = db.Column(db.DateTime, default=now_utc, nullable=False)


class CompanyMembership(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("company.id"), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, unique=True, index=True)
    role = db.Column(db.String(24), nullable=False, default="employee")
    status = db.Column(db.String(24), nullable=False, default="pending")
    company = db.relationship("Company", lazy="joined")
    user = db.relationship("User", lazy="joined")


class ProjectAssignment(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("company.id"), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    project = db.Column(db.String(160), nullable=False, index=True)
    __table_args__ = (db.UniqueConstraint("company_id", "user_id", "project", name="uq_project_assignment"),)


class SubscriptionPlan(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80), nullable=False, unique=True)
    description = db.Column(db.String(500), default="")
    monthly_amount_cents = db.Column(db.Integer, nullable=True)
    annual_amount_cents = db.Column(db.Integer, nullable=True)
    project_limit = db.Column(db.Integer, nullable=True)
    employee_limit = db.Column(db.Integer, nullable=True)
    storage_limit_bytes = db.Column(db.BigInteger, nullable=False, default=0)
    stripe_monthly_price_id = db.Column(db.String(160), default="")
    stripe_annual_price_id = db.Column(db.String(160), default="")
    active = db.Column(db.Boolean, nullable=False, default=True)
    custom_pricing = db.Column(db.Boolean, nullable=False, default=False)
    features_json = db.Column(db.Text, nullable=False,
                              default=lambda: json.dumps(list(DEFAULT_PLAN_FEATURES)))

    @property
    def feature_keys(self):
        try:
            keys = json.loads(self.features_json or "[]")
        except (TypeError, json.JSONDecodeError):
            keys = []
        return [key for key in keys if key in PLAN_FEATURES] if isinstance(keys, list) else []


class CompanySubscription(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("company.id"), nullable=False, index=True)
    plan_id = db.Column(db.Integer, db.ForeignKey("subscription_plan.id"), nullable=True)
    status = db.Column(db.String(32), nullable=False, default="pending")
    billing_interval = db.Column(db.String(12), default="monthly")
    stripe_price_id_override = db.Column(db.String(160), default="")
    custom_amount_cents = db.Column(db.Integer, nullable=True)
    stripe_customer_id = db.Column(db.String(160), default="", index=True)
    stripe_subscription_id = db.Column(db.String(160), nullable=True, unique=True)
    current_period_start = db.Column(db.DateTime, nullable=True)
    current_period_end = db.Column(db.DateTime, nullable=True)
    cancel_at_period_end = db.Column(db.Boolean, nullable=False, default=False)
    past_due_since = db.Column(db.DateTime, nullable=True)
    stripe_event_created = db.Column(db.BigInteger, nullable=False, default=0)
    updated_at = db.Column(db.DateTime, default=now_utc, onupdate=now_utc, nullable=False)
    company = db.relationship("Company", lazy="joined")
    plan = db.relationship("SubscriptionPlan", lazy="joined")


class UploadTransfer(db.Model):
    """Tenant-scoped reservation and state for a resumable R2 multipart upload."""
    __tablename__ = "upload_transfer"
    id = db.Column(db.String(36), primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("company.id"), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    fingerprint = db.Column(db.String(64), nullable=False, index=True)
    project = db.Column(db.String(160), nullable=False)
    date = db.Column(db.Date, nullable=False)
    direction = db.Column(db.String(40), nullable=False)
    title = db.Column(db.String(200), nullable=False)
    area = db.Column(db.String(160), nullable=False, default="")
    tags = db.Column(db.Text, nullable=False, default="[]")
    original_filename = db.Column(db.String(500), nullable=False)
    file_size = db.Column(db.BigInteger, nullable=False)
    content_type = db.Column(db.String(160), nullable=False)
    object_key = db.Column(db.String(700), nullable=False, unique=True)
    multipart_upload_id = db.Column(db.String(500), nullable=True)
    status = db.Column(db.String(20), nullable=False, default="starting", index=True)
    flight_id = db.Column(db.Integer, db.ForeignKey("flight.id"), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=now_utc, index=True)
    expires_at = db.Column(db.DateTime, nullable=False, index=True)
    __table_args__ = (
        db.Index("ix_upload_transfer_company_status_expiry", "company_id", "status", "expires_at"),
        db.Index("ix_upload_transfer_user_fingerprint", "user_id", "fingerprint"),
    )


class ShareAccessOtp(db.Model):
    """One-time email codes that confirm a visitor owns an allow-listed address
    for an email-restricted project share. Public-viewer data (not tenant-scoped)."""
    id = db.Column(db.Integer, primary_key=True)
    access_id = db.Column(db.Integer, db.ForeignKey("project_access.id"), nullable=False, index=True)
    email = db.Column(db.String(254), nullable=False, index=True)
    code_hash = db.Column(db.String(64), nullable=False)
    expires_at = db.Column(db.DateTime, nullable=False)
    attempts = db.Column(db.Integer, nullable=False, default=0)
    used_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=now_utc)


class EmailOptOut(db.Model):
    """Addresses that opted out of non-essential Capture IV email."""
    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(254), unique=True, nullable=False, index=True)
    created_at = db.Column(db.DateTime, nullable=False, default=now_utc)


class StorageReservation(db.Model):
    """Short-lived quota reservation while a regular upload is being stored."""
    id = db.Column(db.String(36), primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("company.id"), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    file_size = db.Column(db.BigInteger, nullable=False)
    expires_at = db.Column(db.DateTime, nullable=False, index=True)
    created_at = db.Column(db.DateTime, nullable=False, default=now_utc)
    __table_args__ = (db.Index("ix_storage_reservation_company_expiry", "company_id", "expires_at"),)


class EmailActionToken(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    token_hash = db.Column(db.String(64), nullable=False, unique=True, index=True)
    purpose = db.Column(db.String(24), nullable=False)
    expires_at = db.Column(db.DateTime, nullable=False)
    used_at = db.Column(db.DateTime, nullable=True)


class EnterpriseRequest(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    company_name = db.Column(db.String(180), nullable=False)
    contact_name = db.Column(db.String(160), nullable=False)
    email = db.Column(db.String(254), nullable=False, index=True)
    phone = db.Column(db.String(40), default="")
    estimated_projects = db.Column(db.String(80), default="")
    estimated_users = db.Column(db.String(80), default="")
    estimated_storage = db.Column(db.String(80), default="")
    comments = db.Column(db.Text, default="")
    status = db.Column(db.String(24), nullable=False, default="new")
    company_id = db.Column(db.Integer, db.ForeignKey("company.id"), nullable=True, index=True)
    admin_user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True, index=True)
    created_at = db.Column(db.DateTime, default=now_utc, nullable=False)


class StripeEvent(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    event_id = db.Column(db.String(160), nullable=False, unique=True)
    event_type = db.Column(db.String(120), nullable=False)
    stripe_created = db.Column(db.BigInteger, nullable=False, default=0)
    received_at = db.Column(db.DateTime, default=now_utc, nullable=False)


class AnnualRefundRequest(db.Model):
    """A customer request for owner-reviewed annual subscription refund."""
    id = db.Column(db.Integer, primary_key=True)
    company_id = db.Column(db.Integer, db.ForeignKey("company.id"), nullable=False, index=True)
    subscription_id = db.Column(db.Integer, db.ForeignKey("company_subscription.id"), nullable=False, index=True)
    requested_by_user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    status = db.Column(db.String(32), nullable=False, default="Submitted", index=True)
    contact_email = db.Column(db.String(254), nullable=False)
    stripe_subscription_reference = db.Column(db.String(160), default="")
    stripe_invoice_reference = db.Column(db.String(160), default="")
    stripe_payment_intent_id = db.Column(db.String(160), default="")
    original_amount_cents = db.Column(db.Integer, nullable=False, default=0)
    approved_amount_cents = db.Column(db.Integer, nullable=True)
    subscription_started_at = db.Column(db.DateTime, nullable=True)
    subscription_ends_at = db.Column(db.DateTime, nullable=True)
    requested_at = db.Column(db.DateTime, nullable=False, default=now_utc)
    reason = db.Column(db.String(80), nullable=False)
    comments = db.Column(db.Text, nullable=False, default="")
    decision_explanation = db.Column(db.Text, nullable=False, default="")
    agreed_termination_at = db.Column(db.DateTime, nullable=True)
    decided_by_user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    stripe_refund_id = db.Column(db.String(160), default="", unique=True)
    idempotency_key = db.Column(db.String(160), nullable=False, unique=True)
    stripe_event_created = db.Column(db.BigInteger, nullable=False, default=0)
    updated_at = db.Column(db.DateTime, nullable=False, default=now_utc, onupdate=now_utc)
    company = db.relationship("Company", lazy="joined")
    subscription = db.relationship("CompanySubscription", lazy="joined")
    requested_by = db.relationship("User", foreign_keys=[requested_by_user_id], lazy="joined")
    decided_by = db.relationship("User", foreign_keys=[decided_by_user_id], lazy="joined")


class RateLimitEvent(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    route = db.Column(db.String(40), nullable=False, index=True)
    subject_hash = db.Column(db.String(64), nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=now_utc, nullable=False, index=True)
    __table_args__ = (db.Index("ix_rate_limit_route_subject_created", "route", "subject_hash", "created_at"),)


TENANT_MODELS = (ProjectAccess, ProjectSiteMap, ProjectPhotoReference, ProjectPhotoAnnotation,
                 ProjectPinnedPhoto, ProjectSiteSetup, ProjectFlightPath, ProjectMapPin, Flight, ProjectFile, UploadTransfer,
                 StorageReservation, ProjectScan, ProjectUtilityLine) + WALKTHROUGH_MODELS + MEDIA_MODELS


def current_membership():
    if not has_request_context() or not current_user.is_authenticated:
        return None
    # Owners explicitly choose one workspace; keep the normal tenant filters.
    # This is request context, not a persisted membership or employee seat.
    if current_user.platform_owner and current_user.active:
        company_id = session.get("owner_company_id")
        if company_id:
            company = Company.query.filter_by(id=company_id, status="active").first()
            if company:
                return SimpleNamespace(company=company, company_id=company.id,
                    user=current_user, user_id=current_user.id, role="company_admin", status="active")
        # Preserve an owner's existing company membership when no workspace
        # has been selected (for example, an account promoted from company admin).
    return CompanyMembership.query.filter_by(user_id=current_user.id, status="active").first()


def current_company_id():
    membership = current_membership()
    return membership.company_id if membership else None


@event.listens_for(Session, "do_orm_execute")
def apply_company_scope(execute_state):
    """Apply a backend tenant filter to ORM reads and ORM bulk mutations."""
    if (not execute_state.is_orm_statement or not has_request_context()
            or getattr(g, "loading_login_user", False) or getattr(g, "resolving_company_scope", False)):
        return
    if not current_user.is_authenticated:
        return
    if getattr(g, "allow_public_viewer_scope", False):
        return
    g.resolving_company_scope = True
    try:
        company_id = current_company_id() or -1
        is_company_admin = bool(current_user.is_admin)
        assigned_projects = tuple(row[0] for row in db.session.query(ProjectAssignment.project).filter_by(
            company_id=company_id, user_id=current_user.id).all()) if not is_company_admin else ()
    finally:
        g.resolving_company_scope = False
    statement = execute_state.statement
    for model in TENANT_MODELS:
        # Models without a `project` column (e.g. StorageReservation) are scoped
        # by company only; adding the project predicate would raise at statement
        # build and 500 employee requests that touch them.
        if is_company_admin or not hasattr(model, "project"):
            criterion = lambda entity: entity.company_id == company_id
        else:
            criterion = lambda entity: (entity.company_id == company_id) & entity.project.in_(assigned_projects)
        statement = statement.options(with_loader_criteria(model, criterion, include_aliases=True))
    execute_state.statement = statement


@event.listens_for(Session, "before_flush")
def attach_company_to_new_records(_session, _flush_context, _instances):
    if not has_request_context() or not current_user.is_authenticated:
        return
    company_id = current_company_id()
    if not company_id:
        return
    for obj in _session.new:
        if isinstance(obj, TENANT_MODELS) and obj.company_id is None:
            obj.company_id = company_id


@login_manager.user_loader
def load_user(user_id):
    try:
        g.loading_login_user = True
        return db.session.get(User, int(user_id))
    except (TypeError, ValueError):
        return None
    finally:
        if has_request_context():
            g.loading_login_user = False


def admin_required(fn):
    @wraps(fn)
    @login_required
    def wrapped(*args, **kwargs):
        membership = current_membership()
        if (not current_user.is_admin or not current_user.active or not membership
                or not membership.company or membership.company.status != "active"):
            abort(403)
        return fn(*args, **kwargs)
    return wrapped


COMPANY_SERVICES = {"drone": "Drone flights", "walkthrough": "Site walkthrough"}
# Plan features that belong to the drone service and disappear when it is not granted.
DRONE_SERVICE_FEATURES = {"flight_scans", "site_maps", "photos"}


def company_service_enabled(service, company_id=None):
    """Whether the Platform Owner granted a service ("drone" or "walkthrough") to a company."""
    if service not in COMPANY_SERVICES:
        return False
    if company_id is None:
        membership = current_membership()
        company_id = membership.company_id if membership else None
    company = db.session.get(Company, company_id) if company_id else None
    if not company:
        return False
    value = getattr(company, "service_" + service, None)
    return (value is not False) if service == "drone" else bool(value)


def company_feature_enabled(feature, company_id=None):
    if feature not in PLAN_FEATURES:
        return False
    membership = current_membership()
    target_company_id = company_id or (membership.company_id if membership else None)
    if not target_company_id:
        return False
    if feature in DRONE_SERVICE_FEATURES and not company_service_enabled("drone", target_company_id):
        return False
    subscription = (CompanySubscription.query.filter_by(company_id=target_company_id)
                    .order_by(CompanySubscription.id.desc()).first())
    # Legacy accounts without an attached plan retain existing capabilities.
    return not subscription or not subscription.plan or feature in subscription.plan.feature_keys


def company_feature_required(feature):
    def decorate(fn):
        @wraps(fn)
        def wrapped(*args, **kwargs):
            membership = current_membership()
            if not membership or not company_feature_enabled(feature, membership.company_id):
                abort(403)
            return fn(*args, **kwargs)
        return wrapped
    return decorate


def upload_user_required(fn):
    """Allow active company members to upload footage; project scope is checked per request."""
    @wraps(fn)
    @login_required
    def wrapped(*args, **kwargs):
        membership = current_membership()
        if (not current_user.active or not membership or not membership.company
                or membership.company.status != "active"):
            abort(403)
        return fn(*args, **kwargs)
    return wrapped


def user_can_upload_project(project, company_id=None):
    membership = current_membership()
    if not membership or not project:
        return False
    if company_id is not None and membership.company_id != company_id:
        return False
    if current_user.is_admin or membership.role == "company_admin":
        return True
    return ProjectAssignment.query.filter_by(company_id=membership.company_id,
        user_id=current_user.id, project=project).first() is not None


def platform_owner_required(fn):
    @wraps(fn)
    @login_required
    def wrapped(*args, **kwargs):
        if not current_user.platform_owner or not current_user.active:
            abort(403)
        return fn(*args, **kwargs)
    return wrapped


def csrf_token():
    token = session.get("_csrf")
    if not token:
        token = secrets.token_urlsafe(32)
        session["_csrf"] = token
    return token


app.jinja_env.globals["csrf_token"] = csrf_token

# Customer-facing legal pages, served by the app so sign-up, checkout and viewer
# links always resolve (the marketing site is private until launch). Company
# details come from the environment; the pages show a draft notice until the
# Platform Owner sets LEGAL_TERMS_APPROVED=1 after legal review.
LEGAL_PAGES = {
    "terms": "Terms of Service",
    "privacy": "Privacy Policy",
    "cookies": "Cookie Policy",
    "billing": "Plans, Billing & Cancellation",
    "refunds": "Refund Policy",
    "copyright": "Copyright & Content Policy",
    "accessibility": "Accessibility Statement",
}


def legal_url(slug):
    return url_for("legal_page", slug=slug)


app.jinja_env.globals["legal_url"] = legal_url
app.jinja_env.globals["annual_billing_enabled"] = annual_billing_enabled

DUMMY_PASSWORD_HASH = generate_password_hash(secrets.token_urlsafe(24))


@app.context_processor
def direction_label_context():
    return {"direction_labels": DIRECTION_LABELS}


@app.after_request
def security_headers(response):
    """Browser protections on every response; a route's own headers win."""
    headers = response.headers
    headers.setdefault("X-Content-Type-Options", "nosniff")
    headers.setdefault("X-Frame-Options", "DENY")
    headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    headers.setdefault("Content-Security-Policy", "frame-ancestors 'none'; base-uri 'self'; object-src 'none'")
    headers.setdefault("Permissions-Policy", "accelerometer=(), camera=(), geolocation=(), gyroscope=(), "
                                             "magnetometer=(), microphone=(), usb=()")
    # Allow popups (Google sign-in) to keep their opener; block other cross-origin windows.
    headers.setdefault("Cross-Origin-Opener-Policy", "same-origin-allow-popups")
    headers.setdefault("X-Permitted-Cross-Domain-Policies", "none")
    # Only the legal pages belong in search results; sign-in and project pages stay out.
    if not request.path.startswith("/legal"):
        headers.setdefault("X-Robots-Tag", "noindex, nofollow")
    # Pages carry per-session CSRF tokens and private data: never cache them.
    if response.mimetype == "text/html" and not request.path.startswith("/legal"):
        headers.setdefault("Cache-Control", "no-store")
    if app.config.get("APP_ENV") == "production":
        headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    return response


SECURITY_TXT = ("Contact: mailto:support@captureiv.com\nExpires: 2027-11-12T00:00:00.000Z\nPreferred-Languages: en\n"
                "Canonical: https://app.captureiv.com/.well-known/security.txt\n"
                "Canonical: https://www.captureiv.com/.well-known/security.txt\n"
                "Policy: https://www.captureiv.com/contact\n")


@app.get("/.well-known/security.txt")
@app.get("/security.txt")
def security_txt():
    return Response(SECURITY_TXT, mimetype="text/plain")


@app.get("/robots.txt")
def robots_txt():
    return Response("User-agent: *\nAllow: /legal/\nDisallow: /\n", mimetype="text/plain")


@app.get("/favicon.ico")
def favicon_ico():
    return redirect(url_for("static", filename="favicon.svg"), 301)


def legal_details():
    return {
        "entity": os.environ.get("LEGAL_ENTITY_NAME", "").strip() or "Capture IV",
        "contact_email": os.environ.get("LEGAL_CONTACT_EMAIL", "").strip() or "support@captureiv.com",
        "postal_address": os.environ.get("LEGAL_POSTAL_ADDRESS", "").strip(),
        "governing_law": os.environ.get("LEGAL_GOVERNING_LAW", "").strip(),
        "arbitration_provider": os.environ.get("LEGAL_ARBITRATION_PROVIDER", "").strip(),
        "arbitration_location": os.environ.get("LEGAL_ARBITRATION_LOCATION", "").strip(),
        "approved": os.environ.get("LEGAL_TERMS_APPROVED", "0").strip() == "1",
        "terms_version": ACCOUNT_TERMS_VERSION,
        "privacy_version": PRIVACY_NOTICE_VERSION,
        "billing_version": BILLING_TERMS_VERSION,
        "pages": LEGAL_PAGES,
        "basic_monthly_price": f"USD {BASIC_MONTHLY_PRICE_CENTS / 100:,.2f}",
        "basic_annual_price": f"USD {BASIC_ANNUAL_PRICE_CENTS / 100:,.2f}",
    }


def record_policy_acceptance(user_id, resource_type, resource_id):
    db.session.add(AuditLog(user_id=user_id, action="account_terms_accepted",
        resource_type=resource_type, resource_id=str(resource_id),
        detail=json.dumps({"terms_version": ACCOUNT_TERMS_VERSION,
                           "privacy_notice_version": PRIVACY_NOTICE_VERSION}),
        ip_address=(request.remote_addr or "")[:80]))

WORKSPACE_PAGES = {"dashboard", "admin", "upload", "site_capture", "fieldview_sandbox",
                   "walkthrough.index", "walkthrough.view", "media_library.index"}


@app.context_processor
def navigation_context():
    endpoint = request.endpoint or ""
    if endpoint.startswith("platform_owner") or endpoint == "select_owner_workspace":
        section = "owner"
    elif endpoint == "fieldview_sandbox":
        section = "sandbox"
    elif endpoint == "upload" or request.path.startswith(("/admin/upload", "/admin/r2-upload")):
        section = "upload"
    elif endpoint == "billing_portal":
        section = "billing"
    elif endpoint == "site_capture":
        section = "capture"
    elif request.path.startswith("/admin"):
        section = "admin"
    elif request.path.startswith("/walkthrough"):
        section = "walkthrough"
    elif request.path.startswith("/media"):
        section = "media"
    else:
        section = "archive"
    membership = current_membership()
    company_id = membership.company_id if membership else None
    # Which work tools the menu offers this user (the routes enforce the same rules).
    nav_tools = {}
    if company_id and current_user.is_authenticated:
        nav_tools["site_capture"] = bool(current_user.is_admin and company_feature_enabled("site_maps", company_id))
        nav_tools["media"] = bool(current_user.active and membership.company
                                  and membership.company.status == "active")
        # Users with Site capture upload there; the separate Upload page is for everyone else.
        nav_tools["upload"] = bool(not nav_tools["site_capture"] and company_feature_enabled("flight_scans", company_id) and (
            current_user.is_admin or ProjectAssignment.query.filter_by(
                company_id=company_id, user_id=current_user.id).first() is not None))
    return {"nav_section": section, "nav_company": membership.company if membership else None,
            "nav_services": {key: company_service_enabled(key, company_id) for key in COMPANY_SERVICES}
                if company_id else {},
            "nav_tools": nav_tools,
            "owner_workspace_choices": Company.query.filter_by(status="active").order_by(Company.name).all()
                if current_user.is_authenticated and current_user.platform_owner and current_user.active else []}


@app.before_request
def prompt_owner_workspace():
    if (request.method in {"GET", "HEAD"} and request.endpoint in WORKSPACE_PAGES
            and current_user.is_authenticated and current_user.platform_owner and current_user.active
            and not current_membership()):
        return render_template("workspace_select.html")


@app.post("/owner/workspace")
@platform_owner_required
def select_owner_workspace():
    company_id = request.form.get("company_id", type=int)
    company = Company.query.filter_by(id=company_id, status="active").first()
    if not company:
        abort(404)
    session["owner_company_id"] = company.id
    destination = request.form.get("next_endpoint", "dashboard")
    if destination not in WORKSPACE_PAGES:
        destination = "dashboard"
    return redirect(url_for(destination))


@app.before_request
def protect_post():
    if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
        if request.path == "/api/billing/stripe-webhook":
            return
        expected = session.get("_csrf")
        supplied = request.form.get("_csrf") or request.headers.get("X-CSRF-Token")
        if not expected or not supplied or not secrets.compare_digest(expected, supplied):
            abort(400, "Invalid CSRF token")


@app.before_request
def protect_private_upload_directory():
    # UPLOAD_DIR predates the protected-file route and resides under Flask's
    # static root. Keep existing files in place, but never serve them through
    # the framework's unauthenticated static-file handler.
    if request.endpoint == "static":
        # Normalise first: "./uploads/x" or "a/../uploads/x" must not slip past the check.
        filename = (request.view_args or {}).get("filename", "").replace("\\", "/")
        name = posixpath.normpath(filename).lstrip("/")
        if name.startswith("..") or name.split("/", 1)[0].lower() == "uploads":
            abort(404)


@app.before_request
def rate_limit_sensitive_routes():
    if request.method != "POST":
        return
    route = {"/login": ("login", 15, timedelta(minutes=15)),
             "/register": ("registration", 8, timedelta(hours=1)),
             "/forgot-password": ("recovery", 8, timedelta(hours=1)),
             "/resend-verification": ("verification", 8, timedelta(hours=1)),
             "/verify-code": ("verify-code", 12, timedelta(minutes=15)),
             "/verify-code/resend": ("verification", 8, timedelta(hours=1)),
             "/": ("viewer-code-open", 12, timedelta(minutes=10))}.get(request.path)
    if route is None and request.path.startswith("/share/"):
        route = ("viewer-code", 20, timedelta(minutes=10))
    if not route:
        return
    prune_rate_limit_events_if_due()
    key, maximum, window = route
    subject = hashlib.sha256((app.config["SECRET_KEY"] + (request.remote_addr or "unknown")).encode()).hexdigest()
    cutoff = now_utc() - window
    count = RateLimitEvent.query.filter_by(route=key, subject_hash=subject).filter(RateLimitEvent.created_at >= cutoff).count()
    if count >= maximum:
        abort(429, "Too many attempts. Wait a while and try again.")
    # The tokenless public code box ('/') resolves a 4-letter code across every
    # tenant, so a single IP limit cannot stop a distributed guess. Cap total
    # attempts globally as a circuit breaker. The '/share/<token>' flow needs the
    # unguessable 256-bit link, so it is intentionally exempt and stays available
    # to legitimate clients even while this breaker is tripped.
    if key == "viewer-code-open":
        global_attempts = RateLimitEvent.query.filter_by(route=key).filter(RateLimitEvent.created_at >= cutoff).count()
        if global_attempts >= 240:
            abort(429, "Too many attempts. Wait a while and try again.")
    db.session.add(RateLimitEvent(route=key, subject_hash=subject))
    db.session.commit()


_last_rate_limit_cleanup = 0.0


def prune_rate_limit_events_if_due():
    """Bound rate-limit table growth while retaining every active window."""
    global _last_rate_limit_cleanup
    now_monotonic = time.monotonic()
    if now_monotonic - _last_rate_limit_cleanup < 3600:
        return
    cutoff = now_utc() - timedelta(hours=1)
    try:
        RateLimitEvent.query.filter(RateLimitEvent.created_at < cutoff).delete(synchronize_session=False)
        db.session.commit()
        _last_rate_limit_cleanup = now_monotonic
    except Exception:
        db.session.rollback()
        app.logger.exception("Expired rate-limit event cleanup failed")


def subscription_retrieval_deadline(subscription):
    """The approved 90-day download window starts when paid access ends."""
    if not subscription:
        return None
    ended_at = None
    if subscription.status in {"canceled", "unpaid"} or subscription.cancel_at_period_end:
        ended_at = subscription.current_period_end
    elif subscription.status == "past_due":
        try:
            grace_days = max(0, min(30, int(os.environ.get("BILLING_GRACE_DAYS", "7"))))
        except ValueError:
            grace_days = 7
        ended_at = (subscription.past_due_since or subscription.updated_at) + timedelta(days=grace_days)
    if not ended_at or ended_at > now_utc():
        return None
    return ended_at + timedelta(days=90)


# Pages and assets anyone may load, whatever the state of their workspace: the
# stylesheets/scripts/fonts every page needs and the legal pages checkout links to.
BILLING_GATE_OPEN_ENDPOINTS = {"logout", "static", "legal_index", "legal_page", "api_health"}


@app.before_request
def enforce_workspace_billing_window():
    if (not has_request_context() or not current_user.is_authenticated
            or request.endpoint in BILLING_GATE_OPEN_ENDPOINTS):
        return
    # Platform staff administer paying companies without owning a subscription.
    if current_user.platform_owner and current_user.active:
        return
    membership = current_membership()
    if not membership or not membership.company:
        pending_membership = CompanyMembership.query.filter_by(user_id=current_user.id, role="company_admin",
                                                               status="verified_pending_billing").first()
        pending_subscription = (CompanySubscription.query.filter_by(company_id=pending_membership.company_id)
                                .order_by(CompanySubscription.id.desc()).first() if pending_membership else None)
        if (request.endpoint in {"subscription_checkout", "checkout_pending"}
                and current_user.email_verified and pending_subscription
                and pending_subscription.status in {"pending", "checkout_started"}):
            return
        logout_user()
        return redirect(url_for("login"))
    company = membership.company
    subscription = (CompanySubscription.query.filter_by(company_id=company.id)
                    .order_by(CompanySubscription.id.desc()).first())
    expired = company.status != "active"
    billing_expired = False
    if subscription and subscription.status in {"canceled", "unpaid"}:
        billing_expired = not subscription.current_period_end or subscription.current_period_end <= now_utc()
        expired = expired or billing_expired
    if subscription and subscription.cancel_at_period_end:
        billing_expired = (not subscription.current_period_end or
                           subscription.current_period_end <= now_utc())
        expired = expired or billing_expired
    if subscription and subscription.status == "past_due":
        try:
            grace_days = max(0, min(30, int(os.environ.get("BILLING_GRACE_DAYS", "7"))))
        except ValueError:
            grace_days = 7
        grace_started = subscription.past_due_since or subscription.updated_at
        billing_expired = grace_started + timedelta(days=grace_days) <= now_utc()
        expired = expired or billing_expired
    if expired:
        deadline = subscription_retrieval_deadline(subscription)
        if (company.status != "suspended" and membership.role == "company_admin"
                and deadline and now_utc() < deadline):
            company.status = "billing_suspended"
            db.session.commit()
            g.retrieval_only = True
            # Only the verified account holder may retrieve existing objects.
            # Public viewers, employees, uploads and administrative edits stay blocked.
            if request.method not in {"GET", "HEAD"}:
                abort(403, "This workspace is restricted to file retrieval.")
            if request.endpoint in {"retrieve_workspace", "protected_file", "static"}:
                return
            return redirect(url_for("retrieve_workspace"))
        # Keep owner suspension separate so a later successful invoice cannot
        # silently undo an administrative access decision.
        if company.status != "suspended":
            company.status = "billing_suspended" if billing_expired else "suspended"
        if not billing_expired:
            for member in CompanyMembership.query.filter_by(company_id=company.id).all():
                member.status = "suspended"
                member.user.active = False
        db.session.commit()
        logout_user()
        flash("Workspace access is paused. Project data and uploads have been preserved.", "error")
        return redirect(url_for("login"))
    if membership.role == "employee" and not company_feature_enabled("employee_accounts", company.id):
        logout_user()
        flash("Employee access is not included in this workspace plan.", "error")
        return redirect(url_for("login"))


def ext_allowed(filename, allowed):
    return bool(filename and "." in filename and filename.rsplit(".", 1)[1].lower() in allowed)


def clean_line(value, limit):
    """One-line user text: drop control characters (CR/LF, tabs, NUL) and trim to a length limit."""
    return re.sub(r"[\x00-\x1f\x7f]+", " ", str(value or "")).strip()[:limit]


UPLOAD_HEAD_BYTES = 8192
_MARKUP_IN_TEXT = re.compile(rb"<\s*(?:!doctype|html|script|svg|iframe|object|embed)\b|javascript:", re.I)


def upload_signature_ok(ext, head):
    """Check an upload's first bytes against its extension.

    Blocks disguised or suspicious files (an executable or web page renamed to
    .pdf/.jpg/.mp4, HTML or script hidden in a .txt/.csv). Unknown types fail."""
    ext = (ext or "").lower()
    if ext == "pdf":
        return head.startswith(b"%PDF-")
    if ext in {"jpg", "jpeg"}:
        return head.startswith(b"\xff\xd8\xff")
    if ext == "png":
        return head.startswith(b"\x89PNG\r\n\x1a\n")
    if ext == "webp":
        return head.startswith(b"RIFF") and head[8:12] == b"WEBP"
    if ext in {"tif", "tiff"}:
        return head[:4] in {b"II*\x00", b"MM\x00*", b"II+\x00", b"MM\x00+"}
    if ext in {"zip", "docx", "xlsx"}:
        return head[:4] in {b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"}
    if ext == "glb":
        return head.startswith(b"glTF")
    if ext in {"las", "laz"}:
        return head.startswith(b"LASF")
    if ext == "e57":
        return head.startswith(b"ASTM-E57")
    if ext in {"mp4", "m4v", "mov"}:
        return head[4:8] in {b"ftyp", b"moov", b"mdat", b"wide", b"free", b"skip", b"pnot"}
    if ext == "webm":
        return head.startswith(b"\x1aE\xdf\xa3")
    if ext == "avi":
        return head.startswith(b"RIFF") and head[8:12] == b"AVI "
    if ext in {"csv", "txt"}:
        text = head
        if head.startswith((b"\xff\xfe", b"\xfe\xff")):
            text = head.decode("utf-16", "ignore").encode("utf-8", "ignore")
        elif b"\x00" in head:
            return False
        return not _MARKUP_IN_TEXT.search(text)
    return False


DOWNLOAD_ONLY_EXTENSIONS = {"txt", "csv", "zip", "docx", "xlsx", "las", "laz", "e57"}


def video_signature_valid(stream, filename):
    """Require supported media container headers before saving uploaded files."""
    ext = extension(filename)
    try:
        position = stream.tell()
        header = stream.read(32)
        stream.seek(position)
    except (AttributeError, OSError, ValueError):
        return False
    if ext in {"mp4", "m4v", "mov"}:
        return len(header) >= 12 and header[4:8] == b"ftyp"
    if ext == "webm":
        return header.startswith(b"\x1a\x45\xdf\xa3")
    if ext == "avi":
        return len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"AVI "
    return False


def video_signature_valid_bytes(header, filename):
    return video_signature_valid(BytesIO(header or b""), filename)


def extension(filename):
    return Path(filename).suffix.lower().lstrip(".")


def human_size(n):
    n = n or 0
    units = ["B", "KB", "MB", "GB", "TB"]
    i = 0
    x = float(n)
    while x >= 1024 and i < len(units) - 1:
        x /= 1024
        i += 1
    return f"{x:.1f} {units[i]}"


app.jinja_env.filters["filesize"] = human_size
app.jinja_env.filters["tags"] = lambda value: ", ".join(parse_tags(value))


def parse_tags(value):
    if not value:
        return []
    if isinstance(value, (list, tuple, set)):
        raw = list(value)
    else:
        try:
            raw = json.loads(value)
            if not isinstance(raw, list):
                raw = str(value).split(",")
        except (json.JSONDecodeError, TypeError):
            raw = str(value).split(",")
    cleaned = []
    seen = set()
    for tag in raw:
        tag = re.sub(r"\s+", " ", str(tag).strip())
        if not tag:
            continue
        tag = tag[: app.config["MAX_TAG_LENGTH"]]
        key = tag.casefold()
        if key not in seen:
            seen.add(key)
            cleaned.append(tag)
        if len(cleaned) >= app.config["MAX_TAGS"]:
            break
    return cleaned


def tags_from_request():
    values = request.form.getlist("tags")
    if len(values) == 1 and "," in values[0]:
        values = values[0].split(",")
    if request.is_json:
        payload = request.get_json(silent=True) or {}
        values = payload.get("tags", values)
    return parse_tags(values)


def safe_name(filename):
    name = secure_filename(filename or "")
    if not name:
        name = "upload"
    return name[:240]


def unique_filename(original):
    return f"{secrets.token_hex(12)}_{safe_name(original)}"


def sha256_file(path, chunk_size=8 * 1024 * 1024):
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


STORAGE_FILE_MODELS = (Flight, ProjectFile, ProjectSiteMap, ProjectPhotoReference, ProjectPinnedPhoto) + WALKTHROUGH_FILE_MODELS + (MediaVideo, ProjectScan)


@contextmanager
def company_wide_queries():
    """Run ORM queries without the per-user project filter (callers filter by company).

    Quota must count every file in the company. Without this, an employee's
    tenant scope hides other projects' files and the quota check undercounts.
    """
    previous = getattr(g, "resolving_company_scope", False) if has_request_context() else False
    if has_request_context():
        g.resolving_company_scope = True
    try:
        yield
    finally:
        if has_request_context():
            g.resolving_company_scope = previous


def company_storage_bytes(company_id):
    with company_wide_queries():
        return sum(
            db.session.query(func.coalesce(func.sum(model.file_size), 0))
            .filter_by(company_id=company_id).scalar() or 0
            for model in STORAGE_FILE_MODELS
        )


def company_reserved_bytes(company_id, now=None):
    """Bytes held by unfinished uploads (local reservations and in-flight R2 transfers)."""
    now = now or now_utc()
    with company_wide_queries():
        local_reserved = (db.session.query(func.coalesce(func.sum(StorageReservation.file_size), 0))
                          .filter(StorageReservation.company_id == company_id,
                                  StorageReservation.expires_at > now).scalar() or 0)
        cloud_reserved = (db.session.query(func.coalesce(func.sum(UploadTransfer.file_size), 0))
                          .filter(UploadTransfer.company_id == company_id,
                                  UploadTransfer.status.in_(("starting", "uploading")),
                                  UploadTransfer.expires_at > now).scalar() or 0)
    return local_reserved + cloud_reserved


def company_storage_limit_bytes(company, subscription=None):
    """Return the effective quota used for upload enforcement and reporting."""
    if company is not None and company.storage_limit_override_bytes is not None:
        return company.storage_limit_override_bytes
    if subscription is None and company is not None:
        subscription = (CompanySubscription.query.filter_by(company_id=company.id)
                        .order_by(CompanySubscription.id.desc()).first())
    if subscription and subscription.plan:
        return (company.storage_limit_bytes if subscription.plan.custom_pricing
                else subscription.plan.storage_limit_bytes)
    return company.storage_limit_bytes if company else 0


def lock_company_quota(company_id):
    """Serialize limit checks and reservations for one tenant."""
    result = db.session.execute(text("UPDATE company SET status = status WHERE id = :company_id"),
                                {"company_id": company_id})
    if not result.rowcount:
        return None
    company = Company.query.filter_by(id=company_id).first()
    if company:
        db.session.refresh(company)
    return company


def reserve_company_storage(company_id, file_size, *, replacing_size=0):
    """Atomically reserve quota before a regular local or R2-backed upload starts."""
    if file_size < 0:
        raise ValueError("The uploaded file size is invalid.")
    company = lock_company_quota(company_id)
    if not company or company.status != "active":
        db.session.rollback()
        raise ValueError("This workspace is not active for uploads.")
    now = now_utc()
    StorageReservation.query.filter(
        StorageReservation.company_id == company.id,
        StorageReservation.expires_at <= now,
    ).delete(synchronize_session=False)
    limit = company_storage_limit_bytes(company)
    used = company_storage_bytes(company.id)
    reserved_size = max(0, file_size - max(0, replacing_size))
    if not limit or used + company_reserved_bytes(company.id, now) + reserved_size > limit:
        db.session.rollback()
        raise ValueError("The upload would exceed the company storage allowance.")
    reservation = StorageReservation(
        id=str(uuid4()), company_id=company.id, user_id=current_user.id,
        file_size=reserved_size, expires_at=now + timedelta(hours=24),
    )
    db.session.add(reservation)
    db.session.commit()
    return reservation.id


def complete_storage_reservation(reservation_id):
    """Remove a reservation in the same transaction that writes file metadata."""
    if not reservation_id:
        return
    reservation = StorageReservation.query.filter_by(id=reservation_id).first()
    if reservation:
        company = lock_company_quota(reservation.company_id)
        if not company:
            abort(404)
        db.session.delete(reservation)


def release_storage_reservation(reservation_id):
    """Release quota after a duplicate or failed upload without affecting other tenants."""
    if not reservation_id:
        return
    reservation = StorageReservation.query.filter_by(id=reservation_id).first()
    if reservation:
        company = lock_company_quota(reservation.company_id)
        if company:
            db.session.delete(reservation)
            db.session.commit()


def aggregate_company_storage(company_ids):
    """Aggregate tenant and project usage in a fixed number of grouped queries."""
    company_ids = set(company_ids)
    totals = {company_id: 0 for company_id in company_ids}
    by_project = {company_id: {} for company_id in company_ids}
    if not company_ids:
        return totals, by_project
    for model in STORAGE_FILE_MODELS:
        company_rows = db.session.query(
            model.company_id, func.coalesce(func.sum(model.file_size), 0)
        ).filter(model.company_id.in_(company_ids)).group_by(model.company_id).all()
        for company_id, amount in company_rows:
            totals[company_id] += int(amount or 0)
        project_rows = db.session.query(
            model.company_id, model.project, func.coalesce(func.sum(model.file_size), 0)
        ).filter(model.company_id.in_(company_ids)).group_by(model.company_id, model.project).all()
        for company_id, project, amount in project_rows:
            project_name = project or "Unassigned"
            by_project[company_id][project_name] = (
                by_project[company_id].get(project_name, 0) + int(amount or 0))
    return totals, by_project


def save_upload(file_storage, *, replacing_size=0):
    """Save an uploaded file safely and return (filename, size, sha256)."""
    original = safe_name(file_storage.filename)
    try:
        head_stream = file_storage.stream
        head_start = head_stream.tell()
        head = head_stream.read(UPLOAD_HEAD_BYTES)
        head_stream.seek(head_start)
    except (AttributeError, OSError, ValueError) as exc:
        raise ValueError("The upload could not be read.") from exc
    if not upload_signature_ok(extension(original), head):
        raise ValueError(f"This file does not match its .{extension(original) or 'unknown'} type, so it was blocked.")
    filename = unique_filename(original)
    destination = UPLOAD_DIR / filename
    company_id = None
    reservation_id = None
    if current_user.is_authenticated:
        company_id = current_company_id()
        if not company_id:
            raise ValueError("This workspace is not active for uploads.")
        try:
            stream = file_storage.stream
            position = stream.tell()
            stream.seek(0, os.SEEK_END)
            expected_size = stream.tell()
            stream.seek(position)
        except (AttributeError, OSError, ValueError) as exc:
            raise ValueError("The upload size could not be verified.") from exc
        reservation_id = reserve_company_storage(company_id, expected_size, replacing_size=replacing_size)
    try:
        file_storage.save(destination)
        size = destination.stat().st_size
        if reservation_id and size != expected_size:
            raise ValueError("The uploaded file size changed while it was being saved.")
    except Exception:
        destination.unlink(missing_ok=True)
        if reservation_id:
            release_storage_reservation(reservation_id)
        raise
    try:
        checksum = sha256_file(destination)
    except Exception:
        destination.unlink(missing_ok=True)
        release_storage_reservation(reservation_id)
        raise
    if cloud_storage_enabled():
        if company_id is None:
            destination.unlink(missing_ok=True)
            release_storage_reservation(reservation_id)
            raise ValueError("Sign in to upload files to private cloud storage.")
        object_key = f"companies/{company_id}/{filename}"
        try:
            content_type = mimetypes.guess_type(original)[0] or "application/octet-stream"
            R2Storage().upload_file(destination, object_key, content_type)
        except Exception:
            destination.unlink(missing_ok=True)
            release_storage_reservation(reservation_id)
            raise
        destination.unlink(missing_ok=True)
        filename = R2_FILENAME_PREFIX + object_key
    return filename, size, checksum, original, reservation_id


PROJECT_MODELS = (Flight, ProjectFile, ProjectAccess, ProjectSiteMap, ProjectPhotoReference,
                  ProjectPhotoAnnotation, ProjectPinnedPhoto, ProjectSiteSetup, ProjectFlightPath, ProjectMapPin,
                  WalkthroughSheet, WalkthroughModel, WalkthroughSession, MediaVideo, ProjectScan,
                  ProjectUtilityLine)


def company_project_names(company_id):
    """Return every project known to a company, including setup-only/photo-only projects."""
    names = set()
    if not company_id:
        return names
    for model in PROJECT_MODELS:
        names.update(value for (value,) in model.query.with_entities(model.project)
                     .filter_by(company_id=company_id).all() if value)
    return names


def project_capacity_available(project):
    company_id = current_company_id()
    if not company_id or not project:
        return False
    company = lock_company_quota(company_id)
    if not company or company.status != "active":
        db.session.rollback()
        return False
    projects = company_project_names(company_id)
    if project in projects:
        return True
    subscription = CompanySubscription.query.filter_by(company_id=company_id).order_by(CompanySubscription.id.desc()).first()
    company = Company.query.filter_by(id=company_id).first()
    limit = company.project_limit if company and company.project_limit is not None else (
        subscription.plan.project_limit if subscription and subscription.plan else None)
    if limit is None:
        return True
    return len(projects) < limit


def delete_stored_file(filename):
    if not filename:
        return
    if is_r2_filename(filename):
        try:
            R2Storage().delete(r2_object_key(filename))
        except Exception:
            app.logger.exception("Could not delete R2 object %s", filename)
        return
    path = UPLOAD_DIR / Path(filename).name
    try:
        path.resolve().relative_to(UPLOAD_DIR.resolve())
    except ValueError:
        return
    if path.exists() and path.is_file():
        path.unlink()


def parse_date(value, fallback=None):
    if isinstance(value, date):
        return value
    try:
        return datetime.strptime(str(value), "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return fallback


def viewer_access_active(access):
    return bool(access and not access.revoked_at
                and (not access.expires_at or access.expires_at > now_utc()))


def share_allow_list(access):
    """Lower-cased allow-list of emails permitted to open a share with Google."""
    if not access or not access.client_emails:
        return []
    return [e.strip().lower() for e in access.client_emails.replace("\n", ",").split(",") if e.strip()]


def google_oauth_enabled():
    """True when a Google OAuth client is configured, so viewers can sign in
    with Google instead of confirming an emailed one-time code."""
    return bool(os.environ.get("GOOGLE_OAUTH_CLIENT_ID", "").strip()
                and os.environ.get("GOOGLE_OAUTH_CLIENT_SECRET", "").strip())


def _google_verified_email(code, redirect_uri):
    """Exchange a Google authorization code for the signed-in account's verified
    email address (lower-cased), or None if it is missing or unverified."""
    data = urlencode({
        "code": code,
        "client_id": os.environ["GOOGLE_OAUTH_CLIENT_ID"].strip(),
        "client_secret": os.environ["GOOGLE_OAUTH_CLIENT_SECRET"].strip(),
        "redirect_uri": redirect_uri,
        "grant_type": "authorization_code",
    }).encode()
    token_req = URLRequest("https://oauth2.googleapis.com/token", data=data,
                           headers={"Content-Type": "application/x-www-form-urlencoded"})
    with urlopen(token_req, timeout=15) as resp:
        payload = json.loads(resp.read().decode())
    access_token = payload.get("access_token")
    if not access_token:
        return None
    info_req = URLRequest("https://openidconnect.googleapis.com/v1/userinfo",
                          headers={"Authorization": f"Bearer {access_token}"})
    with urlopen(info_req, timeout=15) as resp:
        info = json.loads(resp.read().decode())
    email = (info.get("email") or "").strip().lower()
    return email if email and info.get("email_verified") else None


def _email_optout_token(email):
    normalized = (email or "").strip().lower().encode()
    sig = hmac.new(app.config["SECRET_KEY"].encode(), normalized, hashlib.sha256).hexdigest()[:32]
    return normalized.hex() + "." + sig


def _email_from_optout_token(token):
    try:
        hex_email, sig = token.rsplit(".", 1)
        email = bytes.fromhex(hex_email).decode().strip().lower()
    except (ValueError, UnicodeDecodeError):
        return None
    if not email:
        return None
    expected = hmac.new(app.config["SECRET_KEY"].encode(), email.encode(), hashlib.sha256).hexdigest()[:32]
    return email if hmac.compare_digest(sig, expected) else None


def email_opted_out(email):
    return bool(email) and EmailOptOut.query.filter_by(email=email.strip().lower()).first() is not None


def email_unsubscribe_url(email):
    base = (app.config.get("PUBLIC_APP_URL") or "https://app.captureiv.com").rstrip("/")
    return f"{base}/email/unsubscribe/{_email_optout_token(email)}"


def email_footer(recipient):
    support = os.environ.get("LEGAL_CONTACT_EMAIL", "").strip() or "support@captureiv.com"
    return ("\n\n-- \nCapture IV · " + support + "\n"
            "Don't want non-essential email from Capture IV? Opt out here: "
            + email_unsubscribe_url(recipient))


def normalize_client_emails(value):
    recipients = []
    for entry in re.split(r"[\s,;]+", str(value or "").strip()):
        email = entry.strip().lower()
        if not email:
            continue
        if not re.fullmatch(r"[^\s@,;]+@[^\s@,;]+\.[^\s@,;]+", email):
            raise ValueError("Enter valid client email addresses separated by commas or new lines.")
        if email not in recipients:
            recipients.append(email)
    if len(recipients) > 30:
        raise ValueError("A project can have at most 30 client email recipients.")
    return recipients


def send_project_access_code_email(access, recipients, code, *, previous_message_id=""):
    """Send the new project code as a threaded message to configured recipients."""
    recipients = [r for r in (recipients or []) if not email_opted_out(r)]
    if not recipients:
        return None
    host = os.environ.get("SMTP_HOST", "").strip()
    if not host:
        return None
    origin = app.config.get("PUBLIC_APP_URL", "").rstrip("/") or "https://app.captureiv.com"
    body = (f"Your weekly access code for {access.project} is {code}.\n\n"
            f"Open the project link and enter this code: {origin}/share/{access.share_token}\n\n"
            "This code changes weekly. If you did not expect this message, contact your project administrator.")
    last_message_id = ""
    with smtplib.SMTP(host, int(os.environ.get("SMTP_PORT", "587")), timeout=15) as server:
        server.starttls()
        username, password = os.environ.get("SMTP_USERNAME", ""), os.environ.get("SMTP_PASSWORD", "")
        if username:
            server.login(username, password)
        # Send one message per recipient (private) so each gets its own
        # one-click unsubscribe link.
        for recipient in recipients:
            message = EmailMessage()
            message["Subject"] = f"Weekly project access code — {clean_line(access.project, 160)}"
            message["From"] = os.environ.get("MAIL_FROM", "Capture IV <no-reply@captureiv.com>")
            message["To"] = recipient
            message["Message-ID"] = make_msgid(domain="captureiv.com")
            message["List-Unsubscribe"] = f"<{email_unsubscribe_url(recipient)}>"
            if previous_message_id:
                message["In-Reply-To"] = previous_message_id
                message["References"] = previous_message_id
            message.set_content(body + email_footer(recipient))
            server.send_message(message)
            last_message_id = message["Message-ID"]
    return last_message_id


def send_share_invites(access, emails):
    """Email newly allow-listed clients an invitation with the project link and
    access code. Opted-out addresses are skipped. Returns the number sent."""
    origin = app.config.get("PUBLIC_APP_URL", "").rstrip("/") or "https://app.captureiv.com"
    link = f"{origin}/share/{access.share_token}"
    how = ("Open the link and enter the access code below"
           + (", or continue with Google using this email address." if google_oauth_enabled()
              else "."))
    sent = 0
    for email in emails:
        if email_opted_out(email):
            continue
        body = (f"You've been given access to the {access.project} project on Capture IV.\n\n"
                f"Open the project viewer:\n{link}\n\n"
                f"Access code: {access.access_keyword}\n\n"
                f"{how}")
        try:
            if send_account_email(email, f"You've been invited to {access.project} on Capture IV", body):
                sent += 1
        except Exception:
            app.logger.exception("Share invite email failed")
    return sent


def parse_datetime(value):
    if not value:
        return None
    for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            pass
    return None


def request_geo_center():
    """Read coarse coordinates only when the trusted hosting edge supplies them."""
    candidates = [
        (request.headers.get("CF-IPLatitude"), request.headers.get("CF-IPLongitude")),
        (request.headers.get("X-Vercel-IP-Latitude"), request.headers.get("X-Vercel-IP-Longitude")),
    ]
    city_pair = request.headers.get("X-AppEngine-CityLatLong", "").split(",", 1)
    if len(city_pair) == 2:
        candidates.append((city_pair[0], city_pair[1]))
    for raw_lat, raw_lng in candidates:
        try:
            lat, lng = float(raw_lat), float(raw_lng)
        except (TypeError, ValueError):
            continue
        if math.isfinite(lat) and math.isfinite(lng) and -90 <= lat <= 90 and -180 <= lng <= 180:
            return lat, lng
    return 39.8283, -98.5795


def audit(action, resource_type="", resource_id="", detail=""):
    try:
        entry = AuditLog(
            user_id=current_user.id if current_user.is_authenticated else None,
            action=action,
            resource_type=resource_type,
            resource_id=str(resource_id),
            detail=detail[:4000],
            ip_address=(request.remote_addr or "")[:80],
        )
        db.session.add(entry)
        db.session.commit()
    except Exception:
        db.session.rollback()


def migrate_sqlite():
    """Apply the versioned SaaS foundation migration without deleting existing data."""
    inspector = inspect(db.engine)
    existing_tables = set(inspector.get_table_names())
    if not existing_tables:
        db.create_all()
        db.session.add_all([SchemaMigration(revision=CURRENT_SCHEMA_REVISION),
                            SchemaMigration(revision=ENTERPRISE_SCHEMA_REVISION),
                            SchemaMigration(revision=VIEWER_ACCESS_SCHEMA_REVISION),
                            SchemaMigration(revision=RATE_LIMIT_INDEX_SCHEMA_REVISION),
                            SchemaMigration(revision=R2_UPLOAD_SCHEMA_REVISION),
                            SchemaMigration(revision=SHARE_TOKEN_SCHEMA_REVISION),
                            SchemaMigration(revision=PAST_DUE_SCHEMA_REVISION),
                            SchemaMigration(revision=STORAGE_RESERVATION_SCHEMA_REVISION),
                            SchemaMigration(revision=COMPANY_LIMIT_OVERRIDE_SCHEMA_REVISION),
                            SchemaMigration(revision=SCHEDULED_CANCELLATION_SCHEMA_REVISION),
                            SchemaMigration(revision=PLAN_FEATURE_SCHEMA_REVISION),
                            SchemaMigration(revision=PINNED_PHOTO_SCHEMA_REVISION),
                            SchemaMigration(revision=SAAS_BILLING_SCHEMA_REVISION),
                            SchemaMigration(revision=BILLING_PERIOD_START_SCHEMA_REVISION),
                            SchemaMigration(revision=DEMO_WORKSPACE_SCHEMA_REVISION),
                            SchemaMigration(revision=SITE_BOUNDARY_SCHEMA_REVISION),
                            SchemaMigration(revision=PROJECT_CODE_EMAIL_SCHEMA_REVISION),
                            SchemaMigration(revision=WALKTHROUGH_SCHEMA_REVISION),
                            SchemaMigration(revision=WALKTHROUGH_CAPTURE_SCHEMA_REVISION),
                            SchemaMigration(revision=SHARE_KEYWORD_SCHEMA_REVISION),
                            SchemaMigration(revision=EMAIL_OPTOUT_SCHEMA_REVISION),
                            SchemaMigration(revision=SHARE_LINK_CODE_SCHEMA_REVISION),
                            SchemaMigration(revision=MEDIA_LIBRARY_SCHEMA_REVISION),
                            SchemaMigration(revision=PROJECT_SCAN_SCHEMA_REVISION)])
        db.session.commit()
        return
    if "schema_migration" in existing_tables and db.session.get(SchemaMigration, CURRENT_SCHEMA_REVISION):
        apply_enterprise_schema_migration()
        apply_viewer_access_schema_migration()
        apply_rate_limit_index_migration()
        apply_r2_upload_schema_migration()
        apply_share_token_schema_migration()
        apply_past_due_schema_migration()
        apply_storage_reservation_schema_migration()
        apply_company_limit_override_migration()
        apply_scheduled_cancellation_migration()
        apply_plan_feature_migration()
        apply_pinned_photo_migration()
        apply_saas_billing_migration()
        apply_billing_period_start_migration()
        apply_demo_workspace_schema_migration()
        apply_site_boundary_migration()
        apply_site_boundary_name_migration()
        apply_site_image_bounds_migration()
        apply_share_tabs_migration()
        apply_project_code_email_migration()
        apply_share_keyword_migration()
        apply_email_optout_migration()
        apply_share_link_code_migration()
        apply_walkthrough_migration()
        apply_walkthrough_capture_migration()
        apply_media_library_migration()
        apply_project_scan_migration()
        apply_utility_lines_migration()
        return

    timestamp_type = migration_timestamp_type()
    bool_true = migration_boolean_column(default=True)
    bool_false = migration_boolean_column(default=False)
    expected = {
        "user": {
            "last_login_at": timestamp_type,
            "email": "VARCHAR(254)", "email_verified": bool_true,
            "platform_owner": bool_false,
        },
        "flight": {
            "company_id": "INTEGER", "project": "VARCHAR(160)", "area": "VARCHAR(160)", "tags": "TEXT",
            "notes": "TEXT", "drone": "VARCHAR(120)", "pilot": "VARCHAR(120)",
            "client": "VARCHAR(160)", "captured_at": timestamp_type, "latitude": "FLOAT",
            "longitude": "FLOAT", "checksum_sha256": "VARCHAR(64)",
            "status": "VARCHAR(30)", "view_count": "INTEGER", "download_count": "INTEGER",
        },
        "project_file": {
            "company_id": "INTEGER", "project": "VARCHAR(160)", "tags": "TEXT", "notes": "TEXT",
            "original_filename": "VARCHAR(500)", "file_size": "BIGINT",
            "checksum_sha256": "VARCHAR(64)", "download_count": "INTEGER",
        },
        "project_access": {"company_id": "INTEGER", "allow_overview": bool_false,
                           "allow_media": bool_false, "allow_documents": bool_false,
                           "allow_flight_scans": bool_true, "allow_walkthrough": bool_true,
                           "client_emails": "TEXT NOT NULL DEFAULT ''",
                           "access_keyword": "VARCHAR(80) NOT NULL DEFAULT ''",
                           "access_mode": "VARCHAR(10) NOT NULL DEFAULT 'email'",
                           "code_attempts": "INTEGER NOT NULL DEFAULT 0",
                           "code_email_message_id": "VARCHAR(255) NOT NULL DEFAULT ''",
                           "last_code_email_at": timestamp_type},
        "project_site_map": {"company_id": "INTEGER", "file_size": "BIGINT NOT NULL DEFAULT 0"},
        "project_photo_reference": {"company_id": "INTEGER", "file_size": "BIGINT NOT NULL DEFAULT 0"},
        "project_photo_annotation": {"company_id": "INTEGER"},
        "project_site_setup": {"company_id": "INTEGER", "boundary_json": "TEXT NOT NULL DEFAULT '[]'"},
        "project_flight_path": {"company_id": "INTEGER"},
        "project_map_pin": {"company_id": "INTEGER"},
        "company_subscription": {"stripe_event_created": "BIGINT NOT NULL DEFAULT 0"},
        "company": {"is_demo": bool_false},
    }
    for table, columns in expected.items():
        if table not in existing_tables:
            continue
        current = {c["name"] for c in inspect(db.engine).get_columns(table)}
        for column, sql_type in columns.items():
            if column not in current:
                db.session.execute(text(f'ALTER TABLE "{table}" ADD COLUMN "{column}" {sql_type}'))
    db.session.commit()
    db.create_all()
    migrate_tenant_unique_indexes()

    # Normalize NULLs introduced by migrations.
    db.session.execute(text("UPDATE flight SET tags='[]' WHERE tags IS NULL"))
    db.session.execute(text("UPDATE flight SET project='Main Project' WHERE project IS NULL"))
    db.session.execute(text("UPDATE flight SET status='ready' WHERE status IS NULL"))
    db.session.execute(text("UPDATE flight SET view_count=0 WHERE view_count IS NULL"))
    db.session.execute(text("UPDATE flight SET download_count=0 WHERE download_count IS NULL"))
    db.session.execute(text("UPDATE project_file SET tags='[]' WHERE tags IS NULL"))
    db.session.execute(text("UPDATE project_file SET project='Main Project' WHERE project IS NULL"))
    db.session.execute(text("UPDATE project_file SET download_count=0 WHERE download_count IS NULL"))
    db.session.commit()

    # Assign pre-SaaS records to a finite legacy workspace. New registrations are
    # already associated with their own pending companies and are left untouched.
    has_legacy_data = any(model.query.count() for model in (User, Flight, ProjectFile, ProjectAccess))
    if has_legacy_data:
        legacy = Company.query.filter_by(name="Legacy workspace").first()
        if not legacy:
            disk_usage = sum(path.stat().st_size for path in UPLOAD_DIR.rglob("*") if path.is_file())
            row_usage = sum(db.session.query(func.coalesce(func.sum(model.file_size), 0)).scalar() or 0
                            for model in STORAGE_FILE_MODELS)
            legacy = Company(name="Legacy workspace", status="active",
                             storage_limit_bytes=max(disk_usage, row_usage) + 1024**3)
            db.session.add(legacy)
            db.session.flush()
        for model in (Flight, ProjectFile, ProjectAccess, ProjectSiteMap, ProjectPhotoReference,
                      ProjectPhotoAnnotation, ProjectPinnedPhoto, ProjectSiteSetup, ProjectFlightPath, ProjectMapPin):
            model.query.filter(model.company_id.is_(None)).update({"company_id": legacy.id}, synchronize_session=False)
        for user in User.query.all():
            if not CompanyMembership.query.filter_by(user_id=user.id).first():
                db.session.add(CompanyMembership(company_id=legacy.id, user_id=user.id,
                                                 role="company_admin" if user.is_admin else "employee",
                                                 status="active" if user.active else "suspended"))
        legacy_projects = company_project_names(legacy.id)
        for membership in CompanyMembership.query.filter_by(company_id=legacy.id, role="employee").all():
            if not ProjectAssignment.query.filter_by(company_id=legacy.id, user_id=membership.user_id).first():
                db.session.add_all(ProjectAssignment(company_id=legacy.id, user_id=membership.user_id, project=name)
                                   for name in sorted(legacy_projects))
        db.session.commit()
    db.session.add(SchemaMigration(revision=CURRENT_SCHEMA_REVISION))
    db.session.commit()
    apply_enterprise_schema_migration()
    apply_viewer_access_schema_migration()
    apply_rate_limit_index_migration()
    apply_r2_upload_schema_migration()
    apply_share_token_schema_migration()
    apply_past_due_schema_migration()
    apply_storage_reservation_schema_migration()
    apply_company_limit_override_migration()
    apply_scheduled_cancellation_migration()
    apply_demo_workspace_schema_migration()
    apply_plan_feature_migration()
    apply_pinned_photo_migration()
    apply_saas_billing_migration()
    apply_billing_period_start_migration()
    apply_site_boundary_migration()
    apply_site_boundary_name_migration()
    apply_site_image_bounds_migration()
    apply_share_tabs_migration()
    apply_project_code_email_migration()
    apply_share_keyword_migration()
    apply_email_optout_migration()
    apply_share_link_code_migration()
    apply_walkthrough_migration()
    apply_walkthrough_capture_migration()
    apply_media_library_migration()
    apply_project_scan_migration()
    apply_utility_lines_migration()


def apply_enterprise_schema_migration():
    """Add Enterprise provisioning fields as the second tracked schema revision."""
    if db.session.get(SchemaMigration, ENTERPRISE_SCHEMA_REVISION):
        return
    tables = set(inspect(db.engine).get_table_names())
    expected = {
        "company": {"project_limit": "INTEGER", "employee_limit": "INTEGER"},
        "company_subscription": {"stripe_price_id_override": "VARCHAR(160)", "custom_amount_cents": "INTEGER"},
        "enterprise_request": {"company_id": "INTEGER", "admin_user_id": "INTEGER"},
    }
    for table, columns in expected.items():
        if table not in tables:
            continue
        present = {column["name"] for column in inspect(db.engine).get_columns(table)}
        for name, sql_type in columns.items():
            if name not in present:
                db.session.execute(text(f'ALTER TABLE "{table}" ADD COLUMN "{name}" {sql_type}'))
    db.session.commit()
    db.create_all()
    with db.engine.begin() as connection:
        connection.execute(text('CREATE INDEX IF NOT EXISTS "ix_enterprise_request_company_id" ON "enterprise_request" (company_id)'))
        connection.execute(text('CREATE INDEX IF NOT EXISTS "ix_enterprise_request_admin_user_id" ON "enterprise_request" (admin_user_id)'))
    db.session.add(SchemaMigration(revision=ENTERPRISE_SCHEMA_REVISION))
    db.session.commit()


def apply_viewer_access_schema_migration():
    """Add expiry and revocation timestamps without invalidating existing viewer links."""
    if db.session.get(SchemaMigration, VIEWER_ACCESS_SCHEMA_REVISION):
        return
    tables = set(inspect(db.engine).get_table_names())
    if "project_access" in tables:
        columns = {column["name"] for column in inspect(db.engine).get_columns("project_access")}
        for name in ("expires_at", "revoked_at"):
            if name not in columns:
                db.session.execute(text(f'ALTER TABLE "project_access" ADD COLUMN "{name}" TIMESTAMP'))
        db.session.commit()
    db.create_all()
    db.session.add(SchemaMigration(revision=VIEWER_ACCESS_SCHEMA_REVISION))
    db.session.commit()


def apply_rate_limit_index_migration():
    """Index the full rate-limit lookup so it stays efficient as events accumulate."""
    if db.session.get(SchemaMigration, RATE_LIMIT_INDEX_SCHEMA_REVISION):
        return
    db.create_all()
    with db.engine.begin() as connection:
        connection.execute(text(
            'CREATE INDEX IF NOT EXISTS "ix_rate_limit_route_subject_created" '
            'ON "rate_limit_event" (route, subject_hash, created_at)'
        ))
    db.session.add(SchemaMigration(revision=RATE_LIMIT_INDEX_SCHEMA_REVISION))
    db.session.commit()


def apply_r2_upload_schema_migration():
    """Create the additive table used to reserve quota for resumable R2 uploads."""
    if db.session.get(SchemaMigration, R2_UPLOAD_SCHEMA_REVISION):
        return
    db.create_all()
    with db.engine.begin() as connection:
        connection.execute(text(
            'CREATE INDEX IF NOT EXISTS "ix_upload_transfer_company_status_expiry" '
            'ON "upload_transfer" (company_id, status, expires_at)'
        ))
        connection.execute(text(
            'CREATE INDEX IF NOT EXISTS "ix_upload_transfer_user_fingerprint" '
            'ON "upload_transfer" (user_id, fingerprint)'
        ))
    db.session.add(SchemaMigration(revision=R2_UPLOAD_SCHEMA_REVISION))
    db.session.commit()


def apply_share_token_schema_migration():
    """Add independent opaque viewer URLs while preserving every legacy code."""
    if db.session.get(SchemaMigration, SHARE_TOKEN_SCHEMA_REVISION):
        return
    tables = set(inspect(db.engine).get_table_names())
    if "project_access" in tables:
        columns = {column["name"] for column in inspect(db.engine).get_columns("project_access")}
        if "share_token" not in columns:
            db.session.execute(text('ALTER TABLE "project_access" ADD COLUMN "share_token" VARCHAR(64)'))
            db.session.commit()
        for access in ProjectAccess.query.filter(ProjectAccess.share_token.is_(None)).all():
            access.share_token = secrets.token_urlsafe(32)
        db.session.commit()
    db.create_all()
    if "project_access" in set(inspect(db.engine).get_table_names()):
        with db.engine.begin() as connection:
            connection.execute(text(
                'CREATE UNIQUE INDEX IF NOT EXISTS "ix_project_access_share_token" '
                'ON "project_access" (share_token)'
            ))
    db.session.add(SchemaMigration(revision=SHARE_TOKEN_SCHEMA_REVISION))
    db.session.commit()


def apply_past_due_schema_migration():
    """Record the first failed-payment time so unrelated updates cannot reset grace."""
    if db.session.get(SchemaMigration, PAST_DUE_SCHEMA_REVISION):
        return
    tables = set(inspect(db.engine).get_table_names())
    if "company_subscription" in tables:
        columns = {column["name"] for column in inspect(db.engine).get_columns("company_subscription")}
        if "past_due_since" not in columns:
            db.session.execute(text('ALTER TABLE "company_subscription" ADD COLUMN "past_due_since" TIMESTAMP'))
        db.session.execute(text(
            "UPDATE company_subscription SET past_due_since = updated_at "
            "WHERE status = 'past_due' AND past_due_since IS NULL"
        ))
        db.session.commit()
    db.create_all()
    db.session.add(SchemaMigration(revision=PAST_DUE_SCHEMA_REVISION))
    db.session.commit()


def apply_storage_reservation_schema_migration():
    """Create the additive ledger for uploads that are not R2 multipart sessions."""
    if db.session.get(SchemaMigration, STORAGE_RESERVATION_SCHEMA_REVISION):
        return
    db.create_all()
    with db.engine.begin() as connection:
        connection.execute(text(
            'CREATE INDEX IF NOT EXISTS "ix_storage_reservation_company_expiry" '
            'ON "storage_reservation" (company_id, expires_at)'
        ))
    db.session.add(SchemaMigration(revision=STORAGE_RESERVATION_SCHEMA_REVISION))
    db.session.commit()


def apply_company_limit_override_migration():
    """Add an optional per-company storage allowance without changing existing limits."""
    if db.session.get(SchemaMigration, COMPANY_LIMIT_OVERRIDE_SCHEMA_REVISION):
        return
    columns = {column["name"] for column in inspect(db.engine).get_columns("company")}
    if "storage_limit_override_bytes" not in columns:
        db.session.execute(text('ALTER TABLE "company" ADD COLUMN "storage_limit_override_bytes" BIGINT'))
    db.session.add(SchemaMigration(revision=COMPANY_LIMIT_OVERRIDE_SCHEMA_REVISION))
    db.session.commit()


def apply_scheduled_cancellation_migration():
    """Persist Stripe's scheduled cancellation state for clear billing status."""
    if db.session.get(SchemaMigration, SCHEDULED_CANCELLATION_SCHEMA_REVISION):
        return
    columns = {column["name"] for column in inspect(db.engine).get_columns("company_subscription")}
    if "cancel_at_period_end" not in columns:
        db.session.execute(text(
            'ALTER TABLE "company_subscription" ADD COLUMN "cancel_at_period_end" '
            + migration_boolean_column(default=False)
        ))
    db.session.add(SchemaMigration(revision=SCHEDULED_CANCELLATION_SCHEMA_REVISION))
    db.session.commit()


def apply_plan_feature_migration():
    """Add explicit plan entitlements; existing plans retain every capability."""
    if db.session.get(SchemaMigration, PLAN_FEATURE_SCHEMA_REVISION):
        return
    columns = {column["name"] for column in inspect(db.engine).get_columns("subscription_plan")}
    if "features_json" not in columns:
        default_features = json.dumps(list(DEFAULT_PLAN_FEATURES), separators=(",", ":"))
        db.session.execute(text(
            'ALTER TABLE "subscription_plan" ADD COLUMN "features_json" TEXT NOT NULL '
            f"DEFAULT '{default_features}'"
        ))
    db.session.add(SchemaMigration(revision=PLAN_FEATURE_SCHEMA_REVISION))
    db.session.commit()


def apply_pinned_photo_migration():
    """Add private multi-image galleries for mapped photo pins."""
    if db.session.get(SchemaMigration, PINNED_PHOTO_SCHEMA_REVISION):
        return
    db.create_all()
    db.session.add(SchemaMigration(revision=PINNED_PHOTO_SCHEMA_REVISION))
    db.session.commit()


def apply_saas_billing_migration():
    """Create the additive annual refund-review table; retain billing history."""
    if db.session.get(SchemaMigration, SAAS_BILLING_SCHEMA_REVISION):
        return
    db.create_all()
    db.session.add(SchemaMigration(revision=SAAS_BILLING_SCHEMA_REVISION))
    db.session.commit()


def apply_billing_period_start_migration():
    """Store Stripe's actual current period start for annual refund reviews."""
    if db.session.get(SchemaMigration, BILLING_PERIOD_START_SCHEMA_REVISION):
        return
    columns = {column["name"] for column in inspect(db.engine).get_columns("company_subscription")}
    if "current_period_start" not in columns:
        db.session.execute(text(
            'ALTER TABLE "company_subscription" ADD COLUMN "current_period_start" '
            + migration_timestamp_type()
        ))
    db.session.add(SchemaMigration(revision=BILLING_PERIOD_START_SCHEMA_REVISION))
    db.session.commit()


def apply_demo_workspace_schema_migration():
    """Mark the explicitly provisioned, non-billable demonstration tenant."""
    if db.session.get(SchemaMigration, DEMO_WORKSPACE_SCHEMA_REVISION):
        return
    columns = {column["name"] for column in inspect(db.engine).get_columns("company")}
    if "is_demo" not in columns:
        db.session.execute(text(
            'ALTER TABLE "company" ADD COLUMN "is_demo" '
            + migration_boolean_column(default=False)
        ))
    db.session.add(SchemaMigration(revision=DEMO_WORKSPACE_SCHEMA_REVISION))
    db.session.commit()


def apply_site_boundary_migration():
    """Store a company-specific polygon for the project map boundary."""
    if db.session.get(SchemaMigration, SITE_BOUNDARY_SCHEMA_REVISION):
        return
    if "project_site_setup" in set(inspect(db.engine).get_table_names()):
        columns = {column["name"] for column in inspect(db.engine).get_columns("project_site_setup")}
        if "boundary_json" not in columns:
            db.session.execute(text(
                'ALTER TABLE "project_site_setup" ADD COLUMN "boundary_json" TEXT NOT NULL DEFAULT \'[]\''
            ))
    db.session.add(SchemaMigration(revision=SITE_BOUNDARY_SCHEMA_REVISION))
    db.session.commit()


def apply_site_boundary_name_migration():
    """Add a company-visible name for the saved project boundary."""
    tables = set(inspect(db.engine).get_table_names())
    if "project_site_setup" in tables:
        columns = {column["name"] for column in inspect(db.engine).get_columns("project_site_setup")}
        if "boundary_name" not in columns:
            db.session.execute(text(
                'ALTER TABLE "project_site_setup" ADD COLUMN "boundary_name" VARCHAR(160) NOT NULL DEFAULT \'\''
            ))
    if not db.session.get(SchemaMigration, SITE_BOUNDARY_NAME_SCHEMA_REVISION):
        db.session.add(SchemaMigration(revision=SITE_BOUNDARY_NAME_SCHEMA_REVISION))
    db.session.commit()  # never leave the ALTER's table lock open for later migrations


def apply_site_image_bounds_migration():
    """Store the site image placement with the project so every browser and client sees the same alignment."""
    tables = set(inspect(db.engine).get_table_names())
    if "project_site_setup" in tables:
        columns = {column["name"] for column in inspect(db.engine).get_columns("project_site_setup")}
        if "image_bounds_json" not in columns:
            db.session.execute(text(
                'ALTER TABLE "project_site_setup" ADD COLUMN "image_bounds_json" TEXT NOT NULL DEFAULT \'\''
            ))
    if not db.session.get(SchemaMigration, SITE_IMAGE_BOUNDS_SCHEMA_REVISION):
        db.session.add(SchemaMigration(revision=SITE_IMAGE_BOUNDS_SCHEMA_REVISION))
    db.session.commit()


def apply_share_tabs_migration():
    """Let admins pick which viewer tabs each client share shows. Existing shares
    keep what they showed before: all three tabs followed allow_media."""
    tables = set(inspect(db.engine).get_table_names())
    if "project_access" in tables:
        columns = {column["name"] for column in inspect(db.engine).get_columns("project_access")}
        for name in ("allow_flight_scans", "allow_walkthrough"):
            if name not in columns:
                db.session.execute(text(
                    f'ALTER TABLE "project_access" ADD COLUMN "{name}" {migration_boolean_column(default=True)}'
                ))
        if not db.session.get(SchemaMigration, SHARE_TABS_SCHEMA_REVISION):
            db.session.execute(text(
                'UPDATE "project_access" SET "allow_flight_scans" = "allow_media", "allow_walkthrough" = "allow_media"'
            ))
    if not db.session.get(SchemaMigration, SHARE_TABS_SCHEMA_REVISION):
        db.session.add(SchemaMigration(revision=SHARE_TABS_SCHEMA_REVISION))
    db.session.commit()


def apply_share_keyword_migration():
    """Add the custom share keyword column and the one-time-code table for
    email-restricted project shares."""
    if db.session.get(SchemaMigration, SHARE_KEYWORD_SCHEMA_REVISION):
        return
    tables = set(inspect(db.engine).get_table_names())
    if "project_access" in tables:
        columns = {column["name"] for column in inspect(db.engine).get_columns("project_access")}
        if "access_keyword" not in columns:
            db.session.execute(text(
                'ALTER TABLE "project_access" ADD COLUMN "access_keyword" VARCHAR(80) NOT NULL DEFAULT \'\''
            ))
    # Commit before create_all: it runs on a separate connection, and the new
    # share_access_otp table references project_access. On PostgreSQL an
    # uncommitted ALTER here would block that CREATE TABLE forever.
    db.session.commit()
    db.create_all()  # creates share_access_otp if it does not exist yet
    db.session.add(SchemaMigration(revision=SHARE_KEYWORD_SCHEMA_REVISION))
    db.session.commit()


def apply_email_optout_migration():
    """Create the email opt-out table used for unsubscribe handling."""
    if db.session.get(SchemaMigration, EMAIL_OPTOUT_SCHEMA_REVISION):
        return
    db.create_all()  # creates email_opt_out if it does not exist yet
    db.session.add(SchemaMigration(revision=EMAIL_OPTOUT_SCHEMA_REVISION))
    db.session.commit()


def apply_share_link_code_migration():
    """Add the share access-mode and code-attempt columns for link+code shares."""
    if db.session.get(SchemaMigration, SHARE_LINK_CODE_SCHEMA_REVISION):
        return
    tables = set(inspect(db.engine).get_table_names())
    if "project_access" in tables:
        columns = {column["name"] for column in inspect(db.engine).get_columns("project_access")}
        if "access_mode" not in columns:
            db.session.execute(text(
                'ALTER TABLE "project_access" ADD COLUMN "access_mode" VARCHAR(10) NOT NULL DEFAULT \'email\''
            ))
        if "code_attempts" not in columns:
            db.session.execute(text(
                'ALTER TABLE "project_access" ADD COLUMN "code_attempts" INTEGER NOT NULL DEFAULT 0'
            ))
    db.session.add(SchemaMigration(revision=SHARE_LINK_CODE_SCHEMA_REVISION))
    db.session.commit()


def apply_project_code_email_migration():
    """Persist client code recipients and weekly email threading state."""
    if db.session.get(SchemaMigration, PROJECT_CODE_EMAIL_SCHEMA_REVISION):
        return
    if "project_access" in set(inspect(db.engine).get_table_names()):
        columns = {column["name"] for column in inspect(db.engine).get_columns("project_access")}
        for name, sql_type in (("client_emails", "TEXT NOT NULL DEFAULT ''"),
                               ("code_email_message_id", "VARCHAR(255) NOT NULL DEFAULT ''"),
                               ("last_code_email_at", migration_timestamp_type())):
            if name not in columns:
                db.session.execute(text(f'ALTER TABLE "project_access" ADD COLUMN "{name}" {sql_type}'))
    db.session.add(SchemaMigration(revision=PROJECT_CODE_EMAIL_SCHEMA_REVISION))
    db.session.commit()


def apply_walkthrough_migration():
    """Add the per-company service switches and the walkthrough tables (additive only)."""
    if db.session.get(SchemaMigration, WALKTHROUGH_SCHEMA_REVISION):
        return
    columns = {column["name"] for column in inspect(db.engine).get_columns("company")}
    if "service_drone" not in columns:
        db.session.execute(text('ALTER TABLE "company" ADD COLUMN "service_drone" '
                                + migration_boolean_column(default=True)))
    if "service_walkthrough" not in columns:
        db.session.execute(text('ALTER TABLE "company" ADD COLUMN "service_walkthrough" '
                                + migration_boolean_column(default=False)))
    db.session.commit()
    # create_all only creates tables that do not exist yet; existing data is untouched.
    db.metadata.create_all(db.engine, tables=[model.__table__ for model in WALKTHROUGH_MODELS])
    db.session.add(SchemaMigration(revision=WALKTHROUGH_SCHEMA_REVISION))
    db.session.commit()


def apply_walkthrough_capture_migration():
    """Add field-capture columns to the walkthrough tables (additive only)."""
    if db.session.get(SchemaMigration, WALKTHROUGH_CAPTURE_SCHEMA_REVISION):
        return
    tables = set(inspect(db.engine).get_table_names())
    additions = {
        "walkthrough_session": {"kind": "VARCHAR(10) NOT NULL DEFAULT 'photo'"},
        "walkthrough_point": {"t": "FLOAT", "captured_at": migration_timestamp_type()},
        "walkthrough_media": {"captured_at": migration_timestamp_type()},
    }
    for table, columns in additions.items():
        if table not in tables:
            continue
        existing = {column["name"] for column in inspect(db.engine).get_columns(table)}
        for name, sql_type in columns.items():
            if name not in existing:
                db.session.execute(text(f'ALTER TABLE "{table}" ADD COLUMN "{name}" {sql_type}'))
    db.session.add(SchemaMigration(revision=WALKTHROUGH_CAPTURE_SCHEMA_REVISION))
    db.session.commit()


def ensure_media_stream_columns():
    """Add the Cloudflare Stream columns to media_video when an earlier build created it without them."""
    columns = {column["name"] for column in inspect(db.engine).get_columns("media_video")}
    timestamp = migration_timestamp_type()
    for name, ddl in (("stream_uid", "VARCHAR(64) NOT NULL DEFAULT ''"), ("stream_status", "VARCHAR(20) NOT NULL DEFAULT ''"),
                      ("stream_host", "VARCHAR(160) NOT NULL DEFAULT ''"), ("stream_token", "TEXT NOT NULL DEFAULT ''"),
                      ("stream_token_expires", timestamp), ("stream_checked_at", timestamp)):
        if name not in columns:
            db.session.execute(text(f'ALTER TABLE "media_video" ADD COLUMN "{name}" {ddl}'))
    db.session.commit()


def apply_media_library_migration():
    """Create the media library tables (additive only)."""
    if db.session.get(SchemaMigration, MEDIA_LIBRARY_SCHEMA_REVISION):
        if "media_video" in set(inspect(db.engine).get_table_names()):
            ensure_media_stream_columns()
        return
    # Commit first: create_all runs on its own connection and must not wait on this session.
    db.session.commit()
    db.metadata.create_all(db.engine, tables=[model.__table__ for model in (MediaVideo, MediaShare)])
    ensure_media_stream_columns()
    db.session.add(SchemaMigration(revision=MEDIA_LIBRARY_SCHEMA_REVISION))
    db.session.commit()


def apply_project_scan_migration():
    """Create the project_scan table (additive only)."""
    if db.session.get(SchemaMigration, PROJECT_SCAN_SCHEMA_REVISION):
        return
    db.session.commit()  # create_all uses its own connection; don't hold locks it would wait on
    db.metadata.create_all(db.engine, tables=[ProjectScan.__table__])
    db.session.add(SchemaMigration(revision=PROJECT_SCAN_SCHEMA_REVISION))
    db.session.commit()


def apply_utility_lines_migration():
    """Create the project_utility_line table (additive only)."""
    if db.session.get(SchemaMigration, UTILITY_LINES_SCHEMA_REVISION):
        return
    db.session.commit()
    db.metadata.create_all(db.engine, tables=[ProjectUtilityLine.__table__])
    db.session.add(SchemaMigration(revision=UTILITY_LINES_SCHEMA_REVISION))
    db.session.commit()


def apply_basic_plan_defaults():
    """Apply the approved Basic entitlements once, without touching Enterprise."""
    if db.session.get(SchemaMigration, BASIC_PLAN_SCHEMA_REVISION):
        return
    plan = SubscriptionPlan.query.filter_by(name="Basic", custom_pricing=False).first()
    if plan:
        plan.description = ("One construction project, two company accounts, and 1 TB total storage. "
                            "Authorized public viewers are unlimited.")
        plan.monthly_amount_cents = BASIC_MONTHLY_PRICE_CENTS
        plan.project_limit = BASIC_PROJECT_LIMIT
        plan.employee_limit = BASIC_ACCOUNT_LIMIT
        plan.storage_limit_bytes = BASIC_STORAGE_LIMIT_BYTES
        # Stripe Price IDs are intentionally preserved and remain unset until configured.
    db.session.add(SchemaMigration(revision=BASIC_PLAN_SCHEMA_REVISION))
    db.session.commit()


def migrate_tenant_unique_indexes():
    """Replace global project/flight uniqueness with company-scoped constraints."""
    changes = {
        "flight": ("ix_flight_flight_id", "uq_flight_company_flight_id", "company_id, flight_id"),
        "project_access": ("ix_project_access_project", "uq_project_access_company_project", "company_id, project"),
        "project_site_map": ("ix_project_site_map_project", "uq_project_site_map_company_project", "company_id, project"),
        "project_photo_reference": ("ix_project_photo_reference_project", "uq_project_photo_reference_company_project", "company_id, project"),
        "project_photo_annotation": ("ix_project_photo_annotation_project", "uq_project_photo_annotation_company_project", "company_id, project"),
        "project_site_setup": ("ix_project_site_setup_project", "uq_project_site_setup_company_project", "company_id, project"),
    }
    if db.engine.dialect.name not in {"sqlite", "postgresql"}:
        return
    with db.engine.begin() as connection:
        for table, (old_index, new_index, columns) in changes.items():
            if table not in inspect(db.engine).get_table_names():
                continue
            connection.execute(text(f'DROP INDEX IF EXISTS "{old_index}"'))
            connection.execute(text(f'CREATE UNIQUE INDEX IF NOT EXISTS "{new_index}" ON "{table}" ({columns})'))
@app.route("/", methods=["GET", "POST"])
def index():
    # Project-code entry is a public viewer flow, even when the same browser
    # happens to have an unrelated company account signed in.
    g.allow_public_viewer_scope = True
    if request.method == "POST":
        code = re.sub(r"[^A-Z]", "", request.form.get("code", "").upper())[:4]
        access = ProjectAccess.query.filter_by(code=code).first() if len(code) == 4 else None
        if viewer_access_active(access):
            session["viewer_code"] = access.code
            session["viewer_token"] = access.share_token
            return redirect(url_for("shared_project", token=access.share_token))
        flash("That project code was not recognized. Check the four letters and try again.", "error")
        return render_template("access.html")
    # The bare app address no longer shows the old 4-letter code page: signed-in
    # users go to their workspace, everyone else to the marketing homepage.
    # Clients open projects from their /share/<token> link.
    if current_user.is_authenticated:
        return redirect(url_for("platform_owner_dashboard" if current_user.platform_owner else "dashboard"))
    return redirect(app.config.get("MARKETING_SITE_URL") or "https://captureiv.com")


# Public "Try live demo": one sample project anyone can open without a code.
PUBLIC_DEMO_COMPANY = "Capture IV Live Demo"
PUBLIC_DEMO_PROJECT = "Riverside Commons"


PUBLIC_DEMO_OWNER_EMAIL = "live-demo@captureiv.invalid"


def public_demo_company():
    """The seeded live-demo company: is_demo, and its only member is the seed's disabled demo account."""
    owner = User.query.filter_by(username=PUBLIC_DEMO_OWNER_EMAIL).first()
    if not owner:
        return None
    membership = CompanyMembership.query.filter_by(user_id=owner.id).first()
    company = db.session.get(Company, membership.company_id) if membership else None
    if (not company or not company.is_demo or company.name != PUBLIC_DEMO_COMPANY
            or CompanyMembership.query.filter_by(company_id=company.id).count() != 1):
        return None
    return company


def public_demo_access():
    company = public_demo_company()
    if not company or company.status != "active":
        return None
    access = ProjectAccess.query.filter_by(company_id=company.id, project=PUBLIC_DEMO_PROJECT).first()
    return access if viewer_access_active(access) else None


def is_public_demo(access):
    demo = public_demo_access()
    return bool(demo and access and demo.id == access.id)


@app.route("/demo", methods=["GET", "POST"])
def public_demo():
    """Open the sample project in the read-only client viewer; no account or code needed."""
    g.allow_public_viewer_scope = True
    access = public_demo_access()
    if not access:
        flash("The live demo is being refreshed. Please try again shortly.", "info")
        return redirect(url_for("login"))
    # This browser keeps one unlocked client share. If another one is open, switching is a
    # deliberate button press (a POST with the CSRF token), never a link from another site.
    other = (ProjectAccess.query.filter_by(share_token=session.get("viewer_token")).first()
             if session.get("viewer_token") else None)
    if (request.method == "GET" and other and other.id != access.id and viewer_access_active(other)
            and session.get("viewer_code") == other.code):
        return render_template("demo_switch.html")
    session["viewer_code"] = access.code
    session["viewer_token"] = access.share_token
    latest = (Flight.query.filter_by(company_id=access.company_id, project=access.project)
              .order_by(Flight.date.desc()).first())
    args = {"token": access.share_token, "tab": "map"}
    if latest:
        args["date"] = latest.date.isoformat()
    return redirect(url_for("shared_project", **args))


@app.route("/share/<token>", methods=["GET", "POST"])
def shared_project(token):
    g.allow_public_viewer_scope = True
    access = ProjectAccess.query.filter_by(share_token=token).first()
    if not viewer_access_active(access):
        abort(404)
    drone_viewer = company_feature_enabled("flight_scans", access.company_id)
    walkthrough_viewer = bool(access.allow_walkthrough and company_service_enabled("walkthrough", access.company_id))
    if not drone_viewer and not walkthrough_viewer:
        abort(404)
    already_in = (session.get("viewer_token") == access.share_token
                  and session.get("viewer_code") == access.code)
    allow_list = share_allow_list(access)
    # Every share offers the same two ways in: the access code the admin set
    # (link + code), and — when configured and the share has an allow-list —
    # "Continue with Google" for an approved address.
    google_enabled = google_oauth_enabled() and bool(allow_list)
    next_tab = request.values.get("next_tab") or request.args.get("tab", "map")
    locked = (access.code_attempts or 0) >= 5
    # The admin-set access code; fall back to the legacy 4-letter code so old
    # links keep working until they are reissued.
    expected_code = access.access_keyword or access.code

    def _gate():
        return render_template("access.html", share_token=token, next_tab=next_tab,
                               project_name=access.project, code_gate=True,
                               google_enabled=google_enabled, locked=locked)

    if request.method == "POST" and not already_in:
        submitted = request.form.get("code", "").strip()
        if "@" in submitted:
            # A project admin or team member typed their account email instead of a
            # client access code — route them straight to the team sign-in. Access
            # codes never contain "@", so this can't swallow a real code, it works
            # even when the link is locked, and it redirects on any email shape (not
            # only known accounts) so the gate never reveals which emails have logins.
            return redirect(url_for("login"))
        if locked:
            flash("This link is locked after too many incorrect codes. Ask the project team for a new link.", "error")
            return _gate()
        if (submitted and expected_code
                and secrets.compare_digest(submitted.casefold(), expected_code.casefold())):
            if access.code_attempts:
                access.code_attempts = 0
                db.session.commit()
            session["viewer_code"] = access.code
            session["viewer_token"] = access.share_token
            return redirect(url_for("shared_project", token=token, tab=next_tab))
        access.code_attempts = (access.code_attempts or 0) + 1
        db.session.commit()
        remaining = max(0, 5 - access.code_attempts)
        locked = remaining == 0
        if remaining:
            flash(f"That code was not recognized. {remaining} tr{'y' if remaining == 1 else 'ies'} left "
                  "before this link locks.", "error")
        else:
            flash("This link is now locked after too many incorrect codes. Ask the project team for a new link.", "error")
        return _gate()

    if not already_in:
        return _gate()
    if walkthrough_viewer and (not drone_viewer or request.args.get("tab") == "walkthrough"):
        return redirect(url_for("walkthrough.shared", token=token))
    return render_project_view(access)


@app.get("/share/<token>/google")
def share_google_start(token):
    """Begin Google sign-in for an email-restricted share."""
    g.allow_public_viewer_scope = True
    access = ProjectAccess.query.filter_by(share_token=token).first()
    if (not viewer_access_active(access) or not google_oauth_enabled()
            or not share_allow_list(access)):
        abort(404)
    state = secrets.token_urlsafe(24)
    session["google_share_state"] = state
    session["google_share_token"] = token
    session["google_share_tab"] = request.args.get("tab", "map")
    params = urlencode({
        "client_id": os.environ["GOOGLE_OAUTH_CLIENT_ID"].strip(),
        "redirect_uri": absolute_app_url("share_google_callback"),
        "response_type": "code",
        "scope": "openid email",
        "state": state,
        "access_type": "online",
        "prompt": "select_account",
    })
    return redirect("https://accounts.google.com/o/oauth2/v2/auth?" + params)


@app.get("/share/google/callback")
def share_google_callback():
    """Finish Google sign-in: grant access only when the verified Google email
    is on the share's allow-list."""
    g.allow_public_viewer_scope = True
    token = session.get("google_share_token", "")
    expected_state = session.pop("google_share_state", None)
    tab = session.pop("google_share_tab", "map")
    session.pop("google_share_token", None)
    state = request.args.get("state", "")
    if (not google_oauth_enabled() or not token or not expected_state
            or not secrets.compare_digest(state, expected_state)):
        abort(400)
    access = ProjectAccess.query.filter_by(share_token=token).first()
    if not viewer_access_active(access):
        abort(404)
    if request.args.get("error") or not request.args.get("code"):
        flash("Google sign-in was cancelled. Use the access code, or try again.", "error")
        return redirect(url_for("shared_project", token=token))
    try:
        email = _google_verified_email(request.args["code"], absolute_app_url("share_google_callback"))
    except Exception:
        app.logger.exception("Google share sign-in failed")
        flash("Could not complete Google sign-in. Use the access code, or try again.", "error")
        return redirect(url_for("shared_project", token=token))
    if email and email in share_allow_list(access):
        session["viewer_code"] = access.code
        session["viewer_token"] = access.share_token
        session["viewer_email"] = email
        return redirect(url_for("shared_project", token=token, tab=tab))
    flash("That Google account is not on the approved list for this project.", "error")
    return redirect(url_for("shared_project", token=token))


@app.route("/email/unsubscribe/<token>", methods=["GET", "POST"])
def email_unsubscribe(token):
    """Let any email recipient opt out of non-essential Capture IV email."""
    email = _email_from_optout_token(token)
    if not email:
        abort(404)
    done = EmailOptOut.query.filter_by(email=email).first() is not None
    if request.method == "POST" and not done:
        db.session.add(EmailOptOut(email=email))
        db.session.commit()
        done = True
    return render_template("unsubscribe.html", email=email, done=done)


@app.get("/project/<code>")
def project_view(code):
    """Legacy URLs no longer grant access by themselves; send them through code entry."""
    g.allow_public_viewer_scope = True
    access = ProjectAccess.query.filter_by(code=code.upper()).first()
    if not viewer_access_active(access):
        abort(404)
    return redirect(url_for("shared_project", token=access.share_token, **request.args.to_dict()))


def render_project_view(access):
    if not company_feature_enabled("flight_scans", access.company_id):
        abort(404)
    token = access.share_token
    flights = Flight.query.filter_by(project=access.project, company_id=access.company_id).order_by(Flight.date.desc(), Flight.uploaded_at.desc()).all()
    docs = ProjectFile.query.filter_by(project=access.project, company_id=access.company_id).order_by(ProjectFile.date.desc(), ProjectFile.uploaded_at.desc()).all()
    all_flight_paths = ProjectFlightPath.query.filter_by(
        project=access.project, company_id=access.company_id
    ).order_by(ProjectFlightPath.date, ProjectFlightPath.created_at).all()
    scans_by_date = project_scans_blueprint.client_scans_by_date(access)
    dates = sorted(
        {f.date for f in flights} | {path.date for path in all_flight_paths}
        | {date.fromisoformat(day) for day in scans_by_date},
        reverse=True,
    )
    selected_date = parse_date(request.args.get("date"))
    if selected_date not in dates:
        selected_date = dates[0] if dates else now_utc().date()
    compare_date = next((day for day in dates if day != selected_date), selected_date)
    day_flights = [f for f in flights if f.date == selected_date]
    site_map = ProjectSiteMap.query.filter_by(project=access.project, company_id=access.company_id).first()
    photo_reference = ProjectPhotoReference.query.filter_by(project=access.project,
                                                              company_id=access.company_id).first()
    site_setup = ProjectSiteSetup.query.filter_by(project=access.project, company_id=access.company_id).first()
    if not site_setup:
        site_setup = ProjectSiteSetup(project=access.project,
                                      module="image" if site_map or photo_reference else "map")
    site_reference = site_map or photo_reference
    map_pins = ProjectMapPin.query.filter_by(project=access.project, company_id=access.company_id).order_by(ProjectMapPin.id).all()
    map_pin_data = [{"x": pin.x_percent, "y": pin.y_percent, "label": pin.label, "direction": pin.direction} for pin in map_pins]
    photo_pin_data = []
    photo_area_data = []
    if company_feature_enabled("photos", access.company_id):
        annotation_row = ProjectPhotoAnnotation.query.filter_by(project=access.project,
                                                                 company_id=access.company_id).first()
        try:
            annotations = json.loads(annotation_row.data) if annotation_row else {}
        except (TypeError, json.JSONDecodeError):
            annotations = {}
        for area in annotations.get("areas", []) if isinstance(annotations, dict) else []:
            if not isinstance(area, dict) or not isinstance(area.get("points"), list):
                continue
            points = []
            try:
                for point in area["points"]:
                    if not isinstance(point, (list, tuple)) or len(point) != 2:
                        raise ValueError
                    x, y = float(point[0]), float(point[1])
                    if not (math.isfinite(x) and math.isfinite(y) and 0 <= x <= 1000 and 0 <= y <= 620):
                        raise ValueError
                    points.append([x, y])
            except (TypeError, ValueError):
                continue
            if len(points) >= 3:
                photo_area_data.append({"label": str(area.get("label") or "Site area")[:80], "points": points})
        assets = ProjectPinnedPhoto.query.filter_by(project=access.project,
                                                     company_id=access.company_id).order_by(ProjectPinnedPhoto.id).all()
        by_pin = {}
        for asset in assets:
            by_pin.setdefault(asset.pin_id, []).append({
                "url": url_for("protected_file", filename=asset.filename),
                "name": asset.original_filename,
            })
        for pin in annotations.get("pins", []) if isinstance(annotations, dict) else []:
            if not isinstance(pin, dict):
                continue
            try:
                x, y = float(pin.get("x")), float(pin.get("y"))
            except (TypeError, ValueError):
                continue
            if not (math.isfinite(x) and math.isfinite(y) and 0 <= x <= 1000 and 0 <= y <= 620):
                continue
            photo_pin_data.append({
                "id": str(pin.get("id") or ""), "x": x, "y": y,
                "label": str(pin.get("label") or "Site photo")[:80],
                "photos": by_pin.get(str(pin.get("id") or ""), []),
            })
    flight_paths_by_date = {}
    for path in all_flight_paths:
        try:
            points = json.loads(path.points or "[]")
        except (TypeError, json.JSONDecodeError):
            points = []
        flight_paths_by_date.setdefault(path.date.isoformat(), []).append({
            "id": path.id, "name": path.name, "label": path.label,
            "direction": path.direction, "points": points,
            "flight_id": path.flight_id, "flight_title": path.flight.title if path.flight else "",
        })
    flight_path_data = flight_paths_by_date.get(selected_date.isoformat(), [])
    selected_id = request.args.get("flight", type=int)
    selected_flight = next((f for f in day_flights if f.id == selected_id), None) or (day_flights[0] if day_flights else None)
    tab = request.args.get("tab", "map")
    # Client access gates each view. The admin picks the tabs per share: Flight Scans
    # (allow_flight_scans), Media (allow_media), Site walkthrough (allow_walkthrough); Overview/timeline require
    # allow_overview; Documents require allow_documents and the documents feature.
    # It never grants account, billing, or editing access.
    permissions = set()
    drone_viewer = company_feature_enabled("flight_scans", access.company_id)
    walkthrough_viewer = bool(access.allow_walkthrough and company_service_enabled("walkthrough", access.company_id))
    if access.allow_flight_scans and drone_viewer:
        permissions.add("map")
    if access.allow_media and drone_viewer:
        permissions.add("media")
    if access.allow_overview:
        permissions.update({"overview", "timeline"})
    if access.allow_documents and company_feature_enabled("documents", access.company_id):
        permissions.add("documents")
    walkthrough_link = url_for("walkthrough.shared", token=token) if walkthrough_viewer else ""
    if tab not in permissions:
        if not permissions:
            if walkthrough_link:
                return redirect(walkthrough_link)
            abort(403)
        return redirect(url_for("shared_project", token=token,
                                tab=("map" if "map" in permissions else sorted(permissions)[0])))
    return render_template("project_view.html", project=access.project, code=access.access_keyword or access.code, share_token=token,
                           public_demo=is_public_demo(access),
                           flights=flights, day_flights=day_flights, dates=dates, docs=docs,
                           media_areas=sorted({f.area for f in flights if f.area}),
                           selected_date=selected_date, selected_flight=selected_flight, tab=tab,
                           permissions=permissions,
                           site_map=site_map, photo_reference=photo_reference, site_reference=site_reference,
                           map_pins=map_pins, map_pin_data=map_pin_data, photo_pin_data=photo_pin_data,
                           photo_area_data=photo_area_data,
                           site_setup=site_setup, flight_paths=flight_path_data,
                           utility_data=project_utility_data(access.project, access.company_id), utility_types=UTILITY_TYPES,
                           flight_paths_by_date=flight_paths_by_date,
                           scans_by_date=scans_by_date,
                           compare_date=compare_date,
                           google_maps_api_key=app.config.get("GOOGLE_MAPS_API_KEY", ""),
                           map_default_center=request_geo_center(),
                           walkthrough_url=walkthrough_link)


@app.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        return redirect(url_for("platform_owner_dashboard" if current_user.platform_owner else "dashboard"))
    if request.method == "POST":
        username = request.form.get("username", "").strip().lower()
        password = request.form.get("password", "")
        user = User.query.filter(or_(User.username == username, User.email == username)).first()
        if not user:
            check_password_hash(DUMMY_PASSWORD_HASH, password)  # equal timing for unknown accounts
        if user and user.check_password(password):
            membership = CompanyMembership.query.filter_by(user_id=user.id).first()
            pending_subscription = None
            if membership and membership.status == "verified_pending_billing" and user.email_verified:
                pending_subscription = (CompanySubscription.query.filter_by(company_id=membership.company_id)
                                        .order_by(CompanySubscription.id.desc()).first())
            if pending_subscription and pending_subscription.status in {"pending", "checkout_started"}:
                login_user(user, remember=False)
                session["pending_checkout_subscription_id"] = pending_subscription.id
                flash("Your company account is waiting for payment confirmation. Continue checkout to activate it.", "success")
                return redirect(url_for("subscription_checkout", subscription_id=pending_subscription.id))
            if not user.active:
                flash("Incorrect username or password.", "error")
                return render_template("login.html")
            login_user(user, remember=False)
            user.last_login_at = now_utc()
            db.session.commit()
            audit("login", "user", user.id, "Successful login")
            return redirect(url_for("platform_owner_dashboard" if user.platform_owner else "dashboard"))
        flash("Incorrect username or password.", "error")
    return render_template("login.html")


def send_account_email(recipient, subject, body):
    """Send account mail when SMTP is configured; keep secrets in the environment."""
    host = os.environ.get("SMTP_HOST", "").strip()
    if not host:
        return False
    message = EmailMessage()
    message["Subject"] = clean_line(subject, 250)
    message["From"] = os.environ.get("MAIL_FROM", "Capture IV <no-reply@captureiv.com>")
    message["To"] = recipient
    message["List-Unsubscribe"] = f"<{email_unsubscribe_url(recipient)}>"
    message.set_content(body + email_footer(recipient))
    port = int(os.environ.get("SMTP_PORT", "587"))
    with smtplib.SMTP(host, port, timeout=15) as server:
        server.starttls()
        username = os.environ.get("SMTP_USERNAME", "")
        password = os.environ.get("SMTP_PASSWORD", "")
        if username:
            server.login(username, password)
        server.send_message(message)
    return True


VERIFY_CODE_MINUTES = 30
VERIFY_CODE_MAX_FAILURES = 5


def verify_code_hash(user_id, code):
    """Keyed hash of a 6-digit sign-up code, scoped to one user."""
    return hashlib.sha256(f"{app.config['SECRET_KEY']}:verify-code:{user_id}:{code}".encode()).hexdigest()


def issue_email_verification(user):
    """Replace any open verification link/code for this user. Returns (link, code)."""
    EmailActionToken.query.filter_by(user_id=user.id, purpose="verify_email", used_at=None).update(
        {"used_at": now_utc()}, synchronize_session=False)
    # Old codes are removed (not just closed) so a repeated code can never clash with the unique hash.
    EmailActionToken.query.filter_by(user_id=user.id, purpose="verify_code").delete(synchronize_session=False)
    raw_token = secrets.token_urlsafe(32)
    code = f"{secrets.randbelow(10 ** 6):06d}"
    db.session.add_all([
        EmailActionToken(user_id=user.id, token_hash=hashlib.sha256(raw_token.encode()).hexdigest(),
                         purpose="verify_email", expires_at=now_utc() + timedelta(hours=24)),
        EmailActionToken(user_id=user.id, token_hash=verify_code_hash(user.id, code),
                         purpose="verify_code", expires_at=now_utc() + timedelta(minutes=VERIFY_CODE_MINUTES)),
    ])
    return absolute_app_url("verify_email", token=raw_token), code


def verification_email_body(display_name, code, verify_url):
    return (f"Hello {display_name},\n\nYour Capture IV verification code is: {code}\n\n"
            f"Enter it on the sign-up page within {VERIFY_CODE_MINUTES} minutes to continue to checkout.\n\n"
            f"Or open this link within 24 hours: {verify_url}\n\n"
            "Your account will remain pending until subscription billing is confirmed.")


def complete_email_verification(user, straight_to_payment=False):
    """Mark the email verified and return the checkout redirect for the pending subscription.
    With straight_to_payment (the renewal terms were accepted on the code screen), the browser
    re-posts the acceptance to checkout, which records consent and opens Stripe."""
    user.email_verified = True
    EmailActionToken.query.filter(EmailActionToken.user_id == user.id, EmailActionToken.used_at.is_(None),
                                  EmailActionToken.purpose.in_(["verify_email", "verify_code"])).update(
        {"used_at": now_utc()}, synchronize_session=False)
    membership = CompanyMembership.query.filter_by(user_id=user.id).first()
    if membership:
        membership.status = "verified_pending_billing"
    db.session.commit()
    pending_subscription = (CompanySubscription.query.filter_by(company_id=membership.company_id)
                            .order_by(CompanySubscription.id.desc()).first() if membership else None)
    session["pending_checkout_subscription_id"] = pending_subscription.id if pending_subscription else None
    session.pop("verify_user_id", None)
    if straight_to_payment and pending_subscription:
        terms = subscription_checkout_terms(pending_subscription)
        if terms["checkout_ready"]:
            session["billing_review"] = terms["agreement"]
            return redirect(url_for("subscription_checkout", subscription_id=pending_subscription.id), code=307)
    flash("Email verified. Continue to secure checkout; access starts only after billing confirmation.", "success")
    return (redirect(url_for("subscription_checkout", subscription_id=session["pending_checkout_subscription_id"]))
            if session["pending_checkout_subscription_id"] else redirect(url_for("login")))


@app.post("/verify-code")
def verify_code():
    """Sign-up continues on the same screen: the 6-digit code from the email verifies it."""
    email = request.form.get("email", "").strip().lower()[:254]
    code = re.sub(r"\D", "", request.form.get("code", ""))[:6]
    user = db.session.get(User, session.get("verify_user_id") or 0)
    if user and not user.email_verified:
        failures_key = hashlib.sha256(f"{app.config['SECRET_KEY']}:verify-code-user:{user.id}".encode()).hexdigest()
        cutoff = now_utc() - timedelta(minutes=VERIFY_CODE_MINUTES)
        failures = RateLimitEvent.query.filter_by(route="verify-code-user", subject_hash=failures_key).filter(
            RateLimitEvent.created_at >= cutoff).count()
        action = (EmailActionToken.query.filter_by(user_id=user.id, purpose="verify_code", used_at=None)
                  .order_by(EmailActionToken.id.desc()).first())
        if (failures < VERIFY_CODE_MAX_FAILURES and action and action.expires_at >= now_utc() and len(code) == 6
                and secrets.compare_digest(action.token_hash, verify_code_hash(user.id, code))):
            return complete_email_verification(
                user, straight_to_payment=request.form.get("accept_billing_terms") == "yes")
        db.session.add(RateLimitEvent(route="verify-code-user", subject_hash=failures_key))
        if failures + 1 >= VERIFY_CODE_MAX_FAILURES and action:
            action.used_at = now_utc()
            message = "Too many incorrect codes. Send a new code and try again."
        elif action and action.expires_at < now_utc():
            message = "That code has expired. Send a new code and try again."
        else:
            message = "That code is incorrect. Check the latest email and try again."
        db.session.commit()
    else:
        message = "That code is incorrect. Check the latest email and try again."
    flash(message, "error")
    sub = pending_signup_subscription(user) if user else None
    return render_template("registration_pending.html", email=email or (user.email if user else ""),
                           plan=None, local_verify_url="", email_sent=True,
                           billing=signup_billing_notice(sub.plan, sub.billing_interval) if sub else None), 400


@app.post("/verify-code/resend")
def resend_verify_code():
    user = db.session.get(User, session.get("verify_user_id") or 0)
    email = request.form.get("email", "").strip().lower()[:254]
    if user and not user.email_verified and user.email:
        verify_url, code = issue_email_verification(user)
        db.session.commit()
        try:
            send_account_email(user.email, "Your Capture IV verification code",
                               verification_email_body(user.name or user.email, code, verify_url))
        except Exception:
            app.logger.exception("Verification code resend failed")
        email = user.email
    flash("A new code has been sent. It replaces the previous code.", "success")
    sub = pending_signup_subscription(user) if user else None
    return render_template("registration_pending.html", email=email, plan=None,
                           local_verify_url="", email_sent=True,
                           billing=signup_billing_notice(sub.plan, sub.billing_interval) if sub else None)


@app.route("/register", methods=["GET", "POST"])
def register():
    plans = SubscriptionPlan.query.filter_by(active=True, custom_pricing=False).order_by(SubscriptionPlan.id).all()
    requested_plan = request.args.get("plan", "").strip().lower()
    pending_checkout = db.session.get(CompanySubscription, session.get("pending_checkout_subscription_id")) if session.get("pending_checkout_subscription_id") else None
    if request.method == "POST":
        company_name = request.form.get("company_name", "").strip()[:180]
        first = request.form.get("first_name", "").strip()[:80]
        last = request.form.get("last_name", "").strip()[:80]
        email = request.form.get("email", "").strip().lower()[:254]
        password = request.form.get("password", "")
        confirm = request.form.get("confirm_password", "")
        plan = db.session.get(SubscriptionPlan, request.form.get("plan_id", type=int))
        if request.form.get("accept_policies") != "yes":
            flash("Please agree to the Terms and acknowledge the Privacy Policy to create an account.", "error")
        elif not company_name or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
            flash("Complete the company and contact details with a valid work email.", "error")
        elif len(password) < 12:
            flash("Use a password with at least 12 characters.", "error")
        elif password != confirm:
            flash("The passwords do not match.", "error")
        elif request.form.get("billing_interval", "monthly") not in {"monthly", "annual"}:
            flash("Choose monthly or annual billing.", "error")
        elif request.form.get("billing_interval") == "annual" and not annual_billing_enabled():
            flash("Annual billing isn't available right now. Choose monthly billing.", "error")
        elif (request.form.get("billing_interval") == "annual" and
              (not plan or not plan.annual_amount_cents or not plan.stripe_annual_price_id)):
            flash("Annual billing is not available until its price is approved and configured.", "error")
        elif not plan or not plan.active or plan.custom_pricing:
            flash("Choose an available subscription plan.", "error")
        else:
            existing_account = User.query.filter(or_(User.username == email, User.email == email)).first()
            if existing_account:
                # Uniform response: never reveal whether an email is already
                # registered. Notify the real owner instead of the submitter, and
                # return the same pending page a brand-new signup would see.
                try:
                    send_account_email(existing_account.email or email, "About your Capture IV account",
                        "Someone tried to create a Capture IV account with this email address, "
                        "but an account already exists.\n\n"
                        f"If this was you, sign in or recover your account: {absolute_app_url('login')}\n\n"
                        "If this wasn't you, you can ignore this message; no new account was created.")
                except Exception:
                    app.logger.exception("Duplicate-registration notice delivery failed")
                session.pop("verify_user_id", None)
                return render_template("registration_pending.html", email=email, plan=plan,
                                       local_verify_url="", email_sent=True,
                                       billing=signup_billing_notice(plan, request.form.get("billing_interval", "monthly"))), 201
            # Registration starts pending. Email verification alone never grants paid access.
            company = Company(name=company_name, status="pending", storage_limit_bytes=plan.storage_limit_bytes)
            display_name = " ".join(part for part in (first, last) if part).strip() or email.split("@", 1)[0]
            user = User(username=email, email=email, email_verified=False, name=display_name, active=False)
            user.set_password(password)
            db.session.add_all([company, user])
            try:
                db.session.flush()
            except IntegrityError:
                # A concurrent signup may have passed the earlier duplicate
                # lookup. Let the database uniqueness constraint arbitrate, then
                # return the same uniform pending response without revealing that
                # the email already has an account.
                db.session.rollback()
                existing_account = User.query.filter(or_(User.username == email, User.email == email)).first()
                if existing_account:
                    try:
                        send_account_email(existing_account.email or email, "About your Capture IV account",
                            "Someone tried to create a Capture IV account with this email address, "
                            "but an account already exists.\n\n"
                            f"If this was you, sign in or recover your account: {absolute_app_url('login')}\n\n"
                            "If this wasn't you, you can ignore this message; no new account was created.")
                    except Exception:
                        app.logger.exception("Duplicate-registration notice delivery failed")
                session.pop("verify_user_id", None)
                return render_template("registration_pending.html", email=email, plan=plan,
                                       local_verify_url="", email_sent=True,
                                       billing=signup_billing_notice(plan, request.form.get("billing_interval", "monthly"))), 201
            membership = CompanyMembership(company_id=company.id, user_id=user.id, role="company_admin", status="pending")
            subscription = CompanySubscription(company_id=company.id, plan_id=plan.id, status="pending", billing_interval=request.form.get("billing_interval", "monthly"))
            db.session.add_all([membership, subscription])
            verify_url, verify_code_value = issue_email_verification(user)
            db.session.add(AuditLog(user_id=user.id, action="account_terms_accepted",
                resource_type="company_registration", resource_id=str(company.id),
                detail=json.dumps({"terms_version": ACCOUNT_TERMS_VERSION,
                                   "privacy_notice_version": PRIVACY_NOTICE_VERSION,
                                   "accepted_at": now_utc().isoformat()})))
            db.session.commit()
            session["verify_user_id"] = user.id
            try:
                delivered = send_account_email(email, "Your Capture IV verification code",
                    verification_email_body(display_name, verify_code_value, verify_url))
            except Exception:
                app.logger.exception("Account verification email delivery failed")
                delivered = False
            audit("registration_pending", "company", company.id, f"New registration for {company_name}")
            return render_template("registration_pending.html", email=email, plan=plan,
                                   local_verify_url=verify_url if os.environ.get("APP_ENV", "development") != "production" and not delivered else "",
                                   email_sent=delivered,
                                   billing=signup_billing_notice(plan, request.form.get("billing_interval", "monthly"))), 201
        return render_template("register.html", plans=plans, requested_plan=requested_plan, pending_checkout=pending_checkout), 400
    return render_template("register.html", plans=plans, requested_plan=requested_plan, pending_checkout=pending_checkout)


@app.get("/verify-email/<token>")
def verify_email(token):
    digest = hashlib.sha256(token.encode()).hexdigest()
    action = EmailActionToken.query.filter_by(token_hash=digest, purpose="verify_email", used_at=None).first()
    if not action or action.expires_at < now_utc():
        flash("That verification link is invalid or expired. Start registration again or contact support.", "error")
        return redirect(url_for("register"))
    user = db.session.get(User, action.user_id)
    if not user:
        abort(404)
    return complete_email_verification(user)


@app.route("/resend-verification", methods=["GET", "POST"])
def resend_verification():
    if request.method == "GET":
        return render_template("verification_sent.html", local_verify_url="", sent=False)
    email = request.form.get("email", "").strip().lower()[:254]
    local_verify_url = ""
    user = User.query.filter(or_(User.email == email, User.username == email)).first() if email else None
    membership = (CompanyMembership.query.filter_by(user_id=user.id, role="company_admin").first()
                  if user else None)
    if user and user.email and not user.email_verified and membership and membership.status == "pending":
        EmailActionToken.query.filter_by(user_id=user.id, purpose="verify_email", used_at=None).update(
            {"used_at": now_utc()}, synchronize_session=False)
        raw_token = secrets.token_urlsafe(32)
        db.session.add(EmailActionToken(user_id=user.id,
            token_hash=hashlib.sha256(raw_token.encode()).hexdigest(), purpose="verify_email",
            expires_at=now_utc() + timedelta(hours=24)))
        db.session.commit()
        verify_url = absolute_app_url("verify_email", token=raw_token)
        try:
            delivered = send_account_email(user.email, "Verify your Capture IV account",
                f"Verify your email within 24 hours: {verify_url}\n\nYour account will remain pending until subscription billing is confirmed.")
        except Exception:
            app.logger.exception("Account verification email resend failed")
            delivered = False
        if os.environ.get("APP_ENV", "development") != "production" and not delivered:
            local_verify_url = verify_url
    return render_template("verification_sent.html", local_verify_url=local_verify_url, sent=True)


@app.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    local_reset_url = ""
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()[:254]
        user = User.query.filter(or_(User.email == email, User.username == email)).first()
        # Keep the response indistinguishable for known and unknown emails.
        if user and user.email:
            raw_token = secrets.token_urlsafe(32)
            db.session.add(EmailActionToken(user_id=user.id,
                token_hash=hashlib.sha256(raw_token.encode()).hexdigest(), purpose="reset_password",
                expires_at=now_utc() + timedelta(hours=1)))
            db.session.commit()
            reset_url = absolute_app_url("reset_password_with_token", token=raw_token)
            try:
                delivered = send_account_email(email, "Reset your Capture IV password",
                    f"Use this secure link within one hour to set a new password: {reset_url}")
            except Exception:
                app.logger.exception("Password reset email delivery failed")
                delivered = False
            if os.environ.get("APP_ENV", "development") != "production" and not delivered:
                local_reset_url = reset_url
        return render_template("password_reset_sent.html", local_reset_url=local_reset_url)
    return render_template("forgot_password.html")


@app.route("/reset-password/<token>", methods=["GET", "POST"])
def reset_password_with_token(token):
    digest = hashlib.sha256(token.encode()).hexdigest()
    action = EmailActionToken.query.filter_by(token_hash=digest, purpose="reset_password", used_at=None).first()
    if not action or action.expires_at < now_utc():
        flash("That password reset link is invalid or expired.", "error")
        return redirect(url_for("forgot_password"))
    user = db.session.get(User, action.user_id)
    if not user:
        abort(404)
    if request.method == "POST":
        password = request.form.get("password", "")
        confirm = request.form.get("confirm_password", "")
        if len(password) < 12 or password != confirm:
            flash("Use matching passwords with at least 12 characters.", "error")
        else:
            user.set_password(password)
            action.used_at = now_utc()
            db.session.commit()
            flash("Your password has been updated. Sign in to continue.", "success")
            return redirect(url_for("login"))
    return render_template("reset_password.html")


def subscription_checkout_terms(subscription):
    """Price, renewal terms and the recurring-billing agreement shown before payment."""
    plan = subscription.plan
    stripe_key = os.environ.get("STRIPE_SECRET_KEY", "")
    price_id = subscription.stripe_price_id_override or (
        (plan.stripe_annual_price_id if subscription.billing_interval == "annual" else plan.stripe_monthly_price_id)
        if plan else "")
    amount_cents = (subscription.custom_amount_cents if plan and plan.custom_pricing else
                    (plan.annual_amount_cents if subscription.billing_interval == "annual"
                     else plan.monthly_amount_cents) if plan else None)
    renewal_interval = "year" if subscription.billing_interval == "annual" else "month"
    agreement = {"version": BILLING_TERMS_VERSION, "subscription_id": subscription.id,
        "company_id": subscription.company_id, "price_id": price_id,
        "amount_cents": amount_cents, "currency": "usd", "interval": renewal_interval,
        "automatic_renewal": True, "cancellation": "end_of_paid_period", "retrieval_days": 90}
    return {"stripe_key": stripe_key, "price_id": price_id,
            "checkout_ready": stripe_api_key_is_valid(stripe_key) and bool(price_id),
            "amount_cents": amount_cents, "renewal_interval": renewal_interval, "agreement": agreement}


def signup_billing_notice(plan, interval):
    """Renewal disclosure for the sign-up code screen (same for new and duplicate sign-ups)."""
    if not plan:
        return None
    annual = interval == "annual"
    price_id = plan.stripe_annual_price_id if annual else plan.stripe_monthly_price_id
    return {"amount_cents": plan.annual_amount_cents if annual else plan.monthly_amount_cents,
            "interval": "year" if annual else "month",
            "ready": stripe_api_key_is_valid(os.environ.get("STRIPE_SECRET_KEY", "")) and bool(price_id)}


def pending_signup_subscription(user):
    membership = CompanyMembership.query.filter_by(user_id=user.id, role="company_admin").first() if user else None
    return (CompanySubscription.query.filter_by(company_id=membership.company_id)
            .order_by(CompanySubscription.id.desc()).first() if membership else None)


@app.route("/account/checkout/<int:subscription_id>", methods=["GET", "POST"])
def subscription_checkout(subscription_id):
    subscription = db.get_or_404(CompanySubscription, subscription_id)
    membership = CompanyMembership.query.filter_by(company_id=subscription.company_id, role="company_admin").first()
    authenticated_owner = (current_user.is_authenticated and membership
                           and current_user.id == membership.user_id and membership.user.email_verified)
    verified_resume = (session.get("pending_checkout_subscription_id") == subscription.id
                       and membership and membership.user.email_verified)
    if not membership or (not authenticated_owner and not verified_resume):
        abort(403)
    if subscription.status not in {"pending", "checkout_started", "incomplete"}:
        flash("This subscription is no longer waiting for checkout. Review billing from your workspace.", "info")
        return redirect(url_for("dashboard") if current_user.is_authenticated else url_for("register"))
    plan = subscription.plan
    if (subscription.billing_interval == "annual" and
            (not plan or (not plan.custom_pricing
                          and (not plan.annual_amount_cents or not plan.stripe_annual_price_id)))):
        flash("Annual billing is not available until its price is approved and configured.", "error")
        return redirect(url_for("register"))
    terms = subscription_checkout_terms(subscription)
    stripe_key, price_id, checkout_ready = terms["stripe_key"], terms["price_id"], terms["checkout_ready"]
    amount_cents, renewal_interval, agreement = terms["amount_cents"], terms["renewal_interval"], terms["agreement"]
    if request.method == "GET":
        session["billing_review"] = agreement
        if not stripe_api_key_is_valid(stripe_key):
            checkout_message = "Secure checkout is not connected yet. Your registration is saved; no payment can be taken."
        elif not price_id:
            stripe_mode = "live" if app.config.get("APP_ENV") == "production" else "test"
            checkout_message = f"This plan is not connected to a Stripe {stripe_mode} price yet. No payment can be taken."
        else:
            checkout_message = "You will continue to Stripe's secure checkout after reviewing the terms below."
        return render_template("checkout_review.html", subscription=subscription,
                               plan=plan, checkout_ready=checkout_ready,
                               checkout_message=checkout_message, renewal_amount_cents=amount_cents,
                               renewal_interval=renewal_interval, billing_terms_version=BILLING_TERMS_VERSION)
    if request.form.get("accept_billing_terms") != "yes":
        flash("Please review and accept the billing terms before continuing.", "error")
        return redirect(url_for("subscription_checkout", subscription_id=subscription.id))
    if session.get("billing_review") != agreement:
        flash("The billing details have changed or have not been reviewed. Review them again before continuing.", "error")
        return redirect(url_for("subscription_checkout", subscription_id=subscription.id))
    if not stripe_api_key_is_valid(stripe_key):
        flash("Secure subscription checkout is not configured yet. Your registration is saved as pending.", "error")
        return redirect(url_for("register"))
    if not price_id:
        stripe_mode = "live" if app.config.get("APP_ENV") == "production" else "test"
        flash(f"This plan is not connected to a Stripe {stripe_mode} price yet. No payment was taken.", "error")
        return redirect(url_for("register"))
    # Retain evidence of the displayed recurring-billing agreement before
    # starting payment. Do not send the customer to checkout if saving fails.
    consent = AuditLog(user_id=membership.user_id, action="billing_terms_accepted",
        resource_type="company_subscription", resource_id=str(subscription.id),
        detail=json.dumps(agreement),
        ip_address=(request.remote_addr or "")[:80])
    try:
        db.session.add(consent)
        db.session.commit()
    except Exception:
        db.session.rollback()
        app.logger.exception("Billing consent could not be saved")
        abort(503, "Your agreement could not be saved. No checkout was started. Please try again.")
    fields = {
        "mode": "subscription", "success_url": absolute_app_url("checkout_pending"),
        "cancel_url": absolute_app_url("register"), "client_reference_id": str(subscription.id),
        "line_items[0][price]": price_id, "line_items[0][quantity]": "1",
        "metadata[subscription_id]": str(subscription.id),
        "subscription_data[metadata][subscription_id]": str(subscription.id),
        "customer_email": membership.user.email or membership.user.username,
        "integration_identifier": "constructiv_checkout_" + "".join(
            chr(97 + byte % 26) for byte in hashlib.sha256(
                f"constructiv-checkout-{subscription.id}".encode()).digest()[:8]),
    }
    data = urlencode(fields).encode()
    req = URLRequest("https://api.stripe.com/v1/checkout/sessions", data=data,
                     headers={"Authorization": f"Bearer {stripe_key}", "Stripe-Version": STRIPE_API_VERSION,
                              "Content-Type": "application/x-www-form-urlencoded",
                              "Idempotency-Key": f"constructiv-checkout-subscription-{subscription.id}"})
    try:
        with urlopen(req, timeout=20) as response:
            checkout = json.loads(response.read())
        if checkout.get("url"):
            subscription.status = "checkout_started"
            db.session.commit()
            return redirect(checkout["url"], code=303)
    except (HTTPError, URLError, TimeoutError):
        app.logger.exception("Stripe checkout session creation failed")
    flash("Checkout could not be started. Your registration is still saved and no access was granted.", "error")
    return redirect(url_for("register"))


@app.get("/account/checkout-pending")
def checkout_pending():
    return render_template("checkout_pending.html")


@app.get("/account/billing-portal")
@admin_required
def billing_portal():
    key = os.environ.get("STRIPE_SECRET_KEY", "")
    if not stripe_api_key_is_valid(key):
        flash("Billing management is unavailable until Stripe is configured for this environment.", "error")
        return redirect(url_for("dashboard"))
    membership = current_membership()
    subscription = (CompanySubscription.query.filter_by(company_id=membership.company_id)
                    .order_by(CompanySubscription.id.desc()).first() if membership else None)
    if not subscription or not subscription.stripe_customer_id:
        flash("There is no Stripe billing profile on this workspace yet.", "error")
        return redirect(url_for("dashboard"))
    fields = {"customer": subscription.stripe_customer_id,
              "return_url": absolute_app_url("dashboard")}
    req = URLRequest("https://api.stripe.com/v1/billing_portal/sessions", data=urlencode(fields).encode(),
                     headers={"Authorization": f"Bearer {key}", "Stripe-Version": STRIPE_API_VERSION,
                              "Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urlopen(req, timeout=20) as response:
            portal = json.loads(response.read())
        if portal.get("url"):
            return redirect(portal["url"], code=303)
    except (HTTPError, URLError, TimeoutError):
        app.logger.exception("Stripe billing portal could not be opened")
    flash("Billing management could not be opened. Your workspace data is unchanged.", "error")
    return redirect(url_for("dashboard"))


def stripe_request(method, path, fields=None, *, idempotency_key=None):
    """Small server-only Stripe REST helper used for billing mutations and reads."""
    key = os.environ.get("STRIPE_SECRET_KEY", "")
    if not stripe_api_key_is_valid(key):
        raise RuntimeError("Stripe is not configured for this environment.")
    fields = fields or {}
    url = "https://api.stripe.com/v1/" + path.lstrip("/")
    headers = {"Authorization": f"Bearer {key}", "Stripe-Version": STRIPE_API_VERSION}
    if method.upper() == "GET":
        if fields:
            url += "?" + urlencode(fields)
        data = None
    else:
        data = urlencode(fields).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key[:255]
    req = URLRequest(url, data=data, headers=headers, method=method.upper())
    with urlopen(req, timeout=20) as response:
        payload = json.loads(response.read())
    if not isinstance(payload, dict):
        raise ValueError("Stripe returned an invalid response.")
    return payload


def billing_subscription_for_current_company():
    membership = current_membership()
    if not membership:
        abort(403)
    return (CompanySubscription.query.filter_by(company_id=membership.company_id)
            .order_by(CompanySubscription.id.desc()).first())


def stripe_period_timestamp(subscription_obj, field="current_period_end"):
    """Support legacy subscription periods and current single-item Billing payloads.

    Capture IV sells one recurring item per company. Do not guess a paid-through
    date for an unexpected multi-item subscription with different billing periods.
    """
    timestamp = subscription_obj.get(field)
    if type(timestamp) is int and timestamp > 0:
        return timestamp
    items = (subscription_obj.get("items") or {}).get("data") or []
    if len(items) == 1 and isinstance(items[0], dict):
        timestamp = items[0].get(field)
        if type(timestamp) is int and timestamp > 0:
            return timestamp
    return None


def stripe_period_date(subscription_obj):
    timestamp = stripe_period_timestamp(subscription_obj)
    return datetime.utcfromtimestamp(timestamp) if timestamp else None


@app.route("/account/billing/cancel", methods=["GET", "POST"])
@admin_required
def cancel_subscription():
    subscription = billing_subscription_for_current_company()
    if (not subscription or not subscription.stripe_subscription_id
            or subscription.status not in {"active", "trialing", "past_due"}):
        flash("There is no active Stripe subscription to cancel.", "error")
        return redirect(url_for("dashboard"))
    if request.method == "GET":
        return render_template("cancel_subscription.html", subscription=subscription,
                               plan=subscription.plan)
    if subscription.cancel_at_period_end:
        flash("Cancellation is already scheduled. Paid access continues through the date shown.", "info")
        return redirect(url_for("dashboard"))
    try:
        result = stripe_request("POST", f"subscriptions/{subscription.stripe_subscription_id}",
                                {"cancel_at_period_end": "true"},
                                idempotency_key=f"constructiv-schedule-cancel-{subscription.id}-{int((subscription.current_period_end or now_utc()).timestamp())}")
    except (HTTPError, URLError, TimeoutError, RuntimeError, ValueError):
        app.logger.exception("Stripe cancellation scheduling failed for subscription record %s", subscription.id)
        flash("Stripe could not schedule cancellation. Your current subscription is unchanged.", "error")
        return redirect(url_for("dashboard"))
    period_end = stripe_period_date(result)
    if period_end:
        subscription.current_period_end = period_end
    subscription.cancel_at_period_end = bool(result.get("cancel_at_period_end"))
    db.session.commit()
    if not subscription.cancel_at_period_end:
        flash("Stripe did not confirm scheduled cancellation. Your subscription remains active.", "error")
        return redirect(url_for("dashboard"))
    audit("subscription_cancellation_scheduled", "subscription", subscription.id,
          f"Cancel at paid-through date {subscription.current_period_end.isoformat() if subscription.current_period_end else 'from Stripe'}")
    try:
        send_account_email(current_user.email or current_user.username, "Capture IV cancellation scheduled",
                           f"Your {subscription.plan.name if subscription.plan else 'subscription'} renewal is canceled. "
                           f"Paid access remains active through {subscription.current_period_end.strftime('%b %d, %Y') if subscription.current_period_end else 'the paid-through date shown in your billing dashboard'}. "
                           "Your project records and uploaded files have not been deleted. No automatic refund was issued.")
    except Exception:
        app.logger.exception("Cancellation confirmation email could not be delivered")
    flash("Cancellation scheduled. Your paid access continues through the Stripe billing period.", "success")
    return redirect(url_for("dashboard"))


@app.post("/account/billing/cancel/reverse")
@admin_required
def reverse_scheduled_cancellation():
    subscription = billing_subscription_for_current_company()
    if (not subscription or not subscription.stripe_subscription_id
            or not subscription.cancel_at_period_end or not subscription.current_period_end
            or subscription.current_period_end <= now_utc()):
        flash("There is no scheduled cancellation that can be reversed.", "error")
        return redirect(url_for("dashboard"))
    try:
        result = stripe_request("POST", f"subscriptions/{subscription.stripe_subscription_id}",
                                {"cancel_at_period_end": "false"},
                                idempotency_key=f"constructiv-reverse-cancel-{subscription.id}-{int(subscription.current_period_end.timestamp())}")
    except (HTTPError, URLError, TimeoutError, RuntimeError, ValueError):
        app.logger.exception("Stripe scheduled cancellation reversal failed for subscription record %s", subscription.id)
        flash("Stripe could not reverse the scheduled cancellation. Your subscription state is unchanged.", "error")
        return redirect(url_for("dashboard"))
    subscription.cancel_at_period_end = bool(result.get("cancel_at_period_end"))
    subscription.current_period_end = stripe_period_date(result) or subscription.current_period_end
    db.session.commit()
    audit("subscription_cancellation_reversed", "subscription", subscription.id,
          "Scheduled cancellation reversed before the end of the paid period")
    flash("Your subscription renewal is active again.", "success")
    return redirect(url_for("dashboard"))


REFUND_REASONS = ("Project completed early", "Company no longer requires the service",
                  "Billing error", "Duplicate purchase", "Service issue", "Other")


@app.route("/account/billing/refund-request", methods=["GET", "POST"])
@admin_required
def annual_refund_request():
    subscription = billing_subscription_for_current_company()
    if (not subscription or subscription.billing_interval != "annual"
            or subscription.status not in {"active", "trialing", "past_due"}):
        abort(404)
    membership = current_membership()
    existing = AnnualRefundRequest.query.filter_by(
        company_id=membership.company_id, subscription_id=subscription.id
    ).filter(AnnualRefundRequest.status.in_(OPEN_REFUND_STATUSES)).order_by(
        AnnualRefundRequest.requested_at.desc()).first()
    if request.method == "GET":
        return render_template("annual_refund_request.html", subscription=subscription,
                               refund_request=existing, reasons=REFUND_REASONS,
                               company_name=membership.company.name)
    if existing:
        flash("Your refund request is already being reviewed.", "info")
        return redirect(url_for("dashboard"))
    reason = request.form.get("reason", "").strip()
    comments = request.form.get("comments", "").strip()[:4000]
    if reason not in REFUND_REASONS or not comments:
        flash("Choose a reason and add a short explanation for the review.", "error")
        return render_template("annual_refund_request.html", subscription=subscription,
                               refund_request=None, reasons=REFUND_REASONS,
                               company_name=membership.company.name), 400
    amount = subscription.custom_amount_cents
    if amount is None and subscription.plan:
        amount = subscription.plan.annual_amount_cents
    if amount is None:
        amount = 0
    invoice = {}
    if subscription.stripe_subscription_id and stripe_api_key_is_valid():
        try:
            stripe_subscription = stripe_request("GET", f"subscriptions/{subscription.stripe_subscription_id}",
                                                 {"expand[]": "latest_invoice.payment_intent"})
            invoice = stripe_subscription.get("latest_invoice") or {}
            if isinstance(invoice, str):
                invoice = stripe_request("GET", f"invoices/{invoice}")
            if not isinstance(invoice, dict):
                invoice = {}
        except (HTTPError, URLError, TimeoutError, RuntimeError, ValueError):
            app.logger.exception("Annual refund review could not retrieve invoice details for subscription %s", subscription.id)
            invoice = {}
    payment_value = invoice.get("payment_intent") if isinstance(invoice, dict) else None
    payment_intent = payment_value.get("id") if isinstance(payment_value, dict) else payment_value
    invoice_lines = ((invoice.get("lines") or {}).get("data") or []) if isinstance(invoice, dict) else []
    invoice_period = (invoice_lines[0].get("period") or {}) if invoice_lines else {}
    item = AnnualRefundRequest(
        company_id=membership.company_id, subscription_id=subscription.id,
        requested_by_user_id=current_user.id, contact_email=(current_user.email or current_user.username),
        stripe_subscription_reference=subscription.stripe_subscription_id or "",
        stripe_invoice_reference=invoice.get("id", "") if isinstance(invoice, dict) else "",
        stripe_payment_intent_id=payment_intent or "",
        original_amount_cents=int(invoice.get("amount_paid") or amount) if isinstance(invoice, dict) else max(0, amount),
        subscription_started_at=(datetime.utcfromtimestamp(invoice_period["start"])
                                 if isinstance(invoice_period.get("start"), int)
                                 else subscription.current_period_start),
        subscription_ends_at=(datetime.utcfromtimestamp(invoice_period["end"])
                              if isinstance(invoice_period.get("end"), int)
                              else subscription.current_period_end), reason=reason, comments=comments,
        idempotency_key=f"constructiv-annual-refund-{uuid4().hex}")
    db.session.add(item)
    db.session.commit()
    audit("annual_refund_requested", "refund_request", item.id,
          "Annual early termination and refund review submitted; no refund or cancellation was performed")
    flash("Your annual refund request was submitted for Platform Owner review. Your subscription remains active.", "success")
    return redirect(url_for("dashboard"))


@app.get("/account/billing/invoices")
@admin_required
def billing_invoices():
    subscription = billing_subscription_for_current_company()
    invoices = []
    error = ""
    if subscription and subscription.stripe_customer_id and stripe_api_key_is_valid():
        try:
            result = stripe_request("GET", "invoices", {"customer": subscription.stripe_customer_id,
                                                          "limit": "20"})
            rows = (result.get("data") or [])[:20]
            invoices = [{
                "number": row.get("number") or row.get("id") or "Invoice",
                "created_at": datetime.utcfromtimestamp(row["created"]) if isinstance(row.get("created"), int) else None,
                "amount": f"{(row.get('amount_paid') or 0) / 100:,.2f} {str(row.get('currency') or '').upper()}",
                "status": row.get("status") or "unknown",
                "url": row.get("hosted_invoice_url") or "",
                "pdf_url": row.get("invoice_pdf") or "",
            } for row in rows]
        except (HTTPError, URLError, TimeoutError, RuntimeError, ValueError):
            app.logger.exception("Stripe invoice history could not be loaded for subscription %s", subscription.id)
            error = "Invoice history could not be loaded right now. Use Manage Billing to view invoices in Stripe."
    elif not subscription or not subscription.stripe_customer_id:
        error = "Invoices will appear here after a Stripe customer is linked to this workspace."
    else:
        error = "Invoice history is not available until Stripe is configured."
    return render_template("billing_invoices.html", invoices=invoices, error=error,
                           can_manage=bool(subscription and subscription.stripe_customer_id))


@app.post("/owner/refunds/<int:refund_id>")
@platform_owner_required
def review_annual_refund(refund_id):
    item = db.get_or_404(AnnualRefundRequest, refund_id)
    if item.status in {"Denied", "Completed"}:
        flash("This refund review is closed.", "error")
        return redirect(url_for("platform_owner_dashboard") + "#annual-refunds")
    action = request.form.get("action", "").strip()
    explanation = request.form.get("decision_explanation", "").strip()[:4000]
    if action == "under_review":
        item.status = "Under Review"
        item.decision_explanation = explanation
        item.decided_by_user_id = current_user.id
        db.session.commit()
        audit("annual_refund_under_review", "refund_request", item.id, explanation or "Assigned for review")
        flash("Refund request marked under review.", "success")
        return redirect(url_for("platform_owner_dashboard") + "#annual-refunds")
    if action == "deny":
        if not explanation:
            flash("Add a decision explanation before denying a refund request.", "error")
            return redirect(url_for("platform_owner_dashboard") + "#annual-refunds")
        item.status = "Denied"
        item.decision_explanation = explanation
        item.decided_by_user_id = current_user.id
        db.session.commit()
        audit("annual_refund_denied", "refund_request", item.id, explanation)
        flash("Refund request denied. The subscription and company data were not changed.", "success")
        return redirect(url_for("platform_owner_dashboard") + "#annual-refunds")
    if action not in {"approve_full", "approve_partial"}:
        abort(400)
    if not explanation:
        flash("Add the reason for approving this refund.", "error")
        return redirect(url_for("platform_owner_dashboard") + "#annual-refunds")
    termination_value = request.form.get("agreed_termination_date", "").strip()
    agreed_termination = None
    if termination_value:
        try:
            agreed_termination = datetime.combine(date.fromisoformat(termination_value), datetime.min.time())
        except ValueError:
            flash("Enter a valid agreed termination date.", "error")
            return redirect(url_for("platform_owner_dashboard") + "#annual-refunds")
    amount = item.original_amount_cents if action == "approve_full" else request.form.get("approved_amount_cents", type=int)
    if not amount or amount < 1 or amount > item.original_amount_cents:
        flash("Enter an approved refund amount within the original annual payment.", "error")
        return redirect(url_for("platform_owner_dashboard") + "#annual-refunds")
    if item.status == "Completed" or (item.stripe_refund_id and item.status != "Failed"):
        flash("A Stripe refund is already recorded for this request.", "error")
        return redirect(url_for("platform_owner_dashboard") + "#annual-refunds")
    if not item.stripe_subscription_reference:
        flash("The Stripe subscription reference is missing; no refund was sent.", "error")
        return redirect(url_for("platform_owner_dashboard") + "#annual-refunds")
    if item.status != "Processing":
        item.status = "Approved" if amount == item.original_amount_cents else "Partially Approved"
        item.approved_amount_cents = amount
        item.decision_explanation = explanation
        item.agreed_termination_at = agreed_termination
        item.decided_by_user_id = current_user.id
        # Save the review decision before making the external request.
        db.session.commit()
        audit("annual_refund_approved", "refund_request", item.id,
              f"Approved {amount} cents; termination date={agreed_termination.date().isoformat() if agreed_termination else 'not specified'}")
        item.status = "Processing"
        db.session.commit()
    try:
        payment_intent = item.stripe_payment_intent_id
        if not payment_intent:
            subscription_data = stripe_request("GET", f"subscriptions/{item.stripe_subscription_reference}",
                                               {"expand[]": "latest_invoice.payment_intent"})
            invoice = subscription_data.get("latest_invoice") or {}
            if isinstance(invoice, str):
                invoice = stripe_request("GET", f"invoices/{invoice}")
            if not isinstance(invoice, dict):
                raise ValueError("Stripe did not return the annual invoice details.")
            payment_value = invoice.get("payment_intent")
            payment_intent = payment_value.get("id") if isinstance(payment_value, dict) else payment_value
            item.stripe_invoice_reference = invoice.get("id", "")
            item.original_amount_cents = int(invoice.get("amount_paid") or item.original_amount_cents or 0)
            if not payment_intent:
                raise ValueError("Stripe did not provide a payment to refund for this annual term.")
            if amount > item.original_amount_cents:
                raise ValueError("The approved amount exceeds the Stripe invoice payment amount.")
            item.stripe_payment_intent_id = payment_intent
            db.session.commit()
        refund_fields = {"payment_intent": payment_intent}
        if amount < item.original_amount_cents:
            refund_fields["amount"] = str(amount)
        refund = stripe_request("POST", "refunds", refund_fields,
                                idempotency_key=item.idempotency_key)
        refund_status = refund.get("status")
        item.stripe_refund_id = refund.get("id", "")
        item.status = "Completed" if refund_status == "succeeded" else (
            "Processing" if refund_status in {"pending", "requires_action"} else "Failed")
        item.approved_amount_cents = int(refund.get("amount") or amount)
        item.stripe_event_created = int(refund.get("created") or 0)
        db.session.commit()
        audit("annual_refund_processed", "refund_request", item.id,
              f"Stripe refund {item.status.lower()}; amount={item.approved_amount_cents} cents")
        flash(f"Stripe refund status: {item.status}.", "success" if item.status != "Failed" else "error")
    except (HTTPError, URLError, TimeoutError, RuntimeError, ValueError):
        db.session.rollback()
        app.logger.exception("Stripe annual refund processing failed for request %s", item.id)
        item = db.get_or_404(AnnualRefundRequest, refund_id)
        item.status = "Failed"
        db.session.commit()
        audit("annual_refund_processing_failed", "refund_request", item.id,
              "Stripe refund could not be confirmed. Retry uses the same idempotency key.")
        flash("Stripe could not confirm the refund. The request is marked failed; retry will reuse its idempotency key.", "error")
    return redirect(url_for("platform_owner_dashboard") + "#annual-refunds")


def valid_stripe_signature(payload, signature_header, secret):
    try:
        parts = dict(item.split("=", 1) for item in signature_header.split(","))
        timestamp = int(parts["t"])
        if abs(int(time.time()) - timestamp) > 300:
            return False
        expected = hmac.new(secret.encode(), str(timestamp).encode() + b"." + payload, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, parts["v1"])
    except (ValueError, KeyError, TypeError):
        return False


@app.post("/api/billing/stripe-webhook")
def stripe_webhook():
    if not stripe_api_key_is_valid():
        abort(503, "Stripe is not configured for this environment")
    secret = os.environ.get("STRIPE_WEBHOOK_SECRET", "")
    payload = request.get_data(cache=False)
    if not secret or not valid_stripe_signature(payload, request.headers.get("Stripe-Signature", ""), secret):
        abort(400, "Invalid Stripe signature")
    try:
        event = json.loads(payload)
    except (TypeError, json.JSONDecodeError):
        abort(400, "Invalid Stripe event payload")
    event_id, event_type = event.get("id"), event.get("type")
    event_created = event.get("created") if isinstance(event.get("created"), int) else 0
    if not event_id or not event_type:
        abort(400, "Invalid Stripe event")
    if StripeEvent.query.filter_by(event_id=event_id).first():
        return jsonify({"received": True, "duplicate": True})
    # Claim the unique event ID inside this transaction before applying state
    # changes. Concurrent Stripe retries block on the unique constraint and
    # return as duplicates after the winning transaction commits.
    db.session.add(StripeEvent(event_id=event_id, event_type=event_type, stripe_created=event_created))
    try:
        db.session.flush()
    except IntegrityError:
        db.session.rollback()
        if StripeEvent.query.filter_by(event_id=event_id).first():
            return jsonify({"received": True, "duplicate": True})
        raise
    # Delayed payment methods must fulfill only after their signed success event.
    # Preserve the original event type in StripeEvent for audit and deduplication.
    if event_type == "checkout.session.async_payment_succeeded":
        event_type = "checkout.session.completed"
    obj = (event.get("data") or {}).get("object") or {}
    if event_type in {"refund.created", "refund.updated"}:
        refund_item = AnnualRefundRequest.query.filter_by(stripe_refund_id=obj.get("id", "")).first()
        if refund_item and event_created >= refund_item.stripe_event_created:
            refund_item.stripe_event_created = event_created
            refund_item.status = ({"succeeded": "Completed", "pending": "Processing",
                                   "requires_action": "Processing", "failed": "Failed"}
                                  .get(obj.get("status"), refund_item.status))

    subscription_id = ((obj.get("metadata") or {}).get("subscription_id")
                       or obj.get("client_reference_id"))
    record = db.session.get(CompanySubscription, int(subscription_id)) if str(subscription_id or "").isdigit() else None
    stripe_subscription_id = obj.get("subscription") or (
        obj.get("id") if event_type.startswith("customer.subscription.") else None
    )
    parent = obj.get("parent") or {}
    subscription_details = parent.get("subscription_details") or {}
    stripe_subscription_id = stripe_subscription_id or subscription_details.get("subscription")
    if not record and stripe_subscription_id:
        record = CompanySubscription.query.filter_by(stripe_subscription_id=stripe_subscription_id).first()
    if record and event_created >= record.stripe_event_created and event_type in {
            "checkout.session.completed", "customer.subscription.created", "customer.subscription.updated",
            "customer.subscription.deleted", "invoice.payment_failed", "invoice.payment_succeeded", "invoice.paid"}:
        record.stripe_event_created = event_created
        if event_type in {"customer.subscription.created", "customer.subscription.updated"}:
            # Stripe's customer portal owns subscription changes. Mirror a
            # recognized recurring Price into the local plan so limits and
            # storage allowances follow upgrades and downgrades.
            items = ((obj.get("items") or {}).get("data") or [])
            price = (items[0].get("price") or {}) if items and isinstance(items[0], dict) else {}
            price_id = price.get("id") if isinstance(price, dict) else price
            if price_id:
                matched_plan = SubscriptionPlan.query.filter(or_(
                    SubscriptionPlan.stripe_monthly_price_id == price_id,
                    SubscriptionPlan.stripe_annual_price_id == price_id,
                )).first()
                if matched_plan:
                    record.plan = matched_plan
                    if not matched_plan.custom_pricing:
                        record.company.storage_limit_bytes = matched_plan.storage_limit_bytes
                    recurring = price.get("recurring") if isinstance(price, dict) else None
                    interval = (recurring or {}).get("interval")
                    if interval in {"month", "year"}:
                        record.billing_interval = "annual" if interval == "year" else "monthly"
                else:
                    app.logger.warning("Stripe subscription %s uses an unmapped Price ID %s",
                                       obj.get("id", "unknown"), price_id)
            period_end = stripe_period_timestamp(obj)
            if isinstance(period_end, int) and period_end > 0:
                record.current_period_end = datetime.utcfromtimestamp(period_end)
            period_start = stripe_period_timestamp(obj, "current_period_start")
            if isinstance(period_start, int) and period_start > 0:
                record.current_period_start = datetime.utcfromtimestamp(period_start)
            record.cancel_at_period_end = bool(obj.get("cancel_at_period_end", False))
        if event_type == "invoice.payment_failed":
            record.status = "past_due"
            if not record.past_due_since:
                record.past_due_since = datetime.utcfromtimestamp(event_created) if event_created else now_utc()
            enterprise_request = EnterpriseRequest.query.filter_by(company_id=record.company_id).first()
            if enterprise_request:
                enterprise_request.status = "payment_past_due"
        elif event_type in {"invoice.payment_succeeded", "invoice.paid"}:
            # A signed paid renewal is authoritative evidence that Stripe has
            # recovered the subscription after a failed payment.
            if obj.get("paid") is True or obj.get("status") == "paid":
                record.status = "active"
                record.past_due_since = None
                if record.company.status != "suspended":
                    record.company.status = "active"
                    if record.plan and not record.plan.custom_pricing:
                        record.company.storage_limit_bytes = record.plan.storage_limit_bytes
                    enterprise_request = EnterpriseRequest.query.filter_by(company_id=record.company_id).first()
                    if enterprise_request:
                        enterprise_request.status = "active"
        else:
            stripe_status = obj.get("status") or "pending"
            if event_type == "checkout.session.completed" and obj.get("status") == "complete" and obj.get("payment_status") in {"paid", "no_payment_required"} and obj.get("subscription"):
                stripe_status = "active"
            record.stripe_customer_id = obj.get("customer") or record.stripe_customer_id
            record.stripe_subscription_id = (obj.get("subscription") or record.stripe_subscription_id) if event_type == "checkout.session.completed" else (obj.get("id") or record.stripe_subscription_id)
            if stripe_status in {"active", "trialing"} and (event_type != "checkout.session.completed" or obj.get("payment_status") in {"paid", "no_payment_required"}):
                record.status = stripe_status
                record.past_due_since = None
                if record.company.status != "suspended":
                    record.company.status = "active"
                    if record.plan and not record.plan.custom_pricing:
                        record.company.storage_limit_bytes = record.plan.storage_limit_bytes
                    member = CompanyMembership.query.filter_by(company_id=record.company_id, role="company_admin").first()
                    if member and member.user.email_verified:
                        member.status = "active"
                        member.user.active = True
                        member.user.is_admin = True
                        enterprise_request = EnterpriseRequest.query.filter_by(admin_user_id=member.user_id).first()
                        if enterprise_request:
                            enterprise_request.status = "active"
            elif event_type == "customer.subscription.deleted" or stripe_status in {"canceled", "unpaid", "incomplete_expired"}:
                record.status = stripe_status
                record.past_due_since = None
                period_end = stripe_period_timestamp(obj)
                paid_through = datetime.utcfromtimestamp(period_end) if type(period_end) is int and period_end > int(time.time()) else None
                record.current_period_end = (datetime.utcfromtimestamp(period_end)
                                             if type(period_end) is int and period_end > 0
                                             else record.current_period_end)
                # Preserve the actual past period end as a retention/retrieval anchor.
                # Keep billing expiry distinct from an explicit owner
                # suspension so a later verified resubscription can restore
                # access without undoing an owner's security decision.
                record.company.status = "active" if paid_through else "billing_suspended"
                enterprise_request = EnterpriseRequest.query.filter_by(company_id=record.company_id).first()
                if enterprise_request and not paid_through:
                    enterprise_request.status = "billing_ended"
            else:
                record.status = stripe_status
                if stripe_status == "past_due" and not record.past_due_since:
                    record.past_due_since = datetime.utcfromtimestamp(event_created) if event_created else now_utc()
                elif stripe_status not in {"past_due"}:
                    record.past_due_since = None
    db.session.commit()
    return jsonify({"received": True})


@app.route("/enterprise/request", methods=["GET", "POST"])
def enterprise_request():
    if request.method == "POST":
        if request.form.get("website", "").strip():
            abort(400)
        fields = {key: request.form.get(key, "").strip() for key in (
            "company_name", "contact_name", "email", "phone", "estimated_projects",
            "estimated_users", "estimated_storage", "comments")}
        if not fields["company_name"] or not fields["contact_name"] or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", fields["email"]):
            flash("Enter your company, contact name and a valid email address.", "error")
        elif len(fields["comments"]) > 5000:
            flash("Comments are too long.", "error")
        else:
            inquiry = EnterpriseRequest(**fields)
            db.session.add(inquiry)
            db.session.commit()
            audit("enterprise_request_created", "company", fields["company_name"], "Custom pricing request")
            message = "\n".join((
                "A new Enterprise pricing request was submitted.",
                f"Company: {fields['company_name']}",
                f"Contact: {fields['contact_name']}",
                f"Email: {fields['email']}",
                f"Phone: {fields['phone'] or 'Not provided'}",
                f"Estimated projects: {fields['estimated_projects'] or 'Not provided'}",
                f"Estimated users: {fields['estimated_users'] or 'Not provided'}",
                f"Estimated storage: {fields['estimated_storage'] or 'Not provided'}",
                "Additional comments:",
                fields["comments"] or "None provided",
                f"Request reference: {inquiry.id}",
            ))
            notification_delivered = False
            if ENTERPRISE_INQUIRY_EMAIL:
                try:
                    notification_delivered = send_account_email(
                        ENTERPRISE_INQUIRY_EMAIL, "New Capture IV Enterprise pricing request", message)
                except Exception:
                    app.logger.exception("Enterprise request notification could not be sent")
            return render_template("enterprise_received.html",
                                   notification_delivered=notification_delivered), 201
    return render_template("enterprise_request.html")


@app.get("/owner")
@platform_owner_required
def platform_owner_dashboard():
    g.allow_public_viewer_scope = True
    companies = Company.query.order_by(Company.created_at.desc()).all()
    plans = SubscriptionPlan.query.order_by(SubscriptionPlan.id).all()
    requests = EnterpriseRequest.query.order_by(EnterpriseRequest.created_at.desc()).all()
    refund_requests = AnnualRefundRequest.query.order_by(AnnualRefundRequest.requested_at.desc()).all()
    subscriptions = {row.company_id: row for row in CompanySubscription.query.order_by(CompanySubscription.id.desc()).all()}
    pending_admins = {
        membership.company_id: membership.user
        for membership in CompanyMembership.query.filter_by(role="company_admin").all()
        if not membership.user.email_verified
        and (subscription := subscriptions.get(membership.company_id))
        and subscription.status == "pending" and subscription.plan and subscription.plan.custom_pricing
    }
    pending_demo_admins = {
        membership.company_id: membership.user
        for membership in CompanyMembership.query.filter_by(role="company_admin", status="pending").all()
        if membership.company.is_demo and not membership.user.email_verified
    }
    usage, usage_by_project = aggregate_company_storage(company.id for company in companies)
    storage_limits = {}
    for company in companies:
        subscription = subscriptions.get(company.id)
        storage_limits[company.id] = company_storage_limit_bytes(company, subscription)
    storage_warning_levels = {
        company.id: ("critical" if storage_limits[company.id] and usage[company.id] / storage_limits[company.id] >= 0.9
                     else "warning" if storage_limits[company.id] and usage[company.id] / storage_limits[company.id] >= 0.8
                     else "") for company in companies
    }
    near_storage_limit = {company_id: bool(level) for company_id, level in storage_warning_levels.items()}
    growth_since = datetime.combine(date.today() - timedelta(days=30), datetime.min.time())
    growth_30d = sum(
        db.session.query(func.coalesce(func.sum(model.file_size), 0))
        .filter(model.uploaded_at >= growth_since).scalar() or 0
        for model in STORAGE_FILE_MODELS
    )
    stripe_key_ready = stripe_api_key_is_valid()
    stripe_mode = "live" if app.config.get("APP_ENV") == "production" else "test"
    stripe_webhook_ready = bool(os.environ.get("STRIPE_WEBHOOK_SECRET", "").strip())
    standard_plans = [plan for plan in plans if plan.active and not plan.custom_pricing]
    missing_price_plans = []
    for plan in standard_plans:
        missing_intervals = ["monthly"] if not plan.stripe_monthly_price_id else []
        if bool(plan.annual_amount_cents) != bool(plan.stripe_annual_price_id):
            missing_intervals.append("annual price and amount must both be configured")
        if missing_intervals:
            missing_price_plans.append(f"{plan.name} ({', '.join(missing_intervals)})")
    stripe_ready = stripe_key_ready and stripe_webhook_ready and not missing_price_plans
    database_url = app.config.get("SQLALCHEMY_DATABASE_URI", "")
    database_scheme = database_url.split(":", 1)[0].lower()
    postgres_ready = database_scheme in {"postgres", "postgresql"} or database_scheme.startswith("postgresql+")
    smtp_ready = bool(os.environ.get("SMTP_HOST", "").strip())
    enterprise_inbox_ready = bool(ENTERPRISE_INQUIRY_EMAIL)
    r2_requested = cloud_storage_enabled()
    r2_credentials_ready = bool(
        os.environ.get("R2_BUCKET_NAME", "").strip()
        and os.environ.get("R2_ACCESS_KEY_ID", "").strip()
        and os.environ.get("R2_SECRET_ACCESS_KEY", "").strip()
        and (os.environ.get("R2_ENDPOINT_URL", "").strip() or os.environ.get("R2_ACCOUNT_ID", "").strip())
    )
    setup_checks = [
        {"label": "Database", "state": "ready" if postgres_ready else "local",
         "status": "Managed database" if postgres_ready else "Local SQLite",
         "detail": "PostgreSQL is configured." if postgres_ready else "SQLite is suitable for local development; configure PostgreSQL before production."},
        {"label": f"Stripe {stripe_mode} billing", "state": "ready" if stripe_ready else "pending",
         "status": "Ready" if stripe_ready else "Setup needed",
         "detail": (f"Stripe {stripe_mode} key, webhook secret and active plan prices are configured." if stripe_ready else
                    "; ".join(part for part in [
                        f"add STRIPE_SECRET_KEY ({stripe_mode} mode)" if not stripe_key_ready else "",
                        "add STRIPE_WEBHOOK_SECRET" if not stripe_webhook_ready else "",
                        ("configure plan prices: " + "; ".join(missing_price_plans)) if missing_price_plans else "",
                    ] if part))},
        {"label": "Email delivery", "state": "ready" if smtp_ready else "pending",
         "status": "Configured" if smtp_ready else "Setup needed",
         "detail": "SMTP is configured for verification and invitations." if smtp_ready else "Add SMTP_HOST and credentials to deliver account verification, password reset and invitations."},
        {"label": "Enterprise request routing",
         "state": "ready" if smtp_ready and enterprise_inbox_ready else "pending",
         "status": "Private routing configured" if smtp_ready and enterprise_inbox_ready else "Saved for owner review",
         "detail": ("New requests are emailed to the private owner inbox; its address is hidden here."
                    if smtp_ready and enterprise_inbox_ready else
                    "Requests are saved in the owner dashboard. Configure SMTP and ENTERPRISE_INQUIRY_EMAIL to send private notifications.")},
        {"label": "Customer file storage", "state": "ready" if r2_requested and r2_credentials_ready else ("local" if not r2_requested else "pending"),
         "status": "Private R2 enabled" if r2_requested and r2_credentials_ready else ("Local storage" if not r2_requested else "Setup needed"),
         "detail": "New customer files use the configured private bucket." if r2_requested and r2_credentials_ready else ("Local uploads remain enabled. Configure R2 credentials before enabling cloud storage." if not r2_requested else "Complete the bucket, endpoint/account ID and access key settings before uploads can use R2.")},
    ]
    return render_template("owner.html", companies=companies, plans=plans,
                           plan_features=PLAN_FEATURES,
                           enterprise_requests=requests, refund_requests=refund_requests,
                           subscriptions=subscriptions, usage=usage,
                           pending_admins=pending_admins,
                           pending_demo_admins=pending_demo_admins,
                           demo_workspace_result=session.pop("demo_workspace_result", None),
                           storage_limits=storage_limits, usage_by_project=usage_by_project,
                           storage_warning_levels=storage_warning_levels,
                           near_storage_limit=near_storage_limit,
                           stripe_mode=stripe_mode,
                           total_storage_bytes=sum(usage.values()), storage_growth_30d=growth_30d,
                           storage_cost_source="Provider billing data is not connected",
                           setup_checks=setup_checks,
                           local_enterprise_setup_url=session.pop("local_enterprise_setup_url", ""))


@app.post("/owner/plans/<int:plan_id>")
@platform_owner_required
def update_subscription_plan(plan_id):
    plan = db.get_or_404(SubscriptionPlan, plan_id)
    if plan.custom_pricing or plan.name != "Basic":
        flash("Enterprise plan settings are preserved and cannot be changed here.", "error")
        return redirect(url_for("platform_owner_dashboard"))
    def optional_int(key, minimum=0, maximum=2_147_483_647):
        raw = request.form.get(key, "").strip()
        if not raw:
            return None
        try:
            value = int(raw)
            return value if minimum <= value <= maximum else None
        except ValueError:
            return None
    monthly_amount = optional_int("monthly_amount_cents")
    annual_amount = optional_int("annual_amount_cents")
    monthly_price_id = request.form.get("stripe_monthly_price_id", "").strip()[:160]
    annual_price_id = request.form.get("stripe_annual_price_id", "").strip()[:160]
    if monthly_amount != BASIC_MONTHLY_PRICE_CENTS:
        flash("Capture IV Basic is fixed at $399 per month.", "error")
        return redirect(url_for("platform_owner_dashboard"))
    if monthly_price_id and not re.fullmatch(r"price_[A-Za-z0-9]+", monthly_price_id):
        flash("Enter a valid Stripe monthly Price ID.", "error")
        return redirect(url_for("platform_owner_dashboard"))
    if annual_amount is not None and annual_amount <= 0:
        flash("Annual price must be positive when configured.", "error")
        return redirect(url_for("platform_owner_dashboard"))
    if annual_price_id and not re.fullmatch(r"price_[A-Za-z0-9]+", annual_price_id):
        flash("Enter a valid Stripe annual Price ID.", "error")
        return redirect(url_for("platform_owner_dashboard"))
    if bool(annual_amount) != bool(annual_price_id):
        flash("Set both the approved annual amount and annual Stripe Price ID, or leave both blank.", "error")
        return redirect(url_for("platform_owner_dashboard"))
    plan.monthly_amount_cents = BASIC_MONTHLY_PRICE_CENTS
    plan.annual_amount_cents = annual_amount
    plan.project_limit = BASIC_PROJECT_LIMIT
    plan.employee_limit = BASIC_ACCOUNT_LIMIT
    plan.storage_limit_bytes = BASIC_STORAGE_LIMIT_BYTES
    plan.stripe_monthly_price_id = monthly_price_id
    plan.stripe_annual_price_id = annual_price_id
    plan.active = True
    db.session.commit()
    audit("subscription_plan_updated", "plan", plan.id, f"Updated plan {plan.name}")
    flash(f"{plan.name} plan settings saved.", "success")
    return redirect(url_for("platform_owner_dashboard"))


@app.post("/owner/companies/create")
@platform_owner_required
def create_owner_company():
    """Provision a manually negotiated Enterprise workspace, pending verified billing."""
    name = request.form.get("company_name", "").strip()[:180]
    contact = request.form.get("contact_name", "").strip()[:160]
    email = request.form.get("email", "").strip().lower()
    price_id = request.form.get("stripe_price_id", "").strip()[:160]
    interval = request.form.get("billing_interval", "monthly")

    def positive_int(key, maximum=2_147_483_647):
        try:
            value = int(request.form.get(key, ""))
            return value if 1 <= value <= maximum else None
        except (TypeError, ValueError):
            return None

    amount = positive_int("custom_amount_cents")
    projects = positive_int("project_limit")
    employees = positive_int("employee_limit")
    storage_gb = positive_int("storage_gb")
    if (not name or not contact or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email)
            or not re.fullmatch(r"price_[A-Za-z0-9]+", price_id)
            or interval not in {"monthly", "annual"}
            or None in (amount, projects, employees, storage_gb)):
        flash("Enter valid company and admin details, a Stripe Price ID, custom amount, and positive workspace limits.", "error")
        return redirect(url_for("platform_owner_dashboard"))
    if User.query.filter(or_(User.username == email, User.email == email)).first():
        flash("That email already has an account. Review its existing workspace before provisioning.", "error")
        return redirect(url_for("platform_owner_dashboard"))
    plan = SubscriptionPlan.query.filter_by(name="Enterprise", custom_pricing=True).first()
    if not plan:
        flash("The custom Enterprise plan has not been initialized.", "error")
        return redirect(url_for("platform_owner_dashboard"))

    company = Company(name=name, status="pending", storage_limit_bytes=storage_gb * 1024**3,
                      project_limit=projects, employee_limit=employees)
    user = User(username=email, email=email, email_verified=False, name=contact,
                active=False, is_admin=True)
    user.set_password(secrets.token_urlsafe(40))
    db.session.add_all([company, user])
    db.session.flush()
    membership = CompanyMembership(company_id=company.id, user_id=user.id,
                                    role="company_admin", status="pending")
    subscription = CompanySubscription(company_id=company.id, plan_id=plan.id, status="pending",
        billing_interval=interval, stripe_price_id_override=price_id, custom_amount_cents=amount)
    raw_token = secrets.token_urlsafe(32)
    token = EmailActionToken(user_id=user.id, token_hash=hashlib.sha256(raw_token.encode()).hexdigest(),
        purpose="enterprise_setup", expires_at=now_utc() + timedelta(hours=48))
    db.session.add_all([membership, subscription, token])
    db.session.commit()

    setup_url = absolute_app_url("enterprise_setup", token=raw_token)
    try:
        delivered = send_account_email(email, "Set up your Capture IV Enterprise account",
            f"Hello {contact},\n\nYour Capture IV workspace is ready for setup. Create your password and continue to secure subscription checkout here: {setup_url}\n\nThe workspace remains inactive until Stripe confirms payment.")
    except Exception:
        app.logger.exception("Manual Enterprise invitation email delivery failed")
        delivered = False
    if delivered:
        flash("Enterprise workspace created. A secure setup invitation was sent; access stays pending until verified Stripe payment.", "success")
    elif os.environ.get("APP_ENV", "development") != "production":
        session["local_enterprise_setup_url"] = setup_url
        flash("Workspace created pending billing. SMTP is not configured; use the local setup link shown below.", "success")
    else:
        flash("Workspace created pending billing, but the setup email could not be delivered. Configure SMTP and resend from the request record.", "error")
    audit("company_manually_provisioned", "company", company.id,
          "Enterprise workspace created; pending verified Stripe confirmation")
    return redirect(url_for("platform_owner_dashboard"))


@app.post("/owner/demo-workspace/create")
@platform_owner_required
def create_demo_workspace():
    """Create one tightly limited demo tenant without creating Stripe billing."""
    company_name = request.form.get("company_name", "").strip()[:180]
    project_name = request.form.get("project_name", "").strip()[:160]
    admin_email = request.form.get("admin_email", "").strip().lower()[:254]
    if (not company_name or not project_name
            or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", admin_email)):
        flash("Enter the demo company, project, and a valid company-admin email.", "error")
        return redirect(url_for("platform_owner_dashboard"))
    if Company.query.filter_by(name=company_name).first() or company_name.casefold() == PUBLIC_DEMO_COMPANY.casefold():
        flash("A company with that name already exists. Choose a distinct demo name or review the existing workspace.", "error")
        return redirect(url_for("platform_owner_dashboard"))
    if User.query.filter(or_(User.username == admin_email, User.email == admin_email)).first():
        flash("That email already has a platform account. Use a different company-admin email.", "error")
        return redirect(url_for("platform_owner_dashboard"))

    plan_name = "Demo - Non-billable"
    plan = SubscriptionPlan.query.filter_by(name=plan_name).first()
    if not plan:
        plan = SubscriptionPlan(
            name=plan_name,
            description="Private demonstration workspace. No Stripe customer, subscription, or payment is created.",
            monthly_amount_cents=0,
            project_limit=1,
            employee_limit=2,
            storage_limit_bytes=1024 ** 3,
            active=False,
            custom_pricing=True,
            features_json=json.dumps(list(DEFAULT_PLAN_FEATURES), separators=(",", ":")),
        )
        db.session.add(plan)
        db.session.flush()

    company = Company(name=company_name, status="active", is_demo=True,
                      storage_limit_bytes=1024 ** 3, project_limit=1, employee_limit=2)
    admin_user = User(username=admin_email, email=admin_email, name=f"{company_name} Admin",
                      email_verified=False, active=False, is_admin=True)
    admin_user.set_password(secrets.token_urlsafe(40))
    db.session.add_all([company, admin_user])
    db.session.flush()
    membership = CompanyMembership(company_id=company.id, user_id=admin_user.id,
                                   role="company_admin", status="pending")
    subscription = CompanySubscription(company_id=company.id, plan_id=plan.id, status="trialing",
                                       billing_interval="monthly", current_period_start=now_utc())
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ"
    code = ""
    for _ in range(100):
        candidate = "".join(secrets.choice(alphabet) for _ in range(4))
        if not ProjectAccess.query.filter_by(code=candidate).first():
            code = candidate
            break
    if not code:
        db.session.rollback()
        abort(503, "Could not allocate a project access code")
    access = ProjectAccess(
        company_id=company.id, project=project_name, code=code,
        share_token=secrets.token_urlsafe(32), allow_overview=False,
        allow_media=True, allow_documents=False,
        expires_at=now_utc() + timedelta(days=7),
    )
    raw_token = secrets.token_urlsafe(32)
    invite = EmailActionToken(user_id=admin_user.id,
        token_hash=hashlib.sha256(raw_token.encode()).hexdigest(),
        purpose="employee_invite", expires_at=now_utc() + timedelta(hours=48))
    db.session.add_all([membership, subscription, access, invite])
    db.session.commit()

    invite_url = absolute_app_url("employee_setup", token=raw_token)
    try:
        delivered = send_account_email(
            admin_email,
            f"Set up your {company_name} Capture IV company account",
            f"Hello,\n\nYour non-billable Capture IV demo workspace is ready. Choose a password using this secure link within 48 hours: {invite_url}\n\nWorkspace: {company_name}\nProject: {project_name}\nThis demo does not create a Stripe customer or charge.\n",
        )
    except Exception:
        app.logger.exception("Demo company administrator invitation email delivery failed")
        delivered = False
    if not delivered:
        app.logger.warning("Demo company invitation could not be delivered to %s", admin_email)

    link = absolute_app_url("shared_project", token=access.share_token)
    session["demo_workspace_result"] = {
        "company": company_name,
        "project": project_name,
        "admin_email": admin_email,
        "client_code": code,
        "client_link": link,
        "invite_sent": delivered,
    }
    audit("demo_workspace_created", "company", company.id,
          "Created non-billable demo company and seven-day footage-only project access")
    flash("Non-billable demo workspace created. No Stripe subscription or charge was created.",
          "success" if delivered else "error")
    return redirect(url_for("platform_owner_dashboard"))


@app.post("/owner/companies/<int:company_id>/demo-invite/resend")
@platform_owner_required
def resend_demo_company_invite(company_id):
    company = db.get_or_404(Company, company_id)
    membership = CompanyMembership.query.filter_by(company_id=company.id, role="company_admin").first()
    user = membership.user if membership else None
    if not company.is_demo or not user or user.email_verified or membership.status != "pending":
        abort(404)
    EmailActionToken.query.filter_by(user_id=user.id, purpose="employee_invite", used_at=None).update(
        {"used_at": now_utc()}, synchronize_session=False)
    raw_token = secrets.token_urlsafe(32)
    db.session.add(EmailActionToken(user_id=user.id,
        token_hash=hashlib.sha256(raw_token.encode()).hexdigest(), purpose="employee_invite",
        expires_at=now_utc() + timedelta(hours=48)))
    db.session.commit()
    try:
        delivered = send_account_email(user.email, f"Set up your {company.name} Capture IV company account",
            f"Hello,\n\nChoose a password using this secure link within 48 hours: {absolute_app_url('employee_setup', token=raw_token)}\n")
    except Exception:
        app.logger.exception("Demo company invitation resend failed")
        delivered = False
    flash("Demo invitation sent." if delivered else "The demo invitation could not be delivered. Check email delivery settings.",
          "success" if delivered else "error")
    return redirect(url_for("platform_owner_dashboard"))


@app.post("/owner/companies/<int:company_id>/delete-demo")
@platform_owner_required
def delete_demo_workspace(company_id):
    """Remove only a marked demo tenant, including its uploaded private files."""
    company = db.get_or_404(Company, company_id)
    if not company.is_demo:
        abort(404)
    subscriptions = CompanySubscription.query.filter_by(company_id=company.id).all()
    if any(row.stripe_subscription_id or row.stripe_customer_id for row in subscriptions):
        abort(409, "A demo with Stripe billing references cannot be deleted by this action.")
    memberships = CompanyMembership.query.filter_by(company_id=company.id).all()
    user_ids = [row.user_id for row in memberships]
    stream_uids = [uid for (uid,) in db.session.execute(
        select(MediaVideo.__table__.c.stream_uid).where(MediaVideo.__table__.c.company_id == company.id)).all() if uid]
    scan_table = ProjectScan.__table__
    for row in db.session.execute(select(scan_table.c.points_filename, scan_table.c.overlay_filename,
                                         scan_table.c.thumb_filename).where(scan_table.c.company_id == company.id)).all():
        for extra in row:  # converted scan copies aren't in STORAGE_FILE_MODELS' filename column
            if extra:
                delete_stored_file(extra)
    for model in STORAGE_FILE_MODELS:
        for filename, in model.query.with_entities(model.filename).filter_by(company_id=company.id).all():
            if is_r2_filename(filename):
                try:
                    R2Storage().delete(r2_object_key(filename))
                except Exception:
                    db.session.rollback()
                    app.logger.exception("Demo R2 cleanup failed for company %s", company.id)
                    flash("Demo files could not all be deleted from private storage. Nothing else was removed; retry after storage recovers.", "error")
                    return redirect(url_for("platform_owner_dashboard"))
            else:
                delete_stored_file(filename)
    for model in TENANT_MODELS:
        # Use Core deletes here so the request's per-project ORM loader criteria
        # cannot accidentally reference project columns absent on some tenant tables.
        db.session.execute(model.__table__.delete().where(model.company_id == company.id))
    CompanySubscription.query.filter_by(company_id=company.id).delete(synchronize_session=False)
    CompanyMembership.query.filter_by(company_id=company.id).delete(synchronize_session=False)
    ProjectAssignment.query.filter_by(company_id=company.id).delete(synchronize_session=False)
    if user_ids:
        EmailActionToken.query.filter(EmailActionToken.user_id.in_(user_ids)).delete(synchronize_session=False)
        AuditLog.query.filter(AuditLog.user_id.in_(user_ids)).update({"user_id": None}, synchronize_session=False)
        User.query.filter(User.id.in_(user_ids), User.platform_owner.is_(False)).delete(synchronize_session=False)
    name = company.name
    db.session.delete(company)
    db.session.commit()
    if stream_uids:
        import media_library
        for uid in stream_uids:
            media_library.stream_delete_uid(uid)
    audit("demo_workspace_deleted", "company", company_id, "Deleted non-billable demo workspace and its project files")
    flash(f"Demo workspace {name} and its project data were deleted.", "success")
    return redirect(url_for("platform_owner_dashboard"))


@app.post("/owner/companies/<int:company_id>/resend-invite")
@platform_owner_required
def resend_manual_company_invite(company_id):
    company = db.get_or_404(Company, company_id)
    membership = CompanyMembership.query.filter_by(company_id=company.id, role="company_admin").first()
    user = membership.user if membership else None
    subscription = (CompanySubscription.query.filter_by(company_id=company.id)
                    .order_by(CompanySubscription.id.desc()).first())
    if (not user or user.email_verified or company.status != "pending" or not subscription
            or subscription.status != "pending" or not subscription.plan or not subscription.plan.custom_pricing):
        flash("No pending setup invitation is available for this workspace.", "error")
        return redirect(url_for("platform_owner_dashboard"))
    EmailActionToken.query.filter_by(user_id=user.id, purpose="enterprise_setup", used_at=None).update(
        {"used_at": now_utc()}, synchronize_session=False)
    raw_token = secrets.token_urlsafe(32)
    db.session.add(EmailActionToken(user_id=user.id,
        token_hash=hashlib.sha256(raw_token.encode()).hexdigest(), purpose="enterprise_setup",
        expires_at=now_utc() + timedelta(hours=48)))
    db.session.commit()
    setup_url = absolute_app_url("enterprise_setup", token=raw_token)
    try:
        delivered = send_account_email(user.email, "Set up your Capture IV Enterprise account",
            f"Hello {user.name},\n\nCreate your password and continue to secure subscription checkout here: {setup_url}\n\nThe workspace remains inactive until Stripe confirms payment.")
    except Exception:
        app.logger.exception("Manual Enterprise setup invitation resend failed")
        delivered = False
    if delivered:
        flash("A new secure setup invitation was sent.", "success")
    elif os.environ.get("APP_ENV", "development") != "production":
        session["local_enterprise_setup_url"] = setup_url
        flash("SMTP is not configured. Use the local setup link shown below.", "success")
    else:
        flash("The invitation could not be delivered. Check SMTP settings and try again.", "error")
    audit("company_setup_invite_resent", "company", company.id, "Manual Enterprise setup invitation resent")
    return redirect(url_for("platform_owner_dashboard"))


@app.post("/owner/companies/<int:company_id>/status")
@platform_owner_required
def update_company_status(company_id):
    company = db.get_or_404(Company, company_id)
    target = request.form.get("status")
    if target not in {"suspended", "active"}:
        abort(400)
    subscription = CompanySubscription.query.filter_by(company_id=company.id).order_by(CompanySubscription.id.desc()).first()
    if target == "active" and (not subscription or subscription.status not in {"active", "trialing"}):
        flash("The company cannot be reactivated without a verified active subscription.", "error")
        return redirect(url_for("platform_owner_dashboard"))
    company.status = target
    for membership in CompanyMembership.query.filter_by(company_id=company.id).all():
        membership.user.active = target == "active" and membership.user.email_verified
        membership.status = target if target == "suspended" else "active"
    db.session.commit()
    audit("company_status_updated", "company", company.id, target)
    flash(f"{company.name} is {target}.", "success")
    return redirect(url_for("platform_owner_dashboard"))


@app.post("/owner/companies/<int:company_id>/limits")
@platform_owner_required
def update_company_limits(company_id):
    company = db.get_or_404(Company, company_id)

    def optional_positive_int(name, maximum=2_147_483_647):
        raw = request.form.get(name, "").strip()
        if not raw:
            return None
        try:
            value = int(raw)
            return value if 1 <= value <= maximum else False
        except ValueError:
            return False

    project_limit = optional_positive_int("project_limit")
    employee_limit = optional_positive_int("employee_limit")
    storage_gb = optional_positive_int("storage_gb", 2_097_151)
    if False in (project_limit, employee_limit, storage_gb):
        flash("Enter positive whole-number limits, or leave a field blank to use its plan allowance.", "error")
        return redirect(url_for("platform_owner_dashboard"))

    company.project_limit = project_limit
    company.employee_limit = employee_limit
    company.storage_limit_override_bytes = storage_gb * 1024**3 if storage_gb is not None else None
    db.session.commit()
    audit("company_limits_updated", "company", company.id,
          f"Project limit={project_limit or 'plan default'}, employee limit={employee_limit or 'plan default'}, "
          f"storage override={storage_gb if storage_gb is not None else 'plan default'} GB")
    flash(f"Limits updated for {company.name}.", "success")
    return redirect(url_for("platform_owner_dashboard"))


@app.post("/owner/companies/<int:company_id>/services")
@platform_owner_required
def update_company_services(company_id):
    """Grant a company the drone service, the site walkthrough service, or both."""
    company = db.get_or_404(Company, company_id)
    drone = request.form.get("service_drone") == "1"
    walkthrough_service = request.form.get("service_walkthrough") == "1"
    if not drone and not walkthrough_service:
        flash("Give each company at least one service. No changes were saved.", "error")
        return redirect(url_for("platform_owner_dashboard"))
    company.service_drone = drone
    company.service_walkthrough = walkthrough_service
    db.session.commit()
    granted = ", ".join(label for key, label in COMPANY_SERVICES.items()
                        if (drone if key == "drone" else walkthrough_service))
    audit("company_services_updated", "company", company.id, f"Services: {granted}")
    flash(f"Services for {company.name}: {granted}. No files were removed.", "success")
    return redirect(url_for("platform_owner_dashboard"))


@app.post("/owner/enterprise/<int:request_id>/status")
@platform_owner_required
def update_enterprise_request_status(request_id):
    item = db.get_or_404(EnterpriseRequest, request_id)
    target = request.form.get("status")
    if target not in {"new", "reviewing", "rejected"}:
        abort(400)
    if item.company_id and target == "rejected":
        flash("This request already has a pending customer workspace; suspend it from Companies if needed.", "error")
        return redirect(url_for("platform_owner_dashboard"))
    item.status = target
    db.session.commit()
    audit("enterprise_request_reviewed", "enterprise_request", item.id, target)
    flash("Enterprise request status updated.", "success")
    return redirect(url_for("platform_owner_dashboard"))


@app.post("/owner/enterprise/<int:request_id>/resend")
@platform_owner_required
def resend_enterprise_setup(request_id):
    item = db.get_or_404(EnterpriseRequest, request_id)
    user = db.session.get(User, item.admin_user_id) if item.admin_user_id else None
    if not item.company_id or not user or user.email_verified:
        flash("There is no pending Enterprise setup invitation to resend.", "error")
        return redirect(url_for("platform_owner_dashboard"))
    EmailActionToken.query.filter_by(user_id=user.id, purpose="enterprise_setup", used_at=None).update(
        {"used_at": now_utc()}, synchronize_session=False)
    raw_token = secrets.token_urlsafe(32)
    db.session.add(EmailActionToken(user_id=user.id,
        token_hash=hashlib.sha256(raw_token.encode()).hexdigest(), purpose="enterprise_setup",
        expires_at=now_utc() + timedelta(hours=48)))
    setup_url = absolute_app_url("enterprise_setup", token=raw_token)
    db.session.commit()
    try:
        delivered = send_account_email(user.email, "Set up your Capture IV Enterprise account",
            f"Create your password and continue to secure checkout: {setup_url}")
    except Exception:
        app.logger.exception("Enterprise setup resend failed")
        delivered = False
    if delivered:
        item.status = "approved_invited"
        flash("A new one-time setup invitation was sent.", "success")
    elif os.environ.get("APP_ENV", "development") != "production":
        session["local_enterprise_setup_url"] = setup_url
        flash("SMTP is not configured. Use the local setup link below.", "success")
    else:
        item.status = "approved_email_pending"
        flash("Invitation email could not be delivered. Check SMTP configuration.", "error")
    db.session.commit()
    return redirect(url_for("platform_owner_dashboard"))


@app.post("/owner/enterprise/<int:request_id>/provision")
@platform_owner_required
def provision_enterprise_request(request_id):
    item = db.get_or_404(EnterpriseRequest, request_id)
    if item.company_id:
        flash("This Enterprise request already has a customer workspace.", "error")
        return redirect(url_for("platform_owner_dashboard"))
    if item.status == "rejected":
        flash("A rejected request cannot be provisioned. Change its status first.", "error")
        return redirect(url_for("platform_owner_dashboard"))
    email = item.email.strip().lower()
    if User.query.filter(or_(User.username == email, User.email == email)).first():
        flash("That contact email already has an account. Review the existing workspace before provisioning.", "error")
        return redirect(url_for("platform_owner_dashboard"))
    enterprise_plan = SubscriptionPlan.query.filter_by(name="Enterprise", custom_pricing=True).first()
    if not enterprise_plan:
        flash("The custom Enterprise plan has not been initialized.", "error")
        return redirect(url_for("platform_owner_dashboard"))
    price_id = request.form.get("stripe_price_id", "").strip()[:160]
    interval = request.form.get("billing_interval", "monthly")
    def positive_int(key, maximum=2_147_483_647):
        try:
            value = int(request.form.get(key, ""))
            return value if 1 <= value <= maximum else None
        except (TypeError, ValueError):
            return None
    amount = positive_int("custom_amount_cents")
    projects = positive_int("project_limit")
    employees = positive_int("employee_limit")
    storage_gb = positive_int("storage_gb")
    if (not re.fullmatch(r"price_[A-Za-z0-9]+", price_id) or interval not in {"monthly", "annual"}
            or None in (amount, projects, employees, storage_gb)):
        flash("Enter a Stripe Price ID, positive custom amount, project and employee limits, storage allowance, and billing interval.", "error")
        return redirect(url_for("platform_owner_dashboard"))

    company = Company(name=item.company_name, status="pending", storage_limit_bytes=storage_gb * 1024**3,
                      project_limit=projects, employee_limit=employees)
    user = User(username=email, email=email, email_verified=False, name=item.contact_name,
                active=False, is_admin=True)
    user.set_password(secrets.token_urlsafe(40))
    db.session.add_all([company, user])
    db.session.flush()
    membership = CompanyMembership(company_id=company.id, user_id=user.id, role="company_admin", status="pending")
    subscription = CompanySubscription(company_id=company.id, plan_id=enterprise_plan.id, status="pending",
                                       billing_interval=interval, stripe_price_id_override=price_id,
                                       custom_amount_cents=amount)
    db.session.add_all([membership, subscription])
    raw_token = secrets.token_urlsafe(32)
    db.session.add(EmailActionToken(user_id=user.id,
        token_hash=hashlib.sha256(raw_token.encode()).hexdigest(), purpose="enterprise_setup",
        expires_at=now_utc() + timedelta(hours=48)))
    item.company_id, item.admin_user_id, item.status = company.id, user.id, "approved_pending_setup"
    db.session.commit()

    setup_url = absolute_app_url("enterprise_setup", token=raw_token)
    try:
        delivered = send_account_email(email, "Set up your Capture IV Enterprise account",
            f"Hello {item.contact_name},\n\nYour Enterprise request has been approved. Create your account password and continue to secure subscription checkout here: {setup_url}\n\nThe workspace will remain inactive until Stripe confirms payment.")
    except Exception:
        app.logger.exception("Enterprise invitation email delivery failed")
        delivered = False
    if delivered:
        item.status = "approved_invited"
    elif os.environ.get("APP_ENV", "development") != "production":
        session["local_enterprise_setup_url"] = setup_url
        flash("Workspace created in pending state. Use this local setup link to continue.", "success")
    else:
        item.status = "approved_email_pending"
        flash("Workspace is pending, but the invitation email could not be delivered. Configure SMTP and resend the invite.", "error")
    db.session.commit()
    audit("enterprise_workspace_provisioned", "enterprise_request", item.id,
          f"Approved {item.company_name}; subscription is pending Stripe confirmation")
    return redirect(url_for("platform_owner_dashboard"))


@app.get("/enterprise/setup/<token>")
@app.post("/enterprise/setup/<token>")
def enterprise_setup(token):
    digest = hashlib.sha256(token.encode()).hexdigest()
    action = EmailActionToken.query.filter_by(token_hash=digest, purpose="enterprise_setup", used_at=None).first()
    if not action or action.expires_at < now_utc():
        flash("That Enterprise setup link is invalid or expired. Ask your company contact for a new invite.", "error")
        return redirect(url_for("login"))
    user = db.session.get(User, action.user_id)
    membership = CompanyMembership.query.filter_by(user_id=action.user_id, role="company_admin").first()
    if not user or not membership:
        abort(404)
    if request.method == "POST":
        password = request.form.get("password", "")
        confirm = request.form.get("confirm_password", "")
        if request.form.get("accept_policies") != "yes":
            flash("Please agree to the Terms and acknowledge the Privacy Policy to set up your account.", "error")
        elif len(password) < 12 or password != confirm:
            flash("Use matching passwords with at least 12 characters.", "error")
        else:
            record_policy_acceptance(user.id, "enterprise_setup", membership.company_id)
            user.set_password(password)
            user.email_verified = True
            action.used_at = now_utc()
            membership.status = "verified_pending_billing"
            subscription = (CompanySubscription.query.filter_by(company_id=membership.company_id)
                            .order_by(CompanySubscription.id.desc()).first())
            item = EnterpriseRequest.query.filter_by(admin_user_id=user.id).first()
            if item:
                item.status = "awaiting_payment"
            if not subscription:
                abort(409)
            session["pending_checkout_subscription_id"] = subscription.id
            db.session.commit()
            audit("enterprise_admin_setup", "company", membership.company_id, "Password set; awaiting verified billing")
            return redirect(url_for("subscription_checkout", subscription_id=subscription.id))
    return render_template("enterprise_setup.html", email=user.email)


@app.post("/logout")
@login_required
def logout():
    audit("logout", "user", current_user.id, "User signed out")
    logout_user()
    return redirect(url_for("login"))


@app.get("/account/retrieve")
@login_required
def retrieve_workspace():
    membership = current_membership()
    if not membership or membership.role != "company_admin" or membership.company.status == "suspended":
        abort(403)
    subscription = (CompanySubscription.query.filter_by(company_id=membership.company_id)
                    .order_by(CompanySubscription.id.desc()).first())
    deadline = subscription_retrieval_deadline(subscription)
    if not deadline or now_utc() >= deadline:
        abort(403)
    files = []
    for model, label in ((Flight, "Drone footage"), (ProjectFile, "Document"),
                         (ProjectSiteMap, "Site map"), (ProjectPhotoReference, "Reference photo"),
                         (ProjectPinnedPhoto, "Site photo"), (MediaVideo, "Media library video"),
                         (ProjectScan, "Laser scan")):
        for item in model.query.all():
            files.append({"category": label, "project": item.project,
                          "name": (getattr(item, "original_filename", None)
                                   or getattr(item, "title", None)
                                   or getattr(item, "name", None) or item.filename),
                          "filename": item.filename})
    files.sort(key=lambda item: (item["project"] or "", item["category"], item["name"]))
    return render_template("retrieve_workspace.html", files=files, deadline=deadline,
                           company=membership.company)


@app.route("/dashboard")
@login_required
def dashboard():
    features = {key: company_feature_enabled(key) for key in PLAN_FEATURES}
    selected_date = parse_date(request.args.get("date"))
    project = request.args.get("project", "").strip()[:160]
    direction = request.args.get("direction", "").strip()
    tag = request.args.get("tag", "").strip()[:40]
    q = request.args.get("q", "").strip()[: app.config["MAX_SEARCH_LENGTH"]]

    available_dates = ([r[0] for r in Flight.query.with_entities(Flight.date).distinct().order_by(Flight.date.desc()).all()]
                       if features["flight_scans"] else [])
    if not selected_date and project and features["flight_scans"]:
        # Opening one project's flights starts on that project's latest flight date.
        selected_date = db.session.query(func.max(Flight.date)).filter(Flight.project == project).scalar()
    if not selected_date:
        selected_date = available_dates[0] if available_dates else now_utc().date()

    query = Flight.query.filter(Flight.date == selected_date) if features["flight_scans"] else Flight.query.filter(False)
    if project:
        query = query.filter(Flight.project == project)
    if direction in DIRECTIONS:
        query = query.filter(Flight.direction == direction)
    if tag:
        query = query.filter(Flight.tags.ilike(f'%"{tag}"%'))
    if q:
        like = f"%{q}%"
        query = query.filter(or_(Flight.flight_id.ilike(like), Flight.title.ilike(like), Flight.description.ilike(like), Flight.area.ilike(like), Flight.notes.ilike(like), Flight.tags.ilike(like)))
    flights = query.order_by(Flight.direction, Flight.uploaded_at.desc()).all()

    docs_query = ProjectFile.query if features["documents"] else ProjectFile.query.filter(False)
    # Date is a flight-library filter. A documents-only workspace has no flight
    # date selector, so keep its document archive browsable across all dates.
    if features["documents"] and features["flight_scans"]:
        docs_query = docs_query.filter(ProjectFile.date == selected_date)
    if project:
        docs_query = docs_query.filter(ProjectFile.project == project)
    if q:
        like = f"%{q}%"
        docs_query = docs_query.filter(or_(ProjectFile.name.ilike(like), ProjectFile.notes.ilike(like), ProjectFile.tags.ilike(like)))
    docs = docs_query.order_by(ProjectFile.uploaded_at.desc()).all()

    projects = [r[0] for r in Flight.query.with_entities(Flight.project).distinct().order_by(Flight.project).all() if r[0]]
    membership = current_membership()
    company = membership.company if membership else None
    subscription = (CompanySubscription.query.filter_by(company_id=company.id)
                    .order_by(CompanySubscription.id.desc()).first() if company else None)
    storage_limit = company_storage_limit_bytes(company, subscription)
    storage_used = company_storage_bytes(current_company_id()) if current_company_id() else 0
    storage_percent = min(100, storage_used * 100 / storage_limit) if storage_limit else 0
    storage_warning_level = ("critical" if storage_percent >= 90 else
                             "warning" if storage_percent >= 80 else "")
    latest_refund_request = (AnnualRefundRequest.query.filter_by(
        company_id=company.id, subscription_id=subscription.id)
        .order_by(AnnualRefundRequest.requested_at.desc()).first()
        if company and subscription and current_user.is_admin else None)
    billing_summary = None
    if current_user.is_admin and subscription:
        plan = subscription.plan
        amount_cents = subscription.custom_amount_cents
        if amount_cents is None and plan:
            amount_cents = plan.annual_amount_cents if subscription.billing_interval == "annual" else plan.monthly_amount_cents
        billing_grace_end = None
        if subscription.status == "past_due":
            try:
                grace_days = max(0, min(30, int(os.environ.get("BILLING_GRACE_DAYS", "7"))))
            except ValueError:
                grace_days = 7
            billing_grace_end = (subscription.past_due_since or subscription.updated_at) + timedelta(days=grace_days)
        billing_summary = {
            "plan": plan.name if plan else "Custom workspace",
            "interval": subscription.billing_interval or "monthly",
            "price": f"${amount_cents / 100:,.2f} / {subscription.billing_interval or 'month'}" if amount_cents is not None else "Price configured by Capture IV",
            "status": ("Canceling" if subscription.cancel_at_period_end and subscription.status in {"active", "trialing"}
                       else subscription.status.replace("_", " ").title()),
            "period_end": subscription.current_period_end,
            "period_start": subscription.current_period_start,
            "grace_end": billing_grace_end,
            "can_manage": bool(subscription.stripe_customer_id),
            "can_cancel": bool(subscription.stripe_subscription_id and
                                subscription.status in {"active", "trialing", "past_due"} and
                                not subscription.cancel_at_period_end),
            "can_reverse_cancel": bool(subscription.stripe_subscription_id and
                                        subscription.cancel_at_period_end and subscription.current_period_end and
                                        subscription.current_period_end > now_utc()),
            "can_request_refund": bool(subscription.billing_interval == "annual" and
                                        subscription.stripe_subscription_id and
                                        subscription.status in {"active", "trialing", "past_due"} and
                                        (not latest_refund_request or latest_refund_request.status not in OPEN_REFUND_STATUSES)),
        }
    return render_template(
        "dashboard.html", project_cards=project_overview(current_company_id(), features),
        flights=flights, docs=docs, dates=available_dates,
        selected_date=selected_date, directions=DIRECTIONS, projects=projects,
        selected_project=project, selected_direction=direction, selected_tag=tag, search_query=q,
        storage_used=storage_used, storage_limit=storage_limit,
        storage_percent=storage_percent, storage_warning_level=storage_warning_level,
        latest_refund_request=latest_refund_request, billing_summary=billing_summary,
        features=features,
        can_upload=bool(features["flight_scans"] and (current_user.is_admin or (membership and ProjectAssignment.query.filter_by(
            company_id=membership.company_id, user_id=current_user.id).first()))),
    )


def project_overview(company_id, features):
    """Per-project summary for the project home, limited to projects this user can see."""
    if not company_id:
        return []
    names = sorted(company_project_names(company_id))
    if not names:
        return []

    def grouped(model, date_column):
        rows = (db.session.query(model.project, func.count(model.id), func.max(date_column))
                .filter(model.company_id == company_id, model.project.in_(names))
                .group_by(model.project).all())
        return {name: (count, latest) for name, count, latest in rows}

    walkthrough_on = company_service_enabled("walkthrough", company_id)
    flights = grouped(Flight, Flight.date) if features.get("flight_scans") else {}
    walks = grouped(WalkthroughSession, WalkthroughSession.capture_date) if walkthrough_on else {}
    drawings = grouped(WalkthroughSheet, WalkthroughSheet.uploaded_at) if walkthrough_on else {}
    documents = grouped(ProjectFile, ProjectFile.date) if features.get("documents") else {}
    access = ({row.project: row for row in ProjectAccess.query.filter_by(company_id=company_id).all()}
              if current_user.is_admin and features.get("viewer_links") else {})
    cards = []
    for name in names:
        row = access.get(name)
        cards.append({
            "name": name,
            "flights": flights.get(name, (0, None)),
            "walks": walks.get(name, (0, None)),
            "drawings": drawings.get(name, (0, None))[0],
            "documents": documents.get(name, (0, None))[0],
            "access": row if row and viewer_access_active(row) else None,
        })
    return cards


@app.get("/flight/<int:flight_id>")
@login_required
def flight_view(flight_id):
    flight = db.get_or_404(Flight, flight_id)
    if not company_feature_enabled("flight_scans", flight.company_id):
        abort(403)
    flight.view_count = (flight.view_count or 0) + 1
    db.session.commit()
    audit("view", "flight", flight.id, f"Viewed {flight.flight_id}")
    return render_template("flight.html", flight=flight)


def viewer_file_records(safe, viewer_code, require_token=False):
    """Files a client share unlocked in this browser may open: only that project's own records."""
    g.allow_public_viewer_scope = True
    access = ProjectAccess.query.filter_by(code=viewer_code).first() if viewer_code else None
    if not viewer_access_active(access) or (require_token and session.get("viewer_token") != access.share_token):
        abort(403)
    flight_record = Flight.query.filter_by(filename=safe, project=access.project, company_id=access.company_id).first()
    document_record = ProjectFile.query.filter_by(filename=safe, project=access.project, company_id=access.company_id).first()
    map_record = ProjectSiteMap.query.filter_by(filename=safe, project=access.project, company_id=access.company_id).first()
    photo_record = ProjectPhotoReference.query.filter_by(filename=safe, project=access.project, company_id=access.company_id).first()
    pinned_photo_record = ProjectPinnedPhoto.query.filter_by(filename=safe, project=access.project,
                                                              company_id=access.company_id).first()
    if not any((flight_record, document_record, map_record, photo_record, pinned_photo_record)):
        abort(403)
    if flight_record and not company_feature_enabled("flight_scans", access.company_id):
        abort(403)
    if document_record:
        abort(403)
    if map_record and not company_feature_enabled("site_maps", access.company_id):
        abort(403)
    if any((photo_record, pinned_photo_record)) and not company_feature_enabled("photos", access.company_id):
        abort(403)
    return flight_record, document_record, map_record, photo_record, pinned_photo_record


@app.get("/files/<path:filename>")
def protected_file(filename):
    # Never allow traversal; only serve files in our upload directory. Public
    # viewers may access files only from the project that their code unlocks.
    safe = filename if is_r2_filename(filename) else Path(filename).name
    viewer_code = session.get("viewer_code")
    media_record = None
    if current_user.is_authenticated:
        flight_record = Flight.query.filter_by(filename=safe).first()
        document_record = ProjectFile.query.filter_by(filename=safe).first()
        map_record = ProjectSiteMap.query.filter_by(filename=safe).first()
        photo_record = ProjectPhotoReference.query.filter_by(filename=safe).first()
        pinned_photo_record = ProjectPinnedPhoto.query.filter_by(filename=safe).first()
        media_record = MediaVideo.query.filter_by(filename=safe).first()
        if (not any((flight_record, document_record, map_record, photo_record, pinned_photo_record, media_record))
                and viewer_code and session.get("viewer_token")):
            # A signed-in person viewing a client share of another company (for example the
            # live demo) gets exactly what an anonymous viewer of that share would get.
            flight_record, document_record, map_record, photo_record, pinned_photo_record = \
                viewer_file_records(safe, viewer_code, require_token=True)
        if not any((flight_record, document_record, map_record, photo_record, pinned_photo_record, media_record)):
            abort(404)
        if flight_record and not company_feature_enabled("flight_scans", flight_record.company_id):
            abort(403)
        if document_record and not company_feature_enabled("documents", document_record.company_id):
            abort(403)
        if map_record and not company_feature_enabled("site_maps", map_record.company_id):
            abort(403)
        if photo_record and not company_feature_enabled("photos", photo_record.company_id):
            abort(403)
        if pinned_photo_record and not company_feature_enabled("photos", pinned_photo_record.company_id):
            abort(403)
    else:
        flight_record, document_record, map_record, photo_record, pinned_photo_record = \
            viewer_file_records(safe, viewer_code)
    path = UPLOAD_DIR / safe
    if not is_r2_filename(safe) and (not path.exists() or not path.is_file()):
        abort(404)
    download = request.args.get("download") == "1"
    flight = flight_record
    doc = document_record
    if download:
        if flight:
            flight.download_count = (flight.download_count or 0) + 1
            resource = ("flight", flight.id, flight.flight_id)
        elif doc:
            doc.download_count = (doc.download_count or 0) + 1
            resource = ("document", doc.id, doc.name)
        else:
            resource = ("file", safe, safe)
        db.session.commit()
        audit("download", resource[0], resource[1], resource[2])
    else:
        audit("stream", "file", safe, "Authenticated file access")
    content_type = mimetypes.guess_type(safe)[0] or "application/octet-stream"
    if extension(safe) in DOWNLOAD_ONLY_EXTENSIONS:
        download = True
    if is_r2_filename(safe):
        try:
            target = R2Storage().signed_download(
                r2_object_key(safe), flight.original_filename if flight else (doc.original_filename or doc.name) if doc
                else (media_record.original_filename if media_record else safe),
                content_type, download,
            )
        except Exception:
            app.logger.exception("Could not create authorized R2 read URL")
            abort(503)
        return redirect(target, code=302)
    return send_from_directory(str(UPLOAD_DIR), safe, as_attachment=download, conditional=True, mimetype=content_type)


@app.route("/admin", endpoint="admin")
@app.route("/admin/site-capture", endpoint="site_capture")
@admin_required
def admin():
    if request.endpoint == "site_capture" and not company_feature_enabled("site_maps"):
        abort(403)
    member_ids = [row.user_id for row in CompanyMembership.query.filter_by(company_id=current_company_id()).all()]
    users = User.query.filter(User.id.in_(member_ids)).order_by(User.created_at.desc()).all() if member_ids else []
    assignments = {}
    for row in ProjectAssignment.query.filter_by(company_id=current_company_id()).all():
        assignments.setdefault(row.user_id, set()).add(row.project)
    flights = Flight.query.order_by(Flight.date.desc(), Flight.uploaded_at.desc()).limit(250).all()
    docs = ProjectFile.query.order_by(ProjectFile.date.desc(), ProjectFile.uploaded_at.desc()).limit(250).all()
    audit_logs = AuditLog.query.filter(AuditLog.user_id.in_(member_ids)).order_by(AuditLog.created_at.desc()).limit(100).all() if member_ids else []
    project_names = company_project_names(current_company_id())
    access_rows = {row.project: row for row in ProjectAccess.query.all()}
    selected_map_project = request.args.get("map_project", "").strip()
    if selected_map_project not in project_names:
        selected_map_project = "Main Project" if "Main Project" in project_names else (sorted(project_names, key=str.casefold)[0] if project_names else "")
    selected_site_map = ProjectSiteMap.query.filter_by(project=selected_map_project).first() if selected_map_project else None
    selected_photo_reference = ProjectPhotoReference.query.filter_by(project=selected_map_project).first() if selected_map_project else None
    selected_photo_annotations = ProjectPhotoAnnotation.query.filter_by(project=selected_map_project).first() if selected_map_project else None
    try:
        selected_photo_annotation_data = json.loads(selected_photo_annotations.data) if selected_photo_annotations else {"areas": [], "pins": []}
    except (TypeError, json.JSONDecodeError):
        selected_photo_annotation_data = {"areas": [], "pins": []}
    selected_photo_asset_data = [{"pin_id": photo.pin_id,
                                  "url": url_for("protected_file", filename=photo.filename),
                                  "name": photo.original_filename}
                                 for photo in ProjectPinnedPhoto.query.filter_by(
                                     project=selected_map_project).order_by(ProjectPinnedPhoto.id).all()] if selected_map_project else []
    selected_map_pins = ProjectMapPin.query.filter_by(project=selected_map_project).order_by(ProjectMapPin.id).all() if selected_map_project else []
    selected_site_setup = ProjectSiteSetup.query.filter_by(project=selected_map_project).first() if selected_map_project else None
    if not selected_site_setup and selected_map_project:
        selected_site_setup = ProjectSiteSetup(project=selected_map_project,
                                               module="image" if selected_site_map or selected_photo_reference else "map")
    latest_project_date = db.session.query(func.max(Flight.date)).filter_by(project=selected_map_project).scalar() if selected_map_project else None
    map_date = parse_date(request.args.get("map_date")) or latest_project_date or now_utc().date()
    map_paths = ProjectFlightPath.query.filter_by(project=selected_map_project, date=map_date).order_by(ProjectFlightPath.created_at).all() if selected_map_project else []
    map_project_flights = Flight.query.filter_by(project=selected_map_project, date=map_date).order_by(Flight.title).all() if selected_map_project else []
    map_scans = project_scans_blueprint.team_scans_for(selected_map_project, map_date)
    map_scan_dates = project_scans_blueprint.team_scan_dates(selected_map_project)
    template_name = "site_capture.html" if request.path in {"/admin/site-capture", "/admin/upload"} else "admin.html"
    return render_template(template_name, users=users, flights=flights, docs=docs, audit_logs=audit_logs,
                           project_names=sorted(project_names, key=str.casefold), access_rows=access_rows,
                           projects=sorted(project_names, key=str.casefold), directions=DIRECTIONS,
                           initial_view="uploads" if request.path == "/admin/upload" else "videos",
                           selected_map_project=selected_map_project, selected_site_map=selected_site_map,
                           selected_photo_reference=selected_photo_reference,
                           selected_photo_annotations=selected_photo_annotations,
                           selected_photo_annotation_data=selected_photo_annotation_data,
                           selected_photo_asset_data=selected_photo_asset_data,
                           selected_map_pins=selected_map_pins, map_directions=MAP_DIRECTIONS,
                           selected_site_setup=selected_site_setup, map_date=map_date,
                           map_paths=map_paths, map_project_flights=map_project_flights, assignments=assignments,
                           map_scans=map_scans, map_scan_dates=map_scan_dates,
                           utility_data=project_utility_data(selected_map_project), utility_types=UTILITY_TYPES,
                           features={key: company_feature_enabled(key) for key in PLAN_FEATURES},
                           current_time=now_utc(),
                           r2_multipart_enabled=cloud_storage_enabled(),
                           google_maps_api_key=app.config.get("GOOGLE_MAPS_API_KEY", ""),
                           map_default_center=request_geo_center(),
                           local_employee_invite_url=session.pop("local_employee_invite_url", ""))


@app.get("/admin/fieldview-sandbox")
@platform_owner_required
def fieldview_sandbox():
    """Open the standalone interactive site-capture sandbox."""
    return render_template("fieldview_sandbox.html")


@app.post("/admin/projects/photo-reference")
@admin_required
@company_feature_required("photos")
def upload_project_photo_reference():
    project = clean_line(request.form.get("project", ""), 160)
    photo = request.files.get("photo_reference")
    if not project or not photo or not photo.filename or extension(photo.filename) not in {"jpg", "jpeg", "png", "webp"}:
        flash("Choose a JPG, PNG, or WebP site image.", "error")
        return redirect(url_for("site_capture", map_project=project, _anchor="photos"))
    if not project_capacity_available(project):
        flash("The project limit for this plan has been reached.", "error")
        return redirect(url_for("site_capture", map_project=project, _anchor="photos"))
    stored = None
    try:
        reference = ProjectPhotoReference.query.filter_by(project=project).first()
        old_filename = reference.filename if reference else None
        stored = save_upload(photo, replacing_size=reference.file_size if reference else 0)
        filename, size, _checksum, original, reservation_id = stored
        if reference:
            reference.filename, reference.original_filename, reference.file_size, reference.uploaded_at = filename, original, size, now_utc()
        else:
            db.session.add(ProjectPhotoReference(project=project, filename=filename, original_filename=original, file_size=size))
        complete_storage_reservation(reservation_id)
        db.session.commit()
        if old_filename:
            delete_stored_file(old_filename)
        audit("upload_photo_reference", "project", project, f"Uploaded photo coverage reference {original}")
        flash("Photo coverage image uploaded.", "success")
    except Exception:
        db.session.rollback()
        if stored:
            delete_stored_file(stored[0])
            release_storage_reservation(stored[4])
        app.logger.exception("Photo reference upload failed")
        flash("Photo reference upload failed.", "error")
    return redirect(url_for("site_capture", map_project=project, _anchor="photos"))


@app.post("/admin/projects/photo-annotations")
@upload_user_required
@company_feature_required("photos")
def save_project_photo_annotations():
    payload = request.get_json(silent=True) or {}
    project = str(payload.get("project", "")).strip()[:160]
    data = payload.get("annotations")
    if not project or not isinstance(data, dict) or not isinstance(data.get("areas"), list) or not isinstance(data.get("pins"), list):
        abort(400, "Invalid photo annotations")
    if not user_can_upload_project(project):
        abort(403)
    if not project_capacity_available(project):
        abort(403, "The project limit for this plan has been reached")
    if len(data["areas"]) > 300 or len(data["pins"]) > 1000:
        abort(400, "Too many annotations")
    clean = {"areas": [], "pins": []}
    for area in data["areas"]:
        if not isinstance(area, dict) or not isinstance(area.get("points"), list) or not 3 <= len(area["points"]) <= 500:
            abort(400, "Invalid coverage area")
        points = []
        for point in area["points"]:
            if not isinstance(point, (list, tuple)) or len(point) != 2:
                abort(400, "Invalid coverage point")
            try:
                x, y = float(point[0]), float(point[1])
            except (TypeError, ValueError):
                abort(400, "Invalid coverage point")
            if not math.isfinite(x) or not math.isfinite(y) or not 0 <= x <= 1000 or not 0 <= y <= 620:
                abort(400, "Coverage point is outside the image")
            points.append([x, y])
        clean["areas"].append({"label": str(area.get("label", "Coverage area"))[:80], "points": points})
    pin_ids = set()
    for pin in data["pins"]:
        if not isinstance(pin, dict):
            abort(400, "Invalid photo pin")
        try:
            x, y = float(pin.get("x")), float(pin.get("y"))
        except (TypeError, ValueError):
            abort(400, "Invalid photo pin")
        if not math.isfinite(x) or not math.isfinite(y) or not 0 <= x <= 1000 or not 0 <= y <= 620:
            abort(400, "Photo pin is outside the image")
        pin_id = str(pin.get("id") or "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{12,64}", pin_id) or pin_id in pin_ids:
            pin_id = secrets.token_urlsafe(18)
        pin_ids.add(pin_id)
        clean["pins"].append({
            "id": pin_id,
            "x": x,
            "y": y,
            "label": str(pin.get("label", "Site photo"))[:80],
            "area": str(pin.get("area", "Unassigned area"))[:80],
        })
    row = ProjectPhotoAnnotation.query.filter_by(project=project).first()
    orphaned_assets = []
    for asset in ProjectPinnedPhoto.query.filter_by(project=project).all():
        if asset.pin_id not in pin_ids:
            orphaned_assets.append(asset.filename)
            db.session.delete(asset)
    if row:
        row.data = json.dumps(clean)
    else:
        db.session.add(ProjectPhotoAnnotation(project=project, data=json.dumps(clean)))
    db.session.commit()
    for filename in orphaned_assets:
        delete_stored_file(filename)
    audit("save_photo_annotations", "project", project, f"Saved {len(clean['areas'])} areas and {len(clean['pins'])} photo pins")
    return jsonify({"ok": True, "annotations": clean})


@app.post("/admin/projects/photo-pin-photos")
@upload_user_required
@company_feature_required("photos")
def upload_photo_pin_images():
    project = clean_line(request.form.get("project", ""), 160)
    pin_id = request.form.get("pin_id", "").strip()
    if not project or not re.fullmatch(r"[A-Za-z0-9_-]{12,64}", pin_id):
        abort(400, "Choose a valid photo location")
    if not user_can_upload_project(project):
        abort(403)
    if not project_capacity_available(project):
        abort(403, "The project limit for this plan has been reached")
    annotation_row = ProjectPhotoAnnotation.query.filter_by(project=project).first()
    try:
        annotations = json.loads(annotation_row.data) if annotation_row else {}
    except (TypeError, json.JSONDecodeError):
        annotations = {}
    pins = annotations.get("pins", []) if isinstance(annotations, dict) else []
    if not any(isinstance(pin, dict) and pin.get("id") == pin_id for pin in pins):
        abort(404, "Photo location was not found")
    photos = [photo for photo in request.files.getlist("photos") if photo and photo.filename]
    if not photos or len(photos) > 20:
        abort(400, "Choose between 1 and 20 images for this location")
    max_photo_bytes = 25 * 1024 * 1024
    total_photo_bytes = 0
    stored_files = []
    rows = []
    try:
        for photo in photos:
            ext = extension(photo.filename)
            if ext not in {"jpg", "jpeg", "png", "webp"}:
                raise ValueError("Choose JPG, PNG, or WebP images.")
            stream = photo.stream
            position = stream.tell()
            header = stream.read(12)
            stream.seek(0, os.SEEK_END)
            size = stream.tell()
            stream.seek(position)
            valid_image = ((ext in {"jpg", "jpeg"} and header.startswith(b"\xff\xd8\xff"))
                           or (ext == "png" and header.startswith(b"\x89PNG\r\n\x1a\n"))
                           or (ext == "webp" and header.startswith(b"RIFF") and header[8:12] == b"WEBP"))
            if not valid_image:
                raise ValueError("One of the files does not match its JPG, PNG, or WebP format.")
            if size <= 0 or size > max_photo_bytes:
                raise ValueError("Each photo must be smaller than 25 MB.")
            total_photo_bytes += size
            if total_photo_bytes > 100 * 1024 * 1024:
                raise ValueError("Upload no more than 100 MB of photos at a time.")
            stored = save_upload(photo)
            stored_files.append(stored)
            filename, size, _checksum, original, reservation_id = stored
            rows.append(ProjectPinnedPhoto(project=project, pin_id=pin_id, filename=filename,
                                           original_filename=original, file_size=size))
        db.session.add_all(rows)
        for stored in stored_files:
            complete_storage_reservation(stored[4])
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        for filename, _size, _checksum, _original, reservation_id in stored_files:
            delete_stored_file(filename)
            release_storage_reservation(reservation_id)
        if isinstance(exc, ValueError):
            return jsonify({"error": str(exc)}), 400
        app.logger.exception("Photo pin image upload failed")
        return jsonify({"error": "Photo upload failed. Please try again."}), 500
    audit("upload_pinned_photos", "project", project, f"Uploaded {len(rows)} images to a mapped photo pin")
    assets = [{"url": url_for("protected_file", filename=row.filename), "name": row.original_filename}
              for row in rows]
    return jsonify({"ok": True, "photos": assets})


@app.post("/admin/projects/access")
@upload_user_required
@company_feature_required("viewer_links")
def create_project_access():
    project = clean_line(request.form.get("project", ""), 160)
    if not project:
        abort(400, "Project is required")
    if not user_can_upload_project(project):
        abort(403)
    # Site capture's "create your project" form returns there; Admin stays the default.
    back = (url_for("site_capture", map_project=project) + "#videos"
            if request.form.get("return_to") == "site_capture" and current_user.is_admin
            else url_for("admin") + "#project-access")
    code_value = request.form.get("access_keyword", "").strip()[:80]
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 _-]{3,79}", code_value):
        flash("Enter an access code of 4-80 characters "
              "(letters, numbers, spaces, hyphens or underscores).", "error")
        return redirect(back)
    if not project_capacity_available(project):
        flash("The project limit for this plan has been reached.", "error")
        return redirect(back)
    raw_expiration = request.form.get("expires_on", "").strip()
    expiration_date = parse_date(raw_expiration) if raw_expiration else None
    if raw_expiration and not expiration_date:
        flash("Choose a valid viewer-link expiration date.", "error")
        return redirect(back)
    try:
        recipients = normalize_client_emails(request.form.get("client_emails", ""))
    except ValueError as exc:
        flash(str(exc), "error")
        return redirect(back)
    # Tabs the client sees. Older forms without the checkboxes show every tab.
    if request.form.get("tabs_form"):
        tabs = {name: request.form.get(name) == "on"
                for name in ("allow_flight_scans", "allow_media", "allow_walkthrough")}
        if not any(tabs.values()):
            flash("Choose at least one tab for the client to see.", "error")
            return redirect(back)
    else:
        tabs = {"allow_flight_scans": True, "allow_media": True, "allow_walkthrough": True}
    access = ProjectAccess.query.filter_by(project=project).first()
    tabs_changed = bool(access) and any(bool(getattr(access, name)) != value for name, value in tabs.items())
    if (tabs_changed and viewer_access_active(access) and access.access_keyword == code_value
            and set(share_allow_list(access)) == {r.strip().lower() for r in recipients}
            and (not expiration_date or (access.expires_at and access.expires_at.date() == expiration_date))):
        # Same code, emails and expiry: only the tab choices changed, so keep the link working.
        for name, value in tabs.items():
            setattr(access, name, value)
        db.session.commit()
        audit("project_access_tabs", "project", project, "Updated the tabs a client share shows")
        flash(f"Client tabs updated for {project}. The link and code stay the same.", "success")
        return redirect(back)
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ"
    for _ in range(100):
        code = "".join(secrets.choice(alphabet) for _ in range(4))
        if not ProjectAccess.query.filter_by(code=code).first():
            break
    else:
        abort(503, "Could not allocate a unique code")
    if access:
        access.code = code
        access.share_token = secrets.token_urlsafe(32)
        access.created_at = now_utc()
    else:
        access = ProjectAccess(project=project, code=code, share_token=secrets.token_urlsafe(32))
        db.session.add(access)
    # Every share is a unique link + code that expires; default to 14 days when
    # the admin leaves the date blank.
    if not expiration_date:
        expiration_date = (now_utc() + timedelta(days=14)).date()
    access.expires_at = datetime.combine(expiration_date, datetime.max.time()) if expiration_date else None
    access.revoked_at = None
    access.allow_overview = False
    for name, value in tabs.items():
        setattr(access, name, value)
    access.allow_documents = False
    access.access_mode = "code"
    access.code_attempts = 0
    previous_emails = set(share_allow_list(access))
    access.client_emails = ",".join(recipients)
    access.access_keyword = code_value
    db.session.commit()
    audit("project_access", "project", project, "Configured a viewer share link")
    new_emails = [r for r in recipients if r.strip().lower() not in previous_emails]
    invited = send_share_invites(access, new_emails) if new_emails else 0
    note = (f" The link locks after 5 wrong codes and expires on {expiration_date:%b %-d, %Y}.")
    if recipients:
        if new_emails:
            note += (f" Invitation emailed to {invited} new client(s)." if invited
                     else " New clients will be emailed an invitation once SMTP is configured.")
        if google_oauth_enabled():
            note += f" The {len(recipients)} allow-listed email(s) can also continue with Google."
        else:
            note += f" {len(recipients)} email(s) are allow-listed for Google sign-in."
    flash(f"Link + code access created for {project}." + note +
          " Re-save here any time to issue a fresh link and code.", "success")
    return redirect(back)


@app.post("/admin/projects/access/<int:access_id>/revoke")
@admin_required
@company_feature_required("viewer_links")
def revoke_project_access(access_id):
    access = db.get_or_404(ProjectAccess, access_id)
    if not access.revoked_at:
        access.revoked_at = now_utc()
        db.session.commit()
        audit("project_access_revoked", "project", access.project, "Revoked public viewer access")
    flash(f"Viewer access revoked for {access.project}.", "success")
    return redirect(url_for("admin") + "#project-access")


@app.cli.command("rotate-project-access-codes")
def rotate_project_access_codes():
    """Email weekly access-code updates; only rotate a code after successful delivery."""
    now = now_utc()
    cutoff = now - timedelta(days=7)
    due = ProjectAccess.query.filter(
        ProjectAccess.revoked_at.is_(None),
        or_(ProjectAccess.expires_at.is_(None), ProjectAccess.expires_at > now),
        ProjectAccess.client_emails != "",
        # Clients sign in with the admin-set code; only legacy shares without one rotate weekly.
        ProjectAccess.access_keyword == "",
        or_(ProjectAccess.last_code_email_at.is_(None), ProjectAccess.last_code_email_at <= cutoff),
    ).all()
    sent = skipped = 0
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ"
    for access in due:
        try:
            recipients = normalize_client_emails(access.client_emails)
        except ValueError:
            app.logger.warning("Skipping weekly project-code email for access %s with invalid recipients", access.id)
            skipped += 1
            continue
        candidate = None
        for _ in range(100):
            attempt = "".join(secrets.choice(alphabet) for _ in range(4))
            if not ProjectAccess.query.filter(ProjectAccess.code == attempt,
                                              ProjectAccess.id != access.id).first():
                candidate = attempt
                break
        if not candidate:
            skipped += 1
            continue
        try:
            message_id = send_project_access_code_email(
                access, recipients, candidate, previous_message_id=access.code_email_message_id or "")
            if not message_id:
                skipped += 1
                continue
            access.code = candidate
            access.code_email_message_id = message_id
            access.last_code_email_at = now
            db.session.commit()
            audit("project_access_code_emailed", "project", access.project,
                  f"Sent weekly code update to {len(recipients)} configured client recipient(s)")
            sent += 1
        except Exception:
            db.session.rollback()
            app.logger.exception("Weekly access-code email failed for access %s", access.id)
            skipped += 1
    click.echo(f"Weekly project codes emailed: {sent}; skipped: {skipped}.")


@app.route("/admin/upload", methods=["GET", "POST"])
@upload_user_required
@company_feature_required("flight_scans")
def upload():
    if request.method == "GET" and current_user.is_admin and company_feature_enabled("site_maps"):
        # Drone footage is uploaded from Site capture; this page stays for employees without it.
        params = {k: request.args[k] for k in ("map_project", "map_date") if request.args.get(k)}
        return redirect(url_for("site_capture", **params) + "#uploads")
    if request.method == "GET":
        project_names = {r[0] for r in db.session.query(Flight.project).distinct().all() if r[0]}
        project_names.update(r[0] for r in db.session.query(ProjectFile.project).distinct().all() if r[0])
        project_names.update(r[0] for r in db.session.query(ProjectAccess.project).distinct().all())
        return render_template("upload.html", directions=DIRECTIONS,
                               projects=sorted(project_names, key=str.casefold),
                               r2_multipart_enabled=cloud_storage_enabled(),
                               can_manage_capture=current_user.is_admin and company_feature_enabled("site_maps"))
    if request.method == "POST":
        date_value = request.form.get("date", "")
        flight_id = request.form.get("flight_id", "").strip()[:80]
        direction = request.form.get("direction", "").strip()
        title = request.form.get("title", "").strip()[:200]
        description = request.form.get("description", "").strip()
        duration = request.form.get("duration", "").strip()[:30]
        project = request.form.get("project", "Main Project").strip()[:160] or "Main Project"
        area = request.form.get("area", "").strip()[:160]
        notes = request.form.get("notes", "").strip()
        drone = request.form.get("drone", "").strip()[:120]
        pilot = request.form.get("pilot", "").strip()[:120]
        client = request.form.get("client", "").strip()[:160]
        captured_at = parse_datetime(request.form.get("captured_at", ""))
        tags = tags_from_request()
        video = request.files.get("video")

        date_value = parse_date(date_value)
        if not date_value:
            flash("Choose a valid date.", "error")
            return redirect(url_for("upload"))
        if not user_can_upload_project(project):
            abort(403)
        if not flight_id or not title or direction not in DIRECTIONS:
            flash("Flight ID, title, and direction are required.", "error")
            return redirect(url_for("upload"))
        if not video or not video.filename:
            flash("Select a video file.", "error")
            return redirect(url_for("upload"))
        if not ext_allowed(video.filename, ALLOWED_VIDEO):
            flash("Allowed video types: MP4, MOV, M4V, WEBM, AVI.", "error")
            return redirect(url_for("upload"))
        if not video_signature_valid(video.stream, video.filename):
            flash("The selected file does not match a supported video format.", "error")
            return redirect(url_for("upload"))
        if Flight.query.filter_by(flight_id=flight_id).first():
            flash("That Flight ID already exists.", "error")
            return redirect(url_for("upload"))
        if not project_capacity_available(project):
            flash("The project limit for this plan has been reached.", "error")
            return redirect(url_for("upload"))

        stored = None
        try:
            stored = save_upload(video)
            filename, size, checksum, original, reservation_id = stored
            # Avoid duplicate physical uploads even if the flight ID differs.
            duplicate = Flight.query.filter_by(checksum_sha256=checksum).first()
            if duplicate:
                delete_stored_file(filename)
                release_storage_reservation(reservation_id)
                flash(f"This video already exists as Flight {duplicate.flight_id}.", "error")
                return redirect(url_for("upload"))

            flight = Flight(
                flight_id=flight_id, date=date_value, direction=direction, title=title,
                description=description, duration=duration, filename=filename,
                original_filename=original, file_size=size, uploaded_by=current_user.id,
                project=project, area=area, tags=json.dumps(tags), notes=notes,
                drone=drone, pilot=pilot, client=client, captured_at=captured_at,
                checksum_sha256=checksum, status="ready",
            )
            db.session.add(flight)
            complete_storage_reservation(reservation_id)
            db.session.commit()
            audit("upload", "flight", flight.id, f"Uploaded {original}; tags={tags}")
            flash(f"Flight {flight_id} uploaded successfully.", "success")
            return redirect(url_for("admin") if current_user.is_admin else url_for("dashboard"))
        except Exception as exc:
            db.session.rollback()
            if stored:
                delete_stored_file(stored[0])
                release_storage_reservation(stored[4])
            app.logger.exception("Flight upload failed")
            flash(f"Upload failed: {exc}", "error")
            return redirect(url_for("upload"))

    project_names = {r[0] for r in db.session.query(Flight.project).distinct().all() if r[0]}
    project_names.update(r[0] for r in db.session.query(ProjectFile.project).distinct().all() if r[0])
    project_names.update(r[0] for r in db.session.query(ProjectAccess.project).distinct().all())
    return render_template("upload.html", directions=DIRECTIONS,
                           projects=sorted(project_names, key=str.casefold),
                           r2_multipart_enabled=cloud_storage_enabled(),
                           can_manage_capture=current_user.is_admin and company_feature_enabled("site_maps"))


@app.post("/admin/upload-batch")
@upload_user_required
@company_feature_required("flight_scans")
def upload_batch():
    """Upload multiple flights for one project/date with a direction per video."""
    date_value = parse_date(request.form.get("date"))
    project = request.form.get("project", "Main Project").strip()[:160] or "Main Project"
    tags = tags_from_request()
    area = request.form.get("area", "").strip()[:160]
    videos = request.files.getlist("videos")
    directions = request.form.getlist("directions")
    titles = request.form.getlist("titles")
    background = request.headers.get("X-Requested-With") == "XMLHttpRequest"

    def finish(message, ok, target=None):
        """Site capture uploads in the background: answer with JSON so the message reaches the page."""
        target = target or url_for("upload")
        if background:
            if ok:
                flash(message, "success")
            return jsonify({"ok": ok, "message": message, "redirect": target}), (200 if ok else 400)
        flash(message, "success" if ok else "error")
        return redirect(target)

    if len(directions) == len(videos):
        # Rows left without a file are skipped together with their direction and title.
        kept = [i for i, video in enumerate(videos) if video and video.filename]
        videos = [videos[i] for i in kept]
        directions = [directions[i] for i in kept]
        titles = [titles[i] for i in kept if i < len(titles)]
    if not date_value or not videos:
        return finish("Choose a date and add at least one video.", False)
    if not user_can_upload_project(project):
        abort(403)
    if not project_capacity_available(project):
        return finish("The project limit for this plan has been reached.", False)
    directions = [normalize_direction(d) for d in directions]
    if len(directions) != len(videos) or any(d not in DIRECTIONS for d in directions):
        return finish("Choose one video per row and a valid direction for each.", False)

    created = 0
    failed = 0
    skipped = []
    for index, (video, direction) in enumerate(zip(videos, directions)):
        name = Path(video.filename or "").name[:120] if video else ""
        if not video or not video.filename or not ext_allowed(video.filename, ALLOWED_VIDEO):
            failed += 1
            skipped.append(f"{name or 'a row'} (not a supported video type)")
            continue
        if not video_signature_valid(video.stream, video.filename):
            failed += 1
            skipped.append(f"{name} (file content is not a valid video)")
            continue
        stored = None
        try:
            stored = save_upload(video)
            filename, size, checksum, original, reservation_id = stored
            if Flight.query.filter_by(checksum_sha256=checksum).first():
                delete_stored_file(filename)
                release_storage_reservation(reservation_id)
                failed += 1
                skipped.append(f"{name} (already uploaded)")
                continue
            stem = Path(original).stem
            base_id = re.sub(r"[^A-Za-z0-9_-]+", "-", stem).strip("-")[:50] or "FLIGHT"
            flight_id = f"{date_value:%Y%m%d}-{direction.replace('-', '')}-{base_id}"
            suffix = 1
            candidate = flight_id
            while Flight.query.filter_by(flight_id=candidate).first():
                suffix += 1
                candidate = f"{flight_id}-{suffix}"
            supplied_title = titles[index].strip()[:200] if index < len(titles) else ""
            flight = Flight(
                flight_id=candidate, date=date_value, direction=direction,
                title=supplied_title or stem[:200], description="", filename=filename,
                original_filename=original, file_size=size, uploaded_by=current_user.id,
                project=project, area=area, tags=json.dumps(tags), checksum_sha256=checksum,
                status="ready",
            )
            db.session.add(flight)
            complete_storage_reservation(reservation_id)
            db.session.commit()
            audit("upload_batch", "flight", flight.id, f"Uploaded {original}; direction={direction}; date={date_value}")
            created += 1
        except Exception:
            db.session.rollback()
            if stored:
                delete_stored_file(stored[0])
                release_storage_reservation(stored[4])
            failed += 1
            skipped.append(f"{name} (could not be saved, try again)")
    skipped_text = "; ".join(skipped)
    if created:
        message = f"{created} video{'' if created == 1 else 's'} uploaded" + (f". Skipped: {skipped_text}." if failed else ".")
    else:
        message = "No videos were uploaded" + (f". Skipped: {skipped_text}" if skipped else "") + ". Use MP4, MOV, M4V, WEBM or AVI files that haven't been uploaded already."
    if request.form.get("return_to") == "uploads":
        target = url_for("site_capture", map_project=project, map_date=date_value.isoformat(), _anchor="uploads")
    else:
        target = url_for("admin") + "#recent-flights" if current_user.is_admin else url_for("dashboard")
    return finish(message, bool(created), target)


R2_UPLOAD_PART_SIZE = 64 * 1024 * 1024
# Media-library uploads reuse UploadTransfer (so quota counts them) with this direction.
MEDIA_TRANSFER_DIRECTION = "__media__"
# Laser-scan uploads (Site capture) reuse it the same way.
SCAN_TRANSFER_DIRECTION = "__scan__"
NON_FLIGHT_TRANSFER_DIRECTIONS = (MEDIA_TRANSFER_DIRECTION, SCAN_TRANSFER_DIRECTION)
R2_UPLOAD_LIFETIME = timedelta(hours=24)


def upload_transfer_json(transfer, storage):
    parts = storage.list_multipart_parts(transfer.object_key, transfer.multipart_upload_id) if transfer.multipart_upload_id else []
    part_count = math.ceil(transfer.file_size / R2_UPLOAD_PART_SIZE)
    return {
        "uploadId": transfer.id, "status": transfer.status, "partSize": R2_UPLOAD_PART_SIZE,
        "partCount": part_count,
        "uploadedParts": [{"partNumber": part["PartNumber"], "size": part.get("Size", 0)} for part in parts],
        "completedFlightId": transfer.flight_id,
    }


def expire_company_upload_transfers(company_id):
    stale = UploadTransfer.query.filter(
        UploadTransfer.company_id == company_id,
        UploadTransfer.status.in_(("starting", "uploading")),
        UploadTransfer.expires_at <= now_utc(),
    ).all()
    if not stale:
        return
    storage = None
    for transfer in stale:
        if transfer.multipart_upload_id:
            try:
                storage = storage or R2Storage()
                storage.abort_multipart(transfer.object_key, transfer.multipart_upload_id)
            except Exception:
                app.logger.exception("Could not abort expired R2 multipart upload %s", transfer.id)
        transfer.status = "expired"
    db.session.commit()


@app.post("/admin/r2-upload/start")
@upload_user_required
@company_feature_required("flight_scans")
def start_r2_upload():
    if not cloud_storage_enabled():
        return jsonify({"error": "Resumable uploads are available when private R2 storage is enabled."}), 409
    payload = request.get_json(silent=True) or {}
    original = safe_name(str(payload.get("filename", "")))
    date_value = parse_date(payload.get("date"))
    project = str(payload.get("project", "")).strip()[:160]
    direction = normalize_direction(str(payload.get("direction", ""))[:40])
    title = str(payload.get("title", "")).strip()[:200] or Path(original).stem[:200]
    area = str(payload.get("area", "")).strip()[:160]
    try:
        file_size = int(payload.get("size", 0))
        last_modified = int(payload.get("lastModified", 0))
    except (ValueError, TypeError, OverflowError):
        return jsonify({"error": "The selected file has invalid size information."}), 400
    if (not date_value or not project or direction not in DIRECTIONS or not ext_allowed(original, ALLOWED_VIDEO)
            or file_size < 1 or file_size > app.config["MAX_CONTENT_LENGTH"] or last_modified < 0):
        return jsonify({"error": "Choose a valid project, date, direction, and supported video file."}), 400
    if not user_can_upload_project(project):
        abort(403)
    if not project_capacity_available(project):
        return jsonify({"error": "The project limit for this plan has been reached."}), 403
    tags = parse_tags(payload.get("tags", []))
    fingerprint = hashlib.sha256(f"{original}\0{file_size}\0{last_modified}".encode()).hexdigest()
    company_id = current_company_id()
    company = Company.query.filter_by(id=company_id).first() if company_id else None
    if not company or company.status != "active":
        return jsonify({"error": "This workspace is not active for uploads."}), 403
    expire_company_upload_transfers(company.id)
    company = lock_company_quota(company.id)
    if not company or company.status != "active":
        return jsonify({"error": "This workspace is not active for uploads."}), 403
    existing = (UploadTransfer.query.filter_by(company_id=company.id, user_id=current_user.id,
                                                fingerprint=fingerprint)
                .filter(UploadTransfer.direction.notin_(NON_FLIGHT_TRANSFER_DIRECTIONS))
                .order_by(UploadTransfer.created_at.desc()).first())
    if existing and existing.status == "uploading" and existing.expires_at > now_utc():
        try:
            return jsonify(upload_transfer_json(existing, R2Storage()))
        except Exception:
            app.logger.exception("Could not inspect resumable upload %s", existing.id)
            return jsonify({"error": "The saved upload could not be resumed. Try again shortly."}), 503
    if (existing and existing.status == "completed" and existing.created_at > now_utc() - timedelta(minutes=10)
            and existing.flight_id):
        return jsonify({"status": "completed", "completedFlightId": existing.flight_id, "duplicate": True})

    limit = company_storage_limit_bytes(company)
    used = company_storage_bytes(company.id)
    if not limit or used + company_reserved_bytes(company.id) + file_size > limit:
        return jsonify({"error": "This file would exceed the company storage allowance."}), 413

    upload_id = str(uuid4())
    object_key = f"companies/{company.id}/uploads/{upload_id}-{original}"
    content_type = mimetypes.guess_type(original)[0] or "video/mp4"
    if not content_type.startswith("video/"):
        return jsonify({"error": "The selected file is not recognized as video media."}), 400
    transfer = UploadTransfer(
        id=upload_id, company_id=company.id, user_id=current_user.id, fingerprint=fingerprint,
        project=project, date=date_value, direction=direction, title=title, area=area,
        tags=json.dumps(tags), original_filename=original, file_size=file_size,
        content_type=content_type, object_key=object_key, status="starting",
        expires_at=now_utc() + R2_UPLOAD_LIFETIME,
    )
    db.session.add(transfer)
    storage = None
    try:
        db.session.flush()
        storage = R2Storage()
        transfer.multipart_upload_id = storage.start_multipart(object_key, content_type)
        transfer.status = "uploading"
        db.session.commit()
        return jsonify(upload_transfer_json(transfer, storage))
    except Exception:
        db.session.rollback()
        if storage and transfer.multipart_upload_id:
            try:
                storage.abort_multipart(object_key, transfer.multipart_upload_id)
            except Exception:
                app.logger.exception("Could not clean up failed multipart upload initialization")
        app.logger.exception("Could not initialize resumable R2 upload")
        return jsonify({"error": "Could not start cloud upload. Check storage configuration and try again."}), 503


@app.post("/admin/r2-upload/<upload_id>/part-url")
@upload_user_required
@company_feature_required("flight_scans")
def r2_upload_part_url(upload_id):
    transfer = UploadTransfer.query.filter_by(id=upload_id, company_id=current_company_id(),
                                               user_id=current_user.id, status="uploading").filter(
        UploadTransfer.direction.notin_(NON_FLIGHT_TRANSFER_DIRECTIONS)).first_or_404()
    if not user_can_upload_project(transfer.project, transfer.company_id):
        abort(403)
    if transfer.expires_at <= now_utc() or not transfer.multipart_upload_id:
        abort(410)
    try:
        part_number = int((request.get_json(silent=True) or {}).get("partNumber", 0))
    except (ValueError, TypeError):
        return jsonify({"error": "Invalid multipart part number."}), 400
    part_count = math.ceil(transfer.file_size / R2_UPLOAD_PART_SIZE)
    if not 1 <= part_number <= part_count:
        return jsonify({"error": "Multipart part number is outside this upload."}), 400
    try:
        signed_url = R2Storage().signed_upload_part(
            transfer.object_key, transfer.multipart_upload_id, part_number,
        )
    except Exception:
        app.logger.exception("Could not sign R2 multipart part")
        return jsonify({"error": "Could not authorize this upload part."}), 503
    return jsonify({"url": signed_url})


@app.post("/admin/r2-upload/<upload_id>/complete")
@upload_user_required
@company_feature_required("flight_scans")
def complete_r2_upload(upload_id):
    transfer = UploadTransfer.query.filter_by(id=upload_id, company_id=current_company_id(),
                                               user_id=current_user.id).filter(
        UploadTransfer.direction.notin_(NON_FLIGHT_TRANSFER_DIRECTIONS)).first_or_404()
    if not user_can_upload_project(transfer.project, transfer.company_id):
        abort(403)
    if transfer.status == "completed" and transfer.flight_id:
        return jsonify({"id": transfer.flight_id, "duplicate": True})
    if transfer.status != "uploading" or transfer.expires_at <= now_utc():
        return jsonify({"error": "This upload has expired. Start it again to continue."}), 410
    company = lock_company_quota(transfer.company_id)
    if not company or company.status != "active":
        return jsonify({"error": "This workspace is not active for uploads."}), 403
    storage = R2Storage()
    parts = sorted(storage.list_multipart_parts(transfer.object_key, transfer.multipart_upload_id),
                   key=lambda part: part["PartNumber"])
    expected_count = math.ceil(transfer.file_size / R2_UPLOAD_PART_SIZE)
    expected_parts = list(range(1, expected_count + 1))
    if [part.get("PartNumber") for part in parts] != expected_parts:
        return jsonify({"error": "Some upload parts are missing. Retry the interrupted parts."}), 409
    for index, part in enumerate(parts):
        expected_size = (R2_UPLOAD_PART_SIZE if index < expected_count - 1
                         else transfer.file_size - R2_UPLOAD_PART_SIZE * (expected_count - 1))
        if int(part.get("Size", -1)) != expected_size or not part.get("ETag"):
            return jsonify({"error": "An upload part did not match its expected size. Retry that part."}), 409
    try:
        object_key = transfer.object_key
        storage.complete_multipart(transfer.object_key, transfer.multipart_upload_id, parts)
        if storage.object_size(object_key) != transfer.file_size:
            raise ValueError("R2 object size does not match the reserved upload size")
        if not video_signature_valid_bytes(storage.read_prefix(object_key), transfer.original_filename):
            storage.delete(object_key)
            transfer.status = "failed"
            db.session.commit()
            return jsonify({"error": "The selected file does not match a supported video format."}), 400
        if not project_capacity_available(transfer.project):
            raise ValueError("The project limit for this plan has been reached")
        stem = Path(transfer.original_filename).stem
        base_id = f"{transfer.date:%Y%m%d}-{re.sub(r'[^A-Za-z0-9_-]+', '-', transfer.direction).strip('-')}-{re.sub(r'[^A-Za-z0-9_-]+', '-', stem).strip('-')[:40]}".strip("-") or "FLIGHT"
        flight_id = base_id[:80]
        suffix = 1
        candidate = flight_id
        while Flight.query.filter_by(flight_id=candidate).first():
            suffix += 1
            ending = f"-{suffix}"
            candidate = f"{flight_id[:80-len(ending)]}{ending}"
        flight = Flight(
            flight_id=candidate, date=transfer.date, direction=transfer.direction, title=transfer.title,
            description="", filename=R2_FILENAME_PREFIX + transfer.object_key,
            original_filename=transfer.original_filename, file_size=transfer.file_size,
            uploaded_by=current_user.id, project=transfer.project, area=transfer.area,
            tags=transfer.tags, checksum_sha256="", status="ready",
        )
        db.session.add(flight)
        db.session.flush()
        transfer.status = "completed"
        transfer.flight_id = flight.id
        db.session.commit()
        audit("upload_r2_multipart", "flight", flight.id, f"Uploaded {transfer.original_filename}; date={transfer.date}")
        return jsonify({"id": flight.id, "title": flight.title, "direction": flight.direction})
    except Exception:
        db.session.rollback()
        try:
            storage.delete(object_key)
        except Exception:
            app.logger.exception("Could not remove an unreferenced R2 upload object")
        # The multipart session is already consumed if completion succeeded.
        try:
            failed_transfer = UploadTransfer.query.filter_by(id=upload_id, company_id=current_company_id()).first()
            if failed_transfer:
                failed_transfer.status = "failed"
                db.session.commit()
        except Exception:
            db.session.rollback()
        app.logger.exception("Could not finalize resumable R2 upload %s", upload_id)
        return jsonify({"error": "The uploaded video could not be finalized. Retry the upload."}), 500


@app.post("/admin/r2-upload/<upload_id>/abort")
@upload_user_required
@company_feature_required("flight_scans")
def abort_r2_upload(upload_id):
    transfer = UploadTransfer.query.filter_by(id=upload_id, company_id=current_company_id(),
                                          user_id=current_user.id, status="uploading").filter(
        UploadTransfer.direction.notin_(NON_FLIGHT_TRANSFER_DIRECTIONS)).first_or_404()
    if not user_can_upload_project(transfer.project, transfer.company_id):
        abort(403)
    try:
        if transfer.multipart_upload_id:
            R2Storage().abort_multipart(transfer.object_key, transfer.multipart_upload_id)
        transfer.status = "aborted"
        db.session.commit()
    except Exception:
        db.session.rollback()
        app.logger.exception("Could not abort R2 multipart upload %s", upload_id)
        return jsonify({"error": "Could not cancel the cloud upload."}), 503
    return jsonify({"ok": True})


@app.post("/admin/projects/route-video")
@admin_required
@company_feature_required("flight_scans")
def upload_route_video():
    project = clean_line(request.form.get("project", ""), 160)
    date_value = parse_date(request.form.get("date", ""))
    video = request.files.get("video")
    title = request.form.get("title", "").strip()[:200]
    direction = normalize_direction(request.form.get("direction", "Custom path")[:40])
    if direction not in DIRECTIONS:
        direction = "Custom"
    if not project or not date_value or not video or not video.filename or not ext_allowed(video.filename, ALLOWED_VIDEO):
        return jsonify({"error": "Choose a valid project date and an MP4, MOV, M4V, WEBM, or AVI video."}), 400
    if not video_signature_valid(video.stream, video.filename):
        return jsonify({"error": "The selected file does not match a supported video format."}), 400
    if not project_capacity_available(project):
        return jsonify({"error": "The project limit for this plan has been reached."}), 403
    stored = None
    try:
        stored = save_upload(video)
        filename, size, checksum, original, reservation_id = stored
        duplicate = Flight.query.filter_by(checksum_sha256=checksum).first()
        if duplicate:
            delete_stored_file(filename)
            release_storage_reservation(reservation_id)
            if duplicate.project == project and duplicate.date == date_value:
                return jsonify({"id": duplicate.id, "title": duplicate.title, "direction": duplicate.direction, "duplicate": True})
            return jsonify({"error": "This video is already uploaded to another project or date."}), 409
        title = title or Path(original).stem[:200]
        base_id = f"{date_value:%Y%m%d}-ROUTE-{re.sub(r'[^A-Za-z0-9_-]+', '-', Path(original).stem).strip('-')[:40]}".strip("-") or "FLIGHT"
        flight_id, suffix = base_id, 1
        while Flight.query.filter_by(flight_id=flight_id).first():
            suffix += 1
            flight_id = f"{base_id}-{suffix}"
        flight = Flight(
            flight_id=flight_id, date=date_value, direction=direction, title=title,
            description="", filename=filename, original_filename=original,
            file_size=size, uploaded_by=current_user.id, project=project,
            area="", tags="[]", notes="", checksum_sha256=checksum, status="ready",
        )
        db.session.add(flight)
        complete_storage_reservation(reservation_id)
        db.session.commit()
        audit("upload_route_video", "flight", flight.id, f"Uploaded {original} for {project} on {date_value}")
        return jsonify({"id": flight.id, "title": flight.title, "direction": flight.direction})
    except Exception:
        db.session.rollback()
        if stored:
            delete_stored_file(stored[0])
            release_storage_reservation(stored[4])
        app.logger.exception("Route video upload failed")
        return jsonify({"error": "Video upload failed. Please try again."}), 500


@app.post("/admin/projects/map")
@admin_required
@company_feature_required("site_maps")
def upload_project_map():
    project = clean_line(request.form.get("project", ""), 160)
    map_file = request.files.get("map_file")
    module = request.form.get("module", "image").strip()
    allowed = {"tif", "tiff"} if module == "ortho" else {"jpg", "jpeg", "png", "webp"}
    if not project:
        flash("Create your project first: Admin > Client access > Create project and code.", "error")
        return redirect(url_for("site_capture") + "#videos")
    if module not in {"image", "ortho"} or not map_file or not map_file.filename or extension(map_file.filename) not in allowed:
        flash("Choose an image for Site image mode or a GeoTIFF for Orthomosaic mode.", "error")
        return redirect(url_for("site_capture", map_project=project, _anchor="videos"))
    if not project_capacity_available(project):
        flash("The project limit for this plan has been reached.", "error")
        return redirect(url_for("site_capture", map_project=project, _anchor="videos"))
    stored = None
    try:
        site_map = ProjectSiteMap.query.filter_by(project=project).first()
        old_filename = site_map.filename if site_map else None
        stored = save_upload(map_file, replacing_size=site_map.file_size if site_map else 0)
        filename, size, _checksum, original, reservation_id = stored
        if site_map:
            site_map.filename = filename
            site_map.original_filename = original
            site_map.file_size = size
            site_map.uploaded_at = now_utc()
        else:
            site_map = ProjectSiteMap(project=project, filename=filename, original_filename=original, file_size=size)
            db.session.add(site_map)
        setup = ProjectSiteSetup.query.filter_by(project=project).first()
        if not setup:
            setup = ProjectSiteSetup(project=project)
            db.session.add(setup)
        setup.module = module
        if module == "image":
            setup.image_bounds_json = ""  # a new picture is placed afresh and saved by the editor
        complete_storage_reservation(reservation_id)
        db.session.commit()
        if old_filename:
            delete_stored_file(old_filename)
        audit("upload_map", "project", project, f"Uploaded {module} reference {original}")
        flash(f"{('Orthomosaic' if module == 'ortho' else 'Site image')} uploaded successfully.", "success")
    except Exception:
        db.session.rollback()
        if stored:
            delete_stored_file(stored[0])
            release_storage_reservation(stored[4])
        app.logger.exception("Project map upload failed")
        flash("Map upload failed.", "error")
    return redirect(url_for("site_capture", map_project=project, _anchor="videos"))


def parse_image_bounds(value):
    """[[south, west], [north, east]] with valid, non-empty extents, or None."""
    try:
        (south, west), (north, east) = [[float(v) for v in pair] for pair in value]
    except (TypeError, ValueError):
        return None
    values = (south, west, north, east)
    if not all(math.isfinite(v) for v in values) or not (-90 <= south < north <= 90 and -180 <= west < east <= 180):
        return None
    return [[south, west], [north, east]]


@app.post("/admin/projects/site-image-bounds")
@admin_required
@company_feature_required("site_maps")
def save_site_image_bounds():
    payload = request.get_json(silent=True) or {}
    project = clean_line(payload.get("project", ""), 160)
    bounds = parse_image_bounds(payload.get("bounds"))
    if not project or not bounds:
        return jsonify({"error": "Choose a project and a valid image position."}), 400
    setup = ProjectSiteSetup.query.filter_by(project=project).first()
    if not setup:
        if not project_capacity_available(project):
            return jsonify({"error": "The project limit for this plan has been reached."}), 403
        setup = ProjectSiteSetup(project=project, module="image")
        db.session.add(setup)
    setup.image_bounds_json = json.dumps(bounds)
    db.session.commit()
    return jsonify({"ok": True, "bounds": bounds})


@app.post("/admin/projects/site-setup")
@admin_required
@company_feature_required("site_maps")
def save_project_site_setup():
    project = clean_line(request.form.get("project", ""), 160)
    module = request.form.get("module", "map").strip()
    address = request.form.get("address", "").strip()[:300]
    boundary_name = request.form.get("boundary_name", "").strip()[:160]
    if not project:
        abort(400, "Create your project first: Admin > Client access > Create project and code.")
    if module not in {"map", "image", "ortho"}:
        abort(400, "Choose a valid reference type")
    try:
        boundary = json.loads(request.form.get("boundary_json", "[]"))
    except (TypeError, json.JSONDecodeError):
        abort(400, "Invalid project boundary")
    if not isinstance(boundary, list) or (boundary and not 3 <= len(boundary) <= 1000):
        abort(400, "A site boundary needs at least three points")
    normalized_boundary = []
    for point in boundary:
        if not isinstance(point, (list, tuple)) or len(point) != 2:
            abort(400, "Invalid project boundary point")
        try:
            point_lat, point_lng = float(point[0]), float(point[1])
        except (TypeError, ValueError):
            abort(400, "Invalid project boundary point")
        if not (math.isfinite(point_lat) and -90 <= point_lat <= 90
                and math.isfinite(point_lng) and -180 <= point_lng <= 180):
            abort(400, "Project boundary coordinates are outside the valid map range")
        normalized_boundary.append([point_lat, point_lng])
    if normalized_boundary and not boundary_name:
        abort(400, "Add a name for the site boundary")
    if not project_capacity_available(project):
        flash("The project limit for this plan has been reached.", "error")
        return redirect(url_for("site_capture", map_project=project, _anchor="videos"))
    try:
        lat = float(request.form.get("center_lat", ""))
        lng = float(request.form.get("center_lng", ""))
        zoom = int(request.form.get("zoom", "16"))
        if not (math.isfinite(lat) and -90 <= lat <= 90 and math.isfinite(lng) and -180 <= lng <= 180):
            raise ValueError
    except (TypeError, ValueError):
        lat = lng = None
        zoom = 16
    setup = ProjectSiteSetup.query.filter_by(project=project).first()
    if not setup:
        setup = ProjectSiteSetup(project=project)
        db.session.add(setup)
    setup.module, setup.address = module, address
    if lat is not None:
        setup.center_lat, setup.center_lng = lat, lng
    setup.zoom = max(2, min(20, zoom))
    setup.locked = True
    setup.boundary_json = json.dumps(normalized_boundary)
    setup.boundary_name = boundary_name if normalized_boundary else ""
    db.session.commit()
    audit("site_setup", "project", project, f"Saved {module} site reference")
    flash("Project site setup saved.", "success")
    return redirect(url_for("site_capture", map_project=project, _anchor="videos"))


@app.post("/admin/projects/paths")
@admin_required
@company_feature_required("site_maps")
def save_project_flight_path():
    project = clean_line(request.form.get("project", ""), 160)
    name = request.form.get("name", "").strip()[:160]
    label = request.form.get("label", "").strip()[:64]
    direction = request.form.get("direction", "Custom path").strip()[:40]
    date_value = parse_date(request.form.get("date", ""))
    raw_points = request.form.get("points", "[]")
    route_id = request.form.get("route_id", type=int)
    flight_id = request.form.get("flight_id", type=int)
    try:
        points = json.loads(raw_points)
    except (TypeError, json.JSONDecodeError):
        points = None
    if not project or not name or not date_value or not isinstance(points, list) or not 2 <= len(points) <= 1000:
        abort(400, "Add a route name, date, and at least two path points")
    if not project_capacity_available(project):
        abort(403, "The project limit for this plan has been reached")
    normalized = []
    for point in points:
        if not isinstance(point, (list, tuple)) or len(point) != 2:
            abort(400, "Invalid route point")
        try:
            lat, lng = float(point[0]), float(point[1])
        except (TypeError, ValueError):
            abort(400, "Invalid route coordinates")
        if not math.isfinite(lat) or not math.isfinite(lng) or not -90 <= lat <= 90 or not -180 <= lng <= 180:
            abort(400, "Route coordinates are outside the valid map range")
        normalized.append([lat, lng])
    linked_flight = None
    if flight_id:
        linked_flight = Flight.query.filter_by(id=flight_id, project=project, date=date_value).first()
        if not linked_flight:
            abort(400, "Choose a flight from this project and date")
    path = ProjectFlightPath.query.filter_by(id=route_id, project=project).first() if route_id else None
    if route_id and not path:
        abort(404)
    if not path:
        path = ProjectFlightPath(project=project, date=date_value, name=name)
        db.session.add(path)
    path.date, path.name, path.label, path.direction = date_value, name, label, direction
    path.points, path.flight_id = json.dumps(normalized), linked_flight.id if linked_flight else None
    try:
        center_lat = float(request.form.get("center_lat", ""))
        center_lng = float(request.form.get("center_lng", ""))
        site_zoom = int(request.form.get("zoom", "16"))
        if not (math.isfinite(center_lat) and -90 <= center_lat <= 90 and math.isfinite(center_lng) and -180 <= center_lng <= 180):
            raise ValueError
        setup = ProjectSiteSetup.query.filter_by(project=project).first()
        if setup and setup.locked:
            # The admin locked the site view in Site setup; saving a route must not move it.
            raise ValueError
        if not setup:
            setup = ProjectSiteSetup(project=project)
            db.session.add(setup)
        setup.center_lat, setup.center_lng = center_lat, center_lng
        setup.zoom = max(12, min(20, site_zoom))
        setup.address = request.form.get("address", "").strip()[:300]
        setup.module = request.form.get("module", setup.module or "map") if request.form.get("module") in {"map", "image", "ortho"} else setup.module
        setup.locked = True
    except (TypeError, ValueError):
        pass
    db.session.commit()
    audit("save_flight_path", "project", project, f"Saved {name} for {date_value}")
    flash("Flight path saved.", "success")
    return redirect(url_for("site_capture", map_project=project, map_date=date_value.isoformat(),
                            _anchor="overview" if request.form.get("return_to") == "overview" else "videos"))


@app.post("/admin/projects/paths/<int:path_id>/delete")
@admin_required
@company_feature_required("site_maps")
def delete_project_flight_path(path_id):
    path = db.get_or_404(ProjectFlightPath, path_id)
    project, date_value = path.project, path.date
    db.session.delete(path)
    db.session.commit()
    audit("delete_flight_path", "project", project, f"Deleted route {path.name}")
    return redirect(url_for("site_capture", map_project=project, map_date=date_value.isoformat(), _anchor="videos"))


def utility_line_data(line):
    try:
        points = json.loads(line.points or "[]")
    except (TypeError, json.JSONDecodeError):
        points = []
    kind = line.utility_type if line.utility_type in UTILITY_TYPES else "other"
    return {"id": line.id, "type": kind, "label": line.label, "points": points,
            "color": UTILITY_TYPES[kind][1], "type_label": UTILITY_TYPES[kind][0]}


def project_utility_data(project, company_id=None):
    """Utility lines of one project. Pass company_id for client (public viewer) pages, where the automatic
    tenant filter is off."""
    if not project:
        return []
    query = ProjectUtilityLine.query.filter_by(project=project)
    if company_id is not None:
        query = query.filter_by(company_id=company_id)
    return [utility_line_data(line) for line in query.order_by(ProjectUtilityLine.id).all()]


def clean_utility_points(raw):
    """[[lat, lng], ...] with 2+ finite points inside the world, at most UTILITY_MAX_POINTS."""
    points = []
    for item in raw if isinstance(raw, list) else []:
        try:
            lat, lng = float(item[0]), float(item[1])
        except (TypeError, ValueError, IndexError, KeyError):
            continue
        if math.isfinite(lat) and math.isfinite(lng) and -90 <= lat <= 90 and -180 <= lng <= 180:
            points.append([round(lat, 7), round(lng, 7)])
    return points[:UTILITY_MAX_POINTS] if len(points) >= 2 else []


UTILITY_TYPE_WORDS = (  # whole words only, checked in this order
    ("storm", ("storm", "stormwater", "drainage", "culvert")),
    ("sewer", ("sewer", "sanitary", "wastewater")),
    ("water", ("water", "watermain", "hydrant", "potable")),
    ("gas", ("gas",)),
    ("telecom", ("telecom", "telecommunications", "fiber", "fibre", "communications", "telephone", "catv")),
    ("electric", ("electric", "electrical", "power", "elec")),
)


def guess_utility_type(*texts):
    """A type from a folder/layer or line name: an exact type key or label first, then whole words."""
    for text in texts:
        value = (text or "").strip().casefold()
        if not value:
            continue
        for key, (label, _) in UTILITY_TYPES.items():
            if value in {key, label.casefold()}:
                return key
        words = set(re.findall(r"[a-z]+", value))
        for kind, keys in UTILITY_TYPE_WORDS:
            if words & set(keys):
                return kind
    return ""


def parse_utility_file(filename, data, default_type):
    """Lines from a GeoJSON or KML file: [(type, label, points)]. Raises ValueError with a readable message."""
    ext = extension(filename)
    found = []
    if ext in {"geojson", "json"}:
        try:
            doc = json.loads(data.decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ValueError("That GeoJSON file couldn't be read.")
        features = doc.get("features") if isinstance(doc, dict) and doc.get("type") == "FeatureCollection" else [doc]
        lists = lambda value: value if isinstance(value, list) else []
        for feature in lists(features):
            if not isinstance(feature, dict):
                continue
            geometry = feature.get("geometry") if feature.get("type") == "Feature" else feature
            props = feature.get("properties") if isinstance(feature.get("properties"), dict) else {}
            if not isinstance(geometry, dict):
                continue
            kind, coords = geometry.get("type"), lists(geometry.get("coordinates"))
            runs = ([coords] if kind == "LineString" else coords if kind in {"MultiLineString", "Polygon"}
                    else [ring for poly in coords for ring in lists(poly)] if kind == "MultiPolygon" else [])
            name = str(props.get("name") or props.get("Name") or props.get("label") or "")[:160]
            hint = str(props.get("type") or props.get("utility") or props.get("layer") or "")
            for run in runs:
                points = clean_utility_points([[c[1], c[0]] for c in lists(run) if isinstance(c, list) and len(c) >= 2])
                if points:
                    found.append((hint, name, points))
    elif ext == "kml":
        text = data.decode("utf-8-sig", errors="replace")
        if re.search(r"<!(DOCTYPE|ENTITY)", text, re.I):
            raise ValueError("KML files with DOCTYPE or ENTITY declarations aren't accepted.")
        import xml.etree.ElementTree as ET
        try:
            root = ET.fromstring(text)
        except ET.ParseError:
            raise ValueError("That KML file couldn't be read.")
        local = lambda tag: tag.rsplit("}", 1)[-1]
        def walk(node, folder):
            for child in node:
                tag = local(child.tag)
                if tag == "Document":
                    walk(child, folder)
                elif tag == "Folder":
                    title = next((c.text or "" for c in child if local(c.tag) == "name"), "")
                    walk(child, title or folder)
                elif tag == "Placemark":
                    name = next((c.text or "" for c in child if local(c.tag) == "name"), "")[:160]
                    for el in child.iter():
                        if local(el.tag) == "coordinates" and el.text:
                            pts = []
                            for chunk in el.text.split():
                                parts = chunk.split(",")
                                if len(parts) >= 2:
                                    pts.append([parts[1], parts[0]])
                            points = clean_utility_points(pts)
                            if points:
                                found.append((folder, name, points))
        walk(root, "")
    else:
        raise ValueError("Upload a .kml, .geojson or .json file.")
    lines = []
    for hint, name, points in found[:UTILITY_MAX_LINES]:
        kind = guess_utility_type(hint, name) or default_type
        lines.append((kind, name, points))
    if not lines:
        raise ValueError("No lines were found in that file. Export the utilities as lines (LineString).")
    return lines


def utility_reply(message, ok=True, status=200):
    project = clean_line(request.form.get("project", ""), 160)
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return jsonify({"ok": ok, "message": message, "utilities": project_utility_data(project) if ok else None}), status
    flash(message, "success" if ok else "error")
    return redirect(url_for("site_capture", map_project=project, _anchor="videos"))


@app.post("/admin/projects/utilities")
@admin_required
@company_feature_required("site_maps")
def save_project_utility():
    project = clean_line(request.form.get("project", ""), 160)
    if not project or project not in company_project_names(current_company_id()):
        return utility_reply("Choose a project first.", False, 400)
    kind = request.form.get("utility_type", "")
    if kind not in UTILITY_TYPES:
        return utility_reply("Choose a utility type.", False, 400)
    try:
        points = clean_utility_points(json.loads(request.form.get("points", "[]")))
    except (TypeError, json.JSONDecodeError):
        points = []
    if not points:
        return utility_reply("Draw at least two points for the utility line.", False, 400)
    label = clean_line(request.form.get("label", ""), 160)
    line_id = request.form.get("id", type=int)
    if line_id:
        line = ProjectUtilityLine.query.filter_by(id=line_id, project=project).first()
        if not line:
            abort(404)
    else:
        if ProjectUtilityLine.query.filter_by(project=project).count() >= UTILITY_MAX_LINES:
            return utility_reply(f"A project can hold up to {UTILITY_MAX_LINES} utility lines.", False, 400)
        line = ProjectUtilityLine(project=project)
        db.session.add(line)
    line.utility_type, line.label, line.points = kind, label, json.dumps(points)
    db.session.commit()
    audit("save_utility_line", "project", project, f"Saved {UTILITY_TYPES[kind][0]} line {label}".strip())
    return utility_reply(f"{UTILITY_TYPES[kind][0]} line saved.")


@app.post("/admin/projects/utilities/<int:line_id>/delete")
@admin_required
@company_feature_required("site_maps")
def delete_project_utility(line_id):
    line = db.get_or_404(ProjectUtilityLine, line_id)
    project = line.project
    if clean_line(request.form.get("project", ""), 160) != project:
        abort(400)
    db.session.delete(line)
    db.session.commit()
    audit("delete_utility_line", "project", project, f"Deleted utility line {line.label}".strip())
    return utility_reply("Utility line deleted.")


@app.post("/admin/projects/utilities/import")
@admin_required
@company_feature_required("site_maps")
def import_project_utilities():
    project = clean_line(request.form.get("project", ""), 160)
    if not project or project not in company_project_names(current_company_id()):
        return utility_reply("Choose a project first.", False, 400)
    default_type = request.form.get("utility_type", "other")
    default_type = default_type if default_type in UTILITY_TYPES else "other"
    upload = request.files.get("file")
    if not upload or not upload.filename:
        return utility_reply("Choose a KML or GeoJSON file to import.", False, 400)
    data = upload.read(5 * 1024 * 1024 + 1)
    if len(data) > 5 * 1024 * 1024:
        return utility_reply("Utility files can be up to 5 MB.", False, 400)
    try:
        lines = parse_utility_file(upload.filename, data, default_type)
    except ValueError as exc:
        return utility_reply(str(exc), False, 400)
    room = UTILITY_MAX_LINES - ProjectUtilityLine.query.filter_by(project=project).count()
    if room <= 0:
        return utility_reply(f"A project can hold up to {UTILITY_MAX_LINES} utility lines.", False, 400)
    for kind, label, points in lines[:room]:
        db.session.add(ProjectUtilityLine(project=project, utility_type=kind, label=label, points=json.dumps(points)))
    db.session.commit()
    count = min(len(lines), room)
    audit("import_utility_lines", "project", project, f"Imported {count} utility line(s) from {safe_name(upload.filename)}")
    skipped = len(lines) - count
    return utility_reply(f"Imported {count} utility line{'' if count == 1 else 's'}."
                         + (f" {skipped} skipped: the project limit is {UTILITY_MAX_LINES}." if skipped else ""))


@app.post("/admin/projects/pins")
@admin_required
@company_feature_required("site_maps")
def create_project_pin():
    project = clean_line(request.form.get("project", ""), 160)
    label = request.form.get("label", "").strip()[:120]
    direction = request.form.get("direction", "").strip().upper()
    try:
        x = float(request.form.get("x_percent", ""))
        y = float(request.form.get("y_percent", ""))
    except (TypeError, ValueError):
        abort(400, "Click a location on the map first")
    if not ProjectSiteMap.query.filter_by(project=project).first():
        abort(400, "Upload a site map before adding pins")
    if direction not in MAP_DIRECTIONS or not (0 <= x <= 100 and 0 <= y <= 100):
        abort(400, "Pin direction or map coordinates are invalid")
    db.session.add(ProjectMapPin(project=project, label=label or direction, direction=direction,
                                 x_percent=x, y_percent=y))
    db.session.commit()
    audit("add_map_pin", "project", project, f"Added {direction} pin at {x:.1f}%, {y:.1f}%")
    return redirect(url_for("site_capture", map_project=project) + "#videos")


@app.post("/admin/projects/pins/<int:pin_id>/delete")
@admin_required
@company_feature_required("site_maps")
def delete_project_pin(pin_id):
    pin = db.get_or_404(ProjectMapPin, pin_id)
    project = pin.project
    db.session.delete(pin)
    db.session.commit()
    audit("delete_map_pin", "project", project, f"Removed {pin.direction} pin")
    return redirect(url_for("site_capture", map_project=project) + "#videos")


@app.post("/admin/document")
@admin_required
@company_feature_required("documents")
def upload_document():
    date_value = parse_date(request.form.get("date"))
    name = request.form.get("name", "").strip()[:255]
    project = request.form.get("project", "Main Project").strip()[:160] or "Main Project"
    notes = request.form.get("notes", "").strip()
    tags = tags_from_request()
    file = request.files.get("file")
    if not date_value:
        flash("Choose a valid date.", "error")
        return redirect(url_for("admin"))
    if not name or not file or not file.filename:
        flash("Document name and file are required.", "error")
        return redirect(url_for("admin"))
    if not project_capacity_available(project):
        flash("The project limit for this plan has been reached.", "error")
        return redirect(url_for("admin"))
    if not ext_allowed(file.filename, ALLOWED_DOCS):
        flash("That document type is not allowed.", "error")
        return redirect(url_for("admin"))
    stored = None
    try:
        stored = save_upload(file)
        filename, size, checksum, original, reservation_id = stored
        if ProjectFile.query.filter_by(checksum_sha256=checksum).first():
            delete_stored_file(filename)
            release_storage_reservation(reservation_id)
            flash("That exact document already exists.", "error")
            return redirect(url_for("admin"))
        p = ProjectFile(
            date=date_value, name=name, filename=filename, category=extension(original).upper() or "Document",
            uploaded_by=current_user.id, project=project, tags=json.dumps(tags), notes=notes,
            original_filename=original, file_size=size, checksum_sha256=checksum,
        )
        db.session.add(p)
        complete_storage_reservation(reservation_id)
        db.session.commit()
        audit("upload", "document", p.id, f"Uploaded {original}; tags={tags}")
        flash("Document uploaded.", "success")
    except Exception as exc:
        db.session.rollback()
        if stored:
            delete_stored_file(stored[0])
            release_storage_reservation(stored[4])
        app.logger.exception("Document upload failed")
        flash(f"Document upload failed: {exc}", "error")
    return redirect(url_for("admin"))


@app.post("/admin/flight/<int:flight_id>/edit")
@admin_required
def edit_flight(flight_id):
    flight = db.get_or_404(Flight, flight_id)
    flight.title = request.form.get("title", flight.title).strip()[:200] or flight.title
    flight.description = request.form.get("description", flight.description).strip()
    target_project = request.form.get("project", flight.project).strip()[:160] or "Main Project"
    if target_project != flight.project and not project_capacity_available(target_project):
        flash("The project limit for this plan has been reached.", "error")
        return redirect(url_for("admin"))
    flight.project = target_project
    flight.area = request.form.get("area", flight.area).strip()[:160]
    flight.direction = normalize_direction(request.form.get("direction", flight.direction))
    if flight.direction not in DIRECTIONS:
        abort(400, "Invalid direction")
    flight.tags = json.dumps(tags_from_request())
    flight.notes = request.form.get("notes", flight.notes).strip()
    flight.drone = request.form.get("drone", flight.drone).strip()[:120]
    flight.pilot = request.form.get("pilot", flight.pilot).strip()[:120]
    flight.client = request.form.get("client", flight.client).strip()[:160]
    captured = parse_datetime(request.form.get("captured_at", ""))
    if captured:
        flight.captured_at = captured
    db.session.commit()
    audit("edit", "flight", flight.id, f"Updated metadata; tags={flight.tag_list}")
    flash("Flight metadata updated.", "success")
    return redirect(url_for("admin"))


@app.post("/admin/document/<int:doc_id>/edit")
@admin_required
@company_feature_required("documents")
def edit_document(doc_id):
    doc = db.get_or_404(ProjectFile, doc_id)
    doc.name = request.form.get("name", doc.name).strip()[:255] or doc.name
    target_project = request.form.get("project", doc.project).strip()[:160] or "Main Project"
    if target_project != doc.project and not project_capacity_available(target_project):
        flash("The project limit for this plan has been reached.", "error")
        return redirect(url_for("admin"))
    doc.project = target_project
    doc.tags = json.dumps(tags_from_request())
    doc.notes = request.form.get("notes", doc.notes).strip()
    db.session.commit()
    audit("edit", "document", doc.id, f"Updated metadata; tags={doc.tag_list}")
    flash("Document metadata updated.", "success")
    return redirect(url_for("admin"))


@app.post("/admin/users/create")
@admin_required
@company_feature_required("employee_accounts")
def create_user():
    email = request.form.get("email", "").strip().lower()[:254]
    name = request.form.get("name", "").strip()
    is_admin = request.form.get("is_admin") == "on"
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email) or not name:
        flash("Enter a valid work email and full name.", "error")
        return redirect(url_for("admin"))
    if User.query.filter(or_(User.username == email, User.email == email)).first():
        flash("That email already has an account.", "error")
        return redirect(url_for("admin"))
    membership = current_membership()
    if membership:
        locked_company = lock_company_quota(membership.company_id)
        if not locked_company or locked_company.status != "active":
            db.session.rollback()
            flash("This workspace is not active for employee changes.", "error")
            return redirect(url_for("admin"))
    subscription = (CompanySubscription.query.filter_by(company_id=membership.company_id)
                    .order_by(CompanySubscription.id.desc()).first() if membership else None)
    plan = subscription.plan if subscription else None
    company = membership.company if membership else None
    employee_limit = company.employee_limit if company and company.employee_limit is not None else (plan.employee_limit if plan else None)
    if membership and employee_limit is not None:
        count = CompanyMembership.query.filter(
            CompanyMembership.company_id == membership.company_id,
            CompanyMembership.status.in_(("active", "pending"))).count()
        if count >= employee_limit:
            flash("The employee account limit for this plan has been reached.", "error")
            return redirect(url_for("admin"))
    username_stub = re.sub(r"[^a-z0-9._-]+", "-", email.split("@", 1)[0]).strip("-._")[:64] or "employee"
    username = f"{username_stub}-{hashlib.sha256(email.encode()).hexdigest()[:10]}"
    u = User(username=username, email=email, name=name, is_admin=is_admin, active=False, email_verified=False)
    u.set_password(secrets.token_urlsafe(40))
    db.session.add(u)
    db.session.flush()
    if membership:
        db.session.add(CompanyMembership(company_id=membership.company_id, user_id=u.id,
                                         role="company_admin" if is_admin else "employee", status="pending"))
        if not is_admin:
            allowed_projects = company_project_names(membership.company_id)
            chosen_projects = set(request.form.getlist("projects"))
            if not chosen_projects or not chosen_projects.issubset(allowed_projects):
                db.session.rollback()
                flash("Select at least one project from this company for the employee.", "error")
                return redirect(url_for("admin"))
            db.session.add_all(ProjectAssignment(company_id=membership.company_id, user_id=u.id, project=project)
                               for project in sorted(chosen_projects))
    raw_token = secrets.token_urlsafe(32)
    db.session.add(EmailActionToken(user_id=u.id, token_hash=hashlib.sha256(raw_token.encode()).hexdigest(),
        purpose="employee_invite", expires_at=now_utc() + timedelta(hours=48)))
    db.session.commit()
    invite_url = absolute_app_url("employee_setup", token=raw_token)
    try:
        delivered = send_account_email(email, "Set up your Capture IV account",
            f"Hello {name},\n\nYour company invited you to Capture IV. Choose a password using this secure link within 48 hours: {invite_url}")
    except Exception:
        app.logger.exception("Employee invitation email delivery failed")
        delivered = False
    if delivered:
        flash("Employee invitation sent. They can set their own password using the email link.", "success")
    elif os.environ.get("APP_ENV", "development") != "production":
        session["local_employee_invite_url"] = invite_url
        flash("SMTP is not configured. Use the one-time invitation link shown below.", "success")
    else:
        flash("The employee account is pending, but the invitation email could not be delivered. Resend it after SMTP is configured.", "error")
    audit("invite_user", "user", u.id, f"Invited {email}; admin={is_admin}")
    return redirect(url_for("admin"))


@app.route("/employee/setup/<token>", methods=["GET", "POST"])
def employee_setup(token):
    digest = hashlib.sha256(token.encode()).hexdigest()
    action = EmailActionToken.query.filter_by(token_hash=digest, purpose="employee_invite", used_at=None).first()
    if not action or action.expires_at < now_utc():
        flash("That invitation is invalid or expired. Ask your company administrator to resend it.", "error")
        return redirect(url_for("login"))
    user = db.session.get(User, action.user_id)
    membership = CompanyMembership.query.filter_by(user_id=user.id, status="pending").first() if user else None
    if not user or not membership or not membership.company or membership.company.status != "active":
        abort(404)
    if not company_feature_enabled("employee_accounts", membership.company_id):
        flash("Employee accounts are not included in this workspace plan. Contact your company administrator.", "error")
        return redirect(url_for("login"))
    if request.method == "POST":
        password = request.form.get("password", "")
        confirm = request.form.get("confirm_password", "")
        if request.form.get("accept_policies") != "yes":
            flash("Please agree to the Terms and acknowledge the Privacy Policy to set up your account.", "error")
        elif len(password) < 12 or password != confirm:
            flash("Use matching passwords with at least 12 characters.", "error")
        else:
            record_policy_acceptance(user.id, "employee_setup", membership.company_id)
            user.set_password(password)
            user.email_verified = True
            user.active = True
            user.is_admin = membership.role == "company_admin"
            membership.status = "active"
            action.used_at = now_utc()
            db.session.commit()
            flash("Your account is ready. Sign in with your work email and new password.", "success")
            return redirect(url_for("login"))
    return render_template("employee_setup.html", email=user.email)


@app.post("/admin/users/<int:user_id>/resend-invite")
@admin_required
@company_feature_required("employee_accounts")
def resend_employee_invite(user_id):
    membership = current_membership()
    target = CompanyMembership.query.filter_by(company_id=membership.company_id, user_id=user_id,
                                                status="pending").first() if membership else None
    user = target.user if target else None
    if not user or user.email_verified or not EmailActionToken.query.filter_by(
            user_id=user.id, purpose="employee_invite", used_at=None).first():
        abort(404)
    EmailActionToken.query.filter_by(user_id=user.id, purpose="employee_invite", used_at=None).update(
        {"used_at": now_utc()}, synchronize_session=False)
    raw_token = secrets.token_urlsafe(32)
    db.session.add(EmailActionToken(user_id=user.id, token_hash=hashlib.sha256(raw_token.encode()).hexdigest(),
        purpose="employee_invite", expires_at=now_utc() + timedelta(hours=48)))
    db.session.commit()
    invite_url = absolute_app_url("employee_setup", token=raw_token)
    try:
        delivered = send_account_email(user.email, "Set up your Capture IV account",
            f"Hello {user.name},\n\nYour company invited you to Capture IV. Choose a password using this secure link within 48 hours: {invite_url}")
    except Exception:
        app.logger.exception("Employee invitation resend failed")
        delivered = False
    if delivered:
        flash("A new one-time invitation was emailed.", "success")
    elif os.environ.get("APP_ENV", "development") != "production":
        session["local_employee_invite_url"] = invite_url
        flash("SMTP is not configured. Use the replacement invitation link shown below.", "success")
    else:
        flash("The invitation could not be delivered. Check SMTP settings and try again.", "error")
    audit("employee_invite_resent", "user", user.id, "Rotated pending invitation token")
    return redirect(url_for("admin"))


@app.post("/admin/users/<int:user_id>/projects")
@admin_required
@company_feature_required("employee_accounts")
def update_user_projects(user_id):
    membership = current_membership()
    target_membership = (CompanyMembership.query.filter_by(company_id=membership.company_id, user_id=user_id).first()
                         if membership else None)
    if not target_membership or target_membership.role == "company_admin":
        abort(404)
    allowed_projects = company_project_names(membership.company_id)
    selected = set(request.form.getlist("projects"))
    if not selected or not selected.issubset(allowed_projects):
        flash("Select one or more projects in this company.", "error")
        return redirect(url_for("admin"))
    ProjectAssignment.query.filter_by(company_id=membership.company_id, user_id=user_id).delete(synchronize_session=False)
    db.session.add_all(ProjectAssignment(company_id=membership.company_id, user_id=user_id, project=project)
                       for project in sorted(selected))
    db.session.commit()
    audit("project_access_updated", "user", user_id, f"Assigned projects: {', '.join(sorted(selected))}")
    flash("Employee project access updated.", "success")
    return redirect(url_for("admin"))


@app.post("/admin/users/<int:user_id>/toggle")
@admin_required
@company_feature_required("employee_accounts")
def toggle_user(user_id):
    membership = current_membership()
    user_member = CompanyMembership.query.filter_by(company_id=membership.company_id, user_id=user_id).first() if membership else None
    u = user_member.user if user_member else abort(404)
    if u.id == current_user.id:
        flash("You cannot disable your own account.", "error")
        return redirect(url_for("admin"))
    u.active = not u.active
    db.session.commit()
    audit("toggle_user", "user", u.id, f"active={u.active}")
    flash("User status updated.", "success")
    return redirect(url_for("admin"))


@app.post("/admin/users/<int:user_id>/reset")
@admin_required
@company_feature_required("employee_accounts")
def reset_password(user_id):
    membership = current_membership()
    user_member = CompanyMembership.query.filter_by(company_id=membership.company_id, user_id=user_id).first() if membership else None
    u = user_member.user if user_member else abort(404)
    new_password = request.form.get("new_password", "")
    if len(new_password) < 10:
        flash("New password must be at least 10 characters.", "error")
        return redirect(url_for("admin"))
    u.set_password(new_password)
    db.session.commit()
    audit("reset_password", "user", u.id, "Password reset by administrator")
    flash("Password reset.", "success")
    return redirect(url_for("admin"))


@app.post("/admin/flight/<int:flight_id>/delete")
@admin_required
def delete_flight(flight_id):
    f = db.get_or_404(Flight, flight_id)
    filename = f.filename
    flight_id_text = f.flight_id
    db.session.delete(f)
    db.session.commit()
    delete_stored_file(filename)
    audit("delete", "flight", flight_id, f"Deleted {flight_id_text}")
    flash("Flight deleted.", "success")
    return redirect(url_for("admin"))


@app.post("/admin/document/<int:doc_id>/delete")
@admin_required
@company_feature_required("documents")
def delete_document(doc_id):
    d = db.get_or_404(ProjectFile, doc_id)
    filename = d.filename
    db.session.delete(d)
    db.session.commit()
    delete_stored_file(filename)
    audit("delete", "document", doc_id, f"Deleted {d.name}")
    flash("Document deleted.", "success")
    return redirect(url_for("admin"))


# --------------------------- JSON API ---------------------------
# These endpoints let a future React/mobile frontend use the same backend.

@app.get("/legal")
def legal_index():
    return render_template("legal/index.html", legal=legal_details())


@app.get("/legal/<slug>")
def legal_page(slug):
    if slug not in LEGAL_PAGES:
        abort(404)
    return render_template(f"legal/{slug}.html", legal=legal_details(), title=LEGAL_PAGES[slug], slug=slug)


@app.get("/api/health")
def api_health():
    return jsonify({"status": "ok", "service": "construction-drone-portal", "time_utc": now_utc().isoformat()})


@app.get("/api/flights")
@login_required
def api_flights():
    if not company_feature_enabled("flight_scans"):
        abort(403)
    query = Flight.query
    date_value = parse_date(request.args.get("date"))
    project = request.args.get("project", "").strip()[:160]
    direction = request.args.get("direction", "").strip()
    tag = request.args.get("tag", "").strip()[:40]
    q = request.args.get("q", "").strip()[: app.config["MAX_SEARCH_LENGTH"]]
    if date_value:
        query = query.filter(Flight.date == date_value)
    if project:
        query = query.filter(Flight.project == project)
    if direction in DIRECTIONS:
        query = query.filter(Flight.direction == direction)
    if tag:
        query = query.filter(Flight.tags.ilike(f'%"{tag}"%'))
    if q:
        like = f"%{q}%"
        query = query.filter(or_(Flight.flight_id.ilike(like), Flight.title.ilike(like), Flight.description.ilike(like), Flight.area.ilike(like), Flight.tags.ilike(like)))
    rows = query.order_by(Flight.date.desc(), Flight.uploaded_at.desc()).limit(500).all()
    return jsonify({"count": len(rows), "flights": [flight_json(f) for f in rows]})


def flight_json(f):
    return {
        "id": f.id, "flight_id": f.flight_id, "date": f.date.isoformat(), "direction": f.direction,
        "title": f.title, "description": f.description, "project": f.project, "area": f.area,
        "tags": f.tag_list, "notes": f.notes, "drone": f.drone, "pilot": f.pilot, "client": f.client,
        "captured_at": f.captured_at.isoformat() if f.captured_at else None,
        "file_size": f.file_size, "file_size_human": human_size(f.file_size),
        "duration": f.duration, "status": f.status, "view_count": f.view_count,
        "download_count": f.download_count,
        "stream_url": url_for("protected_file", filename=f.filename),
        "download_url": url_for("protected_file", filename=f.filename, download=1),
    }


@app.get("/api/tags")
@login_required
def api_tags():
    features = {key: company_feature_enabled(key) for key in PLAN_FEATURES}
    tags = {}
    if features["flight_scans"]:
        for raw in db.session.query(Flight.tags).all():
            for tag in parse_tags(raw[0]):
                tags[tag.casefold()] = tag
    if features["documents"]:
        for raw in db.session.query(ProjectFile.tags).all():
            for tag in parse_tags(raw[0]):
                tags[tag.casefold()] = tag
    return jsonify(sorted(tags.values(), key=str.casefold))


@app.get("/api/projects")
@login_required
def api_projects():
    features = {key: company_feature_enabled(key) for key in PLAN_FEATURES}
    values = set()
    if features["flight_scans"]:
        values.update(r[0] for r in Flight.query.with_entities(Flight.project).distinct().all() if r[0])
    if features["documents"]:
        values.update(r[0] for r in ProjectFile.query.with_entities(ProjectFile.project).distinct().all() if r[0])
    if features["site_maps"]:
        values.update(r[0] for r in ProjectSiteMap.query.with_entities(ProjectSiteMap.project).distinct().all() if r[0])
    return jsonify(sorted(values, key=str.casefold))


@app.get("/api/stats")
@login_required
def api_stats():
    features = {key: company_feature_enabled(key) for key in PLAN_FEATURES}
    total_flights = Flight.query.count() if features["flight_scans"] else 0
    total_docs = ProjectFile.query.count() if features["documents"] else 0
    total_bytes = sum(db.session.query(func.coalesce(func.sum(model.file_size), 0)).scalar() or 0
                      for model in STORAGE_FILE_MODELS)
    visible_projects = set()
    if features["flight_scans"]:
        visible_projects.update(r[0] for r in Flight.query.with_entities(Flight.project).distinct().all() if r[0])
    if features["documents"]:
        visible_projects.update(r[0] for r in ProjectFile.query.with_entities(ProjectFile.project).distinct().all() if r[0])
    if features["site_maps"]:
        visible_projects.update(r[0] for r in ProjectSiteMap.query.with_entities(ProjectSiteMap.project).distinct().all() if r[0])
    projects = len(visible_projects)
    by_project = {}
    for project, size in db.session.query(Flight.project, func.sum(Flight.file_size)).group_by(Flight.project).all():
        by_project[project or "Unassigned"] = int(size or 0)
    for project, size in db.session.query(ProjectFile.project, func.sum(ProjectFile.file_size)).group_by(ProjectFile.project).all():
        key = project or "Unassigned"
        by_project[key] = by_project.get(key, 0) + int(size or 0)
    for model in (ProjectSiteMap, ProjectPhotoReference):
        for project, size in db.session.query(model.project, func.sum(model.file_size)).group_by(model.project).all():
            key = project or "Unassigned"
            by_project[key] = by_project.get(key, 0) + int(size or 0)
    return jsonify({"flights": total_flights, "documents": total_docs, "storage_bytes": total_bytes,
                    "storage_human": human_size(total_bytes), "storage_by_project": by_project, "projects": projects})


@app.get("/api/audit")
@admin_required
def api_audit():
    try:
        limit = int(request.args.get("limit", 100))
    except (TypeError, ValueError):
        limit = 100
    limit = min(max(limit, 1), 500)
    rows = AuditLog.query.order_by(AuditLog.created_at.desc()).limit(limit).all()
    return jsonify([{
        "id": r.id, "user_id": r.user_id, "action": r.action,
        "resource_type": r.resource_type, "resource_id": r.resource_id,
        "detail": r.detail, "ip_address": r.ip_address, "created_at": r.created_at.isoformat()
    } for r in rows])


@app.errorhandler(400)
def bad_request(error):
    """Form posts from the app return to the page with the reason instead of a bare error page."""
    referrer = request.referrer or ""
    wants_json = (request.is_json or request.headers.get("X-Requested-With") == "XMLHttpRequest"
                  or request.accept_mimetypes.best == "application/json")
    same_site = urlsplit(referrer).netloc == request.host if referrer else False
    if request.method == "POST" and current_user.is_authenticated and same_site and not wants_json:
        flash(getattr(error, "description", None) or "That request could not be completed.", "error")
        return redirect(referrer)
    return error


@app.errorhandler(413)
def too_large(_):
    return "Upload is too large. The server limit is 8 GB.", 413


@app.errorhandler(403)
def forbidden(_):
    return render_template("access_denied.html"), 403


def init_db():
    with app.app_context():
        migrate_sqlite()
        admin_username = os.environ.get("ADMIN_USERNAME", "admin").strip().lower()
        admin_password = os.environ.get("ADMIN_PASSWORD")
        owner = User.query.filter_by(username=admin_username).first()
        if not owner:
            if not admin_password:
                raise RuntimeError("Set ADMIN_PASSWORD before initializing the administrator account.")
            owner = User(username=admin_username, name="Project Administrator", is_admin=True, platform_owner=True)
            owner.set_password(admin_password)
            db.session.add(owner)
            db.session.commit()
            print(f"Created administrator account: {admin_username}")
        elif not owner.platform_owner:
            owner.platform_owner = True
            db.session.commit()
        defaults = [
            ("Basic", "Core construction project workspace; limits and price set by the Platform Owner.", False),
            ("Enterprise", "Custom scope and pricing, reviewed by the Platform Owner.", True),
        ]
        for name, description, custom in defaults:
            if not SubscriptionPlan.query.filter_by(name=name).first():
                db.session.add(SubscriptionPlan(name=name, description=description, custom_pricing=custom,
                                                active=True, storage_limit_bytes=0))
        db.session.commit()
        apply_basic_plan_defaults()


@app.cli.command("reset-platform-owner")
def reset_platform_owner_command():
    """Recover the existing owner only after an explicit hosting-console request."""
    if os.environ.get("OWNER_CREDENTIAL_RESET", "") != "1":
        print("Owner recovery not requested; no account changed.")
        return
    username = os.environ.get("ADMIN_USERNAME", "").strip().lower()
    password = os.environ.get("ADMIN_PASSWORD", "")
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{2,79}", username):
        raise click.ClickException("Choose an owner username of 3-80 letters, numbers, dots, underscores or hyphens.")
    if len(password) < 12 or password.isspace():
        raise click.ClickException("Enter a new owner password of at least 12 characters in the hosting console.")
    owners = User.query.filter_by(platform_owner=True).all()
    if len(owners) != 1:
        raise click.ClickException("Recovery requires exactly one existing platform owner; no accounts changed.")
    owner = owners[0]
    collision = User.query.filter(or_(User.username == username, User.email == username), User.id != owner.id).first()
    if collision:
        raise click.ClickException("That username belongs to another user; no accounts changed.")
    if owner.username == username and owner.check_password(password) and owner.active and owner.is_admin:
        print("Owner credentials already match; no account changed.")
        return
    owner.username = username
    owner.set_password(password)
    owner.active = True
    owner.is_admin = True
    EmailActionToken.query.filter_by(user_id=owner.id, purpose="reset_password", used_at=None).update(
        {"used_at": now_utc()}, synchronize_session=False)
    db.session.commit()
    print("Existing platform owner credentials updated. Remove OWNER_CREDENTIAL_RESET after verifying sign-in.")


@app.cli.command("init-db")
def init_db_command():
    """Apply additive compatibility migrations and create initial local defaults."""
    if db.engine.dialect.name != "postgresql":
        init_db()
        print("Database initialization complete.")
        return
    # A waiting ALTER TABLE queues every later query on that table behind it, so
    # live requests stall for as long as a migration waits. Keep each wait short
    # and retry: every migration step is idempotent and commits as it goes.
    @event.listens_for(db.engine, "connect")
    def _migration_lock_timeout(dbapi_connection, _record):
        cursor = dbapi_connection.cursor()
        cursor.execute("SET lock_timeout = '5s'")
        cursor.close()
        dbapi_connection.commit()  # keep the setting even if a later transaction rolls back
    db.engine.dispose()
    attempts = 12
    for attempt in range(1, attempts + 1):
        try:
            init_db()
            break
        except OperationalError as exc:
            if "lock timeout" not in str(exc).lower() or attempt == attempts:
                raise
            db.session.rollback()
            db.session.remove()
            print(f"Database busy (attempt {attempt}/{attempts}); retrying migrations shortly.")
            time.sleep(min(30, 2 * attempt))
    print("Database initialization complete.")


PUBLIC_DEMO_ROUTES = (
    # (name, label, route direction, flight direction code, asset stem, points as image fractions x,y)
    # Kept near the middle of the image: the viewer fills the map with it, trimming its edges (top/bottom on
    # wide screens, left/right on phones), so each route starts where every screen can see it.
    ("North elevation sweep", "N1", "West → East", "W-E", "north",
     [(0.36, 0.3), (0.52, 0.27), (0.68, 0.29), (0.86, 0.32)]),
    ("West–east site pass", "W2", "West → East", "W-E", "westeast",
     [(0.34, 0.56), (0.48, 0.5), (0.62, 0.58), (0.76, 0.51), (0.9, 0.55)]),
    ("Overhead progress orbit", "O3", "Custom path", "Custom", "overhead",
     [(0.38, 0.38), (0.64, 0.38), (0.7, 0.66), (0.42, 0.7), (0.33, 0.52), (0.38, 0.38)]),
)
PUBLIC_DEMO_DATES = (date(2026, 11, 6), date(2026, 11, 13), date(2026, 11, 20))
PUBLIC_DEMO_BOUNDS = ((40.27314, -76.88930), (40.27566, -76.88490))  # south-west, north-east
PUBLIC_DEMO_UTILITIES = (  # (type, label, points as image fractions x,y)
    ("electric", "Primary 13.2 kV · underground", [(0.04, 0.12), (0.62, 0.12), (0.96, 0.18), (0.96, 0.9)]),
    ("water", "Water main · 8\" DI", [(0.02, 0.74), (0.3, 0.74), (0.3, 0.86), (0.98, 0.86)]),
    ("sewer", "Sanitary sewer · 10\" PVC", [(0.08, 0.94), (0.55, 0.94), (0.98, 0.97)]),
    ("gas", "Gas service · 2\" PE", [(0.07, 0.04), (0.07, 0.45), (0.2, 0.52)]),
    ("telecom", "Fibre / telecom duct", [(0.25, 0.22), (0.92, 0.22)]),
    ("storm", "Storm drain · 12\" RCP", [(0.16, 0.15), (0.16, 0.9)]),
)


def _public_demo_asset(source, name, workdir):
    """Copy a demo asset from a local directory or an https base URL into workdir."""
    target = Path(workdir) / name
    if source.startswith("https://"):
        with urlopen(URLRequest(f"{source.rstrip('/')}/{name}", headers={"User-Agent": "CaptureIV-demo-seed"}),
                     timeout=60) as response, open(target, "wb") as handle:
            handle.write(response.read())
    else:
        target.write_bytes((Path(source) / name).read_bytes())
    return target


def _store_public_demo_file(company_id, path, original):
    """Store a seed file the same way uploads are stored (private R2 when configured)."""
    filename = unique_filename(original)
    destination = UPLOAD_DIR / filename
    destination.write_bytes(Path(path).read_bytes())
    try:
        size, checksum = destination.stat().st_size, sha256_file(destination)
        if cloud_storage_enabled():
            object_key = f"companies/{company_id}/{filename}"
            R2Storage().upload_file(destination, object_key,
                                    mimetypes.guess_type(original)[0] or "application/octet-stream")
            destination.unlink(missing_ok=True)
            filename = R2_FILENAME_PREFIX + object_key
    except Exception:
        destination.unlink(missing_ok=True)
        raise
    return filename, size, checksum


@app.cli.command("seed-public-demo")
@click.option("--source", required=True, help="Directory or https base URL holding demo-site.jpg and demo-<route>-<n>.mp4")
@click.option("--reset", is_flag=True, help="Replace the existing live-demo content (the demo stays online until the swap).")
def seed_public_demo(source, reset):
    """Create or refresh the public live-demo project behind /demo. Never touches other companies."""
    import tempfile
    company = public_demo_company()
    named = Company.query.filter_by(name=PUBLIC_DEMO_COMPANY).all()
    if not company and named:
        raise click.ClickException("A company that isn't the seeded live demo already uses its name; nothing changed.")
    if company and not reset:
        click.echo("Live demo already exists; use --reset to refresh it.")
        return
    with tempfile.TemporaryDirectory() as workdir:
        # 1. Fetch every asset before touching the database or storage.
        site = _public_demo_asset(source, "demo-site.jpg", workdir)
        clips = {(number, stem): _public_demo_asset(source, f"demo-{stem}-{number}.mp4", workdir)
                 for number in range(1, len(PUBLIC_DEMO_DATES) + 1) for *_, stem, _ in PUBLIC_DEMO_ROUTES}
        stored = []
        old_files = []
        try:
            if not company:
                plan = SubscriptionPlan.query.filter_by(name="Demo - Non-billable").first()
                if not plan:
                    plan = SubscriptionPlan(name="Demo - Non-billable", monthly_amount_cents=0, project_limit=1,
                                            employee_limit=2, storage_limit_bytes=1024 ** 3, active=False,
                                            custom_pricing=True,
                                            description="Private demonstration workspace. No Stripe customer, subscription, or payment is created.",
                                            features_json=json.dumps(list(DEFAULT_PLAN_FEATURES), separators=(",", ":")))
                    db.session.add(plan)
                    db.session.flush()
                company = Company(name=PUBLIC_DEMO_COMPANY, status="active", is_demo=True,
                                  storage_limit_bytes=1024 ** 3, project_limit=1, employee_limit=2)
                db.session.add(company)
                db.session.flush()
                db.session.add(CompanySubscription(company_id=company.id, plan_id=plan.id, status="trialing",
                                                   billing_interval="monthly", current_period_start=now_utc()))
                owner = User.query.filter_by(username=PUBLIC_DEMO_OWNER_EMAIL).first()
                if owner:
                    raise click.ClickException("The live-demo account belongs to another company; nothing changed.")
                owner = User(username=PUBLIC_DEMO_OWNER_EMAIL, email=PUBLIC_DEMO_OWNER_EMAIL,
                             name="Capture IV demo team", email_verified=False, active=False)
                owner.set_password(secrets.token_urlsafe(40))  # never used: the account can't sign in
                db.session.add(owner)
                db.session.flush()
                db.session.add(CompanyMembership(company_id=company.id, user_id=owner.id,
                                                 role="company_admin", status="disabled"))
            owner = User.query.filter_by(username=PUBLIC_DEMO_OWNER_EMAIL).one()
            # 2. Rows to replace, collected before the new ones are added.
            replaced = [row for model in (ProjectFlightPath, Flight, ProjectSiteMap, ProjectSiteSetup, ProjectUtilityLine)
                        for row in model.query.filter_by(company_id=company.id).all()]
            old_files = [row.filename for row in replaced if getattr(row, "filename", None)]
            for row in replaced:
                db.session.delete(row)
            db.session.flush()
            # 3. Store the new files and add the new rows.
            (south, west), (north, east) = PUBLIC_DEMO_BOUNDS
            to_latlng = lambda x, y: [round(north - y * (north - south), 6), round(west + x * (east - west), 6)]
            filename, size, _ = _store_public_demo_file(company.id, site, "riverside-commons-site.jpg")
            stored.append(filename)
            db.session.add(ProjectSiteMap(company_id=company.id, project=PUBLIC_DEMO_PROJECT, filename=filename,
                                          original_filename="riverside-commons-site.jpg", file_size=size))
            db.session.add(ProjectSiteSetup(company_id=company.id, project=PUBLIC_DEMO_PROJECT, module="image",
                                            center_lat=(north + south) / 2, center_lng=(east + west) / 2, zoom=17,
                                            locked=True, image_bounds_json=json.dumps([[south, west], [north, east]])))
            for number, flown in enumerate(PUBLIC_DEMO_DATES, start=1):
                for name, label, route_direction, code, stem, points in PUBLIC_DEMO_ROUTES:
                    original = f"{stem}-{flown:%Y%m%d}.mp4"
                    filename, size, checksum = _store_public_demo_file(company.id, clips[(number, stem)], original)
                    stored.append(filename)
                    flight = Flight(company_id=company.id, flight_id=f"DEMO-{flown:%Y%m%d}-{label}", date=flown,
                                    direction=code, title=name, filename=filename, original_filename=original,
                                    file_size=size, uploaded_by=owner.id, project=PUBLIC_DEMO_PROJECT,
                                    area="Riverside Commons", tags=json.dumps(["Sample"]),
                                    checksum_sha256=checksum, status="ready", duration="0:20")
                    db.session.add(flight)
                    db.session.flush()
                    db.session.add(ProjectFlightPath(company_id=company.id, project=PUBLIC_DEMO_PROJECT, date=flown,
                                                     name=name, label=label, direction=route_direction,
                                                     points=json.dumps([to_latlng(x, y) for x, y in points]),
                                                     flight_id=flight.id))
            for kind, label, points in PUBLIC_DEMO_UTILITIES:
                db.session.add(ProjectUtilityLine(company_id=company.id, project=PUBLIC_DEMO_PROJECT, utility_type=kind,
                                                  label=label, points=json.dumps([to_latlng(x, y) for x, y in points])))
            # The share keeps its link and code across refreshes.
            access = ProjectAccess.query.filter_by(company_id=company.id, project=PUBLIC_DEMO_PROJECT).first()
            if not access:
                code = next((c for c in ("DEMO", *(secrets.token_hex(2).upper() for _ in range(50)))
                             if not ProjectAccess.query.filter_by(code=c).first()), None)
                if not code:
                    raise click.ClickException("Could not allocate a code for the live demo.")
                access = ProjectAccess(company_id=company.id, project=PUBLIC_DEMO_PROJECT, code=code,
                                       share_token=secrets.token_urlsafe(32))
                db.session.add(access)
            access.access_keyword, access.access_mode = access.access_keyword or secrets.token_urlsafe(18), "code"
            access.allow_overview, access.allow_media, access.allow_documents = False, True, False
            access.allow_flight_scans, access.allow_walkthrough = True, False
            access.expires_at, access.revoked_at, access.code_attempts = None, None, 0
            # 4. One commit swaps old content for new; the demo is never half-built.
            db.session.commit()
        except BaseException:
            db.session.rollback()
            for filename in stored:
                try:
                    delete_stored_file(filename)
                except Exception:
                    app.logger.exception("Could not remove a live-demo file after a failed seed")
            raise
    for filename in old_files:
        try:
            delete_stored_file(filename)
        except Exception:
            app.logger.exception("Could not remove a replaced live-demo file")
    click.echo(f"Live demo ready: {len(PUBLIC_DEMO_DATES) * len(PUBLIC_DEMO_ROUTES)} flights. "
               f"Open {(app.config.get('PUBLIC_APP_URL') or '').rstrip('/')}/demo")


@app.cli.command("configure-basic-billing")
@click.option("--monthly-price-id", envvar="BASIC_MONTHLY_PRICE_ID", required=True)
@click.option("--annual-price-id", envvar="BASIC_ANNUAL_PRICE_ID", required=True)
def configure_basic_billing(monthly_price_id, annual_price_id):
    """Validate the approved Stripe prices before configuring a fresh Basic plan."""
    plan = SubscriptionPlan.query.filter_by(name="Basic", custom_pricing=False).first()
    if not plan:
        raise click.ClickException("Initialize the database and Basic plan first.")
    expected_mode = app.config.get("APP_ENV") == "production"
    for price_id, interval, amount in ((monthly_price_id, "month", 39900),
                                       (annual_price_id, "year", BASIC_ANNUAL_PRICE_CENTS)):
        if not re.fullmatch(r"price_[A-Za-z0-9]+", price_id):
            raise click.ClickException("Invalid Stripe Price ID; no plan settings changed.")
        try:
            price = stripe_request("GET", "prices/" + price_id)
        except Exception as exc:
            raise click.ClickException("Stripe prices could not be verified; no plan settings changed.") from exc
        recurring = price.get("recurring") or {}
        if (price.get("id") != price_id or price.get("active") is not True
                or price.get("livemode") is not expected_mode or price.get("currency") != "usd"
                or price.get("unit_amount") != amount or recurring.get("interval") != interval
                or recurring.get("interval_count") != 1):
            raise click.ClickException("Stripe price differs from approved Basic billing; no plan settings changed.")
    if ((plan.stripe_monthly_price_id and plan.stripe_monthly_price_id != monthly_price_id)
            or (plan.stripe_annual_price_id and plan.stripe_annual_price_id != annual_price_id)):
        raise click.ClickException("Existing Basic prices differ; review owner settings before changing them.")
    plan.stripe_monthly_price_id = monthly_price_id
    plan.stripe_annual_price_id = annual_price_id
    plan.monthly_amount_cents = 39900
    plan.annual_amount_cents = BASIC_ANNUAL_PRICE_CENTS
    db.session.commit()
    print("Approved Basic monthly and annual prices verified and configured.")


# The site walkthrough viewer lives in its own module and is granted per company.
from walkthrough import create_walkthrough_blueprint  # noqa: E402
app.register_blueprint(create_walkthrough_blueprint(sys.modules[__name__]))
from media_library import create_media_library_blueprint  # noqa: E402
app.register_blueprint(create_media_library_blueprint(sys.modules[__name__]))
from project_scans import create_project_scans_blueprint  # noqa: E402
project_scans_blueprint = create_project_scans_blueprint(sys.modules[__name__])
app.register_blueprint(project_scans_blueprint)
from media_library import ViewerSessionInterface  # noqa: E402
# The public viewer host gets its own session cookie (name and signing salt), so a
# viewer session can never be presented to the platform or the other way round.
app.session_interface = ViewerSessionInterface()


if __name__ == "__main__":
    init_db()
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=False)

