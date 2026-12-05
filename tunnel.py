"""Keeps the ngrok tunnel to the dashboard open (the starstream-tunnel service).

The original web.py opened the tunnel once at startup, which blocked the whole
application whenever the internet was not up yet. This small program does only
that one job and keeps doing it:

* waits for the web application and the internet connection,
* opens the tunnel with the NGROK_AUTHTOKEN from .env,
* writes the public address to data/run/tunnel.json for the dashboard and the
  startup email,
* notices when the tunnel drops and opens it again, waiting longer after each
  failed attempt.

The tunnel is never opened while no dashboard password is set, so the
application cannot be reached from the internet without a login.

Remote access is only for phone-hotspot networks (SSID contains "phone" or
"hotspot"). On a normal home Wi-Fi the tunnel stays closed and the dashboard
is reached at the Pi's .local name or LAN IP.
"""
import os
import signal
import sys
import time
import urllib.request

from dotenv import load_dotenv

import settings
import status

ENV_FILE = os.path.join(settings.BASE_DIR, ".env")
CHECK_SECONDS = 30
MAX_WAIT_SECONDS = 300

_state = {}

def write_state(tunnel_status, url=None, error=None):
	"""Publish the tunnel state. `updated` works as a heartbeat: a stale file means this service is not running."""
	global _state
	now = time.time()
	changed = tunnel_status != _state.get("status") or url != _state.get("url")
	since = now if changed else _state.get("since", now)
	_state = {"status": tunnel_status, "url": url, "error": error, "since": since, "updated": now, "boot_id": status.boot_id()}
	settings.write_json(status.TUNNEL_FILE, _state, mode=0o600)
	if changed:
		settings.log_event(f"Tunnel {tunnel_status}" + (f": {url}" if url else "") + (f" ({error})" if error else ""))

def app_is_up():
	try:
		with urllib.request.urlopen(f"http://127.0.0.1:{settings.PORT}/healthz", timeout=5) as response:
			return response.status == 200
	except OSError:
		return False

def blocked_reason():
	"""Why the tunnel must stay closed right now, or None when it may be opened."""
	load_dotenv(ENV_FILE, override=True)  # picks up edits to .env without restarting the service
	if not os.getenv("NGROK_AUTHTOKEN"):
		return "not_configured", "NGROK_AUTHTOKEN is not set in .env"
	if not settings.password_is_set():
		return "blocked", "No dashboard password is set. Run `make configure` to set one; the tunnel stays closed until then."
	ssid = status.wifi_ssid()
	if not status.is_phone_hotspot(ssid):
		if ssid:
			return "blocked", (
				f"On Wi-Fi '{ssid}', which is not a phone hotspot. "
				"Remote access stays off; open the local address on your network instead."
			)
		return "blocked", (
			"Not on a phone hotspot Wi-Fi (SSID must contain 'phone' or 'hotspot'). "
			"Remote access stays off; open the local address on your network instead."
		)
	if not app_is_up():
		return "waiting", "Waiting for the StarStream web application"
	if not status.internet_reachable():
		return "waiting", "Waiting for an internet connection"
	return None

def open_tunnel():
	"""Start ngrok and return the public https address."""
	from pyngrok import conf, ngrok
	config = conf.get_default()
	config.auth_token = os.getenv("NGROK_AUTHTOKEN")
	config.monitor_thread = False
	return ngrok.connect(settings.PORT, **tunnel_options(getattr(config, "config_version", "2"), os.getenv("NGROK_DOMAIN"))).public_url

def tunnel_options(config_version, domain=None):
	"""
	The options that ask ngrok for an https-only address. Newer versions of pyngrok describe a
	tunnel as an "endpoint" (configuration version 3), which is https unless told otherwise and
	takes a reserved address as `url`; older ones take `bind_tls` and `domain`.
	`domain` is the optional reserved address (NGROK_DOMAIN), so the URL never changes.
	"""
	if str(config_version) == "3":
		return {"url": "https://" + domain} if domain else {}
	options = {"bind_tls": True}
	if domain:
		options["domain"] = domain
	return options

def current_url():
	"""The address of the running tunnel according to the local ngrok agent, or None if it is gone."""
	from pyngrok import ngrok
	try:
		process = ngrok.get_ngrok_process()
		if process.proc.poll() is not None:
			return None
		tunnels = ngrok.get_tunnels()
	except Exception:
		return None
	urls = [tunnel.public_url for tunnel in tunnels if tunnel.public_url.startswith("https://")]
	return urls[0] if urls else None

def close_tunnel():
	try:
		from pyngrok import ngrok
		ngrok.kill()
	except Exception:
		pass

def short_error(error):
	text = str(error).strip().split("\n")[0]
	token = os.getenv("NGROK_AUTHTOKEN")
	if token:
		text = text.replace(token, "[token]")
	return text[:300] or error.__class__.__name__

def main():
	settings.ensure_dirs()
	def stop(_signal, _frame):
		close_tunnel()
		write_state("stopped")
		sys.exit(0)
	signal.signal(signal.SIGTERM, stop)
	signal.signal(signal.SIGINT, stop)
	wait = CHECK_SECONDS
	online = False
	while True:
		reason = blocked_reason()
		if reason:
			if online:
				close_tunnel()
				online = False
			write_state(*reason[:1], error=reason[1])
			time.sleep(CHECK_SECONDS)
			continue
		url = current_url() if online else None
		if url:
			write_state("online", url)
			wait = CHECK_SECONDS
			time.sleep(CHECK_SECONDS)
			continue
		# Not connected (first start, or the tunnel dropped): open it again.
		close_tunnel()
		try:
			url = open_tunnel()
			online = True
			write_state("online", url)
			wait = CHECK_SECONDS
		except Exception as error:
			online = False
			write_state("error", error=short_error(error))
			wait = min(wait * 2, MAX_WAIT_SECONDS)  # wait longer after each failure
		time.sleep(wait if not online else CHECK_SECONDS)

if __name__ == "__main__":
	main()
