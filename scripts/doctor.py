"""Health check for a StarStream installation: `make doctor`.

Prints one line per check:
	[ OK ]  works
	[WARN]  optional feature unavailable, or something worth a look
	[FAIL]  StarStream cannot do its job until this is fixed
and exits with status 1 when anything failed. It only reads; nothing is changed.
"""
import glob
import importlib
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

MODULES = ["flask", "waitress", "skyfield", "numpy", "PIL", "gps3", "pyngrok", "dotenv", "requests", "openai"]
CREDENTIALS = ["GMAIL_ADDRESS", "GMAIL_APP_PASSWORD", "NGROK_AUTHTOKEN", "OPENAI_API_KEY"]
LINUX = sys.platform.startswith("linux")

TAGS = {"ok": " OK ", "warn": "WARN", "fail": "FAIL"}

counts = {"ok": 0, "warn": 0, "fail": 0}

def report(level, text, hint=None):
	counts[level] += 1
	print(f"  [{TAGS[level]}] {text}")
	if hint and level != "ok":
		print(f"         {hint}")

def section(title):
	print(f"\n{title}")

def run(command, timeout=10):
	"""Run a program and return (exit status, output). Status is None when it could not be run."""
	try:
		result = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
		return result.returncode, (result.stdout + result.stderr).strip()
	except (OSError, subprocess.SubprocessError):
		return None, ""

def read(path):
	try:
		with open(path) as file:
			return file.read().strip()
	except OSError:
		return None

# ---------------------------------------------------------------------------

def check_python():
	section("Python")
	version = sys.version_info
	report("ok" if version >= (3, 9) else "fail", f"Python {version.major}.{version.minor}.{version.micro}", "StarStream needs Python 3.9 or newer.")
	in_venv = os.path.realpath(sys.prefix).startswith(os.path.realpath(os.path.join(BASE_DIR, ".venv")))
	report("ok" if in_venv else "warn", "Running from the StarStream environment (.venv)" if in_venv else "Not running from .venv", "Use `make doctor` so the same Python as the services is checked.")
	missing = []
	for name in MODULES:
		try:
			importlib.import_module(name)
		except Exception:
			missing.append(name)
	report("fail" if missing else "ok", "Python packages" + (f" missing: {', '.join(missing)}" if missing else " installed"), "Run `make install`.")
	return not missing

def check_programs(settings):
	section("Radio programs")
	import controls
	for program, purpose, required in [
		(controls.RTL_FM, "receives radio", True),
		(controls.SOX, "turns the signal into audio files", True),
		(controls.MULTIMON, "decodes packet radio", False),
	]:
		found = shutil.which(program)
		report("ok" if found else ("fail" if required else "warn"), f"{os.path.basename(program)} ({purpose})" + ("" if found else " not found"), "Run `make install`.")
	if shutil.which(controls.SOX):
		# The wording of sox's own format list differs between systems, so write a tiny file and see.
		with tempfile.TemporaryDirectory() as folder:
			sample = os.path.join(folder, "check.mp3")
			run([controls.SOX, "-n", "-r", "8000", "-c", "1", sample, "trim", "0", "0.2"])
			can_write = os.path.isfile(sample) and os.path.getsize(sample) > 0
		report("ok" if can_write else "fail", "sox can write MP3" if can_write else "sox cannot write MP3", "Install libsox-fmt-mp3 (run `make install`).")
	problem = settings.satdump_problem()
	if not problem:
		report("ok", "SatDump (decodes weather images)")
	elif "not installed" in problem:
		report("warn", "SatDump not found: weather images are unavailable", "Run `make install`, or see https://www.satdump.org/")
	else:
		report("warn", "SatDump is installed but cannot start on this system: weather images are unavailable",
			"It needs Raspberry Pi OS 12 (bookworm) or newer. Everything else works on this system.")

def check_receiver():
	section("Receiver")
	import status
	devices = status.sdr_devices()
	if devices is None:
		report("warn", "USB devices cannot be listed on this system")
		return
	if devices:
		for device in devices:
			label = " ".join(part for part in (device["manufacturer"], device["product"]) if part)
			report("ok", f"RTL-SDR found: {label} ({device['usb_id']})")
	else:
		report("fail", "No RTL-SDR receiver found on USB", "Plug it in (preferably into a USB 2 port or powered hub) and run `make doctor` again.")
	loaded = read("/proc/modules") or ""
	# The radio programs take the receiver away from the kernel driver each time they start, so a
	# loaded driver is not an error; switching it off (the installer does) just avoids the detour.
	kernel_sdr = any(name in loaded for name in ("dvb_usb_rtl28xxu", "rtl2832_sdr"))
	if not kernel_sdr:
		report("ok", "Kernel RTL/DVB driver is not in the way")
	elif os.path.exists("/etc/modprobe.d/starstream-rtlsdr.conf"):
		report("warn", "The kernel RTL/DVB driver stays loaded until the next restart",
			"Recording often still works. Restart the Raspberry Pi when convenient: `sudo reboot`.")
	else:
		report("warn", "The kernel RTL/DVB driver is loaded", "Run `make install`, then restart the Raspberry Pi.")
	if shutil.which("id"):
		_status, groups = run(["id", "-nG"])
		_status, all_groups = run(["id", "-nG", os.environ.get("USER", "")])
		member = "plugdev" in (groups.split() + all_groups.split())
		report("ok" if member else "warn", "User is in the plugdev group" if member else "User is not in the plugdev group", "Run `make install` so the receiver can be opened without sudo.")

def check_gps():
	section("GPS")
	try:
		connection = socket.create_connection(("127.0.0.1", 2947), timeout=3)
	except OSError:
		# gpsd lives in /usr/sbin, which is not always on the search path.
		search_path = os.pathsep.join([os.environ.get("PATH", ""), "/usr/sbin", "/sbin"])
		if shutil.which("gpsd", path=search_path):
			report("warn", "gpsd is not answering: the saved or manual location is used", "Check with `systemctl status gpsd.socket`.")
		else:
			report("warn", "gpsd is not installed: the saved or manual location is used", "Run `make install`.")
		return
	fix, devices = None, None
	try:
		connection.settimeout(3)
		connection.sendall(b'?WATCH={"enable":true,"json":true}\n')
		buffer, deadline = b"", time.time() + 6
		while time.time() < deadline and fix is None:
			try:
				chunk = connection.recv(4096)
			except socket.timeout:
				continue
			if not chunk:
				break
			buffer += chunk
			while b"\n" in buffer:
				line, buffer = buffer.split(b"\n", 1)
				try:
					message = json.loads(line)
				except ValueError:
					continue
				if message.get("class") == "DEVICES":
					devices = message.get("devices", [])
				elif message.get("class") == "TPV":
					fix = message.get("mode", 0)
	except OSError:
		pass
	finally:
		connection.close()
	report("ok", "gpsd is running")
	if devices is not None and not devices:
		report("warn", "No GPS receiver is connected: the saved or manual location is used", "Plug in the USB GPS receiver. StarStream works without it once a location is saved.")
	elif fix is not None and fix >= 2:
		report("ok", f"GPS has a {'3D' if fix >= 3 else '2D'} position fix")
	else:
		report("warn", "GPS receiver has no position fix yet", "It needs a view of the sky and can take several minutes after power-up.")

def check_configuration(settings):
	section("Configuration")
	env_path = os.path.join(BASE_DIR, ".env")
	if os.path.isfile(env_path):
		mode = stat.S_IMODE(os.stat(env_path).st_mode)
		private = mode & 0o077 == 0
		report("ok" if private else "warn", ".env is readable only by you" if private else f".env can be read by other users (mode {mode:o})", "Run `chmod 600 .env`.")
	else:
		report("warn", ".env does not exist: email, remote access and speech-to-text are off", "Run `make install` to create it from .env.example.")
	set_keys = [key for key in CREDENTIALS if os.getenv(key)]
	mail = os.getenv("GMAIL_ADDRESS") and os.getenv("GMAIL_APP_PASSWORD")
	report("ok" if mail else "warn", "Start-up email is configured" if mail else "Start-up email is not configured (GMAIL_ADDRESS, GMAIL_APP_PASSWORD)")
	report("ok" if "NGROK_AUTHTOKEN" in set_keys else "warn", "Remote access is configured" if "NGROK_AUTHTOKEN" in set_keys else "Remote access is not configured (NGROK_AUTHTOKEN)")
	report("ok", "Speech-to-text is configured" if "OPENAI_API_KEY" in set_keys else "Speech-to-text is off (optional; OPENAI_API_KEY)")
	report("ok" if settings.password_is_set() else "fail", "A dashboard password is set" if settings.password_is_set() else "No dashboard password is set", "Run `make configure`.")
	for path, label in [(settings.DATA_DIR, "data"), (settings.LOG_DIR, "logs"), (settings.RECORDINGS_DIR, "media/recordings"), (settings.IMAGES_DIR, "media/images")]:
		writable = os.path.isdir(path) and os.access(path, os.W_OK)
		if not writable:
			report("fail", f"The {label} folder is missing or not writable: {path}", "Run `make install`. If files there belong to root, run `sudo chown -R $USER .` in the StarStream folder.")
	if all(os.path.isdir(path) and os.access(path, os.W_OK) for path in (settings.DATA_DIR, settings.LOG_DIR, settings.RECORDINGS_DIR, settings.IMAGES_DIR)):
		report("ok", "Data, log and media folders are writable")
	usage = shutil.disk_usage(BASE_DIR)
	free_gb = usage.free / 1e9
	report("ok" if free_gb >= 2 else ("warn" if free_gb >= 0.5 else "fail"), f"{free_gb:.1f} GB of free disk space", "Delete old recordings on the Recordings page.")
	import station
	last_fix = settings.read_json(station.LAST_FIX_FILE)
	manual = settings.load_settings()["station"]
	known = isinstance(last_fix, dict) or (manual["manual_lat"] is not None and manual["manual_lon"] is not None)
	report("ok" if known else "warn", "A station location is saved" if known else "No station location yet", "It is saved at the first GPS fix, or enter it under Settings > Station.")

def check_services(settings):
	section("Services")
	import status
	if not shutil.which("systemctl"):
		report("warn", "systemd is not available here (fine on a development computer)")
	else:
		for name in status.SERVICES:
			_code, enabled = run(["systemctl", "is-enabled", name])
			_code, active = run(["systemctl", "is-active", name])
			good = active == "active" and enabled == "enabled"
			report("ok" if good else "fail", f"{name}: {active or 'unknown'}, {enabled or 'not installed'}", f"Run `make install`, then look at `journalctl -u {name} -n 50`.")
		_code, synced = run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"])
		if synced:
			report("ok" if synced == "yes" else "warn", "The clock is synchronised" if synced == "yes" else "The clock is not synchronised yet", "Pass times depend on the clock. It corrects itself once the Pi is online.")
	app_status = None
	base = f"http://127.0.0.1:{settings.PORT}"
	try:
		with urllib.request.urlopen(base + "/healthz", timeout=5) as response:
			response.read()
		report("ok", f"The dashboard answers on port {settings.PORT}")
	except (OSError, ValueError):
		# Without systemd (a development computer) a stopped app is expected, not a fault.
		report("fail" if shutil.which("systemctl") else "warn", f"The dashboard does not answer on port {settings.PORT}",
			"Start it with `make start` (or `make dev` on a development computer).")
	else:
		try:
			# The same token the tunnel and notify services use; only accepted from this machine.
			request = urllib.request.Request(base + "/api/status", headers={"X-StarStream-Token": settings.internal_token()})
			with urllib.request.urlopen(request, timeout=15) as response:
				app_status = json.load(response)
		except (OSError, ValueError):
			report("warn", "The dashboard is running but its status could not be read")
	if LINUX and "StarStream/boot.sh" in (read("/etc/crontab") or ""):
		report("fail", "The old start-up line (boot.sh) is still in /etc/crontab", "Run `make install` to remove it; otherwise two copies fight over the receiver.")
	return app_status

def check_online(settings, app_status):
	section("Internet and satellite data")
	import status
	online = status.internet_reachable()
	report("ok" if online else "warn", "Internet connection" if online else "No internet connection: saved satellite data is used and remote access is off")
	cache = sorted(glob.glob(os.path.join(settings.CACHE_DIR, "*")))
	if app_status:
		data = app_status["catalog"]
		if data["empty"]:
			report("fail" if online else "warn", "No satellite data has been downloaded yet", "It is fetched automatically when the Pi is online; see Settings > System.")
		elif data["stale"]:
			report("warn", f"Satellite data is {data['age_days']:.0f} days old: pass times are getting less accurate", "It refreshes automatically when the Pi is online.")
		else:
			report("ok", f"Satellite data is {data['age_days']:.1f} days old")
		ssid = status.wifi_ssid()
		if ssid:
			if status.is_phone_hotspot(ssid):
				report("ok", f"Wi-Fi: '{ssid}' (phone hotspot: tunnel and start-up email are allowed)")
			else:
				report("ok", f"Wi-Fi: '{ssid}' (home network: use the local address; tunnel and start-up email stay off)")
		tunnel = app_status["tunnel"]
		if tunnel["status"] == "online":
			report("ok", "Remote access is online (the address is on the dashboard and in the start-up email)")
		elif tunnel["status"] == "not_configured":
			pass  # already reported under Configuration
		elif tunnel["status"] == "blocked" and not status.is_phone_hotspot(ssid):
			report("ok", "Remote access is off on this Wi-Fi (expected on a home network)")
		else:
			report("warn", f"Remote access is {tunnel['status']}" + (f": {tunnel['error']}" if tunnel.get("error") else ""), "Look at `journalctl -u starstream-tunnel -n 50`.")
		for warning in app_status.get("warnings", []):
			report("warn", str(warning))
	elif not cache:
		report("warn", "No satellite data has been downloaded yet")

def main():
	print(f"StarStream check  ({BASE_DIR})")
	if not check_python():
		print("\nThe remaining checks need the Python packages. Run `make install` first.")
		return 1
	try:
		import settings
	except Exception as error:
		report("fail", f"StarStream's settings could not be loaded: {error}")
		return 1
	check_programs(settings)
	if LINUX:
		check_receiver()
		check_gps()
	else:
		section("Receiver and GPS")
		report("warn", "Hardware checks are skipped: this is not a Raspberry Pi (Linux) system")
	check_configuration(settings)
	app_status = check_services(settings)
	check_online(settings, app_status)
	print(f"\n{counts['ok']} OK, {counts['warn']} warning(s), {counts['fail']} failure(s)")
	if counts["fail"]:
		print("Fix the [FAIL] lines first. Details: `make logs`.")
	return 1 if counts["fail"] else 0

if __name__ == "__main__":
	sys.exit(main())
