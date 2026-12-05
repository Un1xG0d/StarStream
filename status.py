"""Lightweight system health for the status panel.

Everything is read from /sys and /proc (no subprocesses) and cached for a few
seconds, so the dashboard can refresh without loading the Raspberry Pi.
"""
import glob
import os
import shutil
import socket
import subprocess
import threading
import time

import settings

TUNNEL_FILE = os.path.join(settings.RUNTIME_DIR, "tunnel.json")
TUNNEL_STALE_SECONDS = 120
SERVICES = ["starstream", "starstream-tunnel", "starstream-notify"]

# USB IDs of RTL2832U-based receivers (vendor 0bda), including the RTL-SDR Blog V3/V4.
RTL_USB_IDS = {("0bda", "2838"), ("0bda", "2832")}

_lock = threading.Lock()
_cache = {}
_cpu_sample = None

def _cached(key, max_age, producer):
	with _lock:
		entry = _cache.get(key)
		if entry and time.time() - entry[0] < max_age:
			return entry[1]
	value = producer()
	with _lock:
		_cache[key] = (time.time(), value)
	return value

def _read(path):
	try:
		with open(path) as file:
			return file.read().strip()
	except OSError:
		return None

def boot_id():
	"""An ID that changes on every boot (used to send the startup email once per boot)."""
	return _read("/proc/sys/kernel/random/boot_id") or "unknown-boot"

def sdr_devices():
	"""Find RTL-SDR receivers on the USB bus. Returns None where /sys is unavailable (not Linux)."""
	if not os.path.isdir("/sys/bus/usb/devices"):
		return None
	devices = []
	for vendor_path in glob.glob("/sys/bus/usb/devices/*/idVendor"):
		base = os.path.dirname(vendor_path)
		ids = (_read(vendor_path), _read(os.path.join(base, "idProduct")))
		if ids in RTL_USB_IDS:
			devices.append({
				"usb_id": ":".join(ids),
				"manufacturer": _read(os.path.join(base, "manufacturer")) or "",
				"product": _read(os.path.join(base, "product")) or "RTL2832U",
				"serial": _read(os.path.join(base, "serial")) or "",
			})
	return devices

def cpu_temperature():
	raw = _read("/sys/class/thermal/thermal_zone0/temp")
	try:
		return round(int(raw) / 1000, 1)
	except (TypeError, ValueError):
		return None

def cpu_percent():
	"""CPU use since the previous call, from /proc/stat."""
	global _cpu_sample
	line = (_read("/proc/stat") or "").split("\n")[0].split()
	if len(line) < 5 or line[0] != "cpu":
		return None
	values = [int(value) for value in line[1:9]]
	idle, total = values[3] + (values[4] if len(values) > 4 else 0), sum(values)
	previous, _cpu_sample = _cpu_sample, (idle, total)
	if previous is None or total == previous[1]:
		return None
	return round(100 * (1 - (idle - previous[0]) / (total - previous[1])), 1)

def memory():
	info = {}
	for line in (_read("/proc/meminfo") or "").split("\n"):
		parts = line.split()
		if len(parts) >= 2 and parts[0] in ("MemTotal:", "MemAvailable:"):
			info[parts[0]] = int(parts[1]) // 1024
	if "MemTotal:" not in info or "MemAvailable:" not in info:
		return None
	return {"total_mb": info["MemTotal:"], "used_mb": info["MemTotal:"] - info["MemAvailable:"]}

def disk():
	try:
		usage = shutil.disk_usage(settings.RECORDINGS_DIR if os.path.isdir(settings.RECORDINGS_DIR) else settings.BASE_DIR)
	except OSError:
		return None
	return {"total_mb": usage.total // 1048576, "free_mb": usage.free // 1048576}

def internet_reachable():
	"""One short TCP handshake to a public DNS server, cached for a minute."""
	def check():
		for host in ("1.1.1.1", "8.8.8.8"):
			try:
				socket.create_connection((host, 53), timeout=3).close()
				return True
			except OSError:
				continue
		return False
	return _cached("internet", 60, check)

# Wi-Fi names that look like a phone tether. Matched as substrings, case-insensitive,
# so "Alan's iPhone 17 Pro" and "Android Hotspot" both qualify.
HOTSPOT_MARKERS = ("phone", "hotspot")

def wifi_ssid():
	"""Current Wi-Fi network name, or None when unknown / not on Wi-Fi."""
	def read():
		if shutil.which("iwgetid"):
			try:
				result = subprocess.run(["iwgetid", "-r"], capture_output=True, text=True, timeout=5)
				ssid = (result.stdout or "").strip()
				if result.returncode == 0 and ssid:
					return ssid
			except (OSError, subprocess.SubprocessError):
				pass
		if shutil.which("nmcli"):
			try:
				result = subprocess.run(
					["nmcli", "-t", "-f", "ACTIVE,SSID", "dev", "wifi"],
					capture_output=True, text=True, timeout=5)
			except (OSError, subprocess.SubprocessError):
				result = None
			if result and result.returncode == 0:
				for line in (result.stdout or "").splitlines():
					# tabular: "yes:Network Name" (SSID may contain colons)
					active, _, rest = line.partition(":")
					if active == "yes" and rest.strip():
						return rest.strip()
		return None
	return _cached("wifi_ssid", 15, read)

def is_phone_hotspot(ssid=None):
	"""True when the Wi-Fi name looks like a phone tether / personal hotspot."""
	name = wifi_ssid() if ssid is None else ssid
	if not name:
		return False
	lowered = name.casefold()
	return any(marker in lowered for marker in HOTSPOT_MARKERS)

def tunnel():
	"""State written by the tunnel service. A missing heartbeat means the service is not running."""
	state = settings.read_json(TUNNEL_FILE)
	configured = bool(os.getenv("NGROK_AUTHTOKEN"))
	if not isinstance(state, dict):
		return {"status": "stopped" if configured else "not_configured", "url": None, "error": None, "since": None}
	fresh = time.time() - state.get("updated", 0) <= TUNNEL_STALE_SECONDS and state.get("boot_id") == boot_id()
	if not fresh:
		return {"status": "stopped" if configured else "not_configured", "url": None,
			"error": "The tunnel service is not running" if configured else None, "since": None}
	return {"status": state.get("status", "unknown"), "url": state.get("url") if state.get("status") == "online" else None,
		"error": state.get("error"), "since": state.get("since")}

def services():
	"""systemd state of the StarStream services (one `systemctl` call, cached)."""
	def check():
		if not shutil.which("systemctl"):
			return None
		try:
			result = subprocess.run(["systemctl", "is-active"] + SERVICES, capture_output=True, text=True, timeout=5)
		except (OSError, subprocess.SubprocessError):
			return None
		states = result.stdout.split()
		return {name: (states[index] if index < len(states) else "unknown") for index, name in enumerate(SERVICES)}
	return _cached("services", 30, check)

def version():
	def read():
		try:
			result = subprocess.run(["git", "log", "-1", "--format=%h|%cs"], cwd=settings.BASE_DIR, capture_output=True, text=True, timeout=5)
			commit, _, date = result.stdout.strip().partition("|")
			return {"commit": commit or None, "date": date or None}
		except (OSError, subprocess.SubprocessError):
			return {"commit": None, "date": None}
	return _cached("version", 3600, read)

def system():
	def collect():
		try:
			load = round(os.getloadavg()[0], 2)
		except OSError:
			load = None
		return {
			"hostname": socket.gethostname(),
			"cpu_temp_c": cpu_temperature(),
			"cpu_percent": cpu_percent(),
			"load_1m": load,
			"memory": memory(),
			"disk": disk(),
			"uptime_s": _uptime(),
		}
	return _cached("system", 10, collect)

def _uptime():
	raw = _read("/proc/uptime")
	try:
		return int(float(raw.split()[0]))
	except (AttributeError, ValueError, IndexError):
		return None

def sdr():
	return _cached("sdr", 10, sdr_devices)
