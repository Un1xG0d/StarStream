"""Shared setup for the StarStream tests.

The tests never touch your real data, credentials or receiver:

* every data, log and media folder points at a temporary folder,
* the credentials from .env are blanked before StarStream is imported,
* `rtl_fm` and `sox` are replaced by small stand-in programs (tests/standins),
* nothing is downloaded: satellite and event data come from tests/fixtures.

Run them with `make test`.
"""
import calendar
import os
import shutil
import sys
import tempfile

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIXTURES = os.path.join(ROOT, "tests", "fixtures")
STANDINS = os.path.join(ROOT, "tests", "standins")
TEMP = tempfile.mkdtemp(prefix="starstream-tests-")

# This must happen before any StarStream module is imported: they read these when loaded.
os.environ.update(
	STARSTREAM_DATA_DIR=os.path.join(TEMP, "data"),
	STARSTREAM_LOG_DIR=os.path.join(TEMP, "logs"),
	STARSTREAM_RECORDINGS_DIR=os.path.join(TEMP, "recordings"),
	STARSTREAM_IMAGES_DIR=os.path.join(TEMP, "images"),
	STARSTREAM_RTL_FM=os.path.join(STANDINS, "rtl_fm"),
	STARSTREAM_SOX=os.path.join(STANDINS, "sox"),
	STARSTREAM_MULTIMON="multimon-ng-is-not-used-in-tests",
	# Empty values win over .env (python-dotenv never replaces a variable that already exists).
	GMAIL_ADDRESS="",
	GMAIL_APP_PASSWORD="",
	NGROK_AUTHTOKEN="",
	OPENAI_API_KEY="",
)
sys.path.insert(0, ROOT)
for name in ("rtl_fm", "sox"):
	os.chmod(os.path.join(STANDINS, name), 0o755)  # the stand-ins must be runnable

import catalog  # noqa: E402
import settings  # noqa: E402
import status  # noqa: E402

# The orbital elements in tests/fixtures/gp_stations.csv were issued on 4 December 2026.
# Tests that predict passes use this fixed moment, so they give the same answer every day.
FIXTURE_NOW = calendar.timegm((2026, 12, 5, 0, 0, 0))
LOCATION = {"lat": 42.36, "lon": -71.06, "alt_m": 10.0, "source": "manual", "time": None}
PASSWORD = "correct-horse-battery"

class FakeStation:
	"""Stands in for the GPS reader: reports a fixed location (or none)."""
	def __init__(self, location=LOCATION):
		self._location = location

	def location(self):
		return dict(self._location)

@pytest.fixture(autouse=True)
def fresh_data():
	"""Every test starts with empty data folders and empty in-memory caches."""
	for path in (settings.DATA_DIR, settings.LOG_DIR, settings.RECORDINGS_DIR, settings.IMAGES_DIR):
		shutil.rmtree(path, ignore_errors=True)
	settings.ensure_dirs()
	catalog.load_catalog.cache_clear()
	catalog._skyfield.clear()
	status._cache.clear()
	settings._satdump_check.update(key=None, problem="")
	yield

@pytest.fixture
def stations_catalog():
	"""Put the saved CelesTrak "stations" data in the cache, as a download would."""
	with open(os.path.join(FIXTURES, "gp_stations.csv")) as file:
		records = catalog.parse_gp_csv(file.read())
	settings.write_json(catalog._group_file("stations"), {"fetched": FIXTURE_NOW, "url": "fixture", "satellites": records})
	catalog.load_catalog.cache_clear()
	return records

@pytest.fixture
def station():
	return FakeStation()

def pytest_sessionfinish(session, exitstatus):
	shutil.rmtree(TEMP, ignore_errors=True)
