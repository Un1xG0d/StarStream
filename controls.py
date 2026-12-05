"""Recording history and the capture pipeline.

There is one capture pipeline, used for scheduled and manual recordings alike:

    rtl_fm (or SatDump for Meteor-M LRPT)  ->  sox (raw -> wav -> mp3)  ->  optional decoding

Only tracker.py calls run_capture(), and only one capture at a time, because
there is a single RTL-SDR receiver. This module never transmits: every program
it starts is receive-only.
"""
import json
import os
import shutil
import signal
import subprocess
import threading
import time
from datetime import datetime

import calculations
import catalog
import settings

RTL_FM = os.environ.get("STARSTREAM_RTL_FM", "rtl_fm")
SOX = os.environ.get("STARSTREAM_SOX", "sox")
MULTIMON = os.environ.get("STARSTREAM_MULTIMON", "multimon-ng")
NOAA_APT = os.path.join(settings.BASE_DIR, "decoder", "noaa-apt")

CAPTURE_LOG_DIR = os.path.join(settings.LOG_DIR, "captures")
PID_FILE = os.path.join(settings.DATA_DIR, "capture.pid")
WBFM_OUTPUT_RATE = 32000      # rtl_fm's fixed output rate in wideband FM mode
RETRY_WAIT_SECONDS = 15
MIN_USEFUL_SECONDS = 30       # do not bother retrying with less than this left in the window
SATDUMP_FINISH_SECONDS = 600  # time SatDump gets to write its images after the pass
MAX_LOG_BYTES = 64 * 1024

# The retired NOAA APT satellites, kept so existing captures stay labelled and can be re-decoded.
LEGACY_NOAA = {"137.62": "NOAA 15", "137.9125": "NOAA 18", "137.1": "NOAA 19"}

_lock = threading.RLock()

class CaptureError(Exception):
	pass

class ProcessingError(Exception):
	pass

# ---------------------------------------------------------------------------
# Recording history (logs/recordings.json, one JSON object per line)
# ---------------------------------------------------------------------------

def _legacy_epoch(entry):
	try:
		return time.mktime(time.strptime(entry.get("timestamp", ""), "%m-%d-%Y %H:%M:%S"))
	except (ValueError, OverflowError):
		return None

def normalize(entry):
	"""Fill in the fields newer versions add, so recordings made by the original trackers still work."""
	record = dict(entry)
	stem = os.path.splitext(os.path.basename(record.get("audio_file") or record.get("image") or ""))[0]
	if not record.get("id"):
		epoch = _legacy_epoch(record)
		record["id"] = stem or (str(int(epoch)) if epoch else str(abs(hash(json.dumps(entry, sort_keys=True)))))
	if "start" not in record:
		record["start"] = float(stem) if stem.isdigit() else _legacy_epoch(record)
	record.setdefault("end", None)
	frequency = str(record.get("frequency", ""))
	has_image = bool(record.get("image"))
	if "type" not in record:
		record["type"] = "weather" if has_image else ("voice" if record.get("distance", "None") != "None" else "audio")
	if "satellite" not in record:
		if has_image and frequency in LEGACY_NOAA:
			record["satellite"] = LEGACY_NOAA[frequency]
		elif record.get("distance", "None") != "None":
			record["satellite"] = "ISS (ZARYA)"
		else:
			record["satellite"] = ""
	if "trigger" not in record:
		record["trigger"] = "auto" if (has_image or record.get("distance", "None") != "None") else "manual"
	if "status" not in record:
		record["status"] = "complete" if record.get("audio_file") else "interrupted"
	if "products" not in record:
		record["products"] = [{"kind": "image", "path": record["image"], "label": "APT image"}] if has_image else []
	# The original trackers escaped apostrophes for inline JavaScript; show them as text again.
	record["transcript"] = (record.get("transcript") or "").replace("&#8216;", "'")
	for key, default in (("norad", None), ("profile_id", ""), ("profile", ""), ("mode", ""), ("max_elevation", None),
			("error", ""), ("event_id", ""), ("notes", []), ("packets", []), ("audio_file", ""), ("image", "")):
		record.setdefault(key, default)
	return record

def _read_lines():
	lines = []
	try:
		with open(settings.RECORDINGS_LOG) as file:
			for line in file:
				line = line.strip()
				if line:
					try:
						lines.append(json.loads(line))
					except ValueError:
						continue
	except OSError:
		pass
	return lines

def _write_lines(lines):
	tmp_path = settings.RECORDINGS_LOG + ".tmp"
	with open(tmp_path, "w") as file:
		for line in lines:
			file.write(json.dumps(line) + "\n")
		file.flush()
		os.fsync(file.fileno())
	os.replace(tmp_path, settings.RECORDINGS_LOG)

def load_recordings():
	"""All recordings, oldest first, in normalized form."""
	with _lock:
		return [normalize(line) for line in _read_lines()]

def get_recording(recording_id):
	return next((record for record in load_recordings() if record["id"] == recording_id), None)

def add_recording(entry):
	with _lock:
		os.makedirs(settings.LOG_DIR, exist_ok=True)
		with open(settings.RECORDINGS_LOG, "a") as file:
			file.write(json.dumps(entry) + "\n")

def update_recording(recording_id, **fields):
	"""Change fields of one recording. Replaces the per-field update functions of the original scripts."""
	with _lock:
		lines = _read_lines()
		found = False
		for line in lines:
			if normalize(line)["id"] == recording_id:
				line.update(fields)
				found = True
		if found:
			_write_lines(lines)
		return found

def add_note(recording_id, note):
	record = get_recording(recording_id)
	if record:
		update_recording(recording_id, notes=record["notes"] + [note])

def _media_path(relative):
	"""Absolute path of a file stored as "recordings/x.mp3" or "images/x.png"."""
	if not relative:
		return None
	folder, _, name = relative.partition("/")
	base = {"recordings": settings.RECORDINGS_DIR, "images": settings.IMAGES_DIR}.get(folder)
	if base is None or ".." in name.split("/"):
		return None
	return os.path.join(base, name)

def thumb_path(relative):
	"""Where the small preview of an image ("images/x.png") is cached."""
	return os.path.join(settings.IMAGES_DIR, "thumbs", relative.replace("/", "__") + ".jpg")

def recording_files(record):
	"""Every file on disk that belongs to a recording."""
	files = set()
	stem = os.path.join(settings.RECORDINGS_DIR, record["id"])
	for extension in (".raw", ".wav", ".mp3", ".packets.txt"):
		files.add(stem + extension)
	for relative in [record.get("audio_file"), record.get("image")] + [product.get("path") for product in record.get("products", [])]:
		path = _media_path(relative)
		if path:
			files.add(path)
	files.add(os.path.join(CAPTURE_LOG_DIR, record["id"] + ".log"))
	return [path for path in files if os.path.isfile(path)]

def delete_recording(recording_id):
	with _lock:
		record = get_recording(recording_id)
		if record is None:
			return False
		if record["status"] in ("recording", "processing"):
			raise CaptureError("This recording is still in progress.")
		for path in recording_files(record):
			try:
				os.remove(path)
			except OSError:
				pass
		for folder in (os.path.join(settings.IMAGES_DIR, "lrpt", recording_id), os.path.join(settings.IMAGES_DIR, "sstv", recording_id)):
			shutil.rmtree(folder, ignore_errors=True)
		for relative in [record.get("image")] + [product.get("path") for product in record.get("products", [])]:
			if relative and os.path.isfile(thumb_path(relative)):
				os.remove(thumb_path(relative))
		_write_lines([line for line in _read_lines() if normalize(line)["id"] != recording_id])
		return True

def apply_retention():
	"""Delete recordings older than their retention period (0 means keep forever)."""
	config = settings.load_settings()
	profiles = {profile["id"]: profile for profile in settings.load_profiles()}
	now = time.time()
	removed = 0
	for record in load_recordings():
		if record["status"] in ("recording", "processing") or not record.get("start"):
			continue
		profile = profiles.get(record["profile_id"])
		days = profile["retention_days"] if profile and profile["retention_days"] else config["recording"]["retention_days"]
		if record["type"] == "weather" and config["weather"]["image_retention_days"]:
			days = config["weather"]["image_retention_days"]
		if days and now - record["start"] > days * 86400:
			if delete_recording(record["id"]):
				removed += 1
	if removed:
		settings.log_event(f"Removed {removed} recording{'s' if removed != 1 else ''} past the retention period.")
	return removed

# ---------------------------------------------------------------------------
# Running external programs
# ---------------------------------------------------------------------------

def _capture_log(recording_id):
	os.makedirs(CAPTURE_LOG_DIR, exist_ok=True)
	return os.path.join(CAPTURE_LOG_DIR, recording_id + ".log")

def _trim_log(path):
	try:
		if os.path.getsize(path) > MAX_LOG_BYTES:
			with open(path, "rb") as file:
				file.seek(-MAX_LOG_BYTES, os.SEEK_END)
				tail = file.read()
			with open(path, "wb") as file:
				file.write(b"[earlier output trimmed]\n" + tail.split(b"\n", 1)[-1])
	except OSError:
		pass

def log_tail(recording_id, lines=40):
	try:
		with open(os.path.join(CAPTURE_LOG_DIR, recording_id + ".log"), errors="replace") as file:
			return "".join(file.readlines()[-lines:])
	except OSError:
		return ""

def _run(command, recording_id, timeout=600, cwd=None):
	"""Run a short helper program (sox, a decoder), logging its output. Raises ProcessingError on failure."""
	try:
		with open(_capture_log(recording_id), "a") as log:
			log.write("$ " + " ".join(command) + "\n")
			log.flush()
			result = subprocess.run(command, stdout=subprocess.PIPE, stderr=log, timeout=timeout, cwd=cwd or settings.BASE_DIR)
	except FileNotFoundError:
		raise ProcessingError(f"{command[0]} is not installed.")
	except subprocess.TimeoutExpired:
		raise ProcessingError(f"{command[0]} did not finish in time.")
	if result.returncode != 0:
		raise ProcessingError(f"{command[0]} failed (exit code {result.returncode}).")
	return result.stdout

def _write_pid(process, name):
	try:
		settings.write_json(PID_FILE, {"pid": process.pid, "name": name})
	except OSError:
		pass

def _clear_pid():
	try:
		os.remove(PID_FILE)
	except OSError:
		pass

def stop_orphaned_capture():
	"""After a crash, stop a capture program left running so the receiver is free again."""
	state = settings.read_json(PID_FILE)
	_clear_pid()
	if not isinstance(state, dict) or not isinstance(state.get("pid"), int):
		return False
	try:
		result = subprocess.run(["ps", "-p", str(state["pid"]), "-o", "comm="], capture_output=True, text=True, timeout=5)
	except (OSError, subprocess.SubprocessError):
		return False
	running = os.path.basename(result.stdout.strip())
	if not running or running != os.path.basename(str(state.get("name", ""))):
		return False
	try:
		os.kill(state["pid"], signal.SIGTERM)
		time.sleep(2)
		os.kill(state["pid"], signal.SIGKILL)
	except OSError:
		pass
	settings.log_event(f"Stopped a leftover {running} process from an interrupted recording.")
	return True

def _stop_process(process, sig=signal.SIGTERM, grace=8):
	if process.poll() is None:
		try:
			process.send_signal(sig)
			process.wait(timeout=grace)
		except subprocess.TimeoutExpired:
			process.kill()
			process.wait(timeout=5)
		except OSError:
			pass

# ---------------------------------------------------------------------------
# Capture
# ---------------------------------------------------------------------------

def effective_gain(profile, sdr):
	return sdr["gain"] if profile["gain"] == "" else profile["gain"]

def output_rate(profile):
	return WBFM_OUTPUT_RATE if profile["modulation"] == "wbfm" else profile["bandwidth_hz"]

def rtl_fm_command(profile, sdr, frequency_hz):
	"""The rtl_fm command for a profile. Defaults reproduce the original: rtl_fm -f 437.8M -s 55k -E deemp -F 9."""
	command = [RTL_FM, "-f", str(int(round(frequency_hz)))]
	if sdr["device_index"]:
		command += ["-d", str(sdr["device_index"])]
	if profile["modulation"] != "fm":
		command += ["-M", profile["modulation"]]
	if profile["modulation"] != "wbfm":
		command += ["-s", str(profile["bandwidth_hz"])]
	gain = effective_gain(profile, sdr)
	if gain != "auto":
		command += ["-g", str(gain)]
	if sdr["ppm"]:
		command += ["-p", str(sdr["ppm"])]
	if profile["squelch"]:
		command += ["-l", str(profile["squelch"])]
	if profile["deemphasis"]:
		command += ["-E", "deemp"]
	if sdr["bias_tee"]:
		command += ["-T"]
	command += ["-F", "9", "-"]
	return command

def satdump_command(profile, sdr, frequency_hz, output_dir, seconds):
	config = settings.load_settings()
	command = [config["weather"]["satdump_path"], "live", profile["pipeline"], output_dir,
		"--source", "rtlsdr", "--samplerate", str(profile["sample_rate"]),
		"--frequency", str(int(round(frequency_hz))), "--timeout", str(int(seconds)), "--fill_missing"]
	gain = effective_gain(profile, sdr)
	command += ["--agc"] if gain == "auto" else ["--gain", str(gain)]
	if sdr["device_index"]:
		command += ["--source_id", str(sdr["device_index"])]
	if sdr["ppm"]:
		command += ["--ppm_correction", str(sdr["ppm"])]
	if sdr["bias_tee"]:
		command += ["--bias"]
	return command

def _error_from_log(recording_id, fallback):
	"""Pick the line that explains a failed capture out of the program output."""
	hints = ("No supported devices found", "usb_claim_interface", "Failed to open", "usb_open error",
		"Could not open", "No devices", "not found", "Permission denied", "Device or resource busy", "error")
	lines = [line.strip() for line in log_tail(recording_id, 30).split("\n") if line.strip()]
	for hint in hints:
		for line in reversed(lines):
			if hint.lower() in line.lower():
				return f"{fallback}: {line[:160]}"
	return fallback

def _doppler_frequency(profile, satellite, location, base_hz, now):
	if not (profile.get("doppler") and satellite is not None and location.get("lat") is not None):
		return base_hz
	view = calculations.look(satellite, location["lat"], location["lon"], location["alt_m"], now)
	return base_hz + calculations.doppler_shift_hz(base_hz, view["range_rate_km_s"])

def _capture_rtl_fm(profile, job, recording_id, raw_path, stop_event, state, location):
	"""Record demodulated audio with rtl_fm until the job ends. Returns the number of bytes captured."""
	sdr = settings.load_settings()["sdr"]
	base_hz = job["frequency_mhz"] * 1e6 + profile["frequency_offset_hz"]
	satellite = catalog.skyfield_satellite(job.get("norad")) if profile["doppler"] else None
	attempts_left = profile["retries"]
	last_error = None
	with open(raw_path, "ab") as raw, open(_capture_log(recording_id), "a") as log:
		while time.time() < job["end"] and not stop_event.is_set():
			tuned_hz = _doppler_frequency(profile, satellite, location, base_hz, time.time())
			command = rtl_fm_command(profile, sdr, tuned_hz)
			log.write("$ " + " ".join(command) + "\n")
			log.flush()
			try:
				process = subprocess.Popen(command, stdout=raw, stderr=log, cwd=settings.BASE_DIR)
			except FileNotFoundError:
				raise CaptureError("rtl_fm is not installed.")
			_write_pid(process, RTL_FM)
			state.update(pid=process.pid, tuned_hz=tuned_hz)
			started = time.time()
			retune = False
			try:
				while process.poll() is None and time.time() < job["end"] and not stop_event.is_set():
					stop_event.wait(0.5)
					if satellite is not None:
						wanted = _doppler_frequency(profile, satellite, location, base_hz, time.time())
						if abs(wanted - tuned_hz) >= profile["doppler_step_hz"]:
							retune = True
							break
			finally:
				exit_code = process.poll()
				_stop_process(process)
				_clear_pid()
			if retune:
				continue
			if exit_code is None:
				break  # we stopped it: the window ended or a stop was requested
			# rtl_fm exited on its own: the receiver is missing, busy or was unplugged.
			last_error = _error_from_log(recording_id, "The receiver stopped unexpectedly" if time.time() - started > 5 else "The receiver could not be started")
			remaining = job["end"] - time.time()
			if attempts_left <= 0 or remaining < MIN_USEFUL_SECONDS + RETRY_WAIT_SECONDS:
				break
			attempts_left -= 1
			add_note(recording_id, f"{last_error.rstrip('.')}. Retrying.")
			stop_event.wait(RETRY_WAIT_SECONDS)
	size = os.path.getsize(raw_path) if os.path.isfile(raw_path) else 0
	if size == 0:
		if os.path.isfile(raw_path):
			os.remove(raw_path)  # nothing was received; do not leave an empty file behind
		raise CaptureError(last_error or "No audio was captured.")
	if last_error:
		add_note(recording_id, last_error)
	return size

def _capture_satdump(profile, job, recording_id, output_dir, stop_event, state):
	"""Receive and decode a Meteor-M LRPT pass with SatDump's live pipeline."""
	sdr = settings.load_settings()["sdr"]
	os.makedirs(output_dir, exist_ok=True)
	attempts_left = profile["retries"]
	while True:
		seconds = max(job["end"] - time.time(), 1)
		command = satdump_command(profile, sdr, job["frequency_mhz"] * 1e6 + profile["frequency_offset_hz"], output_dir, seconds)
		with open(_capture_log(recording_id), "a") as log:
			log.write("$ " + " ".join(command) + "\n")
			log.flush()
			try:
				process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT, cwd=settings.BASE_DIR)
			except FileNotFoundError:
				raise CaptureError("SatDump is not installed. Run `make install` to add the weather decoder.")
			_write_pid(process, command[0])
			state.update(pid=process.pid, phase="recording")
			started = time.time()
			interrupted = False
			try:
				while process.poll() is None and time.time() < job["end"] + 5 and not stop_event.is_set():
					stop_event.wait(0.5)
				if process.poll() is None:
					# Ctrl-C tells SatDump to stop receiving and write its images.
					interrupted = True
					state.update(phase="finishing")
					process.send_signal(signal.SIGINT)
					try:
						process.wait(timeout=SATDUMP_FINISH_SECONDS)
					except subprocess.TimeoutExpired:
						pass
			finally:
				exit_code = process.poll()
				_stop_process(process)
				_clear_pid()
		_trim_log(_capture_log(recording_id))
		if interrupted or exit_code == 0 or time.time() - started > 20:
			return
		# SatDump exited straight away: the receiver is missing or busy.
		error = _error_from_log(recording_id, "SatDump could not start the receiver")
		if attempts_left <= 0 or job["end"] - time.time() < 120 or stop_event.is_set():
			raise CaptureError(error)
		attempts_left -= 1
		add_note(recording_id, f"{error.rstrip('.')}. Retrying.")
		stop_event.wait(RETRY_WAIT_SECONDS)

def unique_recording_id(prefix=""):
	"""Recordings are named after the start time in epoch seconds, like the original scripts."""
	epoch = int(time.time())
	while True:
		recording_id = (prefix + "_" if prefix else "") + str(epoch)
		if not os.path.exists(os.path.join(settings.RECORDINGS_DIR, recording_id + ".mp3")) and get_recording(recording_id) is None:
			return recording_id
		epoch += 1

def run_capture(profile, job, stop_event, state, location):
	"""Run one capture from now until job["end"]. Blocks while the receiver is in use.

	Returns the recording id. The recording is left in status "processing" (audio
	or products still to be handled by process_recording) or "failed".
	"""
	os.makedirs(settings.RECORDINGS_DIR, exist_ok=True)
	recording_id = unique_recording_id(profile.get("file_prefix", ""))
	started = datetime.now()
	free_mb = shutil.disk_usage(settings.RECORDINGS_DIR).free // 1048576
	entry = {
		"id": recording_id,
		"timestamp": started.strftime("%m-%d-%Y %H:%M:%S"),
		"user_location": str([location["lat"], location["lon"]]) if location.get("lat") is not None else "None",
		"iss_location": "None",
		"distance": "None",
		"elevation_angle": "None",
		"frequency": str(job["frequency_mhz"]),
		"audio_file": "",
		"transcript": "",
		"image": "",
		"satellite": job.get("satellite", ""),
		"norad": job.get("norad"),
		"profile_id": profile.get("id", ""),
		"profile": profile.get("name", ""),
		"type": "weather" if profile["type"] == "lrpt" else profile["type"],
		"trigger": job.get("trigger", "auto"),
		"mode": job.get("mode") or (profile["pipeline"] if profile["type"] == "lrpt" else profile["modulation"].upper()),
		"start": time.time(),
		"end": None,
		"max_elevation": job.get("max_elevation"),
		"status": "recording",
		"error": "",
		"products": [],
		"event_id": job.get("event_id", ""),
		"job_id": job.get("id", ""),
		"notes": [],
		# Options are stored with the recording, so later profile edits do not change how it is processed.
		"audio_rate": None if profile["type"] == "lrpt" else output_rate(profile),
		"transcribe": bool(profile.get("transcribe")),
		"auto_process": bool(profile.get("auto_process", True)),
		"keep_wav": bool(profile.get("keep_wav")),
	}
	# Keep the fields the original ISS tracker logged, now computed locally.
	satellite = catalog.skyfield_satellite(job.get("norad"))
	if satellite is not None and location.get("lat") is not None:
		try:
			point = calculations.subpoint(satellite, time.time())
			view = calculations.look(satellite, location["lat"], location["lon"], location["alt_m"], time.time())
			entry["iss_location"] = str([round(point["lat"], 4), round(point["lon"], 4), round(point["alt_km"], 1)])
			entry["distance"] = str(round(view["range_km"] / calculations.KM_PER_MILE, 1))
			entry["elevation_angle"] = str(round(view["elevation"], 1))
		except Exception:
			pass
	add_recording(entry)
	state.update(recording_id=recording_id, phase="recording")
	label = job.get("satellite") or "manual recording"
	settings.log_event(f"Started recording {label} on {job['frequency_mhz']} MHz ({profile.get('name') or 'manual'}).")
	try:
		if free_mb < settings.load_settings()["recording"]["min_free_mb"]:
			raise CaptureError(f"Not enough free disk space ({free_mb} MB).")
		if profile["type"] == "lrpt":
			output_dir = os.path.join(settings.IMAGES_DIR, "lrpt", recording_id)
			_capture_satdump(profile, job, recording_id, output_dir, stop_event, state)
		else:
			raw_path = os.path.join(settings.RECORDINGS_DIR, recording_id + ".raw")
			_capture_rtl_fm(profile, job, recording_id, raw_path, stop_event, state, location)
	except CaptureError as error:
		update_recording(recording_id, status="failed", error=str(error), end=time.time())
		settings.log_event(f"Recording failed: {error}")
		return recording_id
	except Exception as error:
		update_recording(recording_id, status="failed", error=f"Unexpected error: {error}", end=time.time())
		settings.log_event(f"Recording failed: {error}")
		return recording_id
	update_recording(recording_id, status="processing", end=time.time())
	return recording_id

# ---------------------------------------------------------------------------
# Processing (runs after the receiver has been released)
# ---------------------------------------------------------------------------

def transcribe_audio(mp3_path):
	"""Optional speech-to-text through the OpenAI API. Returns None when no API key is configured."""
	api_key = os.getenv("OPENAI_API_KEY")
	if not api_key:
		return None
	import openai
	with open(mp3_path, "rb") as audio:
		if hasattr(openai, "OpenAI"):
			client = openai.OpenAI(api_key=api_key, timeout=180)
			return client.audio.transcriptions.create(model="whisper-1", file=audio).text
		openai.api_key = api_key  # openai < 1.0, as used by the original scripts
		return openai.Audio.transcribe("whisper-1", audio)["text"]

def _convert_audio(record, profile_rate):
	"""raw -> wav -> mp3 with sox, as the original scripts did. Returns the wav path."""
	stem = os.path.join(settings.RECORDINGS_DIR, record["id"])
	raw_path, wav_path, mp3_path = stem + ".raw", stem + ".wav", stem + ".mp3"
	if os.path.isfile(raw_path):
		_run([SOX, "-t", "raw", "-r", str(profile_rate), "-e", "signed", "-b", "16", "-c", "1", raw_path, wav_path], record["id"])
		os.remove(raw_path)
	if os.path.isfile(wav_path) and not os.path.isfile(mp3_path):
		_run([SOX, wav_path, "-C", "1", mp3_path], record["id"])
	if not os.path.isfile(wav_path):
		if not os.path.isfile(mp3_path):
			raise ProcessingError("The audio for this recording is no longer on disk.")
		_run([SOX, mp3_path, wav_path], record["id"])
	update_recording(record["id"], audio_file="recordings/" + record["id"] + ".mp3")
	return wav_path

def decode_packets(recording_id, wav_path):
	"""Decode AX.25 / APRS packets (1200 baud AFSK) with multimon-ng."""
	if not shutil.which(MULTIMON):
		raise ProcessingError("multimon-ng is not installed, so packets were not decoded.")
	raw_22k = os.path.join(settings.RECORDINGS_DIR, recording_id + ".22k.raw")
	try:
		_run([SOX, wav_path, "-t", "raw", "-e", "signed", "-b", "16", "-c", "1", "-r", "22050", raw_22k], recording_id)
		output = _run([MULTIMON, "-q", "-a", "AFSK1200", "-A", "-t", "raw", raw_22k], recording_id).decode("utf-8", "replace")
	finally:
		if os.path.isfile(raw_22k):
			os.remove(raw_22k)
	packets = [line.strip() for line in output.split("\n") if line.strip() and not line.startswith("multimon")]
	if packets:
		with open(os.path.join(settings.RECORDINGS_DIR, recording_id + ".packets.txt"), "w") as file:
			file.write("\n".join(packets) + "\n")
	return packets

def decode_apt(record, wav_path):
	"""Decode a NOAA APT recording with the bundled noaa-apt decoder (historical recordings only)."""
	if not os.path.isfile(NOAA_APT):
		raise ProcessingError("The noaa-apt decoder is not installed (decoder/noaa-apt).")
	image = os.path.join(settings.IMAGES_DIR, record["id"] + ".png")
	command = [NOAA_APT, wav_path, "-o", image, "--rotate", "yes"]
	satellite = (record.get("satellite") or "").lower().replace(" ", "_")
	if satellite.startswith("noaa_"):
		command += ["--sat", satellite]
	_run(command, record["id"], cwd=os.path.dirname(NOAA_APT))
	return "images/" + record["id"] + ".png"

def collect_lrpt_products(recording_id):
	"""Find the images SatDump wrote for a pass. Returns (products, primary_path)."""
	config = settings.load_settings()["weather"]
	output_dir = os.path.join(settings.IMAGES_DIR, "lrpt", recording_id)
	products = []
	for root, _dirs, files in os.walk(output_dir):
		for name in sorted(files):
			path = os.path.join(root, name)
			lower = name.lower()
			if lower.endswith((".png", ".jpg", ".jpeg")):
				relative = os.path.relpath(path, settings.IMAGES_DIR).replace(os.sep, "/")
				label = os.path.splitext(name)[0].replace("_", " ").replace("-", " ")
				products.append({"kind": "image", "path": "images/" + relative, "label": label, "bytes": os.path.getsize(path)})
			elif lower.endswith((".cadu", ".soft", ".frm")) and not config["keep_raw_frames"]:
				os.remove(path)
	def rank(product):
		name = product["path"].lower()
		score = 0
		if "rgb" in name or "composite" in name or "221" in name or "321" in name:
			score += 4
		if "corrected" in name:
			score += 2
		if "projected" in name or "map" in name:
			score += 1
		return (-score, -product["bytes"])
	products.sort(key=rank)
	return products, (products[0]["path"] if products else "")

def process_recording(recording_id, on_step=lambda step: None, force=False):
	"""Convert and decode a finished capture. Safe to run again to reprocess a recording."""
	import sstv
	record = get_recording(recording_id)
	if record is None:
		return
	config = settings.load_settings()
	record_type = record["type"]
	notes = list(record["notes"])
	fields = {}
	try:
		if record_type == "weather" and record.get("mode") in settings.LRPT_PIPELINES:
			on_step("Collecting weather images")
			products, primary = collect_lrpt_products(recording_id)
			if not products:
				raise ProcessingError("SatDump produced no images. The satellite may not have been transmitting, or the signal was too weak to lock.")
			fields.update(products=products, image=primary)
		else:
			on_step("Converting audio")
			wav_path = _convert_audio(record, int(record.get("audio_rate") or 55000))
			automatic = force or record.get("auto_process", True)
			try:
				if record_type == "weather" and automatic:
					on_step("Decoding APT image")
					image = decode_apt(record, wav_path)
					fields.update(image=image, products=[{"kind": "image", "path": image, "label": "APT image"}])
				elif record_type == "packet" and automatic:
					on_step("Decoding packets")
					packets = decode_packets(recording_id, wav_path)
					fields.update(packets=packets[:500])
					if not packets:
						notes.append("No packets were decoded from this pass.")
				elif record_type == "sstv" and automatic:
					on_step("Decoding SSTV images")
					images = sstv.decode(recording_id, wav_path, record.get("mode") or "")
					products = [{"kind": "image", "path": image["path"],
						"label": " ".join(part for part in (f"SSTV image {index + 1}", image["mode"] and f"({image['mode']})",
							"" if image["complete"] else f"partial, {image['lines']} of {image['of']} lines") if part)}
						for index, image in enumerate(images)]
					fields.update(products=products, image=images[0]["path"] if images else "")
					if not images:
						notes.append("No SSTV image was found in this recording.")
				elif record_type in ("voice", "audio") and automatic and (force or record.get("transcribe")):
					on_step("Transcribing audio")
					try:
						transcript = transcribe_audio(os.path.join(settings.RECORDINGS_DIR, recording_id + ".mp3"))
						if transcript is None:
							notes.append("Transcription skipped: no OpenAI API key is configured.")
						else:
							fields.update(transcript=transcript)
					except Exception as error:
						notes.append(f"Transcription failed: {error.__class__.__name__}: {str(error)[:200]}")
			except ProcessingError as error:
				notes.append(str(error))
			finally:
				keep_wav = record.get("keep_wav") or config["recording"]["keep_wav"] or (record_type == "weather")
				if not keep_wav and os.path.isfile(wav_path):
					os.remove(wav_path)
		notes = list(dict.fromkeys(notes))  # processing again must not repeat the same note
		fields.update(status="complete", error="", notes=notes)
		settings.log_event(f"Finished processing recording {recording_id}.")
	except ProcessingError as error:
		fields.update(status="failed", error=str(error), notes=notes)
		settings.log_event(f"Processing failed for {recording_id}: {error}")
	except Exception as error:
		fields.update(status="failed", error=f"Unexpected error: {error}", notes=notes)
		settings.log_event(f"Processing failed for {recording_id}: {error}")
	update_recording(recording_id, **fields)
