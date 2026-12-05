"""Persistent configuration for StarStream.

Three kinds of data live here:

* settings  - station, SDR, tracking and notification preferences (data/settings.json)
* profiles  - reusable SDR recording profiles (data/profiles.json)
* auth      - the access password hash and session secret (data/auth.json, mode 0600)
"""
import copy
import json
import os
import re
import secrets
import shutil
import tempfile
import threading
from datetime import datetime

from dotenv import load_dotenv
from werkzeug.security import check_password_hash, generate_password_hash

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# .env holds the credentials (and optional STARSTREAM_* overrides). Every StarStream program
# imports this module first, so loading it here makes the values available everywhere.
load_dotenv(os.path.join(BASE_DIR, ".env"))

DATA_DIR = os.environ.get("STARSTREAM_DATA_DIR") or os.path.join(BASE_DIR, "data")
CACHE_DIR = os.path.join(DATA_DIR, "cache")
LOG_DIR = os.environ.get("STARSTREAM_LOG_DIR") or os.path.join(BASE_DIR, "logs")
MEDIA_DIR = os.environ.get("STARSTREAM_MEDIA_DIR") or os.path.join(BASE_DIR, "media")
STATIC_DIR = os.path.join(BASE_DIR, "static")
RECORDINGS_DIR = os.environ.get("STARSTREAM_RECORDINGS_DIR") or os.path.join(MEDIA_DIR, "recordings")
IMAGES_DIR = os.environ.get("STARSTREAM_IMAGES_DIR") or os.path.join(MEDIA_DIR, "images")

# Short-lived state shared between the three services (tunnel address, notification bookkeeping).
# Each file records the boot it was written in, so leftovers from before a reboot are ignored.
RUNTIME_DIR = os.path.join(DATA_DIR, "run")

SETTINGS_FILE = os.path.join(DATA_DIR, "settings.json")
PROFILES_FILE = os.path.join(DATA_DIR, "profiles.json")
AUTH_FILE = os.path.join(DATA_DIR, "auth.json")
OUTPUT_LOG = os.path.join(LOG_DIR, "output.log")
RECORDINGS_LOG = os.path.join(LOG_DIR, "recordings.json")

PORT = int(os.environ.get("STARSTREAM_PORT", "80"))
MAX_LOG_BYTES = 1024 * 1024

_lock = threading.RLock()

def local_url(hostname=None):
	"""http://hostname.local for the dashboard; omits :80 so browsers show a clean address."""
	import socket
	host = hostname or socket.gethostname()
	if "." not in host:
		host += ".local"
	return f"http://{host}" if PORT == 80 else f"http://{host}:{PORT}"

def ensure_dirs():
	for path in (DATA_DIR, CACHE_DIR, RUNTIME_DIR, LOG_DIR, MEDIA_DIR, RECORDINGS_DIR, IMAGES_DIR):
		os.makedirs(path, exist_ok=True)
	for path in (OUTPUT_LOG, RECORDINGS_LOG):
		if not os.path.isfile(path):
			open(path, "a").close()

def read_json(path, default=None):
	"""Read a JSON file, returning `default` if it is missing or damaged."""
	try:
		with open(path) as file:
			return json.load(file)
	except (OSError, ValueError):
		return default

def write_json(path, data, mode=0o644):
	"""Write JSON atomically: a crash or power cut never leaves a half-written file."""
	os.makedirs(os.path.dirname(path), exist_ok=True)
	fd, tmp_path = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp-")
	try:
		with os.fdopen(fd, "w") as file:
			json.dump(data, file, indent=1)
			file.flush()
			os.fsync(file.fileno())
		os.chmod(tmp_path, mode)
		os.replace(tmp_path, path)
	except BaseException:
		if os.path.exists(tmp_path):
			os.remove(tmp_path)
		raise

def log_event(message):
	"""Append a line to logs/output.log, the activity log shown in the web interface."""
	line = "[" + datetime.now().strftime("%m-%d-%Y %H:%M:%S") + "] " + str(message) + "\n"
	with _lock:
		try:
			os.makedirs(LOG_DIR, exist_ok=True)
			if os.path.isfile(OUTPUT_LOG) and os.path.getsize(OUTPUT_LOG) > MAX_LOG_BYTES:
				os.replace(OUTPUT_LOG, OUTPUT_LOG + ".1")
			with open(OUTPUT_LOG, "a") as file:
				file.write(line)
		except OSError:
			pass

# ---------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------

class ValidationError(Exception):
	"""Raised with a dict of {field: message} when user input is not acceptable."""
	def __init__(self, errors):
		super().__init__("; ".join(f"{key}: {value}" for key, value in errors.items()))
		self.errors = errors

def _to_bool(value):
	if isinstance(value, bool):
		return value
	if isinstance(value, (int, float)):
		return bool(value)
	if isinstance(value, str):
		if value.strip().lower() in ("true", "1", "yes", "on"):
			return True
		if value.strip().lower() in ("false", "0", "no", "off", ""):
			return False
	raise ValueError("must be on or off")

def _to_number(value, spec, integer):
	if value is None or (isinstance(value, str) and value.strip() == ""):
		if spec.get("nullable"):
			return None
		raise ValueError("is required")
	if isinstance(value, bool):
		raise ValueError("must be a number")
	try:
		number = float(value)
	except (TypeError, ValueError):
		raise ValueError("must be a number")
	if number != number or number in (float("inf"), float("-inf")):
		raise ValueError("must be a number")
	if integer:
		if number != int(number):
			raise ValueError("must be a whole number")
		number = int(number)
	if "min" in spec and number < spec["min"]:
		raise ValueError(f"must be at least {spec['min']}")
	if "max" in spec and number > spec["max"]:
		raise ValueError(f"must be at most {spec['max']}")
	return number

def _to_gain(value, spec):
	"""Gain is "auto", "" (inherit the SDR default, profiles only) or a number of dB."""
	if value is None:
		value = ""
	if isinstance(value, str):
		text = value.strip().lower()
		if text == "auto":
			return "auto"
		if text == "":
			if spec.get("allow_blank"):
				return ""
			raise ValueError("must be auto or a number of dB")
	return _to_number(value, {"min": 0, "max": 50}, False)

def coerce(spec, value):
	"""Convert one submitted value to the type described by `spec`, or raise ValueError."""
	kind = spec["type"]
	if kind == "bool":
		return _to_bool(value)
	if kind == "int":
		return _to_number(value, spec, True)
	if kind == "float":
		return _to_number(value, spec, False)
	if kind == "gain":
		return _to_gain(value, spec)
	if kind == "choice":
		if value not in spec["choices"]:
			raise ValueError("must be one of: " + ", ".join(str(choice) for choice in spec["choices"]))
		return value
	if kind == "str":
		text = "" if value is None else str(value).strip()
		if len(text) > spec.get("max", 200):
			raise ValueError(f"must be at most {spec.get('max', 200)} characters")
		if spec.get("required") and not text:
			raise ValueError("is required")
		if spec.get("pattern") and text and not re.fullmatch(spec["pattern"], text):
			raise ValueError(spec.get("pattern_help", "has an invalid format"))
		return text
	raise ValueError("unsupported setting type")

# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

CATEGORIES = ["stations", "weather", "amateur", "science", "earth", "other"]

SETTINGS_SCHEMA = {
	"station": {
		"name": {"type": "str", "max": 60, "default": ""},
		"location_mode": {"type": "choice", "choices": ["auto", "manual"], "default": "auto"},
		"manual_lat": {"type": "float", "min": -90, "max": 90, "nullable": True, "default": None},
		"manual_lon": {"type": "float", "min": -180, "max": 180, "nullable": True, "default": None},
		"manual_alt_m": {"type": "float", "min": -500, "max": 9000, "default": 0},
	},
	"sdr": {
		"device_index": {"type": "int", "min": 0, "max": 7, "default": 0},
		"gain": {"type": "gain", "default": "auto"},
		"ppm": {"type": "int", "min": -200, "max": 200, "default": 0},
		"bias_tee": {"type": "bool", "default": False},
	},
	"tracking": {
		"categories": {
			"stations": {"type": "bool", "default": True},
			"weather": {"type": "bool", "default": True},
			"amateur": {"type": "bool", "default": True},
			"science": {"type": "bool", "default": True},
			"earth": {"type": "bool", "default": False},
			"other": {"type": "bool", "default": True},
		},
		"catalog_refresh_hours": {"type": "int", "min": 2, "max": 168, "default": 12},
		"transmitter_refresh_days": {"type": "int", "min": 1, "max": 90, "default": 7},
		"pass_min_elevation": {"type": "int", "min": 0, "max": 80, "default": 10},
		"lookahead_hours": {"type": "int", "min": 6, "max": 72, "default": 24},
	},
	"weather": {
		# "local_only" settings name programs that StarStream runs. They can be changed only by editing
		# data/settings.json on the Raspberry Pi, never through the web interface, so that someone who
		# learns the dashboard password cannot use it to run commands on the Pi.
		"satdump_path": {"type": "str", "max": 200, "default": "satdump", "local_only": True},
		"keep_raw_frames": {"type": "bool", "default": False},
		"image_retention_days": {"type": "int", "min": 0, "max": 3650, "default": 0},
	},
	"sstv": {
		"discover_events": {"type": "bool", "default": True},
		"events_refresh_hours": {"type": "int", "min": 1, "max": 168, "default": 6},
		"auto_record": {"type": "bool", "default": False},
		"decoder_command": {"type": "str", "max": 300, "default": "", "local_only": True},
	},
	"recording": {
		"keep_wav": {"type": "bool", "default": False},
		"retention_days": {"type": "int", "min": 0, "max": 3650, "default": 0},
		"min_free_mb": {"type": "int", "min": 50, "max": 100000, "default": 500},
	},
	"notifications": {
		"startup_email": {"type": "bool", "default": True},
	},
}

def _is_leaf(node):
	return "type" in node and isinstance(node["type"], str)

def _defaults(schema):
	return {key: (node["default"] if _is_leaf(node) else _defaults(node)) for key, node in schema.items()}

def _merge_valid(schema, stored, target):
	"""Copy stored values over defaults, silently dropping anything unknown or invalid."""
	if not isinstance(stored, dict):
		return
	for key, node in schema.items():
		if key not in stored:
			continue
		if _is_leaf(node):
			try:
				target[key] = coerce(node, stored[key])
			except ValueError:
				pass
		else:
			_merge_valid(node, stored[key], target[key])

def _apply_patch(schema, patch, target, errors, prefix=""):
	if not isinstance(patch, dict):
		errors[prefix.rstrip(".") or "settings"] = "must be a group of settings"
		return
	for key, value in patch.items():
		path = prefix + key
		if key not in schema:
			errors[path] = "is not a known setting"
			continue
		node = schema[key]
		if _is_leaf(node):
			try:
				coerced = coerce(node, value)
			except ValueError as error:
				errors[path] = str(error)
				continue
			if node.get("local_only") and coerced != target[key]:
				errors[path] = "can only be changed in data/settings.json on the Raspberry Pi"
				continue
			target[key] = coerced
		else:
			_apply_patch(node, value, target[key], errors, path + ".")

def load_settings():
	"""Return the full settings dict. Missing or damaged values fall back to defaults."""
	with _lock:
		result = _defaults(SETTINGS_SCHEMA)
		_merge_valid(SETTINGS_SCHEMA, read_json(SETTINGS_FILE, {}), result)
		return result

def update_settings(patch):
	"""Validate a partial update, save it, and return the new settings.

	Raises ValidationError without saving anything if any value is invalid.
	"""
	with _lock:
		current = load_settings()
		updated = copy.deepcopy(current)
		errors = {}
		_apply_patch(SETTINGS_SCHEMA, patch, updated, errors)
		station = updated["station"]
		if station["location_mode"] == "manual" and (station["manual_lat"] is None or station["manual_lon"] is None):
			errors["station.location_mode"] = "manual mode needs a latitude and longitude"
		if (station["manual_lat"] is None) != (station["manual_lon"] is None):
			errors["station.manual_lat"] = "enter both latitude and longitude, or leave both empty"
		if errors:
			raise ValidationError(errors)
		write_json(SETTINGS_FILE, updated)
		return updated

# ---------------------------------------------------------------------------
# Recording profiles
# ---------------------------------------------------------------------------

PROFILE_TYPES = {
	"voice": "FM voice",
	"packet": "Packet / APRS",
	"sstv": "SSTV images",
	"lrpt": "Meteor-M LRPT (SatDump)",
	"audio": "Audio only",
}

# Which capture program a profile type uses.
def receiver_for(profile_type):
	return "satdump" if profile_type == "lrpt" else "rtl_fm"

LRPT_PIPELINES = ["meteor_m2-x_lrpt", "meteor_m2-x_lrpt_80k"]

# `only` lists the profile types a field applies to. Fields without it apply to all.
RTL_FM_TYPES = ["voice", "packet", "sstv", "audio"]
PROFILE_FIELDS = {
	"name": {"type": "str", "max": 60, "required": True, "default": ""},
	"type": {"type": "choice", "choices": list(PROFILE_TYPES), "default": "voice"},
	"enabled": {"type": "bool", "default": False},
	"priority": {"type": "int", "min": 1, "max": 10, "default": 5},
	"satellite_norad": {"type": "int", "min": 1, "max": 999999999, "nullable": True, "default": None},
	"satellite_name": {"type": "str", "max": 60, "default": ""},
	"frequency_mhz": {"type": "float", "min": 24, "max": 1766, "default": 145.8},
	"frequency_offset_hz": {"type": "int", "min": -100000, "max": 100000, "default": 0},
	"gain": {"type": "gain", "allow_blank": True, "default": ""},
	"modulation": {"type": "choice", "choices": ["fm", "wbfm", "am", "usb", "lsb"], "default": "fm", "only": RTL_FM_TYPES},
	"bandwidth_hz": {"type": "int", "min": 8000, "max": 250000, "default": 55000, "only": RTL_FM_TYPES},
	"squelch": {"type": "int", "min": 0, "max": 2000, "default": 0, "only": RTL_FM_TYPES},
	"deemphasis": {"type": "bool", "default": True, "only": RTL_FM_TYPES},
	"doppler": {"type": "bool", "default": False, "only": RTL_FM_TYPES},
	"doppler_step_hz": {"type": "int", "min": 100, "max": 10000, "default": 1000, "only": RTL_FM_TYPES},
	"sample_rate": {"type": "int", "min": 900000, "max": 3200000, "default": 1024000, "only": ["lrpt"]},
	"pipeline": {"type": "choice", "choices": LRPT_PIPELINES, "default": LRPT_PIPELINES[0], "only": ["lrpt"]},
	"schedule": {"type": "choice", "choices": ["passes", "events", "manual"], "default": "passes"},
	"min_elevation": {"type": "int", "min": 0, "max": 85, "default": 15},
	"max_distance_miles": {"type": "int", "min": 0, "max": 5000, "default": 0},
	"max_duration_s": {"type": "int", "min": 0, "max": 3600, "default": 0},
	"file_prefix": {"type": "str", "max": 20, "pattern": r"[A-Za-z0-9_-]*", "pattern_help": "may only contain letters, numbers, - and _", "default": ""},
	"keep_wav": {"type": "bool", "default": False, "only": RTL_FM_TYPES},
	"retention_days": {"type": "int", "min": 0, "max": 3650, "default": 0},
	"transcribe": {"type": "bool", "default": False, "only": ["voice", "audio"]},
	"auto_process": {"type": "bool", "default": True},
	"retries": {"type": "int", "min": 0, "max": 5, "default": 2},
}

def profile_defaults(profile_type="voice"):
	profile = {key: spec["default"] for key, spec in PROFILE_FIELDS.items()}
	profile["type"] = profile_type
	if profile_type == "packet":
		profile.update(bandwidth_hz=22050, deemphasis=False)
	elif profile_type == "sstv":
		profile.update(bandwidth_hz=48000, deemphasis=False, schedule="events")
	elif profile_type == "lrpt":
		profile.update(frequency_mhz=137.9, min_elevation=20)
	return profile

_satdump_check = {"key": None, "problem": ""}

def satdump_problem():
	"""
	Why SatDump (the weather-image decoder) cannot be used, or "" when it can.

	Being installed is not enough: a package built for a newer system installs without
	complaint and then fails to start. So the program is started once, without arguments,
	which makes it print its usage and leave. The answer is remembered until the file changes.
	"""
	import subprocess
	program = shutil.which(load_settings()["weather"]["satdump_path"])
	if not program:
		return "SatDump is not installed, so weather images cannot be received. Run `make install` on the Raspberry Pi."
	try:
		details = os.stat(program)
		key = (program, details.st_mtime, details.st_size)
	except OSError:
		key = (program, None, None)
	if _satdump_check["key"] == key:
		return _satdump_check["problem"]
	problem = ""
	try:
		result = subprocess.run([program], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20)
		output = (result.stderr or "") + (result.stdout or "")
		if result.returncode in (126, 127) or "error while loading shared libraries" in output or "not found (required by" in output:
			problem = ("SatDump is installed but cannot start on this system (it was built for a newer one), so weather images cannot be received. "
				"It needs Raspberry Pi OS 12 (bookworm) or newer.")
	except subprocess.TimeoutExpired:
		pass  # it started and kept running, so it can run
	except OSError as error:
		problem = f"SatDump is installed but cannot start ({error.strerror or error}), so weather images cannot be received."
	_satdump_check.update(key=key, problem=problem)
	return problem

def _seed_profiles():
	"""Starting profiles. The ISS voice profile mirrors the original tracker_iss.py settings."""
	satdump_ready = not satdump_problem()
	seeds = [
		dict(id="iss-voice", type="voice", name="ISS voice repeater", enabled=True, priority=5,
			satellite_norad=25544, satellite_name="ISS (ZARYA)", frequency_mhz=437.8,
			min_elevation=15, max_distance_miles=750, max_duration_s=600, transcribe=True),
		dict(id="iss-packet", type="packet", name="ISS packet / APRS", enabled=False, priority=4,
			satellite_norad=25544, satellite_name="ISS (ZARYA)", frequency_mhz=145.825,
			min_elevation=15, max_duration_s=600),
		dict(id="iss-sstv", type="sstv", name="ISS SSTV", enabled=False, priority=8,
			satellite_norad=25544, satellite_name="ISS (ZARYA)", frequency_mhz=437.55,
			min_elevation=10, schedule="events"),
		dict(id="meteor-m2-4", type="lrpt", name="Meteor-M N2-4 LRPT", enabled=satdump_ready, priority=6,
			satellite_norad=59051, satellite_name="METEOR-M2 4", frequency_mhz=137.9, min_elevation=20),
		dict(id="meteor-m2-3", type="lrpt", name="Meteor-M N2-3 LRPT", enabled=satdump_ready, priority=5,
			satellite_norad=57166, satellite_name="METEOR-M2 3", frequency_mhz=137.9, min_elevation=25),
	]
	profiles = []
	for seed in seeds:
		profile = profile_defaults(seed["type"])
		profile.update(seed)
		profiles.append(profile)
	return profiles

def _clean_profile(raw):
	"""Rebuild a stored profile against the schema so old or hand-edited files still load."""
	profile_type = raw.get("type") if raw.get("type") in PROFILE_TYPES else "voice"
	profile = profile_defaults(profile_type)
	for key, spec in PROFILE_FIELDS.items():
		if key in raw:
			try:
				profile[key] = coerce(spec, raw[key])
			except ValueError:
				pass
	profile["id"] = str(raw.get("id") or _new_profile_id(profile["name"], []))
	return profile

def load_profiles():
	with _lock:
		stored = read_json(PROFILES_FILE)
		if not isinstance(stored, list):
			profiles = _seed_profiles()
			write_json(PROFILES_FILE, profiles)
			return profiles
		return [_clean_profile(raw) for raw in stored if isinstance(raw, dict)]

def get_profile(profile_id):
	for profile in load_profiles():
		if profile["id"] == profile_id:
			return profile
	return None

def _new_profile_id(name, existing_ids):
	base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:30] or "profile"
	candidate = base
	while candidate in existing_ids:
		candidate = base + "-" + secrets.token_hex(2)
	return candidate

def validate_profile(data, base=None):
	"""Return a complete, validated profile built from `data` on top of `base` (or defaults)."""
	errors = {}
	profile_type = data.get("type", base["type"] if base else "voice")
	if profile_type not in PROFILE_TYPES:
		raise ValidationError({"type": "must be one of: " + ", ".join(PROFILE_TYPES)})
	profile = profile_defaults(profile_type)
	if base and base["type"] == profile_type:
		profile.update({key: base[key] for key in PROFILE_FIELDS if key in base})
	elif base:
		# The type changed: keep the fields both types share.
		for key, spec in PROFILE_FIELDS.items():
			if key in base and "only" not in spec and key != "type":
				profile[key] = base[key]
	for key, value in data.items():
		if key in ("id",):
			continue
		spec = PROFILE_FIELDS.get(key)
		if spec is None:
			errors[key] = "is not a known profile setting"
			continue
		if "only" in spec and profile_type not in spec["only"]:
			continue
		try:
			profile[key] = coerce(spec, value)
		except ValueError as error:
			errors[key] = str(error)
	if not errors:
		if profile["schedule"] != "manual" and profile["satellite_norad"] is None:
			errors["satellite_norad"] = "choose a satellite, or set scheduling to manual"
		if profile["schedule"] == "events" and profile_type != "sstv":
			errors["schedule"] = "event scheduling is only available for SSTV profiles"
		if profile_type == "lrpt" and not 136 <= profile["frequency_mhz"] <= 138:
			errors["frequency_mhz"] = "Meteor-M LRPT is transmitted between 137 and 138 MHz"
		if profile["schedule"] == "manual" and profile["max_duration_s"] == 0:
			profile["max_duration_s"] = 300
	if errors:
		raise ValidationError(errors)
	return profile

def save_profile(data, profile_id=None):
	"""Create a profile (profile_id None) or update an existing one. Returns the saved profile."""
	with _lock:
		profiles = load_profiles()
		if profile_id is None:
			profile = validate_profile(data)
			profile["id"] = _new_profile_id(profile["name"], [existing["id"] for existing in profiles])
			profiles.append(profile)
		else:
			index = next((i for i, existing in enumerate(profiles) if existing["id"] == profile_id), None)
			if index is None:
				raise KeyError(profile_id)
			profile = validate_profile(data, base=profiles[index])
			profile["id"] = profile_id
			profiles[index] = profile
		write_json(PROFILES_FILE, profiles)
		return profile

def duplicate_profile(profile_id):
	with _lock:
		profiles = load_profiles()
		original = next((profile for profile in profiles if profile["id"] == profile_id), None)
		if original is None:
			raise KeyError(profile_id)
		duplicate = copy.deepcopy(original)
		duplicate["name"] = (original["name"] + " copy")[:60]
		duplicate["enabled"] = False
		duplicate["id"] = _new_profile_id(duplicate["name"], [profile["id"] for profile in profiles])
		profiles.append(duplicate)
		write_json(PROFILES_FILE, profiles)
		return duplicate

def delete_profile(profile_id):
	with _lock:
		profiles = load_profiles()
		remaining = [profile for profile in profiles if profile["id"] != profile_id]
		if len(remaining) == len(profiles):
			raise KeyError(profile_id)
		write_json(PROFILES_FILE, remaining)

# ---------------------------------------------------------------------------
# Access password
# ---------------------------------------------------------------------------

MIN_PASSWORD_LENGTH = 8

def _load_auth():
	auth = read_json(AUTH_FILE, {})
	return auth if isinstance(auth, dict) else {}

def _save_auth(auth):
	write_json(AUTH_FILE, auth, mode=0o600)

def password_is_set():
	return bool(_load_auth().get("password_hash"))

def set_password(password):
	if not isinstance(password, str) or len(password) < MIN_PASSWORD_LENGTH:
		raise ValidationError({"password": f"must be at least {MIN_PASSWORD_LENGTH} characters"})
	with _lock:
		auth = _load_auth()
		auth["password_hash"] = generate_password_hash(password)
		# Changing the password signs every existing session out.
		auth["secret_key"] = secrets.token_hex(32)
		auth.setdefault("internal_token", secrets.token_hex(32))
		_save_auth(auth)

def check_password(password):
	stored = _load_auth().get("password_hash")
	if not stored or not isinstance(password, str):
		return False
	return check_password_hash(stored, password)

def _auth_value(key):
	with _lock:
		auth = _load_auth()
		if not auth.get(key):
			auth[key] = secrets.token_hex(32)
			_save_auth(auth)
		return auth[key]

def secret_key():
	"""Key that signs session cookies. Created on first use and kept across restarts."""
	return _auth_value("secret_key")

def internal_token():
	"""Shared secret that lets the tunnel and notify services read status from the app."""
	return _auth_value("internal_token")
