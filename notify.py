"""Sends the startup email (the starstream-notify service).

Once per boot, when the ngrok tunnel is online, the public dashboard address is
emailed through mailer.py. This program adds what a headless station needs around that:

* it waits for the internet and the tunnel instead of failing at startup,
* it retries when sending fails,
* it does not send again when a service merely restarts, only when the public
  address changes,
* if the tunnel is still down 15 minutes after boot it sends a "needs
  attention" email with the local address instead.
"""
import json
import os
import socket
import sys
import time
import urllib.request
from datetime import datetime

import mailer
import settings
import status

STATE_FILE = os.path.join(settings.RUNTIME_DIR, "notify.json")
CHECK_SECONDS = 20
TUNNEL_GRACE_SECONDS = 15 * 60
MAX_RETRY_SECONDS = 15 * 60

def load_state():
	state = settings.read_json(STATE_FILE, {})
	if not isinstance(state, dict) or state.get("boot_id") != status.boot_id():
		# A new boot: forget what was sent before the restart.
		state = {"boot_id": status.boot_id(), "started": time.time(), "sent_url": None, "problem_sent": False, "error": None, "last_sent": None}
	return state

def save_state(state):
	settings.write_json(STATE_FILE, state, mode=0o600)

def app_status():
	"""Ask the web application for its status, using the internal token instead of a login."""
	request = urllib.request.Request(f"http://127.0.0.1:{settings.PORT}/api/status", headers={"X-StarStream-Token": settings.internal_token()})
	try:
		with urllib.request.urlopen(request, timeout=10) as response:
			return json.loads(response.read().decode("utf-8"))
	except (OSError, ValueError):
		return None

def local_address():
	hostname = socket.gethostname()
	return f"http://{hostname if '.' in hostname else hostname + '.local'}:{settings.PORT}"

def main():
	settings.ensure_dirs()
	retry_wait = CHECK_SECONDS
	announced_skip = False
	while True:
		state = load_state()
		enabled = settings.load_settings()["notifications"]["startup_email"]
		if not enabled or not mailer.is_configured():
			if not announced_skip:
				settings.log_event("Startup email is off." if not enabled else "Startup email skipped: GMAIL_ADDRESS and GMAIL_APP_PASSWORD are not set in .env.")
				announced_skip = True
			save_state(state)
			time.sleep(60)
			continue
		announced_skip = False
		tunnel = status.tunnel()
		url = tunnel["url"]
		timestamp = datetime.now().strftime("%m-%d-%Y %H:%M")
		message = None
		if url and url != state["sent_url"]:
			heading = "StarStream started at" if state["sent_url"] is None and not state["problem_sent"] else "The StarStream dashboard address changed at"
			message = dict(dashboard_url=url, heading=heading)
		elif not url and not state["problem_sent"] and state["sent_url"] is None and time.time() - state["started"] > TUNNEL_GRACE_SECONDS:
			note = "The ngrok tunnel is not online" + (f": {tunnel['error']}" if tunnel.get("error") else ".") + " The dashboard is only reachable on the local network for now."
			message = dict(dashboard_url=local_address() + " (local network only)", tunnel_note=note)
		if message:
			try:
				mailer.send_email(timestamp, status=app_status(), **message)
				if "tunnel_note" in message:
					state["problem_sent"] = True
				else:
					state["sent_url"] = url
				state["error"], state["last_sent"] = None, time.time()
				settings.log_event("Startup email sent." if "tunnel_note" not in message else "Startup email sent (tunnel not available).")
				retry_wait = CHECK_SECONDS
			except mailer.MailError as error:
				if state.get("error") != str(error):
					settings.log_event(f"Startup email failed: {error}")
				state["error"] = str(error)
				retry_wait = min(retry_wait * 2, MAX_RETRY_SECONDS)
			save_state(state)
			time.sleep(retry_wait)
			continue
		save_state(state)
		time.sleep(CHECK_SECONDS)

if __name__ == "__main__":
	try:
		main()
	except KeyboardInterrupt:
		sys.exit(0)
