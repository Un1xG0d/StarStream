"""Satellite catalog: orbital elements and radio transmitters from free public sources.

* CelesTrak GP data (OMM fields, CSV transport) - orbital elements, no key needed.
* SatNOGS DB - transmitter frequencies and modes (CC BY-SA 4.0), no key needed.

Everything downloaded is cached in data/cache and reused until it is due for a
refresh, so the Raspberry Pi makes a handful of requests per day at most. All
outbound data requests in StarStream go through fetch() in this module.

CelesTrak asks clients to download each data set at most once per update (every
2 hours) and to stop on any error response. Both rules are enforced here.
"""
import csv
import io
import json
import os
import threading
import time

import requests

import calculations
import settings

USER_AGENT = "StarStream (+https://github.com/Un1xG0d/StarStream)"
HTTP_TIMEOUT = 25
CELESTRAK_URL = "https://celestrak.org/NORAD/elements/gp.php"
SATNOGS_URL = "https://db.satnogs.org/api/transmitters/?format=json&status=active"
MIN_REFRESH_SECONDS = 2 * 3600        # CelesTrak only updates every 2 hours
ERROR_BACKOFF_SECONDS = 2 * 3600      # after a failed request, leave the source alone
BLOCKED_BACKOFF_SECONDS = 12 * 3600   # after HTTP 403 (rate limited), back off for longer
STALE_AFTER_DAYS = 3                  # elements this old are flagged in the interface
UNUSABLE_AFTER_DAYS = 30              # elements this old are not used for scheduling

# StarStream category -> CelesTrak group
GROUPS = {
	"stations": {"label": "Space stations", "group": "stations"},
	"weather": {"label": "Weather", "group": "weather"},
	"amateur": {"label": "Amateur radio", "group": "amateur"},
	"science": {"label": "Science", "group": "science"},
	"earth": {"label": "Earth observation", "group": "resource"},
	"other": {"label": "Bright and notable", "group": "visual"},
}
EXTRA = "profiles"  # satellites needed by a recording profile but not in an enabled category

NUMERIC_FIELDS = ["MEAN_MOTION", "ECCENTRICITY", "INCLINATION", "RA_OF_ASC_NODE", "ARG_OF_PERICENTER",
	"MEAN_ANOMALY", "EPHEMERIS_TYPE", "NORAD_CAT_ID", "ELEMENT_SET_NO", "REV_AT_EPOCH", "BSTAR",
	"MEAN_MOTION_DOT", "MEAN_MOTION_DDOT"]
REQUIRED_FIELDS = ["OBJECT_NAME", "EPOCH", "MEAN_MOTION", "ECCENTRICITY", "INCLINATION", "RA_OF_ASC_NODE",
	"ARG_OF_PERICENTER", "MEAN_ANOMALY", "NORAD_CAT_ID", "BSTAR"]

SOURCES_FILE = os.path.join(settings.CACHE_DIR, "sources.json")
TRANSMITTERS_FILE = os.path.join(settings.CACHE_DIR, "transmitters.json")

_lock = threading.RLock()
_memory = {"key": None, "satellites": [], "by_norad": {}}
_skyfield = {}

class FetchError(Exception):
	def __init__(self, message, status=None):
		super().__init__(message)
		self.status = status

def fetch(url, timeout=HTTP_TIMEOUT):
	"""The single place StarStream downloads public data from. Returns the response text."""
	try:
		response = requests.get(url, timeout=timeout, headers={"User-Agent": USER_AGENT})
	except requests.RequestException as error:
		raise FetchError(f"Could not reach {url.split('/')[2]}: {error.__class__.__name__}")
	if response.status_code != 200:
		raise FetchError(f"{url.split('/')[2]} answered HTTP {response.status_code}", response.status_code)
	return response.text

# -- Source bookkeeping -------------------------------------------------------

def _sources():
	data = settings.read_json(SOURCES_FILE, {})
	return data if isinstance(data, dict) else {}

def _record(name, error=None, status=None):
	with _lock:
		sources = _sources()
		entry = sources.get(name, {})
		entry["attempted"] = time.time()
		if error is None:
			entry.update(fetched=time.time(), error=None, retry_after=0)
		else:
			backoff = BLOCKED_BACKOFF_SECONDS if status == 403 else ERROR_BACKOFF_SECONDS
			entry.update(error=str(error), retry_after=time.time() + backoff)
		sources[name] = entry
		settings.write_json(SOURCES_FILE, sources)

def source_due(name, max_age_seconds):
	"""True when a source may be downloaded again: old enough and not backing off after an error."""
	entry = _sources().get(name, {})
	now = time.time()
	if now < entry.get("retry_after", 0):
		return False
	return now - entry.get("fetched", 0) >= max(max_age_seconds, 0)

def record_source(name, error=None, status=None):
	_record(name, error, status)

# -- CelesTrak orbital elements ----------------------------------------------

def _group_file(name):
	return os.path.join(settings.CACHE_DIR, f"gp_{name}.json")

def parse_gp_csv(text):
	"""Parse CelesTrak GP data in CSV form into a list of OMM records (dicts of strings)."""
	reader = csv.DictReader(io.StringIO(text))
	if not reader.fieldnames or any(field not in reader.fieldnames for field in REQUIRED_FIELDS):
		raise FetchError("CelesTrak returned an unexpected response: " + text[:80].strip().replace("\n", " "))
	records = []
	for row in reader:
		try:
			int(row["NORAD_CAT_ID"])
			float(row["MEAN_MOTION"])
		except (TypeError, ValueError):
			continue
		records.append({key: (value or "").strip() for key, value in row.items() if key})
	return records

def _fetch_group(name, query):
	url = f"{CELESTRAK_URL}?{query}&FORMAT=csv"
	try:
		records = parse_gp_csv(fetch(url))
		if not records:
			raise FetchError("CelesTrak returned no satellites for " + name)
	except FetchError as error:
		_record("celestrak:" + name, error, error.status)
		settings.log_event(f"Orbital data update failed ({name}): {error}")
		return False
	settings.write_json(_group_file(name), {"fetched": time.time(), "url": url, "satellites": records})
	_record("celestrak:" + name)
	return True

def _profile_norads():
	"""Satellites StarStream must have elements for: recording targets and current SSTV event satellites."""
	import events
	wanted = {profile["satellite_norad"] for profile in settings.load_profiles() if profile["satellite_norad"]}
	try:
		wanted |= events.upcoming_norads()
	except Exception:
		pass
	return wanted

def refresh(force=False):
	"""Download any orbital data that is due. Returns the number of data sets updated."""
	config = settings.load_settings()["tracking"]
	max_age = max(config["catalog_refresh_hours"] * 3600, MIN_REFRESH_SECONDS)
	updated = 0
	for name, group in GROUPS.items():
		if not config["categories"][name]:
			continue
		if source_due("celestrak:" + name, MIN_REFRESH_SECONDS if force else max_age):
			updated += _fetch_group(name, "GROUP=" + group["group"])
	# Satellites that profiles depend on but that no enabled category provides.
	load_catalog.cache_clear()
	known = load_catalog()["by_norad"]
	missing = sorted(norad for norad in _profile_norads() if norad not in known or known[norad]["category"] == EXTRA)
	extra = settings.read_json(_group_file(EXTRA), {})
	extra = extra if isinstance(extra, dict) else {}
	have = {int(record["NORAD_CAT_ID"]) for record in extra.get("satellites", [])} | set(extra.get("unavailable", []))
	is_new = bool(set(missing) - have)
	is_due = source_due("celestrak:" + EXTRA, MIN_REFRESH_SECONDS if force else max_age)
	not_backing_off = source_due("celestrak:" + EXTRA, 0)
	if missing and not_backing_off and (is_new or is_due):
		records, unavailable, failed = [], [], False
		for norad in missing:
			try:
				records += parse_gp_csv(fetch(f"{CELESTRAK_URL}?CATNR={norad}&FORMAT=csv"))
			except FetchError as error:
				if error.status is None and "unexpected response" in str(error):
					# CelesTrak has no elements for this object (for example, it has decayed).
					unavailable.append(norad)
					continue
				_record("celestrak:" + EXTRA, error, error.status)
				settings.log_event(f"Orbital data update failed (NORAD {norad}): {error}")
				failed = True
				break
		if not failed:
			settings.write_json(_group_file(EXTRA), {"fetched": time.time(), "url": CELESTRAK_URL, "satellites": records, "unavailable": unavailable})
			_record("celestrak:" + EXTRA)
			updated += 1
	if updated:
		load_catalog.cache_clear()
		settings.log_event(f"Updated orbital data from CelesTrak ({updated} data set{'s' if updated != 1 else ''}).")
	return updated

def _same_position(a, b):
	return all(a.get(key) == b.get(key) for key in ("EPOCH", "MEAN_MOTION", "ECCENTRICITY", "INCLINATION", "RA_OF_ASC_NODE", "MEAN_ANOMALY"))

def _load_catalog():
	config = settings.load_settings()["tracking"]
	names = [name for name in GROUPS if config["categories"][name]] + [EXTRA]
	key = tuple((name, os.path.getmtime(_group_file(name)) if os.path.isfile(_group_file(name)) else 0) for name in names)
	with _lock:
		if _memory["key"] == key:
			return _memory
		satellites, by_norad = [], {}
		now = time.time()
		for name in names:
			data = settings.read_json(_group_file(name))
			if not isinstance(data, dict):
				continue
			kept = []
			for record in data.get("satellites", []):
				try:
					norad = int(record["NORAD_CAT_ID"])
				except (KeyError, ValueError, TypeError):
					continue
				if norad in by_norad:
					continue
				# Docked modules and visiting vehicles share a station's exact elements:
				# show the station once and list the others with it.
				twin = next((other for other in kept if _same_position(other["omm"], record)), None) if name == "stations" else None
				if twin:
					twin["docked"].append(record.get("OBJECT_NAME", str(norad)))
					by_norad[norad] = twin
					continue
				satellite = {"norad": norad, "name": record.get("OBJECT_NAME", str(norad)), "intl_id": record.get("OBJECT_ID", ""),
					"category": name, "omm": record, "fetched": data.get("fetched", 0), "docked": []}
				kept.append(satellite)
				by_norad[norad] = satellite
			satellites += kept
		_memory.update(key=key, satellites=satellites, by_norad=by_norad)
		_skyfield.clear()
		return _memory

def load_catalog():
	"""All tracked satellites: {"satellites": [...], "by_norad": {...}} (cached in memory)."""
	return _load_catalog()

def _cache_clear():
	with _lock:
		_memory["key"] = None
load_catalog.cache_clear = _cache_clear

def get(norad):
	return load_catalog()["by_norad"].get(int(norad)) if norad is not None else None

def skyfield_satellite(norad):
	"""A ready-to-propagate skyfield object for a catalog satellite, or None."""
	entry = get(norad)
	if entry is None:
		return None
	with _lock:
		if entry["norad"] not in _skyfield:
			try:
				_skyfield[entry["norad"]] = calculations.make_satellite(entry["omm"])
			except Exception:
				return None
		return _skyfield[entry["norad"]]

def element_age_days(norad):
	satellite = skyfield_satellite(norad)
	return calculations.element_age_days(satellite) if satellite else None

def browser_omm(record):
	"""OMM record with numbers as numbers, the form satellite.js expects."""
	result = {"CCSDS_OMM_VERS": "3.0"}
	for key, value in record.items():
		if key in NUMERIC_FIELDS:
			try:
				number = float(value)
				result[key] = int(number) if key in ("NORAD_CAT_ID", "ELEMENT_SET_NO", "REV_AT_EPOCH", "EPHEMERIS_TYPE") else number
			except (TypeError, ValueError):
				result[key] = 0
		else:
			result[key] = value
	return result

def summary():
	"""Freshness of every data source, for the interface."""
	config = settings.load_settings()["tracking"]
	sources = _sources()
	now = time.time()
	categories = {}
	newest = None
	oldest = None
	for name, group in GROUPS.items():
		if not config["categories"][name]:
			continue
		entry = sources.get("celestrak:" + name, {})
		data = settings.read_json(_group_file(name))
		fetched = data.get("fetched") if isinstance(data, dict) else None
		count = len(data.get("satellites", [])) if isinstance(data, dict) else 0
		categories[name] = {"label": group["label"], "fetched": fetched, "count": count, "error": entry.get("error")}
		if fetched:
			newest = max(newest or 0, fetched)
			oldest = min(oldest or fetched, fetched)
	transmitters = settings.read_json(TRANSMITTERS_FILE, {})
	errors = [f"{categories[name]['label']}: {categories[name]['error']}" for name in categories if categories[name]["error"]]
	return {
		"categories": categories,
		"fetched": newest,
		"oldest": oldest,
		"age_days": round((now - oldest) / 86400, 2) if oldest else None,
		"stale": bool(oldest and now - oldest > STALE_AFTER_DAYS * 86400),
		"empty": not load_catalog()["satellites"],
		"errors": errors,
		"transmitters": {"fetched": transmitters.get("fetched"), "error": sources.get("satnogs", {}).get("error")},
		"attribution": {"orbits": "CelesTrak (celestrak.org)", "transmitters": "SatNOGS DB (db.satnogs.org), CC BY-SA 4.0"},
	}

# -- SatNOGS transmitters ------------------------------------------------------

def refresh_transmitters(force=False):
	config = settings.load_settings()["tracking"]
	max_age = config["transmitter_refresh_days"] * 86400
	if not source_due("satnogs", MIN_REFRESH_SECONDS if force else max_age):
		return False
	wanted = set(load_catalog()["by_norad"]) | _profile_norads()
	if not wanted:
		return False
	try:
		data = json.loads(fetch(SATNOGS_URL, timeout=60))
		if isinstance(data, dict):
			data = data.get("results", [])
		if not isinstance(data, list):
			raise FetchError("SatNOGS DB returned an unexpected response")
	except (FetchError, ValueError) as error:
		_record("satnogs", error, getattr(error, "status", None))
		settings.log_event(f"Transmitter data update failed: {error}")
		return False
	by_norad = {}
	for item in data:
		if not isinstance(item, dict) or item.get("norad_cat_id") not in wanted or not item.get("downlink_low"):
			continue
		by_norad.setdefault(str(item["norad_cat_id"]), []).append({
			"description": item.get("description") or "",
			"mode": item.get("mode") or "",
			"downlink_mhz": round(item["downlink_low"] / 1e6, 6),
			"baud": item.get("baud"),
			"service": item.get("service") or "",
			"alive": bool(item.get("alive")),
			"unconfirmed": bool(item.get("unconfirmed")),
		})
	for entries in by_norad.values():
		entries.sort(key=lambda entry: entry["downlink_mhz"])
	settings.write_json(TRANSMITTERS_FILE, {"fetched": time.time(), "by_norad": by_norad})
	_record("satnogs")
	_transmitters_memory.clear()
	settings.log_event(f"Updated transmitter data from SatNOGS DB ({len(by_norad)} satellites).")
	return True

_transmitters_memory = {}

def transmitters(norad):
	"""Known downlinks for a satellite (plus those of anything docked to it)."""
	path = TRANSMITTERS_FILE
	mtime = os.path.getmtime(path) if os.path.isfile(path) else 0
	with _lock:
		if _transmitters_memory.get("mtime") != mtime:
			data = settings.read_json(path, {})
			_transmitters_memory.update(mtime=mtime, by_norad=data.get("by_norad", {}) if isinstance(data, dict) else {})
		return list(_transmitters_memory["by_norad"].get(str(norad), []))

def transmitter_counts():
	transmitters(0)
	with _lock:
		return {int(norad): len(entries) for norad, entries in _transmitters_memory.get("by_norad", {}).items()}
