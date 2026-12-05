"""SSTV events: reading the official ARISS announcements without guessing anything.

tests/fixtures holds copies of the ARISS "Upcoming SSTV events" page and the
ARISS press-release feed as they were on 5 December 2026.
"""
import calendar
import os

import pytest
from conftest import FIXTURES

import events
import settings


def utc(year, month, day, hour=0, minute=0):
	return calendar.timegm((year, month, day, hour, minute, 0))

def read(name):
	with open(os.path.join(FIXTURES, name), encoding="utf-8") as file:
		return file.read()

@pytest.fixture(scope="module")
def merged():
	announcements = events.parse_upcoming_page(read("ariss_upcoming_sstv.html")) + events.parse_feed(read("ariss_press_releases.xml"))
	return {event["id"]: event for event in events.merge_announcements(announcements)}

def test_dates_frequency_and_mode_come_from_the_announcement(merged):
	event = merged["ariss-25544-series-35"]
	assert event["start"] == utc(2026, 11, 9, 17, 45) and event["end"] == utc(2026, 11, 16, 8, 15)
	assert event["frequency_mhz"] == 437.55 and event["mode"] == "Robot 36"
	assert event["satellite"] == "ISS" and event["norad"] == 25544 and event["series"] == 35
	assert event["kind"] == "official" and event["confirmed"] is True

def test_page_and_press_release_about_one_event_are_merged(merged):
	assert len(merged["ariss-25544-series-35"]["sources"]) == 2
	assert len([event for event in merged.values() if event["series"] == 35]) == 1
	assert all(source["url"].startswith("https://") and "ariss" in source["url"] for event in merged.values() for source in event["sources"])

def test_every_series_on_the_page_is_found(merged):
	assert {event["series"] for event in merged.values() if event["norad"] == 25544 and event["series"]} == {30, 31, 32, 33, 34, 35}
	assert merged["ariss-25544-series-31"]["start"] == utc(2026, 4, 10, 11, 15)
	assert merged["ariss-25544-series-32"]["end"] == utc(2026, 5, 12, 16, 30)

def test_a_year_is_worked_out_from_the_announcement_date(merged):
	"""Announcements say "December 5" without a year; it comes from when they were published."""
	event = merged["ariss-25544-series-30"]
	assert event["start"] == utc(2025, 11, 12, 17, 5) and event["end"] == utc(2025, 11, 19, 14, 55)
	assert event["frequency_mhz"] == 145.8 and event["mode"] == "PD 120"

def test_an_event_from_another_satellite_keeps_its_own_identity(merged):
	event = merged["ariss-57189-series-30"]
	assert event["satellite"] == "RS-38S" and event["norad"] == 57189
	assert event["frequency_mhz"] == 437.825 and event["mode"] == "Robot 36"

def test_incomplete_announcements_are_listed_but_never_recorded(merged):
	"""A postponement notice has no end time, frequency or mode: nothing is filled in for it."""
	event = next(event for event in merged.values() if event["series"] is None)
	assert event["end"] is None and event["frequency_mhz"] is None and event["mode"] is None
	assert event["confirmed"] is False

def test_only_receive_frequencies_are_accepted():
	"""The ISS uplink (145.990 MHz) and anything outside the amateur satellite bands is ignored."""
	text = "The SSTV event begins January 5, 2027 at 10:00 UTC and ends January 8 at 18:00 UTC in PD 120."
	def parse(body):
		return events.parse_announcement("SSTV test", body, utc(2027, 1, 2), "https://www.ariss.org/", "ARISS")
	assert parse(text + " Downlink on 145.800 MHz.")["frequency_mhz"] == 145.8
	assert parse(text + " Listen on 437.550 MHz.")["frequency_mhz"] == 437.55
	assert parse(text + " Tune to 137.100 MHz.")["frequency_mhz"] is None
	assert parse(text)["frequency_mhz"] is None
	parsed = parse(text)
	assert parsed["start"] == utc(2027, 1, 5, 10) and parsed["end"] == utc(2027, 1, 8, 18) and parsed["mode"] == "PD 120"

def test_text_that_is_not_an_announcement_gives_no_events():
	assert events.parse_upcoming_page("<html><body><h1>Maintenance</h1><p>Back soon.</p></body></html>") == []
	assert events.parse_feed("<rss><channel><item><title>School contact</title><pubDate>Sat, 05 Dec 2026 10:00:00 +0000</pubDate></item></channel></rss>") == []

def test_states_and_auto_record(merged):
	settings.write_json(events.EVENTS_FILE, {"fetched": utc(2026, 11, 1), "events": list(merged.values())})
	before = events.list_events(utc(2026, 11, 5))
	series_35 = next(event for event in before["current"] if event["id"] == "ariss-25544-series-35")
	assert series_35["state"] == "upcoming" and series_35["auto_record"] is False  # off until the user switches it on
	assert events.recordable(utc(2026, 11, 5)) == []
	events.set_auto_record("ariss-25544-series-35", True)
	during = events.list_events(utc(2026, 11, 10))
	assert during["current"][0]["id"] == "ariss-25544-series-35" and during["current"][0]["state"] == "active"
	assert [event["id"] for event in events.recordable(utc(2026, 11, 10))] == ["ariss-25544-series-35"]
	after = events.list_events(utc(2026, 12, 5))
	assert "ariss-25544-series-35" in [event["id"] for event in after["past"]]
	assert events.recordable(utc(2026, 12, 5)) == []
	with pytest.raises(KeyError):
		events.set_auto_record("no-such-event", True)

def test_unconfirmed_events_cannot_be_set_to_record(merged):
	settings.write_json(events.EVENTS_FILE, {"fetched": 0, "events": list(merged.values())})
	unconfirmed = next(event for event in merged.values() if not event["confirmed"])
	events.set_auto_record(unconfirmed["id"], True)
	listed = events.list_events(unconfirmed["start"] - 86400)
	assert next(event for event in listed["current"] if event["id"] == unconfirmed["id"])["auto_record"] is False

def test_events_added_by_hand_are_validated_and_labelled():
	with pytest.raises(settings.ValidationError) as caught:
		events.add_manual_event({"title": "", "norad": "ISS", "start": "tomorrow", "end": "2027-01-01T00:00", "frequency_mhz": 5, "mode": "Robot 99", "source_url": "ftp://x"})
	assert set(caught.value.errors) == {"title", "norad", "start", "frequency_mhz", "mode", "source_url"}
	event = events.add_manual_event({"title": "Club SSTV test", "satellite": "ISS", "norad": 25544, "start": "2027-02-01T10:00", "end": "2027-02-03T18:00Z",
		"frequency_mhz": "145.8", "mode": "PD 120", "source_url": "https://example.org/post"})
	assert event["start"] == utc(2027, 2, 1, 10) and event["end"] == utc(2027, 2, 3, 18)  # times are UTC
	listed = events.list_events(utc(2027, 1, 20))["current"][0]
	assert listed["kind"] == "community" and "unverified" in listed["kind_label"]
	with pytest.raises(settings.ValidationError):
		events.add_manual_event({"title": "Too long", "norad": 25544, "start": "2027-02-01T10:00", "end": "2027-04-01T10:00", "frequency_mhz": 145.8, "mode": "PD 120"})
	events.delete_manual_event(event["id"])
	assert events.list_events(utc(2027, 1, 20))["current"] == []

def test_official_events_cannot_be_deleted(merged):
	settings.write_json(events.EVENTS_FILE, {"fetched": 0, "events": list(merged.values())})
	with pytest.raises(KeyError):
		events.delete_manual_event("ariss-25544-series-35")

def test_discovery_can_be_switched_off(monkeypatch):
	import catalog
	monkeypatch.setattr(catalog, "fetch", lambda *_arguments, **_keywords: pytest.fail("nothing may be downloaded"))
	settings.update_settings({"sstv": {"discover_events": False}})
	assert events.refresh(force=True) is False

def test_a_failed_download_keeps_the_events_already_known(merged, monkeypatch):
	import catalog
	settings.write_json(events.EVENTS_FILE, {"fetched": 1, "events": list(merged.values())})
	def offline(url, timeout=None):
		raise catalog.FetchError("Could not reach www.ariss.org: ConnectionError")
	monkeypatch.setattr(catalog, "fetch", offline)
	assert events.refresh() is False
	listed = events.list_events(utc(2026, 11, 10))
	assert listed["current"][0]["id"] == "ariss-25544-series-35"
	assert "Could not reach" in listed["error"]
	assert events.refresh() is False  # and it waits before trying again instead of hammering the site
