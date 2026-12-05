"""The StarStream web application.

One process serves the dashboard and owns the hardware: the GPS reader, the SDR
scheduler and the data updates run as background threads next to the web
server, so every page and button talks to the same objects that control the
receiver.

Start it with `make start` (systemd) or, for development, `python web.py`.
"""
import gzip
import hmac
import ipaddress
import mimetypes
import os
import secrets
import shutil
import signal
import threading
import time
from datetime import timedelta

from dotenv import load_dotenv
from flask import Flask, Response, abort, jsonify, redirect, render_template, request, send_from_directory, session
from flask.sessions import SecureCookieSessionInterface

import calculations
import catalog
import controls
import events
import mailer
import settings
import status
import tracker
from station import station

load_dotenv(os.path.join(settings.BASE_DIR, ".env"))

HOST = os.environ.get("STARSTREAM_HOST", "0.0.0.0")
PUBLIC_STATIC = ("css/", "js/", "vendor/", "img/")  # everything else under /static needs a login
COMPRESSIBLE = (".js", ".css", ".geojson", ".json", ".svg", ".txt")
PASS_CATEGORIES = ("stations", "weather")           # satellites listed under "Upcoming passes"
PASSES_MAX_AGE_SECONDS = 600
REFRESH_SECONDS = 300
THUMB_SIZE = 640

NAV = [
	{"id": "dashboard", "url": "/", "label": "Dashboard", "short": "Home", "icon": "globe"},
	{"id": "satellites", "url": "/satellites", "label": "Satellites", "icon": "satellite"},
	{"id": "radio", "url": "/radio", "label": "Radio", "icon": "radio"},
	{"id": "weather", "url": "/weather", "label": "Weather", "icon": "cloud"},
	{"id": "recordings", "url": "/recordings", "label": "Recordings", "short": "Records", "icon": "list"},
	{"id": "sstv", "url": "/sstv", "label": "SSTV Events", "short": "SSTV", "icon": "image"},
	{"id": "settings", "url": "/settings", "label": "Settings", "icon": "gear"},
]

class SessionInterface(SecureCookieSessionInterface):
	"""Signed-cookie sessions with two additions for StarStream."""

	def open_session(self, app, request):
		# Load the signing key before the cookie is read. It changes when the password
		# changes (also from `make configure`), which signs every browser out.
		refresh_secret_key()
		return super().open_session(app, request)

	def get_cookie_secure(self, app):
		# Mark the cookie "Secure" when the page was reached over HTTPS (through the tunnel).
		return request.is_secure or request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip() == "https"

app = Flask(__name__, static_folder=None)
app.session_interface = SessionInterface()
app.config.update(
	SESSION_COOKIE_NAME="starstream_session",
	SESSION_COOKIE_HTTPONLY=True,
	SESSION_COOKIE_SAMESITE="Lax",
	PERMANENT_SESSION_LIFETIME=timedelta(days=30),
	MAX_CONTENT_LENGTH=256 * 1024,
)
app.json.sort_keys = False

scheduler = tracker.Scheduler(station)

# ---------------------------------------------------------------------------
# Access control
# ---------------------------------------------------------------------------

LOGIN_WINDOW_SECONDS = 300
LOGIN_ATTEMPTS = 5          # failed logins allowed per client in the window
LOGIN_ATTEMPTS_TOTAL = 30   # ...and from everyone together
_login_failures = {}
_login_lock = threading.Lock()
_secret = {"mtime": None}

def refresh_secret_key():
	"""Load the cookie-signing key from data/auth.json when that file has changed."""
	try:
		mtime = os.path.getmtime(settings.AUTH_FILE)
	except OSError:
		mtime = 0
	if _secret["mtime"] != mtime or not app.secret_key:
		app.secret_key = settings.secret_key()  # creates the key on first use
		_secret["mtime"] = os.path.getmtime(settings.AUTH_FILE)

# How the web server treats the "X-Forwarded-..." headers that ngrok adds to every request it
# passes on. Only a connection from this machine (where the ngrok program runs) may supply them;
# from anyone else they are thrown away, so a visitor cannot pretend to be somewhere else.
# For a tunnel request the server then reports the real visitor's address instead of 127.0.0.1.
SERVER_OPTIONS = {
	"trusted_proxy": "127.0.0.1",
	"trusted_proxy_count": 1,
	"trusted_proxy_headers": {"x-forwarded-for", "x-forwarded-proto"},
	"clear_untrusted_proxy_headers": True,
}
NGROK_HOSTS = (".ngrok-free.app", ".ngrok-free.dev", ".ngrok.app", ".ngrok.dev", ".ngrok.io")

def client_is_local():
	"""True for a browser on the local network talking to StarStream directly (not through the tunnel)."""
	if any(header in request.headers for header in ("X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto", "Forwarded", "X-Real-Ip")):
		return False
	# A second, independent check: a request addressed to the tunnel's public name is not local.
	host = request.host.split(":")[0].lower()
	reserved = os.getenv("NGROK_DOMAIN", "").strip().lower()
	if host.endswith(NGROK_HOSTS) or (reserved and host == reserved):
		return False
	try:
		address = ipaddress.ip_address(request.remote_addr or "")
	except ValueError:
		return False
	if address.version == 6 and address.ipv4_mapped:
		address = address.ipv4_mapped
	return address.is_loopback or address.is_private or address.is_link_local

def client_key():
	"""The visitor's address, used to count failed logins. For tunnel visitors the server has already replaced 127.0.0.1 with their real address."""
	return request.remote_addr or "unknown"

def login_blocked():
	now = time.time()
	with _login_lock:
		for key in list(_login_failures):
			_login_failures[key] = [moment for moment in _login_failures[key] if now - moment < LOGIN_WINDOW_SECONDS]
			if not _login_failures[key]:
				del _login_failures[key]
		total = sum(len(moments) for moments in _login_failures.values())
		return len(_login_failures.get(client_key(), [])) >= LOGIN_ATTEMPTS or total >= LOGIN_ATTEMPTS_TOTAL

def record_login_failure():
	with _login_lock:
		_login_failures.setdefault(client_key(), []).append(time.time())
	settings.log_event(f"Failed login attempt from {client_key()}.")

def csrf_token():
	if "csrf" not in session:
		session["csrf"] = secrets.token_hex(16)
	return session["csrf"]

def has_internal_token():
	"""The notify service identifies itself with a token from data/auth.json; only accepted from this machine."""
	supplied = request.headers.get("X-StarStream-Token", "")
	if not supplied or not client_is_local():
		return False
	try:
		loopback = ipaddress.ip_address(request.remote_addr or "").is_loopback
	except ValueError:
		return False
	return loopback and hmac.compare_digest(supplied, settings.internal_token())

def wants_json():
	return request.path.startswith("/api/")

@app.before_request
def guard():
	endpoint = request.endpoint
	if endpoint in ("healthz", "login", "setup"):
		return check_csrf() if request.method == "POST" else None
	if endpoint == "static" and (request.view_args or {}).get("filename", "").startswith(PUBLIC_STATIC):
		return None
	if endpoint == "api_status" and has_internal_token():
		return None
	if not session.get("auth") or not settings.password_is_set():
		if wants_json() or endpoint in ("static", "thumbnail"):
			return jsonify(error="Sign in to continue.", login=True), 401
		return redirect("/login")
	if request.method not in ("GET", "HEAD", "OPTIONS"):
		return check_csrf()
	return None

def check_csrf():
	expected = session.get("csrf")
	supplied = request.headers.get("X-CSRF-Token") or request.form.get("csrf_token", "")
	if not expected or not hmac.compare_digest(str(supplied), expected):
		if wants_json():
			return jsonify(error="This page is out of date. Reload it and try again."), 403
		return render_template("login.html", mode="login" if settings.password_is_set() else "setup", error="The form expired. Please try again.",
			csrf=csrf_token(), min_length=settings.MIN_PASSWORD_LENGTH, **page_context("login")), 403
	return None

@app.after_request
def finish(response):
	response.headers.setdefault("X-Content-Type-Options", "nosniff")
	response.headers.setdefault("X-Frame-Options", "DENY")
	response.headers.setdefault("Referrer-Policy", "same-origin")
	response.headers.setdefault("Content-Security-Policy",
		"default-src 'self'; img-src 'self' data: blob: https://*.basemaps.cartocdn.com; style-src 'self' 'unsafe-inline'; "
		"script-src 'self'; connect-src 'self'; media-src 'self' blob:; object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'")
	if "Cache-Control" not in response.headers:
		response.headers["Cache-Control"] = "no-store"
	# Compress JSON and HTML: it makes the catalog about five times smaller over the tunnel.
	if (not response.direct_passthrough and response.status_code == 200 and "Content-Encoding" not in response.headers
			and response.mimetype in ("application/json", "text/html") and "gzip" in request.headers.get("Accept-Encoding", "")):
		body = response.get_data()
		if len(body) > 1024:
			response.set_data(gzip.compress(body, 5))
			response.headers["Content-Encoding"] = "gzip"
			response.headers["Vary"] = "Accept-Encoding"
	return response

@app.errorhandler(404)
def not_found(_error):
	if wants_json():
		return jsonify(error="Not found."), 404
	return render_template("message.html", title="Page not found", message="That page does not exist.", **page_context("")), 404

@app.errorhandler(413)
def too_large(_error):
	return jsonify(error="That request is too large."), 413

@app.errorhandler(Exception)
def unexpected(error):
	from werkzeug.exceptions import HTTPException
	if isinstance(error, HTTPException):
		return (jsonify(error=error.description), error.code) if wants_json() else error
	settings.log_event(f"Web error on {request.path}: {error.__class__.__name__}: {error}")
	if wants_json():
		return jsonify(error=f"Something went wrong: {error.__class__.__name__}. Details are in the log."), 500
	return render_template("message.html", title="Something went wrong", message="The error was written to the log (Settings > System).", **page_context("")), 500

def json_body():
	data = request.get_json(silent=True)
	if not isinstance(data, dict):
		abort(400, description="Expected a JSON object.")
	return data

def validation_failed(error):
	return jsonify(error="Please check the highlighted fields.", errors=error.errors), 400

# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------

def asset_version():
	"""Changes whenever a stylesheet or script changes, so browsers never use stale copies."""
	newest = 0
	for folder in ("css", "js"):
		directory = os.path.join(settings.STATIC_DIR, folder)
		for name in os.listdir(directory) if os.path.isdir(directory) else []:
			newest = max(newest, int(os.path.getmtime(os.path.join(directory, name))))
	return format(newest, "x")

def page_context(page):
	return {
		"page": page,
		"nav": NAV,
		"station_name": settings.load_settings()["station"]["name"],
		"asset": asset_version(),
		"signed_in": bool(session.get("auth")),
	}

def render_page(page, title):
	return render_template(page + ".html", title=title, csrf=csrf_token(), **page_context(page))

@app.route("/")
def dashboard():
	return render_page("dashboard", "Dashboard")

@app.route("/satellites")
def satellites_page():
	return render_page("satellites", "Satellites")

@app.route("/radio")
def radio_page():
	return render_page("radio", "Radio")

@app.route("/weather")
def weather_page():
	return render_page("weather", "Weather")

@app.route("/recordings")
def recordings_page():
	return render_page("recordings", "Recordings")

@app.route("/sstv")
def sstv_page():
	return render_page("sstv", "SSTV Events")

@app.route("/settings")
def settings_page():
	return render_page("settings", "Settings")

# Addresses used by the original interface.
@app.route("/controls")
def legacy_controls():
	return redirect("/radio")

@app.route("/logs")
def legacy_logs():
	return redirect("/settings#system")

@app.route("/healthz")
def healthz():
	"""Liveness check for the tunnel service. Deliberately says nothing about the station."""
	return jsonify(ok=True)

def login_page(error=None, code=200):
	if settings.password_is_set():
		mode = "login"
	else:
		mode = "setup" if client_is_local() else "locked"
	return render_template("login.html", mode=mode, error=error, csrf=csrf_token(), min_length=settings.MIN_PASSWORD_LENGTH, **page_context("login")), code

def sign_in():
	session.clear()
	session["auth"] = True
	session["csrf"] = secrets.token_hex(16)
	session.permanent = True

@app.route("/login", methods=["GET", "POST"])
def login():
	if request.method == "GET":
		if session.get("auth") and settings.password_is_set():
			return redirect("/")
		return login_page()
	if not settings.password_is_set():
		return login_page()
	if login_blocked():
		return login_page("Too many failed attempts. Wait a few minutes and try again.", 429)
	if not settings.check_password(request.form.get("password", "")):
		record_login_failure()
		return login_page("That password is not correct.", 401)
	sign_in()
	return redirect("/")

@app.route("/setup", methods=["POST"])
def setup():
	"""First start: choose the dashboard password. Only possible from the local network, and only once."""
	if settings.password_is_set() or not client_is_local():
		return redirect("/login")
	password = request.form.get("password", "")
	if password != request.form.get("confirm", ""):
		return login_page("The two passwords do not match.", 400)
	try:
		settings.set_password(password)
	except settings.ValidationError as error:
		return login_page("The password " + error.errors["password"] + ".", 400)
	refresh_secret_key()
	sign_in()
	settings.log_event("Dashboard password set.")
	return redirect("/")

@app.route("/logout", methods=["POST"])
def logout():
	session.clear()
	return redirect("/login")

# ---------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------

_gzip_cache = {}

def media_root(filename):
	"""Map /static/recordings and /static/images URLs onto media/ (or STARSTREAM_*_DIR overrides)."""
	folder, _, rest = filename.partition("/")
	if folder == "recordings":
		return settings.RECORDINGS_DIR, rest
	if folder == "images":
		return settings.IMAGES_DIR, rest
	return settings.STATIC_DIR, filename

@app.route("/static/<path:filename>", endpoint="static")
def static_files(filename):
	directory, name = media_root(filename)
	public = filename.startswith(PUBLIC_STATIC)
	cache = "public, max-age=604800" if public and request.args.get("v") else ("public, max-age=3600" if public else "private, max-age=3600")
	path = os.path.join(directory, name)
	if public and name.endswith(COMPRESSIBLE) and "gzip" in request.headers.get("Accept-Encoding", "") and ".." not in name.split("/") and os.path.isfile(path):
		stat = os.stat(path)
		etag = f'"{stat.st_mtime_ns:x}-{stat.st_size:x}-gz"'
		if request.headers.get("If-None-Match") == etag:
			return Response(status=304, headers={"ETag": etag, "Cache-Control": cache})
		if _gzip_cache.get(path, (None,))[0] != etag:
			with open(path, "rb") as file:
				_gzip_cache[path] = (etag, gzip.compress(file.read(), 6))
		kind = "application/geo+json" if name.endswith(".geojson") else (mimetypes.guess_type(name)[0] or "application/octet-stream")
		return Response(_gzip_cache[path][1], mimetype=kind, headers={"Content-Encoding": "gzip", "Vary": "Accept-Encoding", "ETag": etag, "Cache-Control": cache})
	response = send_from_directory(directory, name, conditional=True, as_attachment=request.args.get("download") == "1")
	response.headers["Cache-Control"] = cache
	return response

@app.route("/thumb/<path:filename>")
def thumbnail(filename):
	"""A small JPEG preview of an image product, made on first use and then kept on disk."""
	if not filename.startswith("images/") or not filename.lower().endswith((".png", ".jpg", ".jpeg")):
		abort(404)
	source = controls._media_path(filename)
	if source is None or not os.path.isfile(source):
		abort(404)
	target = controls.thumb_path(filename)
	if not os.path.isfile(target) or os.path.getmtime(target) < os.path.getmtime(source):
		from PIL import Image
		Image.MAX_IMAGE_PIXELS = 300_000_000  # weather images are large but come from our own decoder
		os.makedirs(os.path.dirname(target), exist_ok=True)
		with Image.open(source) as image:
			image.draft("RGB", (THUMB_SIZE, THUMB_SIZE))
			image.thumbnail((THUMB_SIZE, THUMB_SIZE))
			image.convert("RGB").save(target + ".tmp", "JPEG", quality=80)
		os.replace(target + ".tmp", target)
	response = send_from_directory(os.path.dirname(target), os.path.basename(target), conditional=True)
	response.headers["Cache-Control"] = "private, max-age=86400"
	return response

# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------

def tools():
	"""Which helper programs are installed."""
	return {
		"rtl_fm": shutil.which(controls.RTL_FM) is not None,
		"sox": shutil.which(controls.SOX) is not None,
		"multimon_ng": shutil.which(controls.MULTIMON) is not None,
		"satdump": not settings.satdump_problem(),
		"satdump_note": settings.satdump_problem(),  # why not, in words, for the pages to show
		"noaa_apt": bool(controls.NOAA_APT) and os.path.isfile(controls.NOAA_APT),
	}

def build_status():
	snapshot = scheduler.snapshot()
	devices = status.sdr()
	summary = catalog.summary()
	event_list = events.list_events()
	station_status = station.status()
	station_status["name"] = settings.load_settings()["station"]["name"]
	system = dict(status.system())
	hostname = system["hostname"]
	system["local_url"] = f"http://{hostname if '.' in hostname else hostname + '.local'}:{settings.PORT}"
	return {
		"time": time.time(),
		"station": station_status,
		"sdr": {
			"detected": None if devices is None else bool(devices),
			"devices": devices or [],
			"owner": snapshot["owner"],
			"busy": snapshot["busy"],
			"tools": tools(),
		},
		"current": snapshot["current"],
		"processing": snapshot["processing"],
		"queued": snapshot["queued"],
		"next": snapshot["next"],
		"warnings": snapshot["warnings"],
		"tunnel": status.tunnel(),
		"internet": status.internet_reachable(),
		"system": system,
		"services": status.services(),
		"catalog": {key: summary[key] for key in ("fetched", "age_days", "stale", "empty", "errors")},
		"events": {
			"active": sum(1 for event in event_list["current"] if event["state"] == "active"),
			"upcoming": sum(1 for event in event_list["current"] if event["state"] == "upcoming"),
		},
		"version": status.version(),
	}

@app.route("/api/status")
def api_status():
	return jsonify(build_status())

@app.route("/api/schedule")
def api_schedule():
	return jsonify(scheduler.snapshot())

@app.route("/api/logs")
def api_logs():
	try:
		count = min(max(int(request.args.get("lines", 200)), 1), 1000)
	except ValueError:
		count = 200
	lines = []
	try:
		with open(settings.OUTPUT_LOG, errors="replace") as file:
			lines = file.read().splitlines()[-count:]
	except OSError:
		pass
	return jsonify(lines=lines)

# ---------------------------------------------------------------------------
# Satellites and passes
# ---------------------------------------------------------------------------

_passes = {"key": None, "computed": 0, "passes": []}
_passes_lock = threading.Lock()

def describe_pass(found, satellite):
	return {
		"norad": satellite["norad"], "satellite": satellite["name"], "category": satellite["category"],
		"aos": found["aos"], "los": found["los"], "tca": found["tca"], "max_elevation": found["max_elevation"],
		"aos_azimuth": found["aos_azimuth"], "los_azimuth": found["los_azimuth"], "duration": found["duration"],
		"partial": found["partial"], "quality": events.pass_quality(found["max_elevation"]),
	}

def passes_for(norad, start, end, min_elevation, location=None):
	"""Predicted passes of one satellite over the station, or [] when they cannot be computed."""
	location = location or station.location()
	entry = catalog.get(norad)
	satellite = catalog.skyfield_satellite(norad)
	if location["lat"] is None or entry is None or satellite is None:
		return []
	if calculations.element_age_days(satellite, start) > catalog.UNUSABLE_AFTER_DAYS:
		return []
	try:
		found = calculations.find_passes(satellite, location["lat"], location["lon"], location["alt_m"], start, end, min_elevation)
	except Exception:
		return []
	return [describe_pass(item, entry) for item in found]

def upcoming_passes():
	"""Passes of the stations, weather satellites and recording targets for the look-ahead period (cached)."""
	config = settings.load_settings()["tracking"]
	location = station.location()
	loaded = catalog.load_catalog()
	if location["lat"] is None:
		return []
	key = (round(location["lat"], 2), round(location["lon"], 2), loaded["key"], config["pass_min_elevation"], config["lookahead_hours"])
	with _passes_lock:
		now = time.time()
		if _passes["key"] == key and now - _passes["computed"] < PASSES_MAX_AGE_SECONDS:
			return [item for item in _passes["passes"] if item["los"] > now]
		wanted = {satellite["norad"] for satellite in loaded["satellites"] if satellite["category"] in PASS_CATEGORIES}
		wanted |= {profile["satellite_norad"] for profile in settings.load_profiles() if profile["satellite_norad"] and profile["enabled"]}
		found = []
		for norad in wanted:
			found += passes_for(norad, now, now + config["lookahead_hours"] * 3600, config["pass_min_elevation"], location)
		found.sort(key=lambda item: item["aos"])
		_passes.update(key=key, computed=now, passes=found)
		return found

@app.route("/api/catalog")
def api_catalog():
	loaded = catalog.load_catalog()
	counts = catalog.transmitter_counts()
	targets = {profile["satellite_norad"] for profile in settings.load_profiles() if profile["satellite_norad"]}
	response = jsonify(
		satellites=[{
			"norad": satellite["norad"], "name": satellite["name"], "category": satellite["category"], "intl_id": satellite["intl_id"],
			"docked": satellite["docked"], "transmitters": counts.get(satellite["norad"], 0), "profile": satellite["norad"] in targets,
			"omm": catalog.browser_omm(satellite["omm"]),
		} for satellite in loaded["satellites"]],
		categories={name: group["label"] for name, group in catalog.GROUPS.items()} | {catalog.EXTRA: "Recording targets"},
		summary=catalog.summary(),
	)
	return response

@app.route("/api/catalog/refresh", methods=["POST"])
def api_catalog_refresh():
	refresher.request(force=True)
	return jsonify(ok=True, message="Checking for new data. CelesTrak allows one download every two hours, so this may not change anything.")

@app.route("/api/satellites/<int:norad>")
def api_satellite(norad):
	entry = catalog.get(norad)
	if entry is None:
		return jsonify(error="That satellite is not in the catalog."), 404
	config = settings.load_settings()["tracking"]
	now = time.time()
	location = station.location()
	satellite = catalog.skyfield_satellite(norad)
	look = None
	age = None
	if satellite is not None:
		age = round(calculations.element_age_days(satellite, now), 2)
		if location["lat"] is not None:
			try:
				look = calculations.look(satellite, location["lat"], location["lon"], location["alt_m"], now)
			except Exception:
				look = None
	return jsonify(
		norad=entry["norad"], name=entry["name"], category=entry["category"], intl_id=entry["intl_id"], docked=entry["docked"],
		element_age_days=age, epoch=entry["omm"].get("EPOCH"), look=look,
		transmitters=catalog.transmitters(entry["norad"]),
		passes=passes_for(norad, now, now + max(config["lookahead_hours"], 48) * 3600, config["pass_min_elevation"], location)[:12],
		profiles=[{"id": profile["id"], "name": profile["name"], "enabled": profile["enabled"], "type": profile["type"], "frequency_mhz": profile["frequency_mhz"]}
			for profile in settings.load_profiles() if profile["satellite_norad"] == entry["norad"]],
		location_known=location["lat"] is not None,
	)

@app.route("/api/passes")
def api_passes():
	"""Upcoming passes: the soonest 60 of all listed satellites, or every pass of the satellites named in ?norad=1,2."""
	location = station.location()
	config = settings.load_settings()["tracking"]
	requested = [int(value) for value in request.args.get("norad", "").split(",") if value.strip().isdigit()][:20]
	if requested:
		now = time.time()
		found = []
		for norad in dict.fromkeys(requested):
			found += passes_for(norad, now, now + config["lookahead_hours"] * 3600, config["pass_min_elevation"], location)
		found.sort(key=lambda item: item["aos"])
	else:
		found = upcoming_passes()[:60]
	return jsonify(passes=found, location_known=location["lat"] is not None, min_elevation=config["pass_min_elevation"])

# ---------------------------------------------------------------------------
# Recording control and profiles
# ---------------------------------------------------------------------------

@app.route("/api/record/manual", methods=["POST"])
def api_record_manual():
	data = json_body()
	satellite = None
	if data.get("profile_id"):
		profile = settings.get_profile(str(data["profile_id"]))
		if profile is None:
			return jsonify(error="That profile no longer exists."), 404
	else:
		custom = dict(data.get("custom") or {})
		custom.update(schedule="manual", enabled=True)
		custom.setdefault("name", "Manual recording")
		# A one-off voice/audio recording is usually meant to be listened to; turn
		# transcription on unless the request (or the form) says otherwise.
		if custom.get("type", "voice") in ("voice", "audio"):
			custom.setdefault("transcribe", True)
		try:
			profile = settings.validate_profile(custom)
		except settings.ValidationError as error:
			return validation_failed(error)
	if profile["satellite_norad"]:
		entry = catalog.get(profile["satellite_norad"])
		satellite = {"norad": profile["satellite_norad"], "name": entry["name"] if entry else (profile["satellite_name"] or f"NORAD {profile['satellite_norad']}")}
	if profile["type"] == "lrpt" and settings.satdump_problem():
		return jsonify(error=settings.satdump_problem()), 400
	if not tools()["rtl_fm"] and profile["type"] != "lrpt":
		return jsonify(error="rtl_fm is not installed. Run `make install` on the Raspberry Pi."), 400
	try:
		duration = settings.coerce({"type": "int", "min": 10, "max": 3600}, data.get("duration_s", profile["max_duration_s"] or 300))
	except ValueError as error:
		return jsonify(error="Please check the highlighted fields.", errors={"duration_s": str(error)}), 400
	try:
		result = scheduler.start_manual(profile, duration, force=bool(data.get("force")), satellite=satellite)
	except tracker.SchedulerError as error:
		return jsonify(error=str(error)), 409
	if "conflict" in result:
		job = result["conflict"]
		return jsonify(error=f"This would overlap the scheduled recording of {job['satellite']} ({job['profile_name']}).", conflict=job), 409
	return jsonify(ok=True, job=result["job"])

@app.route("/api/record/stop", methods=["POST"])
def api_record_stop():
	try:
		scheduler.stop_current()
	except tracker.SchedulerError as error:
		return jsonify(error=str(error)), 409
	return jsonify(ok=True)

def profiles_changed():
	scheduler.request_plan()
	refresher.request()  # a new target satellite may need orbital data
	with _passes_lock:
		_passes["key"] = None

@app.route("/api/profiles")
def api_profiles():
	fields = {key: {name: value for name, value in spec.items() if name not in ("pattern",)} for key, spec in settings.PROFILE_FIELDS.items()}
	return jsonify(
		profiles=settings.load_profiles(),
		types=settings.PROFILE_TYPES,
		fields=fields,
		defaults={kind: settings.profile_defaults(kind) for kind in settings.PROFILE_TYPES},
		tools=tools(),
	)

@app.route("/api/profiles", methods=["POST"])
def api_profile_create():
	try:
		profile = settings.save_profile(json_body())
	except settings.ValidationError as error:
		return validation_failed(error)
	profiles_changed()
	return jsonify(ok=True, profile=profile)

@app.route("/api/profiles/<profile_id>", methods=["PUT", "DELETE"])
def api_profile(profile_id):
	try:
		if request.method == "DELETE":
			settings.delete_profile(profile_id)
			profiles_changed()
			return jsonify(ok=True)
		profile = settings.save_profile(json_body(), profile_id)
	except KeyError:
		return jsonify(error="That profile no longer exists."), 404
	except settings.ValidationError as error:
		return validation_failed(error)
	profiles_changed()
	return jsonify(ok=True, profile=profile)

@app.route("/api/profiles/<profile_id>/duplicate", methods=["POST"])
def api_profile_duplicate(profile_id):
	try:
		profile = settings.duplicate_profile(profile_id)
	except KeyError:
		return jsonify(error="That profile no longer exists."), 404
	return jsonify(ok=True, profile=profile)

# ---------------------------------------------------------------------------
# Recordings
# ---------------------------------------------------------------------------

def public_recording(record, detail=False):
	"""A recording as the interface needs it: with addresses for its files instead of paths."""
	def exists(relative):
		path = controls._media_path(relative)
		return bool(path and os.path.isfile(path))
	products = [{"kind": product.get("kind", "image"), "label": product.get("label", ""), "url": "/static/" + product["path"], "thumb": "/thumb/" + product["path"],
		"bytes": os.path.getsize(controls._media_path(product["path"]))}
		for product in record.get("products", []) if product.get("path") and exists(product["path"])]
	result = {
		"id": record["id"], "type": record["type"], "satellite": record["satellite"], "norad": record["norad"],
		"profile": record["profile"], "trigger": record["trigger"], "status": record["status"], "error": record["error"],
		"start": record["start"], "end": record["end"], "frequency": record.get("frequency"), "mode": record["mode"],
		"max_elevation": record["max_elevation"], "distance": record.get("distance"), "elevation_angle": record.get("elevation_angle"),
		"transcript": record["transcript"], "notes": record["notes"], "event_id": record["event_id"],
		"audio_url": "/static/" + record["audio_file"] if exists(record["audio_file"]) else "",
		"image_url": "/static/" + record["image"] if exists(record["image"]) else "",
		"thumb_url": "/thumb/" + record["image"] if exists(record["image"]) else "",
		"products": products,
		"packet_count": len(record["packets"]),
	}
	if detail:
		result["packets"] = record["packets"]
		result["log"] = controls.log_tail(record["id"])
	return result

@app.route("/api/recordings")
def api_recordings():
	records = controls.load_recordings()
	arguments = request.args
	def number(name):
		try:
			return float(arguments[name])
		except (KeyError, ValueError):
			return None
	kind, satellite, state, trigger, has = (arguments.get(name, "") for name in ("type", "satellite", "status", "trigger", "has"))
	# The choices offered by the filters. Satellites follow the chosen kind, so "Weather" lists only weather satellites.
	facets = {
		"types": sorted({record["type"] for record in records}),
		"satellites": sorted({record["satellite"] for record in records if record["satellite"] and (not kind or record["type"] == kind)}),
		"statuses": sorted({record["status"] for record in records}),
	}
	query = arguments.get("q", "").strip().lower()
	start, end = number("from"), number("to")
	def keep(record):
		if kind and record["type"] != kind:
			return False
		if satellite and record["satellite"] != satellite:
			return False
		if state and record["status"] != state:
			return False
		if trigger and record["trigger"] != trigger:
			return False
		if has == "image" and not (record["image"] or record["products"]):
			return False
		if has == "transcript" and not record["transcript"]:
			return False
		if start and (record["start"] or 0) < start:
			return False
		if end and (record["start"] or 0) > end:
			return False
		if query:
			text = " ".join(str(record.get(key) or "") for key in ("satellite", "profile", "transcript", "frequency", "mode", "error")) + " " + " ".join(record["notes"]) + " " + " ".join(record["packets"][:50])
			if query not in text.lower():
				return False
		return True
	matching = sorted((record for record in records if keep(record)), key=lambda record: -(record["start"] or 0))
	offset = int(number("offset") or 0)
	limit = min(int(number("limit") or 30), 100)
	return jsonify(total=len(matching), offset=offset, recordings=[public_recording(record) for record in matching[offset:offset + limit]], facets=facets)

@app.route("/api/recordings/<recording_id>", methods=["GET", "DELETE"])
def api_recording(recording_id):
	record = controls.get_recording(recording_id)
	if record is None:
		return jsonify(error="That recording no longer exists."), 404
	if request.method == "DELETE":
		try:
			controls.delete_recording(recording_id)
		except controls.CaptureError as error:
			return jsonify(error=str(error)), 409
		settings.log_event(f"Deleted recording {recording_id}.")
		return jsonify(ok=True)
	return jsonify(recording=public_recording(record, detail=True))

@app.route("/api/recordings/<recording_id>/process", methods=["POST"])
def api_recording_process(recording_id):
	try:
		scheduler.reprocess(recording_id)
	except tracker.SchedulerError as error:
		return jsonify(error=str(error)), 409
	return jsonify(ok=True)

# ---------------------------------------------------------------------------
# SSTV events
# ---------------------------------------------------------------------------

EVENT_PASS_DAYS = 10

def events_changed():
	scheduler.request_plan()
	refresher.request()

@app.route("/api/events")
def api_events():
	listing = events.list_events()
	now = time.time()
	location = station.location()
	profiles = [profile for profile in settings.load_profiles() if profile["type"] == "sstv" and profile["schedule"] == "events"]
	recordings = controls.load_recordings()
	for event in listing["current"] + listing["past"]:
		profile = next((item for item in profiles if item["satellite_norad"] == event.get("norad")), None)
		event["profile"] = {"id": profile["id"], "name": profile["name"], "enabled": profile["enabled"]} if profile else None
		event["tracked"] = catalog.get(event.get("norad")) is not None
		event["passes"] = []
		if event["state"] in ("active", "upcoming") and event["start"] and event["end"]:
			window_start = max(now, event["start"])
			window_end = min(event["end"], window_start + EVENT_PASS_DAYS * 86400)
			event["passes"] = passes_for(event["norad"], window_start, window_end, profile["min_elevation"] if profile else 5, location)
		event["recordings"] = [{"id": record["id"], "start": record["start"], "status": record["status"], "images": len(record["products"])}
			for record in recordings if record["event_id"] == event["id"]]
	listing["location_known"] = location["lat"] is not None
	listing["modes"] = events.SSTV_MODES
	listing["decodable"] = list(__import__("sstv").MODES)
	listing["settings"] = settings.load_settings()["sstv"]
	return jsonify(listing)

@app.route("/api/events", methods=["POST"])
def api_event_add():
	try:
		event = events.add_manual_event(json_body())
	except settings.ValidationError as error:
		return validation_failed(error)
	events_changed()
	return jsonify(ok=True, event=event)

@app.route("/api/events/refresh", methods=["POST"])
def api_events_refresh():
	refresher.request(force=True)
	return jsonify(ok=True, message="Checking the ARISS pages for announcements.")

@app.route("/api/events/<event_id>", methods=["PUT", "DELETE"])
def api_event(event_id):
	try:
		if request.method == "DELETE":
			events.delete_manual_event(event_id)
		else:
			events.set_auto_record(event_id, bool(json_body().get("auto_record")))
	except KeyError:
		return jsonify(error="That event cannot be changed (only events you added can be deleted)."), 404
	events_changed()
	return jsonify(ok=True)

# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

def credentials():
	"""Which optional credentials are present. Their values never leave the server."""
	return {
		"gmail": mailer.is_configured(),
		"ngrok": bool(os.getenv("NGROK_AUTHTOKEN")),
		"openai": bool(os.getenv("OPENAI_API_KEY")),
	}

@app.route("/api/settings")
def api_settings():
	return jsonify(
		settings=settings.load_settings(),
		schema=settings.SETTINGS_SCHEMA,
		credentials=credentials(),
		tools=tools(),
		categories={name: group["label"] for name, group in catalog.GROUPS.items()},
		catalog=catalog.summary(),
	)

@app.route("/api/settings", methods=["PUT"])
def api_settings_update():
	try:
		updated = settings.update_settings(json_body())
	except settings.ValidationError as error:
		return validation_failed(error)
	catalog.load_catalog.cache_clear()
	profiles_changed()
	return jsonify(ok=True, settings=updated)

@app.route("/api/password", methods=["POST"])
def api_password():
	data = json_body()
	if login_blocked():
		return jsonify(error="Too many failed attempts. Wait a few minutes and try again."), 429
	if not settings.check_password(data.get("current", "")):
		record_login_failure()
		return jsonify(error="Please check the highlighted fields.", errors={"current": "is not the current password"}), 400
	try:
		settings.set_password(data.get("new", ""))
	except settings.ValidationError as error:
		return jsonify(error="Please check the highlighted fields.", errors={"new": error.errors["password"]}), 400
	# The signing key changed, which signs out every other browser; keep this one signed in.
	refresh_secret_key()
	sign_in()
	settings.log_event("Dashboard password changed.")
	return jsonify(ok=True, csrf=session["csrf"])

@app.route("/api/notifications/test", methods=["POST"])
def api_notifications_test():
	if not mailer.is_configured():
		return jsonify(error="Email is not set up. Add GMAIL_ADDRESS and GMAIL_APP_PASSWORD to .env on the Raspberry Pi, then run `make restart`."), 400
	try:
		mailer.send_test_email(status.tunnel()["url"], build_status())
	except mailer.MailError as error:
		return jsonify(error=str(error)), 502
	return jsonify(ok=True, message="Test email sent to " + mailer.get_config()["sender"] + ".")

# ---------------------------------------------------------------------------
# Background work
# ---------------------------------------------------------------------------

class Refresher:
	"""Keeps orbital data, transmitter data and SSTV events up to date, and applies retention."""

	def __init__(self):
		self._wake = threading.Event()
		self._force = False
		self._last_retention = 0

	def start(self):
		threading.Thread(target=self._run, name="refresher", daemon=True).start()

	def request(self, force=False):
		self._force = self._force or force
		self._wake.set()

	def _run(self):
		while True:
			force, self._force = self._force, False
			self._wake.clear()
			try:
				self.cycle(force)
			except Exception as error:  # never let the updater die
				settings.log_event(f"Data update error: {error.__class__.__name__}: {error}")
			self._wake.wait(REFRESH_SECONDS)

	def cycle(self, force=False):
		# Only try when there is a connection, so a failed attempt while offline does not delay the next one.
		if status.internet_reachable():
			changed = events.refresh(force)  # first, so the catalog also fetches event satellites
			changed = bool(catalog.refresh(force)) or changed
			catalog.refresh_transmitters(force)
			if changed:
				scheduler.request_plan()
		if time.time() - self._last_retention > 3600:
			self._last_retention = time.time()
			controls.apply_retention()
		upcoming_passes()  # keep the pass list warm so the dashboard opens quickly

refresher = Refresher()

def main():
	from waitress import serve
	settings.ensure_dirs()
	settings.log_event("StarStream starting.")
	station.start()
	scheduler.start()
	refresher.start()
	def shutdown(_signal, _frame):
		raise SystemExit(0)
	signal.signal(signal.SIGTERM, shutdown)
	try:
		serve(app, host=HOST, port=settings.PORT, threads=8, ident="StarStream", **SERVER_OPTIONS)
	finally:
		# Stop the running capture cleanly so the receiver is released before the process ends.
		scheduler.stop()
		station.stop()
		settings.log_event("StarStream stopped.")

if __name__ == "__main__":
	main()
