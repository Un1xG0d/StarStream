"""Checks on the project itself: install files, the email text, and rules the code base must keep."""
import os
import re
import subprocess

import pytest
from conftest import ROOT

import mailer
import notify
import settings
import tunnel

SOURCE_SUFFIXES = (".py", ".html", ".js", ".css", ".sh", ".service", ".md", ".txt", ".example")
SKIPPED_FOLDERS = {".git", ".venv", "__pycache__", "vendor", "data", "logs", "media", "recordings", "images", "fixtures", ".pytest_cache", "node_modules"}

def project_files():
	for folder, folders, files in os.walk(ROOT):
		folders[:] = [name for name in folders if name not in SKIPPED_FOLDERS]
		for name in files:
			if name.endswith(SOURCE_SUFFIXES) or name == "Makefile":
				yield os.path.join(folder, name)

def read(path):
	with open(path, encoding="utf-8", errors="replace") as file:
		return file.read()

def test_nothing_is_tied_to_one_user_or_folder():
	"""The original scripts assumed the user `admin` and /home/admin/StarStream."""
	for path in project_files():
		if os.path.basename(path) == "test_project.py":
			continue
		assert "/home/admin" not in read(path), path

def test_service_files_are_templates():
	for name in ("starstream", "starstream-tunnel", "starstream-notify"):
		text = read(os.path.join(ROOT, "systemd", name + ".service"))
		assert "User=@USER@" in text and "WorkingDirectory=@APP_DIR@" in text
		assert "ExecStart=@APP_DIR@/.venv/bin/python " in text
		assert "Restart=always" in text and "WantedBy=multi-user.target" in text
		assert "User=root" not in text
	web = read(os.path.join(ROOT, "systemd", "starstream.service"))
	assert "AmbientCapabilities=CAP_NET_BIND_SERVICE" in web
	assert "CapabilityBoundingSet=CAP_NET_BIND_SERVICE" in web

def test_installer_is_valid_and_careful():
	script = os.path.join(ROOT, "scripts", "install.sh")
	assert subprocess.run(["bash", "-n", script]).returncode == 0
	text = read(script)
	assert "set -euo pipefail" in text
	assert "if [ ! -f .env ]" in text                       # an existing .env is never replaced
	assert "chmod 600 .env" in text
	assert not re.search(r"rm -rf? +(data|logs|media|static)\b", text)  # user data is never deleted
	assert "crontab.starstream-backup" in text              # the old cron line is backed up before removal

def test_env_example_has_no_values_and_env_is_ignored():
	for line in read(os.path.join(ROOT, ".env.example")).splitlines():
		if line and not line.startswith("#"):
			key, _, value = line.partition("=")
			assert value == "", f"{key} has a value in .env.example"
	ignored = {line.strip() for line in read(os.path.join(ROOT, ".gitignore")).splitlines() if line.strip() and not line.strip().startswith("#")}
	assert ".env" in ignored and "data/" in ignored
	for key in ("GMAIL_ADDRESS", "GMAIL_APP_PASSWORD", "NGROK_AUTHTOKEN", "OPENAI_API_KEY", "N2YO_API_KEY"):
		assert key in read(os.path.join(ROOT, ".env.example"))

def test_the_application_is_called_starstream_everywhere():
	pattern = re.compile(r"starstream[\s_-]*v?2\b|\bv2\b|version 2\b", re.I)
	for path in project_files():
		if os.path.basename(path) == "test_project.py":
			continue
		for number, line in enumerate(read(path).splitlines(), 1):
			assert not pattern.search(line), f"{path}:{number}: {line.strip()}"

def test_nothing_can_transmit():
	"""StarStream is receive-only. No program that keys a transmitter is ever started."""
	for name in ("controls.py", "tracker.py", "sstv.py", "web.py"):
		text = read(os.path.join(ROOT, name))
		for program in ("rpitx", "hackrf_transfer", "rtl_tx", "sendiq", "direwolf", "beacon", "kissattach"):
			assert program not in text, f"{name} mentions {program}"
	assert all(profile["frequency_mhz"] != 145.99 for profile in settings.load_profiles())

def test_n2yo_is_not_required():
	for name in os.listdir(ROOT):
		if name.endswith(".py"):
			assert "N2YO" not in read(os.path.join(ROOT, name)), name

# -- the start-up email ---------------------------------------------------------

STATUS = {
	"station": {"fix": "3d", "satellites_used": 9, "location": {"source": "gps", "lat": 42.123456, "lon": -71.123456}},
	"sdr": {"detected": True, "devices": [{"product": "RTL2838UHIDIR"}]},
	"next": {"satellite": "ISS (ZARYA)", "start": 1796428800},
}

def test_startup_email_has_the_address_and_station_state():
	subject, body = mailer.startup_message("12-05-2026 08:00", "https://example.ngrok-free.app", STATUS)
	assert subject == "StarStream"
	assert "StarStream started at: 12-05-2026 08:00" in body
	assert "Dashboard URL: https://example.ngrok-free.app" in body
	assert "GPS: 3D fix (9 satellites)" in body and "SDR: detected (RTL2838UHIDIR)" in body
	assert "Next recording: ISS (ZARYA)" in body and "Everything started normally." in body

def test_startup_email_does_not_contain_the_station_coordinates():
	_subject, body = mailer.startup_message("12-05-2026 08:00", "https://example.ngrok-free.app", STATUS)
	assert "42.12" not in body and "71.12" not in body

def test_startup_email_reports_problems():
	status = {"station": {"fix": "no_device", "location": {"source": "none"}}, "sdr": {"detected": False, "devices": []}, "next": None}
	subject, body = mailer.startup_message("12-05-2026 08:00", "http://starstream.local:8000", status, tunnel_note="The ngrok tunnel is not online: no internet connection.")
	assert subject == "StarStream (needs attention)"
	assert "Tunnel: not available" in body and "SDR: NOT detected" in body and "GPS: receiver not detected" in body
	assert body.index("Needs attention:") < body.index("- The ngrok tunnel is not online")

def test_startup_email_treats_cached_gps_as_healthy():
	"""Right after boot the email often sees a saved fix before live gpsd catches up."""
	status = {
		"station": {"fix": "cached", "location": {"source": "gps_cached", "lat": 42.1, "lon": -71.1}},
		"sdr": {"detected": True, "devices": [{"product": "RTL2838UHIDIR"}]},
		"next": None,
	}
	subject, body = mailer.startup_message("12-05-2026 08:00", "https://example.ngrok-free.app", status)
	assert subject == "StarStream"
	assert "GPS: using last good fix" in body
	assert "Needs attention" not in body
	assert "unavailable" not in body

def test_email_is_skipped_cleanly_without_credentials():
	assert mailer.is_configured() is False
	with pytest.raises(mailer.MailError, match="GMAIL_ADDRESS"):
		mailer.send_email("12-05-2026 08:00", "http://starstream.local:8000")

def test_email_uses_the_configured_gmail_account(monkeypatch):
	sent = {}
	class FakeServer:
		def __init__(self, host, port, timeout=None):
			sent["server"] = (host, port)
		def __enter__(self):
			return self
		def __exit__(self, *_details):
			return False
		def login(self, user, password):
			sent["login"] = (user, password)
		def sendmail(self, sender, recipients, message):
			sent["mail"] = (sender, recipients, message)
	monkeypatch.setenv("GMAIL_ADDRESS", "station@example.com")
	monkeypatch.setenv("GMAIL_APP_PASSWORD", "app-password-value")
	monkeypatch.setattr(mailer.smtplib, "SMTP_SSL", FakeServer)
	mailer.send_email("12-05-2026 08:00", "https://example.ngrok-free.app", STATUS)
	assert sent["server"] == ("smtp.gmail.com", 465)
	assert sent["login"] == ("station@example.com", "app-password-value")
	assert sent["mail"][0] == "station@example.com" and sent["mail"][1] == ["station@example.com"]
	assert "app-password-value" not in sent["mail"][2]  # the password is used to log in, never written into the email

def test_local_address_is_not_doubled(monkeypatch):
	monkeypatch.setattr("socket.gethostname", lambda: "starstream.local")
	assert notify.local_address() == settings.local_url("starstream.local")
	monkeypatch.setattr("socket.gethostname", lambda: "starstream")
	assert notify.local_address() == settings.local_url("starstream")
	assert settings.local_url("starstream") == ("http://starstream.local" if settings.PORT == 80 else f"http://starstream.local:{settings.PORT}")

def test_phone_hotspot_ssid_matching():
	import status
	assert status.is_phone_hotspot("Alan's iPhone 17 Pro")
	assert status.is_phone_hotspot("Android Hotspot")
	assert status.is_phone_hotspot("PHONE-HOTSPOT")
	assert not status.is_phone_hotspot("Home-WiFi")
	assert not status.is_phone_hotspot("Starlink")
	assert not status.is_phone_hotspot("")

def test_tunnel_stays_closed_off_a_phone_hotspot(monkeypatch):
	monkeypatch.setattr(tunnel, "load_dotenv", lambda *_args, **_kwargs: None)
	monkeypatch.setenv("NGROK_AUTHTOKEN", "test-token")
	monkeypatch.setattr(settings, "password_is_set", lambda: True)
	monkeypatch.setattr(tunnel.status, "wifi_ssid", lambda: "LivingRoom")
	monkeypatch.setattr(tunnel.status, "is_phone_hotspot", lambda ssid=None: False)
	code, message = tunnel.blocked_reason()
	assert code == "blocked"
	assert "LivingRoom" in message and "phone hotspot" in message

def test_tunnel_opens_on_a_phone_hotspot_when_ready(monkeypatch):
	monkeypatch.setattr(tunnel, "load_dotenv", lambda *_args, **_kwargs: None)
	monkeypatch.setenv("NGROK_AUTHTOKEN", "test-token")
	monkeypatch.setattr(settings, "password_is_set", lambda: True)
	monkeypatch.setattr(tunnel.status, "wifi_ssid", lambda: "Alan's iPhone 17 Pro")
	monkeypatch.setattr(tunnel.status, "is_phone_hotspot", lambda ssid=None: True)
	monkeypatch.setattr(tunnel, "app_is_up", lambda: True)
	monkeypatch.setattr(tunnel.status, "internet_reachable", lambda: True)
	assert tunnel.blocked_reason() is None

def test_startup_email_is_skipped_off_a_phone_hotspot(monkeypatch):
	monkeypatch.setattr(settings, "load_settings", lambda: {"notifications": {"startup_email": True}})
	monkeypatch.setattr(mailer, "is_configured", lambda: True)
	monkeypatch.setattr(notify.status, "wifi_ssid", lambda: "OfficeNet")
	monkeypatch.setattr(notify.status, "is_phone_hotspot", lambda ssid=None: False)
	assert "OfficeNet" in notify.skip_reason()

def test_tunnel_is_always_requested_as_https():
	# Found on the Pi: current ngrok programs reject the older `bind_tls` wording, so both forms are kept apart.
	assert tunnel.tunnel_options("3") == {}  # endpoints are https unless told otherwise
	assert tunnel.tunnel_options("3", "station.example.com") == {"url": "https://station.example.com"}
	assert tunnel.tunnel_options("2") == {"bind_tls": True}
	assert tunnel.tunnel_options("2", "station.example.com") == {"bind_tls": True, "domain": "station.example.com"}
