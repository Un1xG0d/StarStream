"""The SDR scheduler: the single owner of the RTL-SDR receiver.

The original project ran one tracker script per satellite family, and each could
start rtl_fm on its own. This module replaces them with one loop that:

* plans upcoming recordings from the enabled recording profiles,
* resolves overlapping passes by profile priority,
* runs one capture at a time through controls.run_capture(),
* hands finished captures to a processing worker, so the receiver is free again
  as soon as a pass ends,
* recovers recordings that were interrupted by a crash or reboot.

It runs as threads inside the web application process, so manual recordings and
the status panel talk to the same object that controls the receiver.
"""
import fcntl
import os
import queue
import shutil
import threading
import time

import calculations
import catalog
import controls
import settings

PLAN_INTERVAL_SECONDS = 600
SDR_RELEASE_GAP_SECONDS = 20   # time left between two recordings for the receiver to be released
MIN_JOB_SECONDS = 60           # shorter windows are not worth recording
MIN_TRIMMED_SECONDS = 120      # a pass shortened by a conflict must still be this long
KEEP_SOON_SECONDS = 120        # jobs starting this soon are not re-planned
HISTORY_LIMIT = 40
LOCK_FILE = os.path.join(settings.DATA_DIR, "sdr.lock")

class SchedulerError(Exception):
	"""A request the scheduler cannot carry out; the message is shown to the user."""

def overlaps(a_start, a_end, b_start, b_end, gap=0):
	return a_start < b_end + gap and b_start < a_end + gap

def free_segments(start, end, busy, gap=SDR_RELEASE_GAP_SECONDS):
	"""The parts of [start, end] not covered by any (busy_start, busy_end) interval, padded by `gap`."""
	segments = [(start, end)]
	for busy_start, busy_end in busy:
		remaining = []
		for segment_start, segment_end in segments:
			if not overlaps(segment_start, segment_end, busy_start, busy_end, gap):
				remaining.append((segment_start, segment_end))
				continue
			if segment_start < busy_start - gap:
				remaining.append((segment_start, busy_start - gap))
			if segment_end > busy_end + gap:
				remaining.append((busy_end + gap, segment_end))
		segments = remaining
	return segments

def resolve_conflicts(fixed, candidates):
	"""Decide which candidate jobs get the receiver.

	`fixed` jobs (already running or about to start) always keep their slot.
	Candidates are considered in order of priority, then maximum elevation. A
	candidate that overlaps an accepted job is shortened to its longest free part
	when that is still useful, otherwise it is marked as a conflict.
	Returns all jobs sorted by start time.
	"""
	accepted = list(fixed)
	rejected = []
	ordered = sorted(candidates, key=lambda job: (-job["priority"], -(job.get("max_elevation") or 0), job["start"]))
	for job in ordered:
		blockers = [other for other in accepted if overlaps(job["start"], job["end"], other["start"], other["end"], SDR_RELEASE_GAP_SECONDS)]
		if not blockers:
			accepted.append(job)
			continue
		blocker = max(blockers, key=lambda other: min(job["end"], other["end"]) - max(job["start"], other["start"]))
		segments = free_segments(job["start"], job["end"], [(other["start"], other["end"]) for other in accepted])
		best = max(segments, key=lambda segment: segment[1] - segment[0], default=None)
		job["conflict_with"] = blocker["id"]
		if best and best[1] - best[0] >= MIN_TRIMMED_SECONDS:
			job["start"], job["end"] = best
			job["note"] = f"Shortened: overlaps {blocker['profile_name']} ({blocker['satellite']})"
			accepted.append(job)
		else:
			job["status"] = "conflict"
			job["note"] = f"Skipped: overlaps {blocker['profile_name']} ({blocker['satellite']}), which has priority"
			rejected.append(job)
	return sorted(accepted + rejected, key=lambda job: job["start"])

def recording_window(profile, satellite, location, found):
	"""Turn a predicted pass into the time window a profile records. Returns (start, end) or None."""
	start, end = found["aos"], found["los"]
	if profile["max_distance_miles"]:
		limited = calculations.limit_to_distance(satellite, location["lat"], location["lon"], location["alt_m"], start, end, profile["max_distance_miles"])
		if limited is None:
			return None
		start, end = limited
	limit = profile["max_duration_s"]
	if limit and end - start > limit:
		# Keep the best part of the pass: centred on the highest point.
		centre = found.get("tca") or (start + end) / 2
		centre = min(max(centre, start + limit / 2), end - limit / 2)
		start, end = centre - limit / 2, centre + limit / 2
	if end - start < MIN_JOB_SECONDS:
		return None
	return start, end

class Scheduler:
	def __init__(self, station):
		self.station = station
		self.lock = threading.RLock()
		self.jobs = []
		self.history = []
		self.warnings = []
		self.current = None
		self.processing = None
		self.planned_at = 0
		self.owner = False
		self._lock_handle = None
		self._done_windows = []
		self._queue = queue.Queue()
		self._stop_capture = threading.Event()
		self._shutdown = threading.Event()
		self._replan = threading.Event()
		self._threads = []
		self._capture_thread = None

	# -- lifecycle -----------------------------------------------------------

	def start(self):
		self._acquire()
		if self.owner:
			self.recover()
		for name, target in (("scheduler", self._loop), ("processing", self._processing_loop)):
			thread = threading.Thread(target=target, name=name, daemon=True)
			thread.start()
			self._threads.append(thread)

	def stop(self):
		"""Graceful shutdown: end the running capture cleanly so the receiver is released."""
		self._shutdown.set()
		self._stop_capture.set()
		thread = self._capture_thread
		if thread and thread.is_alive():
			thread.join(timeout=20)

	def _acquire(self):
		"""Take the receiver lock. A second StarStream process cannot get it, so it never touches the SDR."""
		if self.owner:
			return True
		try:
			os.makedirs(settings.DATA_DIR, exist_ok=True)
			handle = open(LOCK_FILE, "w")
			fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
		except OSError:
			return False
		handle.write(str(os.getpid()))
		handle.flush()
		self._lock_handle = handle
		self.owner = True
		return True

	def recover(self):
		"""Tidy up after a crash or power loss."""
		controls.stop_orphaned_capture()
		for record in controls.load_recordings():
			if record["status"] == "recording":
				raw_path = os.path.join(settings.RECORDINGS_DIR, record["id"] + ".raw")
				lrpt_dir = os.path.join(settings.IMAGES_DIR, "lrpt", record["id"])
				if (os.path.isfile(raw_path) and os.path.getsize(raw_path) > 0) or os.path.isdir(lrpt_dir):
					controls.update_recording(record["id"], status="processing", end=record.get("end") or time.time(),
						notes=record["notes"] + ["The capture was interrupted (StarStream restarted); what was received has been kept."])
					self._queue.put((record["id"], False))
				else:
					controls.update_recording(record["id"], status="interrupted", end=record.get("end") or time.time(),
						error="The capture was interrupted before anything was received.")
			elif record["status"] == "processing":
				self._queue.put((record["id"], False))

	# -- planning ------------------------------------------------------------

	def request_plan(self):
		self._replan.set()

	def _candidates(self, now, location, warnings):
		import events
		config = settings.load_settings()
		horizon = now + config["tracking"]["lookahead_hours"] * 3600
		satdump_ready = shutil.which(config["weather"]["satdump_path"]) is not None
		candidates = []
		for profile in settings.load_profiles():
			if not profile["enabled"] or profile["schedule"] == "manual" or not profile["satellite_norad"]:
				continue
			name = profile["satellite_name"] or f"NORAD {profile['satellite_norad']}"
			if profile["type"] == "lrpt" and not satdump_ready:
				warnings.append(f"{profile['name']}: SatDump is not installed, so this profile cannot record.")
				continue
			satellite = catalog.skyfield_satellite(profile["satellite_norad"])
			if satellite is None:
				warnings.append(f"{profile['name']}: no orbital data for {name} yet.")
				continue
			age = calculations.element_age_days(satellite, now)
			if age > catalog.UNUSABLE_AFTER_DAYS:
				warnings.append(f"{profile['name']}: orbital data for {name} is {int(age)} days old, too old to schedule from.")
				continue
			if age > catalog.STALE_AFTER_DAYS:
				warnings.append(f"{profile['name']}: orbital data for {name} is {int(age)} days old; pass times may be off.")
			if profile["schedule"] == "events":
				windows = [(max(now, event["start"]), min(horizon, event["end"]), event) for event in events.recordable(now)
					if event.get("norad") == profile["satellite_norad"]]
			else:
				windows = [(now, horizon, None)]
			for window_start, window_end, event in windows:
				if window_end - window_start < MIN_JOB_SECONDS:
					continue
				try:
					passes = calculations.find_passes(satellite, location["lat"], location["lon"], location["alt_m"], window_start, window_end, profile["min_elevation"])
				except Exception as error:
					warnings.append(f"{profile['name']}: pass prediction failed ({error}).")
					continue
				for found in passes:
					window = recording_window(profile, satellite, location, found)
					if window is None:
						continue
					candidates.append({
						"id": f"{profile['id']}:{profile['satellite_norad']}:{int(found['tca'] // 60)}",
						"profile_id": profile["id"],
						"profile_name": profile["name"],
						"type": profile["type"],
						"norad": profile["satellite_norad"],
						"satellite": catalog.get(profile["satellite_norad"])["name"],
						"frequency_mhz": event["frequency_mhz"] if event else profile["frequency_mhz"],
						"mode": (event.get("mode") or "") if event else "",
						"start": window[0],
						"end": window[1],
						"aos": found["aos"],
						"los": found["los"],
						"tca": found["tca"],
						"max_elevation": found["max_elevation"],
						"priority": profile["priority"],
						"status": "scheduled",
						"note": "",
						"conflict_with": "",
						"trigger": "event" if event else "auto",
						"event_id": event["id"] if event else "",
						"event_title": event["title"] if event else "",
					})
		return candidates

	def plan(self):
		"""Rebuild the list of upcoming recordings."""
		now = time.time()
		warnings = []
		location = self.station.location()
		with self.lock:
			# Jobs already running or about to start keep their slot.
			fixed = [job for job in self.jobs if job["status"] == "recording" or (job["status"] == "scheduled" and job["start"] <= now + KEEP_SOON_SECONDS)]
		candidates = []
		if location["lat"] is None:
			warnings.append("No station location yet: waiting for a GPS fix. Enter coordinates under Settings > Station to schedule without GPS.")
		else:
			try:
				candidates = self._candidates(now, location, warnings)
			except Exception as error:
				warnings.append(f"Scheduling failed: {error}")
		with self.lock:
			self._done_windows = [window for window in self._done_windows if window[3] > now - 3600]
			usable = []
			for job in candidates:
				same = lambda other: other["profile_id"] == job["profile_id"] and other["norad"] == job["norad"]
				if any(same(other) and overlaps(job["aos"], job["los"], other["aos"], other["los"]) for other in fixed if "aos" in other):
					continue
				if any(window[0] == job["profile_id"] and window[1] == job["norad"] and overlaps(job["aos"], job["los"], window[2], window[3]) for window in self._done_windows):
					continue
				usable.append(job)
			self.jobs = resolve_conflicts(fixed, usable)
			self.warnings = warnings
			self.planned_at = now

	# -- main loop -----------------------------------------------------------

	def _loop(self):
		while not self._shutdown.is_set():
			try:
				self._tick()
			except Exception as error:  # the scheduler must survive anything
				settings.log_event(f"Scheduler error: {error}")
			self._shutdown.wait(1)

	def _tick(self):
		now = time.time()
		if not self.owner and not self._acquire():
			with self.lock:
				self.warnings = ["Another StarStream process controls the receiver. Recording is disabled in this one."]
			self._shutdown.wait(30)
			return
		if self._replan.is_set() or now - self.planned_at > PLAN_INTERVAL_SECONDS:
			self._replan.clear()
			self.plan()
		with self.lock:
			if self.current is not None:
				return
			for job in list(self.jobs):
				if job["status"] != "scheduled":
					continue
				if job["end"] - now < controls.MIN_USEFUL_SECONDS:
					if job["end"] <= now or job["start"] <= now:
						self._finish(job, "missed", job.get("note") or "The receiver was busy or StarStream was not running.")
						settings.log_event(f"Missed {job['satellite']} ({job['profile_name']}): {job['note']}")
					continue
				if job["start"] <= now:
					profile = settings.get_profile(job["profile_id"])
					if profile is None or not profile["enabled"]:
						self._finish(job, "missed", "The profile was disabled or deleted.")
						continue
					self._launch(job, profile)
					return

	def _finish(self, job, status, note=""):
		"""Move a job out of the plan and into the history. Called with the lock held."""
		job["status"] = status
		if note:
			job["note"] = note
		job["finished"] = time.time()
		if job in self.jobs:
			self.jobs.remove(job)
		if "aos" in job:
			self._done_windows.append((job["profile_id"], job["norad"], job["aos"], job["los"]))
		self.history = ([job] + self.history)[:HISTORY_LIMIT]

	def _launch(self, job, profile):
		"""Start a capture thread. Called with the lock held and the receiver free."""
		job["status"] = "recording"
		job["started"] = time.time()
		job["phase"] = "recording"
		self.current = job
		self._stop_capture.clear()
		location = self.station.location()
		self._capture_thread = threading.Thread(target=self._capture, args=(job, profile, location), name="capture", daemon=True)
		self._capture_thread.start()

	def _capture(self, job, profile, location):
		recording_id = None
		try:
			recording_id = controls.run_capture(profile, job, self._stop_capture, job, location)
		except Exception as error:
			settings.log_event(f"Capture error: {error}")
		finally:
			stopped = self._stop_capture.is_set()
			with self.lock:
				self.current = None
				record = controls.get_recording(recording_id) if recording_id else None
				failed = record is None or record["status"] == "failed"
				note = (record["error"] if record else "The capture could not be started.") if failed else ("Stopped early." if stopped else "")
				self._finish(job, "failed" if failed else "done", note)
			if recording_id and not failed:
				self._queue.put((recording_id, False))
			self.request_plan()

	# -- processing worker ---------------------------------------------------

	def _processing_loop(self):
		while not self._shutdown.is_set():
			try:
				recording_id, force = self._queue.get(timeout=1)
			except queue.Empty:
				continue
			self.processing = {"recording_id": recording_id, "step": "Starting", "started": time.time()}
			try:
				controls.process_recording(recording_id, on_step=lambda step: self.processing.update(step=step), force=force)
			except Exception as error:
				controls.update_recording(recording_id, status="failed", error=f"Processing error: {error}")
			finally:
				self.processing = None

	def reprocess(self, recording_id):
		record = controls.get_recording(recording_id)
		if record is None:
			raise SchedulerError("That recording no longer exists.")
		if record["status"] in ("recording", "processing"):
			raise SchedulerError("That recording is already being worked on.")
		controls.update_recording(recording_id, status="processing", error="")
		self._queue.put((recording_id, True))

	# -- manual control ------------------------------------------------------

	def start_manual(self, profile, duration, force=False, satellite=None):
		"""Start a recording now. Raises SchedulerError when the receiver is not available.

		Returns {"conflict": job} without starting when a scheduled recording would
		be delayed and `force` is not set, so the user can decide.
		"""
		now = time.time()
		with self.lock:
			if not self.owner:
				raise SchedulerError("Another StarStream process controls the receiver.")
			if self.current is not None:
				until = time.strftime("%H:%M:%S", time.localtime(self.current["end"]))
				raise SchedulerError(f"The receiver is busy recording {self.current['satellite'] or 'a manual recording'} until {until}.")
			end = now + duration
			upcoming = [job for job in self.jobs if job["status"] == "scheduled" and overlaps(now, end, job["start"], job["end"], SDR_RELEASE_GAP_SECONDS)]
			if upcoming and not force:
				return {"conflict": public_job(upcoming[0])}
			job = {
				"id": f"manual:{int(now)}",
				"profile_id": profile.get("id", ""),
				"profile_name": profile.get("name") or "Manual recording",
				"type": profile["type"],
				"norad": satellite["norad"] if satellite else None,
				"satellite": satellite["name"] if satellite else "",
				"frequency_mhz": profile["frequency_mhz"],
				"mode": "",
				"start": now,
				"end": end,
				"max_elevation": None,
				"priority": 10,
				"status": "scheduled",
				"note": "",
				"conflict_with": "",
				"trigger": "manual",
				"event_id": "",
				"event_title": "",
			}
			self._launch(job, profile)
			return {"job": public_job(job)}

	def stop_current(self):
		with self.lock:
			if self.current is None:
				raise SchedulerError("Nothing is being recorded.")
			self._stop_capture.set()

	# -- status --------------------------------------------------------------

	def snapshot(self):
		with self.lock:
			jobs = [public_job(job) for job in self.jobs]
			scheduled = [job for job in jobs if job["status"] == "scheduled"]
			return {
				"owner": self.owner,
				"busy": self.current is not None,
				"current": public_job(self.current) if self.current else None,
				"processing": dict(self.processing) if self.processing else None,
				"queued": self._queue.qsize(),
				"next": scheduled[0] if scheduled else None,
				"jobs": scheduled,
				"conflicts": [job for job in jobs if job["status"] == "conflict"],
				"history": [public_job(job) for job in self.history[:15]],
				"warnings": list(self.warnings),
				"planned_at": self.planned_at,
			}

PUBLIC_JOB_FIELDS = ["id", "profile_id", "profile_name", "type", "norad", "satellite", "frequency_mhz", "mode", "start", "end",
	"aos", "los", "tca", "max_elevation", "priority", "status", "note", "conflict_with", "trigger", "event_id", "event_title",
	"started", "finished", "phase", "recording_id", "tuned_hz"]

def public_job(job):
	return {key: job[key] for key in PUBLIC_JOB_FIELDS if key in job}
