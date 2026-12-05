"""SSTV events: upcoming slow-scan TV transmissions worth receiving.

Events come from two official ARISS sources, both free and without an account:

* the "Upcoming SSTV events" page on ariss.org
* the ARISS press-release feed

Both are written for people, not programs, so parsing is deliberately
conservative: an event is only "confirmed" (and eligible for automatic
recording) when its start, end, frequency and mode were all read with
confidence. Anything less is shown with a link to the source and never recorded
automatically. No dates are built into the code, and nothing is invented.

Users can also add events by hand (for example a community report of another
satellite's SSTV activation); those are labelled as such.
"""
import calendar
import hashlib
import html
import os
import re
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

import catalog
import settings

EVENTS_FILE = os.path.join(settings.DATA_DIR, "events.json")
SOURCES = {
	"page": {"name": "ARISS: Upcoming SSTV events", "url": "https://www.ariss.org/upcoming-sstv-events.html"},
	"feed": {"name": "ARISS press releases", "url": "https://www.ariss.org/press-releases/feed", "link": "https://www.ariss.org/press-releases"},
}
ISS = {"norad": 25544, "name": "ISS"}
MAX_EVENT_DAYS = 21
YEARLESS_PAST_DAYS = 60     # a date without a year this far before its announcement means next year
YEARLESS_FUTURE_DAYS = 120  # ...but only if that is within this long after the announcement
ANNOUNCEMENT_CHARS = 1000   # older, undated text can follow an announcement on the page; ignore it
PAST_EVENTS_KEPT = 12
KINDS = {"official": "Official announcement", "community": "Community report (unverified)", "manual": "Added manually"}
SSTV_MODES = ["Robot 36", "Robot 72", "PD 50", "PD 90", "PD 120", "PD 160", "PD 180", "PD 240", "PD 290",
	"Martin 1", "Martin 2", "Scottie 1", "Scottie 2", "Scottie DX"]

_lock = threading.RLock()

MONTHS = {name[:3].lower(): number for number, name in enumerate(calendar.month_name) if name}
MONTH_PATTERN = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"
DATE_PATTERN = re.compile(MONTH_PATTERN + r"\s*(\d{1,2})(?:st|nd|rd|th)?(?:\s*,?\s*(20\d\d))?", re.I)
TIME_PATTERN = re.compile(r"\b(\d{1,2}):(\d{2})\s*(?:UTC|GMT|Z\b)", re.I)
BEGIN_PATTERN = re.compile(r"\b(?:begin\w*|start\w*)\b", re.I)
END_PATTERN = re.compile(r"\b(?:conclud\w*|end|ends|ending|finish\w*)\b", re.I)
FREQUENCY_PATTERN = re.compile(r"\b(1[34]\d\.\d{1,4}|4[23]\d\.\d{1,4})\s*MHz", re.I)
MODE_PATTERN = re.compile(r"\b(Robot|PD|Martin|Scottie)\s*-?\s*(DX|\d{1,3})\b", re.I)
SERIES_PATTERN = re.compile(r"\bSeries\s*-?\s*(\d{1,3})\b", re.I)
NORAD_PATTERN = re.compile(r"\bNORAD\s*(?:ID|#|:)?\s*(\d{5,9})\b", re.I)
SATELLITE_PATTERN = re.compile(r"\bSatellite\s*:?\s*([A-Za-z][A-Za-z0-9-]{2,15})")
BLOCK_DATE_PATTERN = re.compile(r"^\s*(?:(20\d\d)-(\d{1,2})-(\d{1,2})|(\d{1,2})-(\d{1,2})-(20\d\d))\b\s*(.*)$")
SCHEDULE_LINE_PATTERN = re.compile(r"^\s*(\d{3,4}\s*(UTC|GMT)|TBD)\b", re.I)  # "1140 UTC start": a timetable row, not a headline

# -- text helpers -------------------------------------------------------------

def html_to_text(markup):
	"""Reduce a web page to plain text, keeping line breaks between blocks."""
	text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", markup, flags=re.S | re.I)
	text = re.sub(r"<br\s*/?>|</p>|</div>|</li>|</h\d>|</tr>", "\n", text, flags=re.I)
	text = html.unescape(re.sub(r"<[^>]+>", " ", text))
	text = re.sub(r"[ \t\xa0\u200b]+", " ", text)
	return re.sub(r"\s*\n\s*", "\n", text).strip()

def _epoch(year, month, day, hour=0, minute=0):
	try:
		return datetime(year, month, day, hour, minute, tzinfo=timezone.utc).timestamp()
	except ValueError:
		return None

def _moment(clause, announced):
	"""Read one date with a UTC time from a short piece of text. Returns epoch seconds or None."""
	date = DATE_PATTERN.search(clause)
	clock = TIME_PATTERN.search(clause)
	if not date or not clock:
		return None
	month, day = MONTHS[date.group(1)[:3].lower()], int(date.group(2))
	hour, minute = int(clock.group(1)), int(clock.group(2))
	if hour > 23 or minute > 59:
		return None
	reference = datetime.fromtimestamp(announced, timezone.utc)
	if date.group(3):
		return _epoch(int(date.group(3)), month, day, hour, minute)
	# No year given: take the announcement's year, or the next one for a date well before it
	# (a December announcement of a January event). Anything that would land more than a few
	# months after the announcement is too uncertain to use, so it is left unknown.
	moment = _epoch(reference.year, month, day, hour, minute)
	if moment is not None and moment < announced - YEARLESS_PAST_DAYS * 86400:
		moment = _epoch(reference.year + 1, month, day, hour, minute)
	if moment is not None and moment > announced + YEARLESS_FUTURE_DAYS * 86400:
		return None
	return moment

def _clean_mode(match):
	family, number = match.group(1).title(), match.group(2).upper()
	return f"{'PD' if family == 'Pd' else family} {number}"

def parse_announcement(title, body, announced, source_url, source_name):
	"""Extract an event from one announcement. Missing details are left as None, never guessed."""
	text = f"{title}\n{body}"
	start = end = None
	begin = BEGIN_PATTERN.search(body)
	while begin and start is None:
		following_end = END_PATTERN.search(body, begin.end())
		stop = min(following_end.start() if following_end else len(body), begin.start() + 170)
		start = _moment(body[begin.start():stop], announced)
		begin = BEGIN_PATTERN.search(body, begin.end())
	for finish in END_PATTERN.finditer(body):
		following_begin = BEGIN_PATTERN.search(body, finish.end())
		stop = min(following_begin.start() if following_begin else len(body), finish.start() + 170)
		candidate = _moment(body[finish.start():stop], announced)
		if candidate is not None and (start is None or candidate > start):
			end = candidate
			break
	frequency = FREQUENCY_PATTERN.search(text)
	frequency = float(frequency.group(1)) if frequency else None
	if frequency is not None and not (144 <= frequency <= 146 or 430 <= frequency <= 440):
		frequency = None
	mode = MODE_PATTERN.search(text)
	series = SERIES_PATTERN.search(text)
	norad = NORAD_PATTERN.search(text)
	satellite = dict(ISS)
	if norad and int(norad.group(1)) != ISS["norad"]:
		named = SATELLITE_PATTERN.search(text)
		satellite = {"norad": int(norad.group(1)), "name": named.group(1) if named else f"NORAD {norad.group(1)}"}
	return {
		"title": re.sub(r"\s+", " ", title).strip(" :-") or "SSTV event",
		"series": int(series.group(1)) if series else None,
		"satellite": satellite["name"],
		"norad": satellite["norad"],
		"start": start,
		"end": end,
		"frequency_mhz": frequency,
		"mode": _clean_mode(mode) if mode else None,
		"description": re.sub(r"\s+", " ", body).strip()[:700],
		"source_url": source_url,
		"source_name": source_name,
		"kind": "official",
		"announced": announced,
	}

def parse_upcoming_page(markup):
	"""Announcements on the ARISS "Upcoming SSTV events" page: dated blocks under the heading."""
	text = html_to_text(markup)
	heading = text.rfind("Upcoming SSTV events")
	if heading < 0:
		return []
	blocks, current = [], None
	for line in text[heading:].split("\n"):
		dated = BLOCK_DATE_PATTERN.match(line)
		if dated and not SCHEDULE_LINE_PATTERN.match(dated.group(7)):
			if dated.group(1):
				announced = _epoch(int(dated.group(1)), int(dated.group(2)), int(dated.group(3)))
			else:
				announced = _epoch(int(dated.group(6)), int(dated.group(4)), int(dated.group(5)))
			current = {"announced": announced, "title": dated.group(7), "lines": []} if announced else None
			if current:
				blocks.append(current)
		elif current is not None:
			current["lines"].append(line)
	source = SOURCES["page"]
	return [parse_announcement(block["title"], "\n".join(block["lines"])[:ANNOUNCEMENT_CHARS], block["announced"], source["url"], source["name"]) for block in blocks]

def parse_feed(xml_text):
	"""SSTV announcements in the ARISS press-release RSS feed."""
	try:
		root = ET.fromstring(xml_text)
	except ET.ParseError:
		raise catalog.FetchError("The ARISS press-release feed could not be read")
	announcements = []
	for item in root.findall("./channel/item"):
		title = (item.findtext("title") or "").strip()
		if "sstv" not in title.lower() and "slow scan" not in title.lower():
			continue
		body = item.findtext("{http://purl.org/rss/1.0/modules/content/}encoded") or item.findtext("description") or ""
		try:
			announced = calendar.timegm(time.strptime((item.findtext("pubDate") or "")[5:25].strip(), "%d %b %Y %H:%M:%S"))
		except ValueError:
			continue
		link = (item.findtext("link") or SOURCES["feed"]["link"]).strip()
		announcements.append(parse_announcement(re.sub(r"ARISS News Release\s*(No\.?)?\s*[\d-]+\s*", "", title), html_to_text(body), announced, link, SOURCES["feed"]["name"]))
	return announcements

def _same_event(a, b):
	if a["norad"] != b["norad"]:
		return False
	if a["series"] is not None and b["series"] is not None:
		return a["series"] == b["series"]
	if a["start"] and b["start"]:
		return abs(a["start"] - b["start"]) < 36 * 3600
	return False

def merge_announcements(announcements):
	"""Combine announcements about the same event (updates, press releases) into one event each.

	Newer announcements win; older ones only fill in details the newer ones lack.
	"""
	events = []
	for announcement in sorted(announcements, key=lambda item: -(item["announced"] or 0)):
		match = next((event for event in events if _same_event(event, announcement)), None)
		if match is None:
			event = dict(announcement)
			event["sources"] = [{"name": announcement["source_name"], "url": announcement["source_url"]}]
			events.append(event)
			continue
		if match["series"] is None and announcement["series"] is not None:
			match["title"] = announcement["title"]  # the headline that names the series is the clearer one
		for key in ("start", "end", "frequency_mhz", "mode", "series"):
			if match[key] is None and announcement[key] is not None:
				match[key] = announcement[key]
		if not any(source["url"] == announcement["source_url"] for source in match["sources"]):
			match["sources"].append({"name": announcement["source_name"], "url": announcement["source_url"]})
	# Details filled in from older announcements can reveal that two entries are the same event.
	merged = []
	for event in events:
		match = next((other for other in merged if _same_event(other, event)), None)
		if match is None:
			merged.append(event)
			continue
		if match["series"] is None and event["series"] is not None:
			match["title"] = event["title"]
		for key in ("start", "end", "frequency_mhz", "mode", "series"):
			if match[key] is None and event[key] is not None:
				match[key] = event[key]
		match["sources"] += [source for source in event["sources"] if not any(known["url"] == source["url"] for known in match["sources"])]
	events = merged
	for event in events:
		complete = all(event[key] is not None for key in ("start", "end", "frequency_mhz", "mode"))
		event["confirmed"] = bool(complete and 0 < event["end"] - event["start"] <= MAX_EVENT_DAYS * 86400)
		if event["series"] is not None:
			event["id"] = f"ariss-{event['norad']}-series-{event['series']}"
		else:
			key = str(int(event["start"] // 86400)) if event["start"] else hashlib.sha1(event["title"].encode()).hexdigest()[:10]
			event["id"] = f"ariss-{event['norad']}-{key}"
	return events

# -- storage ------------------------------------------------------------------

def _load():
	data = settings.read_json(EVENTS_FILE, {})
	if not isinstance(data, dict):
		data = {}
	data.setdefault("fetched", None)
	data.setdefault("events", [])
	data.setdefault("manual", [])
	data.setdefault("overrides", {})
	return data

def refresh(force=False):
	"""Check the ARISS sources when due. Returns True when the event list was updated."""
	config = settings.load_settings()["sstv"]
	if not config["discover_events"]:
		return False
	max_age = catalog.MIN_REFRESH_SECONDS if force else config["events_refresh_hours"] * 3600
	if not force and not catalog.source_due("ariss", max_age):
		return False
	if force and not catalog.source_due("ariss", 300):
		return False
	announcements, errors = [], []
	for key, parser in (("page", parse_upcoming_page), ("feed", parse_feed)):
		try:
			announcements += parser(catalog.fetch(SOURCES[key]["url"]))
		except catalog.FetchError as error:
			errors.append(str(error))
	if len(errors) == len(SOURCES):
		catalog.record_source("ariss", "; ".join(errors))
		settings.log_event("SSTV event update failed: " + "; ".join(errors))
		return False
	with _lock:
		data = _load()
		data["events"] = merge_announcements(announcements)
		data["fetched"] = time.time()
		data["partial_error"] = "; ".join(errors) or None
		settings.write_json(EVENTS_FILE, data)
	catalog.record_source("ariss")
	return True

def _decorate(event, data, now, default_auto):
	result = dict(event)
	override = data["overrides"].get(event["id"], {})
	result["auto_record"] = bool(override.get("auto_record", default_auto)) and result.get("confirmed", False)
	if result["start"] and result["end"]:
		result["state"] = "ended" if result["end"] <= now else ("active" if result["start"] <= now else "upcoming")
	elif result["start"]:
		# Without a known end, treat the event as over a week after it started.
		result["state"] = "upcoming" if result["start"] > now else ("unknown" if now - result["start"] < 7 * 86400 else "ended")
	else:
		result["state"] = "unknown" if now - (result.get("announced") or 0) < 30 * 86400 else "ended"
	result["kind_label"] = KINDS.get(result.get("kind"), KINDS["manual"])
	return result

def list_events(now=None):
	"""Events grouped as current (active, upcoming, or details unknown) and past."""
	now = now or time.time()
	default_auto = settings.load_settings()["sstv"]["auto_record"]
	with _lock:
		data = _load()
	events = [_decorate(event, data, now, default_auto) for event in data["events"] + data["manual"]]
	order = {"active": 0, "upcoming": 1, "unknown": 2}
	current = sorted((event for event in events if event["state"] != "ended"), key=lambda event: (order[event["state"]], event["start"] or event.get("announced") or 0))
	past = sorted((event for event in events if event["state"] == "ended"), key=lambda event: -(event["end"] or event["start"] or event.get("announced") or 0))
	return {
		"current": current,
		"past": past[:PAST_EVENTS_KEPT],
		"fetched": data["fetched"],
		"error": catalog._sources().get("ariss", {}).get("error") or data.get("partial_error"),
		"sources": [{"name": source["name"], "url": source.get("link", source["url"])} for source in SOURCES.values()],
	}

def get_event(event_id):
	events = list_events()
	return next((event for event in events["current"] + events["past"] if event["id"] == event_id), None)

def recordable(now=None):
	"""Confirmed events with automatic recording switched on that have not ended."""
	return [event for event in list_events(now)["current"] if event["auto_record"] and event["confirmed"] and event["state"] in ("active", "upcoming")]

def upcoming_norads():
	"""Satellites of current events, so the catalog keeps orbital data for them."""
	return {event["norad"] for event in list_events()["current"] if event.get("norad")}

def set_auto_record(event_id, enabled):
	with _lock:
		data = _load()
		if not any(event["id"] == event_id for event in data["events"] + data["manual"]):
			raise KeyError(event_id)
		data["overrides"].setdefault(event_id, {})["auto_record"] = bool(enabled)
		settings.write_json(EVENTS_FILE, data)

def _parse_time(value, field, errors):
	"""Accept epoch seconds or an ISO date-time; times without a zone are taken as UTC."""
	if isinstance(value, (int, float)) and not isinstance(value, bool):
		return float(value)
	try:
		moment = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
	except ValueError:
		errors[field] = "must be a date and time"
		return None
	if moment.tzinfo is None:
		moment = moment.replace(tzinfo=timezone.utc)
	return moment.timestamp()

def add_manual_event(form):
	"""Add a user-entered event. Raises settings.ValidationError on bad input."""
	errors = {}
	title = str(form.get("title", "")).strip()[:120]
	if not title:
		errors["title"] = "is required"
	satellite = str(form.get("satellite", "")).strip()[:40]
	try:
		norad = int(form.get("norad"))
		if norad <= 0:
			raise ValueError
	except (TypeError, ValueError):
		norad = None
		errors["norad"] = "must be a NORAD catalog number"
	start = _parse_time(form.get("start"), "start", errors)
	end = _parse_time(form.get("end"), "end", errors)
	if start and end and not 0 < end - start <= MAX_EVENT_DAYS * 86400:
		errors["end"] = f"must be after the start, and within {MAX_EVENT_DAYS} days of it"
	try:
		frequency = float(form.get("frequency_mhz"))
		if not 24 <= frequency <= 1766:
			raise ValueError
	except (TypeError, ValueError):
		frequency = None
		errors["frequency_mhz"] = "must be a frequency in MHz the receiver can tune (24 to 1766)"
	mode = str(form.get("mode", "")).strip()
	if mode not in SSTV_MODES:
		errors["mode"] = "must be one of: " + ", ".join(SSTV_MODES)
	kind = form.get("kind") if form.get("kind") in ("community", "manual") else "community"
	source_url = str(form.get("source_url", "")).strip()[:300]
	if source_url and not re.match(r"https?://", source_url):
		errors["source_url"] = "must start with http:// or https://"
	if errors:
		raise settings.ValidationError(errors)
	event = {
		"id": "user-" + hashlib.sha1(f"{title}{start}{norad}{time.time()}".encode()).hexdigest()[:10],
		"title": title, "series": None, "satellite": satellite or f"NORAD {norad}", "norad": norad,
		"start": start, "end": end, "frequency_mhz": frequency, "mode": mode,
		"description": str(form.get("description", "")).strip()[:700],
		"source_url": source_url, "source_name": "", "sources": [{"name": source_url.split("/")[2], "url": source_url}] if source_url else [],
		"kind": kind, "confirmed": True, "announced": time.time(),
	}
	with _lock:
		data = _load()
		data["manual"].append(event)
		settings.write_json(EVENTS_FILE, data)
	return event

def delete_manual_event(event_id):
	with _lock:
		data = _load()
		remaining = [event for event in data["manual"] if event["id"] != event_id]
		if len(remaining) == len(data["manual"]):
			raise KeyError(event_id)
		data["manual"] = remaining
		data["overrides"].pop(event_id, None)
		settings.write_json(EVENTS_FILE, data)

def pass_quality(max_elevation):
	"""How realistic reception is with a simple antenna, judged by the pass's highest point."""
	if max_elevation >= 30:
		return "good"
	if max_elevation >= 15:
		return "fair"
	return "low"
