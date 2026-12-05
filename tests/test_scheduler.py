"""The SDR scheduler: one receiver, so never two recordings at once."""
import os
import random
import time

import pytest
from conftest import FIXTURE_NOW, LOCATION, FakeStation

import controls
import events
import settings
import tracker

GAP = tracker.SDR_RELEASE_GAP_SECONDS

def job(name, start, end, priority=5, max_elevation=40):
	return {"id": name, "profile_id": name, "profile_name": name, "satellite": "SAT " + name, "norad": 1,
		"start": start, "end": end, "aos": start, "los": end, "tca": (start + end) / 2,
		"priority": priority, "max_elevation": max_elevation, "status": "scheduled", "note": "", "conflict_with": ""}

def by_id(jobs):
	return {item["id"]: item for item in jobs}

# -- conflict resolution (pure logic) -----------------------------------------

def test_passes_that_do_not_overlap_are_all_recorded():
	planned = tracker.resolve_conflicts([], [job("a", 0, 600), job("b", 600 + GAP, 1200), job("c", 5000, 5600)])
	assert [item["status"] for item in planned] == ["scheduled"] * 3
	assert [item["id"] for item in planned] == ["a", "b", "c"]

def test_higher_priority_wins_an_overlap():
	planned = by_id(tracker.resolve_conflicts([], [job("voice", 0, 600, priority=5), job("sstv", 100, 700, priority=8)]))
	assert planned["sstv"]["status"] == "scheduled" and (planned["sstv"]["start"], planned["sstv"]["end"]) == (100, 700)
	assert planned["voice"]["status"] == "conflict"
	assert planned["voice"]["conflict_with"] == "sstv"
	assert "which has priority" in planned["voice"]["note"] and "sstv" in planned["voice"]["note"]

def test_equal_priority_prefers_the_higher_pass():
	planned = by_id(tracker.resolve_conflicts([], [job("low", 0, 600, max_elevation=20), job("high", 100, 700, max_elevation=75)]))
	assert planned["high"]["status"] == "scheduled" and planned["low"]["status"] == "conflict"

def test_a_partly_overlapping_pass_is_shortened_not_dropped():
	planned = by_id(tracker.resolve_conflicts([], [job("first", 0, 600, priority=8), job("second", 400, 1200, priority=5)]))
	second = planned["second"]
	assert second["status"] == "scheduled"
	assert second["start"] == 600 + GAP and second["end"] == 1200  # starts once the receiver is free again
	assert second["note"].startswith("Shortened")

def test_too_short_a_remainder_is_skipped():
	planned = by_id(tracker.resolve_conflicts([], [job("first", 0, 600, priority=8), job("second", 300, 600 + GAP + 60, priority=5)]))
	assert planned["second"]["status"] == "conflict"

def test_a_recording_in_progress_is_never_displaced():
	running = job("running", 0, 600, priority=1)
	running["status"] = "recording"
	planned = by_id(tracker.resolve_conflicts([running], [job("important", 100, 500, priority=10)]))
	assert planned["running"]["status"] == "recording" and (planned["running"]["start"], planned["running"]["end"]) == (0, 600)
	assert planned["important"]["status"] == "conflict"

def test_back_to_back_passes_leave_time_to_release_the_receiver():
	planned = by_id(tracker.resolve_conflicts([], [job("a", 0, 600, priority=8), job("b", 605, 1300, priority=5)]))
	assert planned["b"]["start"] == 600 + GAP

def test_the_receiver_is_never_double_booked():
	"""Whatever the passes look like, no two accepted recordings may overlap."""
	generator = random.Random(1234)
	for _round in range(200):
		candidates = []
		for index in range(generator.randint(2, 12)):
			start = generator.uniform(0, 6000)
			candidates.append(job(str(index), start, start + generator.uniform(90, 900), generator.randint(1, 10), generator.uniform(5, 90)))
		planned = tracker.resolve_conflicts([], candidates)
		accepted = sorted((item for item in planned if item["status"] == "scheduled"), key=lambda item: item["start"])
		assert len(planned) == len(candidates)  # every pass is either scheduled or explained
		for earlier, later in zip(accepted, accepted[1:]):
			assert later["start"] >= earlier["end"] + GAP - 1e-6
		for item in accepted:
			assert item["end"] - item["start"] >= min(tracker.MIN_TRIMMED_SECONDS, item["los"] - item["aos"])
		for item in planned:
			if item["status"] == "conflict":
				assert item["note"] and item["conflict_with"]

def test_free_segments():
	assert tracker.free_segments(0, 1000, [], gap=10) == [(0, 1000)]
	assert tracker.free_segments(0, 1000, [(400, 500)], gap=10) == [(0, 390), (510, 1000)]
	assert tracker.free_segments(0, 1000, [(-50, 2000)], gap=10) == []

# -- planning from real orbital elements ---------------------------------------

def test_passes_are_planned_from_the_enabled_profiles(stations_catalog, station):
	scheduler = tracker.Scheduler(station)
	warnings = []
	candidates = scheduler._candidates(FIXTURE_NOW, LOCATION, warnings)
	voice = [item for item in candidates if item["profile_id"] == "iss-voice"]
	assert voice, "the ISS passes over the test location within a day"
	for item in voice:
		assert item["norad"] == 25544 and item["frequency_mhz"] == 437.8 and item["trigger"] == "auto"
		assert FIXTURE_NOW <= item["start"] < item["end"] <= FIXTURE_NOW + 24 * 3600
		assert item["aos"] <= item["start"] and item["end"] <= item["los"]  # limited to the 750-mile part of the pass
		assert item["end"] - item["start"] <= 600
		assert item["max_elevation"] >= 15
	# Disabled profiles (ISS packet, ISS SSTV) plan nothing.
	assert {item["profile_id"] for item in candidates} <= {"iss-voice", "meteor-m2-3", "meteor-m2-4"}

def test_profiles_without_orbital_data_are_reported_not_guessed(station):
	settings.save_profile({"enabled": True}, "iss-packet")
	scheduler = tracker.Scheduler(station)
	warnings = []
	assert scheduler._candidates(FIXTURE_NOW, LOCATION, warnings) == []
	assert any("no orbital data" in warning for warning in warnings)

def test_old_orbital_data_is_not_used_for_scheduling(stations_catalog, station):
	warnings = []
	later = FIXTURE_NOW + 45 * 86400
	assert tracker.Scheduler(station)._candidates(later, LOCATION, warnings) == []
	assert any("too old to schedule" in warning for warning in warnings)

def test_no_location_means_no_schedule_and_a_clear_warning(stations_catalog):
	scheduler = tracker.Scheduler(FakeStation({"lat": None, "lon": None, "alt_m": None, "source": "none", "time": None}))
	scheduler.plan()
	assert scheduler.jobs == []
	assert any("No station location" in warning for warning in scheduler.warnings)

def add_sstv_event():
	event = events.add_manual_event({"title": "Test SSTV event", "satellite": "ISS", "norad": 25544, "start": FIXTURE_NOW - 3600,
		"end": FIXTURE_NOW + 20 * 3600, "frequency_mhz": 437.55, "mode": "Robot 36"})
	events.set_auto_record(event["id"], True)
	return event

def test_sstv_profile_records_only_during_an_event(stations_catalog, station):
	settings.save_profile({"enabled": True}, "iss-sstv")
	scheduler = tracker.Scheduler(station)
	assert not [item for item in scheduler._candidates(FIXTURE_NOW, LOCATION, []) if item["profile_id"] == "iss-sstv"]
	event = add_sstv_event()
	sstv = [item for item in scheduler._candidates(FIXTURE_NOW, LOCATION, []) if item["profile_id"] == "iss-sstv"]
	assert sstv
	for item in sstv:
		assert item["trigger"] == "event" and item["event_id"] == event["id"]
		assert item["frequency_mhz"] == 437.55 and item["mode"] == "Robot 36"
		assert item["start"] >= FIXTURE_NOW and item["end"] <= FIXTURE_NOW + 20 * 3600

def test_an_event_without_auto_record_is_not_recorded(stations_catalog, station):
	settings.save_profile({"enabled": True}, "iss-sstv")
	event = add_sstv_event()
	events.set_auto_record(event["id"], False)
	assert not [item for item in tracker.Scheduler(station)._candidates(FIXTURE_NOW, LOCATION, []) if item["profile_id"] == "iss-sstv"]

def test_sstv_event_takes_the_receiver_from_voice(stations_catalog, station):
	"""Both profiles want the same ISS passes; SSTV has the higher priority."""
	settings.save_profile({"enabled": True}, "iss-sstv")
	add_sstv_event()
	planned = tracker.resolve_conflicts([], tracker.Scheduler(station)._candidates(FIXTURE_NOW, LOCATION, []))
	accepted = sorted((item for item in planned if item["status"] == "scheduled"), key=lambda item: item["start"])
	for earlier, later in zip(accepted, accepted[1:]):
		assert later["start"] >= earlier["end"] + GAP - 1e-6
	skipped = [item for item in planned if item["status"] == "conflict"]
	assert skipped and all(item["profile_id"] == "iss-voice" for item in skipped)
	assert all("ISS SSTV" in item["note"] for item in skipped)

# -- capture with the stand-in receiver -----------------------------------------

def manual_profile(**changes):
	profile = settings.validate_profile({"name": "Test capture", "type": "audio", "schedule": "manual", "frequency_mhz": 145.8, "retries": 0})
	profile.update(changes)
	return profile

@pytest.fixture
def scheduler(station):
	"""A scheduler that owns the receiver lock but runs no background loops (the tests drive it)."""
	instance = tracker.Scheduler(station)
	assert instance._acquire()
	yield instance
	instance._stop_capture.set()
	if instance._capture_thread:
		instance._capture_thread.join(timeout=15)
	instance._lock_handle.close()

def wait_for(condition, seconds=10):
	deadline = time.time() + seconds
	while time.time() < deadline:
		if condition():
			return True
		time.sleep(0.05)
	return False

def finish(scheduler):
	"""Wait for the capture to end, then run the processing step the worker thread would run."""
	scheduler._capture_thread.join(timeout=20)
	assert not scheduler._capture_thread.is_alive()
	processed = []
	while not scheduler._queue.empty():
		recording_id, force = scheduler._queue.get()
		controls.process_recording(recording_id, force=force)
		processed.append(recording_id)
	return processed

def test_manual_recording_runs_through_the_whole_pipeline(scheduler):
	result = scheduler.start_manual(manual_profile(), 2)
	assert result["job"]["status"] == "recording" and scheduler.snapshot()["busy"]
	with pytest.raises(tracker.SchedulerError, match="busy"):
		scheduler.start_manual(manual_profile(), 2)  # one receiver: a second recording is refused
	processed = finish(scheduler)
	assert len(processed) == 1
	record = controls.get_recording(processed[0])
	assert record["status"] == "complete" and record["error"] == ""
	assert record["trigger"] == "manual" and record["type"] == "audio" and record["frequency"] == "145.8"
	assert record["audio_file"] == f"recordings/{record['id']}.mp3"
	stem = os.path.join(settings.RECORDINGS_DIR, record["id"])
	assert os.path.getsize(stem + ".mp3") > 10000
	assert not os.path.exists(stem + ".raw") and not os.path.exists(stem + ".wav")  # intermediate files are removed
	assert record["end"] - record["start"] < 10
	# The receiver is free again and the job is in the history.
	snapshot = scheduler.snapshot()
	assert not snapshot["busy"] and snapshot["history"][0]["status"] == "done"
	assert not os.path.exists(controls.PID_FILE)
	# The exact command is kept in the capture log; it is the original rtl_fm invocation.
	assert "-f 145800000 -s 55000 -E deemp -F 9 -" in controls.log_tail(record["id"])

def test_stopping_early_keeps_what_was_received(scheduler):
	scheduler.start_manual(manual_profile(), 60)
	assert wait_for(lambda: scheduler.current and scheduler.current.get("pid"))
	time.sleep(0.6)
	started = time.time()
	scheduler.stop_current()
	processed = finish(scheduler)
	assert time.time() - started < 10
	record = controls.get_recording(processed[0])
	assert record["status"] == "complete"
	assert scheduler.snapshot()["history"][0]["note"] == "Stopped early."

def test_missing_receiver_is_reported_and_the_receiver_is_released(scheduler, monkeypatch):
	monkeypatch.setenv("STANDIN_RTL_FM_FAIL", "1")
	scheduler.start_manual(manual_profile(), 5)
	assert finish(scheduler) == []
	record = controls.load_recordings()[-1]
	assert record["status"] == "failed"
	assert "No supported devices found" in record["error"]
	assert not os.path.exists(os.path.join(settings.RECORDINGS_DIR, record["id"] + ".raw"))
	snapshot = scheduler.snapshot()
	assert not snapshot["busy"] and snapshot["history"][0]["status"] == "failed"
	# The next recording works as soon as the receiver is back.
	monkeypatch.delenv("STANDIN_RTL_FM_FAIL")
	scheduler.start_manual(manual_profile(), 2)
	assert controls.get_recording(finish(scheduler)[0])["status"] == "complete"

def test_manual_recording_asks_before_delaying_a_scheduled_pass(scheduler):
	upcoming = job("iss-voice", time.time() + 60, time.time() + 600)
	scheduler.jobs = [upcoming]
	result = scheduler.start_manual(manual_profile(), 300)
	assert result["conflict"]["id"] == "iss-voice" and scheduler.current is None
	assert "job" in scheduler.start_manual(manual_profile(), 1, force=True)
	finish(scheduler)

def test_only_one_process_can_own_the_receiver(scheduler, station):
	second = tracker.Scheduler(station)
	assert second._acquire() is False and second.owner is False
	with pytest.raises(tracker.SchedulerError, match="Another StarStream process"):
		second.start_manual(manual_profile(), 2)

def test_interrupted_recordings_are_recovered_after_a_restart(scheduler):
	"""Power was lost in the middle of two recordings: one had received audio, one had not."""
	base = {"timestamp": "12-05-2026 00:00:00", "frequency": "437.8", "type": "voice", "satellite": "ISS (ZARYA)", "trigger": "auto",
		"status": "recording", "start": time.time() - 300, "audio_rate": 55000, "audio_file": "", "transcript": "", "image": ""}
	controls.add_recording(dict(base, id="1000000001"))
	controls.add_recording(dict(base, id="1000000002"))
	with open(os.path.join(settings.RECORDINGS_DIR, "1000000001.raw"), "wb") as file:
		file.write(b"\x00\x01" * 55000)
	scheduler.recover()
	kept, lost = controls.get_recording("1000000001"), controls.get_recording("1000000002")
	assert kept["status"] == "processing" and any("interrupted" in note for note in kept["notes"])
	assert lost["status"] == "interrupted" and "before anything was received" in lost["error"]
	recording_id, _force = scheduler._queue.get_nowait()
	controls.process_recording(recording_id)
	kept = controls.get_recording("1000000001")
	assert kept["status"] == "complete" and os.path.isfile(os.path.join(settings.RECORDINGS_DIR, "1000000001.mp3"))

def test_a_missed_pass_is_recorded_in_the_history(scheduler):
	missed = job("iss-voice", time.time() - 900, time.time() - 300)
	scheduler.jobs = [missed]
	scheduler.planned_at = time.time()
	scheduler._tick()
	assert scheduler.jobs == []
	assert scheduler.history[0]["status"] == "missed"

# -- recording history ----------------------------------------------------------

def test_recordings_from_the_original_trackers_still_load():
	"""logs/recordings.json lines written by tracker_iss.py and tracker_noaa.py keep working."""
	controls.add_recording({"timestamp": "08-12-2024 21:14:03", "user_location": "[0.0, 0.0]", "iss_location": "[1.0, 2.0, 420.0]", "distance": "512.3",
		"elevation_angle": "33.1", "frequency": "437.8", "audio_file": "recordings/1723511643.mp3", "transcript": "It&#8216;s a test", "image": ""})
	controls.add_recording({"timestamp": "08-13-2024 09:02:11", "user_location": "[0.0, 0.0]", "iss_location": "None", "distance": "None",
		"elevation_angle": "None", "frequency": "137.1", "audio_file": "recordings/1723554131.mp3", "transcript": "", "image": "images/1723554131.png"})
	voice, weather = controls.load_recordings()
	assert voice["id"] == "1723511643" and voice["type"] == "voice" and voice["satellite"] == "ISS (ZARYA)"
	assert voice["status"] == "complete" and voice["transcript"] == "It's a test" and voice["start"] == 1723511643.0
	assert weather["type"] == "weather" and weather["satellite"] == "NOAA 19"
	assert weather["products"] == [{"kind": "image", "path": "images/1723554131.png", "label": "APT image"}]
	assert controls.update_recording("1723511643", transcript="Changed")
	assert controls.get_recording("1723511643")["transcript"] == "Changed"

def test_deleting_a_recording_removes_its_files():
	controls.add_recording({"id": "1700000000", "timestamp": "11-14-2023 22:13:20", "frequency": "437.8", "status": "complete",
		"audio_file": "recordings/1700000000.mp3", "transcript": "", "image": "", "type": "voice"})
	path = os.path.join(settings.RECORDINGS_DIR, "1700000000.mp3")
	open(path, "wb").close()
	assert controls.delete_recording("1700000000") is True
	assert not os.path.exists(path) and controls.load_recordings() == []
	assert controls.delete_recording("1700000000") is False

def test_rtl_fm_command_matches_the_profile():
	sdr = settings.load_settings()["sdr"]
	voice = settings.get_profile("iss-voice")
	assert controls.rtl_fm_command(voice, sdr, 437.8e6)[1:] == ["-f", "437800000", "-s", "55000", "-E", "deemp", "-F", "9", "-"]
	packet = dict(settings.get_profile("iss-packet"), gain=40.2, squelch=20)
	sdr = dict(sdr, ppm=3, bias_tee=True, device_index=1)
	assert controls.rtl_fm_command(packet, sdr, 145.825e6)[1:] == ["-f", "145825000", "-d", "1", "-s", "22050", "-g", "40.2", "-p", "3", "-l", "20", "-T", "-F", "9", "-"]

def test_satdump_command_for_meteor():
	command = controls.satdump_command(settings.get_profile("meteor-m2-4"), settings.load_settings()["sdr"], 137.9e6, "/tmp/out", 720)
	assert command[:4] == ["satdump", "live", "meteor_m2-x_lrpt", "/tmp/out"]
	assert command[command.index("--frequency") + 1] == "137900000" and command[command.index("--timeout") + 1] == "720"
	assert "--source" in command and command[command.index("--source") + 1] == "rtlsdr"

def satdump_stand_in(tmp_path, script):
	"""Point StarStream at a small program that behaves like SatDump would in one situation."""
	program = tmp_path / "satdump"
	program.write_text("#!/bin/sh\n" + script + "\n")
	program.chmod(0o755)
	settings.write_json(settings.SETTINGS_FILE, {"weather": {"satdump_path": str(program)}})
	return program

def test_satdump_that_cannot_start_is_reported_not_scheduled(tmp_path, stations_catalog, station):
	"""Found on the Pi: a SatDump package built for a newer system installs, then fails as soon as it is started."""
	satdump_stand_in(tmp_path, 'echo "satdump: error while loading shared libraries: libvolk.so.2.5: cannot open shared object file" >&2; exit 127')
	problem = settings.satdump_problem()
	assert "cannot start on this system" in problem and "Raspberry Pi OS 12" in problem
	settings.save_profile(dict(settings.get_profile("meteor-m2-4"), enabled=True, satellite_norad=25544, satellite_name="ISS (ZARYA)"), "meteor-m2-4")
	warnings = []
	jobs = tracker.Scheduler(station)._candidates(FIXTURE_NOW, LOCATION, warnings)
	assert not [job for job in jobs if job["type"] == "lrpt"]            # no passes are booked for it
	assert any("cannot start on this system" in warning for warning in warnings)  # and the dashboard says why

def test_satdump_that_starts_is_accepted(tmp_path):
	satdump_stand_in(tmp_path, 'echo "Usage : satdump [pipeline_id] [input_level] [input_file] [output_file_or_directory]"; exit 1')
	assert settings.satdump_problem() == ""

def test_missing_satdump_is_reported_as_not_installed():
	settings.write_json(settings.SETTINGS_FILE, {"weather": {"satdump_path": "satdump-that-is-not-installed"}})
	assert "not installed" in settings.satdump_problem()
