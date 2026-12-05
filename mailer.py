import os
import smtplib
import socket
from datetime import datetime
from email.mime.text import MIMEText

from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

SMTP_TIMEOUT_SECONDS = 30

class MailError(Exception):
	pass

def get_config():
	"""Sender and recipients, read when needed so a changed .env is picked up after a restart."""
	return {
		"sender": os.getenv("GMAIL_ADDRESS"),
		"recipients": [os.getenv("GMAIL_ADDRESS")]
	}

def is_configured():
	return bool(os.getenv("GMAIL_ADDRESS") and os.getenv("GMAIL_APP_PASSWORD"))

def _send(subject, body):
	"""Send one plain-text email through Gmail. Raises MailError with a readable reason."""
	if not is_configured():
		raise MailError("GMAIL_ADDRESS and GMAIL_APP_PASSWORD are not both set in .env")
	config = get_config()
	msg = MIMEText(body)
	msg["Subject"] = subject
	msg["From"] = config["sender"]
	msg["To"] = ", ".join(config["recipients"])
	try:
		with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=SMTP_TIMEOUT_SECONDS) as smtp_server:
			smtp_server.login(config["sender"], os.getenv("GMAIL_APP_PASSWORD"))
			smtp_server.sendmail(config["sender"], config["recipients"], msg.as_string())
	except smtplib.SMTPAuthenticationError:
		raise MailError("Gmail rejected the login. Check GMAIL_ADDRESS and the app password.")
	except (smtplib.SMTPException, OSError) as error:
		raise MailError(f"Could not send email: {error.__class__.__name__}: {error}")

def describe_status(status):
	"""Turn the application status into email lines. Returns (lines, problems)."""
	lines, problems = [], []
	if not status:
		return ["GPS: unknown", "SDR: unknown"], ["StarStream did not answer its status check."]
	station = status.get("station", {})
	location = station.get("location") or {}
	source = {"gps": "live GPS", "gps_cached": "last known GPS fix", "manual": "manual coordinates", "none": "none"}.get(location.get("source"), "unknown")
	# A fixed station only needs a location. Live GPS gaps are fine when a saved or manual position exists.
	has_location = location.get("lat") is not None and location.get("source") in ("gps", "gps_cached", "manual")
	fix = station.get("fix")
	if fix in ("3d", "2d"):
		used = station.get("satellites_used")
		lines.append(f"GPS: {fix.upper()} fix" + (f" ({used} satellites)" if used else ""))
	elif fix == "cached" or (has_location and location.get("source") == "gps_cached"):
		lines.append("GPS: using last good fix")
	elif fix == "searching":
		lines.append("GPS: connected, no fix yet")
		if not has_location:
			problems.append("The GPS has not acquired a fix yet. It can take a few minutes with a clear view of the sky.")
	elif fix == "no_device":
		lines.append("GPS: receiver not detected")
		if not has_location:
			problems.append("gpsd is running but sees no GPS receiver. Check the USB connection.")
	elif fix == "unavailable":
		lines.append("GPS: gpsd not reachable yet")
		if not has_location:
			problems.append("gpsd is not reachable, so there is no station location yet.")
	else:
		lines.append("GPS: unknown")
		if not has_location:
			problems.append("GPS status is unclear and no station location is available.")
	lines.append(f"Location source: {source}")
	if source == "none":
		problems.append("No station location is available, so passes cannot be scheduled.")
	sdr = status.get("sdr", {})
	if sdr.get("detected") is True:
		names = ", ".join(device.get("product") or "RTL-SDR" for device in sdr.get("devices", []))
		lines.append(f"SDR: detected ({names})")
	elif sdr.get("detected") is False:
		lines.append("SDR: NOT detected")
		problems.append("No RTL-SDR receiver was found on USB. Recordings will fail until it is connected.")
	else:
		lines.append("SDR: unknown")
	upcoming = status.get("next")
	if upcoming:
		lines.append("Next recording: " + upcoming.get("satellite", "") + " at " + datetime.fromtimestamp(upcoming["start"]).strftime("%m-%d-%Y %H:%M"))
	return lines, problems

def startup_message(timestamp, dashboard_url, status=None, tunnel_note=None, heading="StarStream started at"):
	"""Build the subject and body of the startup email."""
	lines, problems = describe_status(status)
	if tunnel_note:
		problems.insert(0, tunnel_note)
	body = heading + ": " + timestamp + "\nDashboard URL: " + dashboard_url + "\n"
	body += "\nHost: " + socket.gethostname()
	body += "\nTunnel: " + ("online" if not tunnel_note else "not available")
	body += "\n" + "\n".join(lines) + "\n"
	if problems:
		body += "\nNeeds attention:\n" + "\n".join("- " + problem for problem in problems) + "\n"
	else:
		body += "\nEverything started normally.\n"
	subject = "StarStream" if not problems else "StarStream (needs attention)"
	return subject, body

def send_email(timestamp, dashboard_url, status=None, tunnel_note=None, heading="StarStream started at"):
	subject, body = startup_message(timestamp, dashboard_url, status, tunnel_note, heading)
	_send(subject, body)

def send_test_email(dashboard_url, status=None):
	subject, body = startup_message(datetime.now().strftime("%m-%d-%Y %H:%M"), dashboard_url or "(no public address right now)", status,
		None if dashboard_url else "The ngrok tunnel is not online.", heading="This is a test email from StarStream, sent at")
	_send("StarStream test email", body)
