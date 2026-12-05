"""Satellite data and positions, all computed locally from saved orbital elements."""
import json
import math
import os
import shutil
import subprocess

import pytest
from conftest import FIXTURE_NOW, FIXTURES, LOCATION, ROOT

import calculations
import catalog
import settings


def test_celestrak_csv_is_parsed(stations_catalog):
	names = [record["OBJECT_NAME"] for record in stations_catalog]
	assert "ISS (ZARYA)" in names and "CSS (TIANHE)" in names
	iss = catalog.get(25544)
	assert iss["name"] == "ISS (ZARYA)" and iss["category"] == "stations" and iss["intl_id"] == "1998-067A"

def test_docked_vehicles_are_shown_with_their_station(stations_catalog):
	loaded = catalog.load_catalog()
	iss = catalog.get(25544)
	assert {"POISK", "ISS (NAUKA)"} <= set(iss["docked"])
	assert catalog.get(36086) is iss  # looking up POISK leads to the station
	assert len(loaded["satellites"]) < len(stations_catalog)

def test_an_error_page_is_not_mistaken_for_data():
	for text in ("", "No GP data found", "<html><body>403 Forbidden</body></html>", "OBJECT_NAME,EPOCH\nISS,2026"):
		with pytest.raises(catalog.FetchError):
			catalog.parse_gp_csv(text)

def test_failed_download_keeps_cached_data_and_backs_off(stations_catalog, monkeypatch):
	calls = []
	def offline(url, timeout=None):
		calls.append(url)
		raise catalog.FetchError("Could not reach celestrak.org: ConnectionError")
	monkeypatch.setattr(catalog, "fetch", offline)
	assert catalog.refresh() == 0
	assert catalog.get(25544) is not None       # the saved elements are still used
	attempts = len(calls)
	assert attempts > 0
	assert catalog.refresh() == 0
	assert len(calls) == attempts               # no second attempt straight away
	assert "Could not reach" in " ".join(catalog.summary()["errors"])

def test_downloads_respect_the_refresh_interval(monkeypatch):
	"""CelesTrak asks for at most one download per data set every two hours."""
	with open(os.path.join(FIXTURES, "gp_stations.csv")) as file:
		text = file.read()
	calls = []
	def fake_fetch(url, timeout=None):
		calls.append(url)
		return text
	monkeypatch.setattr(catalog, "fetch", fake_fetch)
	settings.update_settings({"tracking": {"categories": {"weather": False, "amateur": False, "science": False, "other": False}}})
	assert catalog.refresh() >= 1
	first = len(calls)
	assert any("GROUP=stations" in url and "FORMAT=csv" in url for url in calls)
	catalog.refresh()
	catalog.refresh(force=True)
	assert len([url for url in calls if "GROUP=" in url]) == len([url for url in calls[:first] if "GROUP=" in url])

def test_iss_position_is_plausible(stations_catalog):
	satellite = catalog.skyfield_satellite(25544)
	point = calculations.subpoint(satellite, FIXTURE_NOW)
	assert -51.7 <= point["lat"] <= 51.7           # the ISS never goes beyond its orbital inclination
	assert 380 <= point["alt_km"] <= 440
	assert 7.5 <= point["velocity_km_s"] <= 7.8
	assert 0 < calculations.element_age_days(satellite, FIXTURE_NOW) < 1

def test_passes_are_consistent(stations_catalog):
	satellite = catalog.skyfield_satellite(25544)
	passes = calculations.find_passes(satellite, LOCATION["lat"], LOCATION["lon"], LOCATION["alt_m"], FIXTURE_NOW, FIXTURE_NOW + 2 * 86400, 10)
	assert 4 <= len(passes) <= 16
	for found in passes:
		assert FIXTURE_NOW <= found["aos"] < found["tca"] < found["los"] <= FIXTURE_NOW + 2 * 86400
		assert 60 < found["duration"] < 11 * 60
		assert 10 <= found["max_elevation"] <= 90
		at_peak = calculations.look(satellite, LOCATION["lat"], LOCATION["lon"], LOCATION["alt_m"], found["tca"])
		assert abs(at_peak["elevation"] - found["max_elevation"]) < 0.2
		at_rise = calculations.look(satellite, LOCATION["lat"], LOCATION["lon"], LOCATION["alt_m"], found["aos"])
		assert abs(at_rise["elevation"] - 10) < 0.5
		assert at_rise["range_rate_km_s"] < 0  # approaching while it rises
	for earlier, later in zip(passes, passes[1:]):
		assert later["aos"] > earlier["los"]

def test_doppler_shift_direction_and_size():
	assert calculations.doppler_shift_hz(437.8e6, -7.0) == pytest.approx(10222, abs=5)   # approaching: received higher
	assert calculations.doppler_shift_hz(437.8e6, 7.0) == pytest.approx(-10222, abs=5)
	assert calculations.doppler_shift_hz(145.8e6, 0.0) == 0

def test_geostationary_satellites_have_no_passes(stations_catalog):
	omm = dict(catalog.get(25544)["omm"], MEAN_MOTION="1.0027", ECCENTRICITY=".0001", INCLINATION="0.05")
	satellite = calculations.make_satellite(omm)
	assert calculations.find_passes(satellite, 42.36, -71.06, 10, FIXTURE_NOW, FIXTURE_NOW + 86400, 5) == []

@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is only needed for this cross-check")
def test_browser_and_server_agree_on_positions(stations_catalog):
	"""The map (satellite.js in the browser) and the pass predictions (skyfield on the Pi) use the
	same orbital elements. This runs the browser code in Node.js and compares the two."""
	norads = [25544, 48274]  # ISS and the Chinese space station
	moments = [FIXTURE_NOW + minutes * 60 for minutes in (0, 17, 45, 90, 360, 1440)]
	entries = [{"norad": norad, "omm": catalog.browser_omm(catalog.get(norad)["omm"])} for norad in norads]
	script = """
		const fs = require("fs"), vm = require("vm");
		const context = vm.createContext({ console, Math, Date, JSON });
		for (const file of ["static/vendor/satellite/satellite.min.js", "static/js/orbit.js"]) {
			vm.runInContext(fs.readFileSync(file, "utf8"), context, { filename: file });
		}
		const input = JSON.parse(fs.readFileSync(0, "utf8"));
		const output = vm.runInContext(`((input) => input.entries.map((entry) => {
			Orbit.prepare(entry);
			return input.moments.map((moment) => {
				const found = Orbit.position(entry, new Date(moment * 1000));
				const view = Orbit.look(found, input.observer);
				return { lat: found.lat, lon: found.lon, alt_km: found.alt_km, speed_km_s: found.speed_km_s, elevation: view.elevation, azimuth: view.azimuth, range_km: view.range_km };
			});
		}))`, context)(input);
		console.log(JSON.stringify(output));
	"""
	result = subprocess.run(["node", "-e", script], input=json.dumps({"entries": entries, "moments": moments, "observer": LOCATION}),
		capture_output=True, text=True, cwd=ROOT, timeout=60)
	assert result.returncode == 0, result.stderr
	browser = json.loads(result.stdout)
	for norad, positions in zip(norads, browser):
		satellite = catalog.skyfield_satellite(norad)
		for moment, seen in zip(moments, positions):
			point = calculations.subpoint(satellite, moment)
			view = calculations.look(satellite, LOCATION["lat"], LOCATION["lon"], LOCATION["alt_m"], moment)
			longitude_difference = (seen["lon"] - point["lon"] + 180) % 360 - 180
			assert abs(seen["lat"] - point["lat"]) < 0.05, (norad, moment)
			assert abs(longitude_difference) * math.cos(math.radians(point["lat"])) < 0.05, (norad, moment)
			assert abs(seen["alt_km"] - point["alt_km"]) < 1.0
			assert abs(seen["speed_km_s"] - point["velocity_km_s"]) < 0.01
			assert abs(seen["elevation"] - view["elevation"]) < 0.1
			assert abs(seen["range_km"] - view["range_km"]) < 5
