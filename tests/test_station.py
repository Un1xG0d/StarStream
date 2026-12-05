"""GPS reader behaviour for a fixed ground station."""
import time

import station as station_module


def make_station(**fields):
	gps = station_module.Station()
	gps.gpsd_connected = True
	gps.gpsd_error = ""
	gps.devices = []
	gps.mode = 0
	gps.fix = None
	gps.cached = None
	for key, value in fields.items():
		setattr(gps, key, value)
	return gps

def test_tpv_fix_counts_even_when_devices_list_is_empty():
	"""After a restart gpsd can send TPV before DEVICES; that is still a receiver."""
	gps = make_station()
	gps._handle('{"class":"TPV","device":"/dev/ttyUSB0","mode":3,"lat":42.46,"lon":-70.93,"altMSL":10.0}')
	assert gps.devices == ["/dev/ttyUSB0"]
	assert gps.mode == 3 and gps.fix is not None
	status = gps.status()
	assert status["fix"] == "3d"
	assert status["location"]["source"] == "gps"

def test_cached_fix_is_used_calmly_when_live_gps_pauses():
	# Past the freshness window: still a good station status, not a yellow warning.
	age = station_module.FIX_FRESH_SECONDS + 60
	gps = make_station(
		devices=["/dev/ttyUSB0"],
		mode=3,
		fix={"lat": 42.46, "lon": -70.93, "alt_m": 10.0, "time": time.time() - age},
		cached={"lat": 42.46, "lon": -70.93, "alt_m": 10.0, "time": time.time() - age},
	)
	status = gps.status()
	assert status["location"]["source"] == "gps_cached"
	assert status["fix"] == "cached"
	assert status["location"]["lat"] == 42.46

def test_empty_devices_without_any_fix_is_no_device():
	gps = make_station(gpsd_connected=True, devices=[])
	assert gps.status()["fix"] == "no_device"

def test_restart_with_saved_fix_does_not_claim_missing_receiver():
	gps = make_station(
		gpsd_connected=True,
		devices=[],
		cached={"lat": 42.46, "lon": -70.93, "alt_m": 10.0, "time": time.time() - 600},
	)
	status = gps.status()
	assert status["fix"] == "cached"
	assert status["location"]["source"] == "gps_cached"

def test_reconnect_window_keeps_cached_fix():
	"""Right after make restart, gpsd may not be connected yet — still not a yellow warning."""
	gps = make_station(
		gpsd_connected=False,
		gpsd_error="Not started",
		devices=[],
		cached={"lat": 42.46, "lon": -70.93, "alt_m": 10.0, "time": time.time() - 600},
	)
	assert gps.status()["fix"] == "cached"
