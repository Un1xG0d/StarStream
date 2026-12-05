"""Ground-station location.

The USB GPS receiver (read through gpsd with the gps3 library) is the primary
source. The last good fix is saved to disk, so a temporary loss of signal, or a
boot without a fix, still gives the tracker a location to work with. Manual
coordinates from the settings are the fallback, or can be forced.

Everything here stays on the Raspberry Pi: no coordinates are sent anywhere.
"""
import json
import math
import os
import socket
import threading
import time

from gps3 import agps3

import settings

LAST_FIX_FILE = os.path.join(settings.DATA_DIR, "last_fix.json")
# A fixed ground station only needs an occasional good fix. Keep calling it "live"
# for a while after the last TPV so brief gpsd gaps do not flap the dashboard.
FIX_FRESH_SECONDS = 30 * 60
SAVE_INTERVAL_SECONDS = 600  # write the fix to disk at most this often (protects the SD card)
SAVE_DISTANCE_M = 200        # ...unless the station has moved this far
RECONNECT_SECONDS = 30
GPSD_HOST = "127.0.0.1"
GPSD_PORT = 2947

def distance_m(lat_1, lon_1, lat_2, lon_2):
	"""Approximate ground distance between two points (fine for short distances)."""
	mean_lat = math.radians((lat_1 + lat_2) / 2)
	d_lat = math.radians(lat_2 - lat_1) * 6371000
	d_lon = math.radians(lon_2 - lon_1) * 6371000 * math.cos(mean_lat)
	return math.hypot(d_lat, d_lon)

def _number(value):
	return value if isinstance(value, (int, float)) and not isinstance(value, bool) and value == value else None

class Station:
	def __init__(self):
		self._lock = threading.Lock()
		self._thread = None
		self._stop = threading.Event()
		self.gpsd_connected = False
		self.gpsd_error = "Not started"
		self.devices = []          # device paths reported by gpsd
		self.mode = 0              # gpsd fix mode: 0/1 none, 2 = 2D, 3 = 3D
		self.satellites_used = None
		self.satellites_visible = None
		self.hdop = None
		self.accuracy_m = None
		self.fix = None            # last live fix {lat, lon, alt_m, time}
		self.cached = settings.read_json(LAST_FIX_FILE)
		if not (isinstance(self.cached, dict) and _number(self.cached.get("lat")) is not None and _number(self.cached.get("lon")) is not None):
			self.cached = None
		self._last_saved = 0

	# -- GPS reader thread ---------------------------------------------------

	def start(self):
		if self._thread is None:
			self._thread = threading.Thread(target=self._run, name="gps", daemon=True)
			self._thread.start()

	def stop(self):
		self._stop.set()

	def _run(self):
		while not self._stop.is_set():
			try:
				self._read_gpsd()
			except Exception as error:  # never let the GPS thread die
				self._set_disconnected(f"GPS reader error: {error}")
			self._stop.wait(RECONNECT_SECONDS)

	def _set_disconnected(self, message):
		with self._lock:
			self.gpsd_connected = False
			self.gpsd_error = message
			self.devices = []
			self.mode = 0
			self.satellites_used = None
			self.satellites_visible = None

	def _read_gpsd(self):
		# gps3 prints every failed connection to the log, so check quietly first that gpsd is listening.
		try:
			socket.create_connection((GPSD_HOST, GPSD_PORT), timeout=3).close()
		except OSError:
			self._set_disconnected("gpsd is not running or not reachable on port 2947")
			return
		gpsd_socket = agps3.GPSDSocket()
		gpsd_socket.connect(GPSD_HOST, GPSD_PORT)
		try:
			if gpsd_socket.streamSock is None:
				raise OSError("no socket")
			gpsd_socket.streamSock.getpeername()
		except OSError:
			self._set_disconnected("gpsd is not running or not reachable on port 2947")
			return
		gpsd_socket.watch()
		with self._lock:
			self.gpsd_connected = True
			self.gpsd_error = ""
		last_data = time.time()
		try:
			while not self._stop.is_set():
				response = gpsd_socket.next(timeout=2)
				if response is None:
					if time.time() - last_data > 60:
						self._set_disconnected("gpsd stopped sending data")
						return
					continue
				if response == "":
					self._set_disconnected("gpsd closed the connection")
					return
				last_data = time.time()
				self._handle(response)
		finally:
			try:
				gpsd_socket.close()
			except OSError:
				pass

	def _handle(self, response):
		try:
			data = json.loads(response)
		except ValueError:
			return
		if not isinstance(data, dict):
			return
		kind = data.get("class")
		with self._lock:
			if kind == "DEVICES":
				self.devices = [device.get("path") for device in data.get("devices", []) if isinstance(device, dict) and device.get("path")]
			elif kind == "DEVICE":
				path = data.get("path")
				if path and data.get("activated") and path not in self.devices:
					self.devices.append(path)
				elif path and not data.get("activated") and path in self.devices:
					self.devices.remove(path)
			elif kind == "SKY":
				satellites = data.get("satellites")
				if isinstance(satellites, list):
					self.satellites_visible = len(satellites)
					self.satellites_used = sum(1 for satellite in satellites if isinstance(satellite, dict) and satellite.get("used"))
				elif _number(data.get("uSat")) is not None:
					self.satellites_used = int(data["uSat"])
					self.satellites_visible = int(data["nSat"]) if _number(data.get("nSat")) is not None else None
				if _number(data.get("hdop")) is not None:
					self.hdop = round(data["hdop"], 1)
			elif kind == "TPV":
				self.mode = data.get("mode") if isinstance(data.get("mode"), int) else 0
				# After `make restart`, gpsd often sends TPV before (or without) a DEVICES
				# list. Treat the path on the fix as proof the receiver is attached.
				path = data.get("device")
				if path and path not in self.devices:
					self.devices.append(path)
				lat, lon = _number(data.get("lat")), _number(data.get("lon"))
				if self.mode >= 2 and lat is not None and lon is not None and -90 <= lat <= 90 and -180 <= lon <= 180:
					altitude = _number(data.get("altMSL"))
					if altitude is None:
						altitude = _number(data.get("alt"))
					if altitude is None and self.fix:
						altitude = self.fix.get("alt_m")
					self.fix = {"lat": lat, "lon": lon, "alt_m": altitude, "time": time.time()}
					errors = [value for value in (_number(data.get("epx")), _number(data.get("epy"))) if value is not None]
					horizontal = _number(data.get("eph"))
					if horizontal is not None:
						self.accuracy_m = round(horizontal, 1)
					elif errors:
						self.accuracy_m = round(max(errors), 1)
					self._maybe_save()

	def _maybe_save(self):
		"""Persist the fix occasionally so it survives restarts. Called with the lock held."""
		now = time.time()
		moved = self.cached is None or distance_m(self.cached["lat"], self.cached["lon"], self.fix["lat"], self.fix["lon"]) > SAVE_DISTANCE_M
		if moved or now - self._last_saved > SAVE_INTERVAL_SECONDS:
			self.cached = dict(self.fix)
			self._last_saved = now
			try:
				settings.write_json(LAST_FIX_FILE, self.cached)
			except OSError:
				pass

	# -- Public API ----------------------------------------------------------

	def location(self):
		"""Return the location to use right now, and where it came from.

		source is one of: "gps" (live fix), "gps_cached" (last known fix),
		"manual" (settings) or "none".
		"""
		station_settings = settings.load_settings()["station"]
		manual = None
		if station_settings["manual_lat"] is not None and station_settings["manual_lon"] is not None:
			manual = {"lat": station_settings["manual_lat"], "lon": station_settings["manual_lon"],
				"alt_m": station_settings["manual_alt_m"], "source": "manual", "time": None}
		if station_settings["location_mode"] == "manual" and manual:
			return manual
		with self._lock:
			if self.fix and time.time() - self.fix["time"] <= FIX_FRESH_SECONDS:
				return {"lat": self.fix["lat"], "lon": self.fix["lon"], "alt_m": self._altitude(self.fix, station_settings),
					"source": "gps", "time": self.fix["time"]}
			last = self.fix or self.cached
			if last:
				return {"lat": last["lat"], "lon": last["lon"], "alt_m": self._altitude(last, station_settings),
					"source": "gps_cached", "time": last.get("time")}
		if manual:
			return manual
		return {"lat": None, "lon": None, "alt_m": None, "source": "none", "time": None}

	@staticmethod
	def _altitude(fix, station_settings):
		# A 2D fix has no altitude; fall back to the configured station altitude.
		return fix["alt_m"] if fix.get("alt_m") is not None else station_settings["manual_alt_m"]

	def status(self):
		"""GPS and location details for the status panel."""
		location = self.location()
		with self._lock:
			live = bool(self.fix and time.time() - self.fix["time"] <= FIX_FRESH_SECONDS)
			# After restart, DEVICES may lag behind; a disk-cached fix still means the station is fine.
			has_saved = bool(self.cached) or location["source"] in ("gps", "gps_cached")
			has_receiver = bool(self.devices) or live or bool(self.fix) or bool(self.cached)
			if live:
				fix = "3d" if self.mode >= 3 else "2d"
			elif has_saved:
				# Keep the last good fix for a fixed station; do not flap to "searching"/no_device
				# while gpsd reconnects or before the DEVICES sentence arrives.
				fix = "cached"
			elif not self.gpsd_connected:
				fix = "unavailable"
			elif not has_receiver:
				fix = "no_device"
			else:
				fix = "searching"
			return {
				"location": location,
				"gpsd_connected": self.gpsd_connected,
				"gpsd_error": self.gpsd_error,
				"devices": list(self.devices),
				"fix": fix,
				"satellites_used": self.satellites_used,
				"satellites_visible": self.satellites_visible,
				"hdop": self.hdop,
				"accuracy_m": self.accuracy_m if live else None,
			}

station = Station()
