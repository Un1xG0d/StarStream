"""SSTV image decoding for recorded passes.

A single ISS pass usually contains several pictures with pauses in between
(for example 36 seconds of Robot 36, then two minutes off), and a pass often
starts or ends in the middle of a picture. Decoding therefore works like this:

1. find_transmissions() scans the recording for stretches of audio whose
   energy sits in the SSTV tone range (1100-2300 Hz).
2. demodulate() turns each stretch into a "frequency over time" signal: SSTV
   sends brightness as an audio tone between 1500 Hz (black) and 2300 Hz
   (white), with a 1200 Hz pulse at the start of every line.
3. The spacing of those 1200 Hz pulses identifies the mode, so a picture can
   be decoded even when its header was missed. A straight line is then fitted
   through the pulse times, which removes slant caused by clock differences.
4. Each line is sliced into pixels and converted to an RGB image.

The built-in decoder handles the modes used from the ISS (Robot 36 and PD 120)
and their relatives (Robot 72, PD 50/90/160/180/240/290). A different
command-line decoder can be set under Settings > SSTV.
"""
import os
import shlex
import shutil
import wave

import numpy

import controls
import settings

BLOCK_SECONDS = 0.5
TONE_BAND = (1050.0, 2350.0)    # sync at 1200 Hz, picture between 1500 and 2300 Hz
REFERENCE_BAND = (300.0, 6000.0)
TONE_FRACTION = 0.55            # share of the audio energy that must be in the tone band
MIN_TRANSMISSION_SECONDS = 15
MAX_TRANSMISSION_SECONDS = 330  # longer than the slowest supported mode (PD 290)
MAX_GAP_SECONDS = 3
LEAD_SECONDS = 2.0
TAIL_SECONDS = 1.5
MAX_IMAGES = 12

DEMOD_BAND = (800.0, 2800.0)    # audio kept for demodulation
DEMOD_MIN_RATE = 10000          # the demodulated signal has at least this many samples per second
BLACK_HZ, WHITE_HZ, SYNC_HZ, LEADER_HZ = 1500.0, 2300.0, 1200.0, 1900.0
MIN_SYNC_SCORE = 0.45           # how clearly line pulses must stand out to accept a mode
LINE_PRESENT = 0.5              # a line counts as received when its sync pulse scores this
MIN_LINES = 16
CLOCK_STEP = 0.0003             # clock differences are searched in steps of 300 parts per million...
CLOCK_STEPS = 6                 # ...up to this many steps either way
MAX_CLOCK_ERROR = 0.003

def _pd(vis, width, height, pixel_seconds):
	return {"vis": vis, "family": "pd", "width": width, "height": height, "sync": 0.020, "scan": pixel_seconds * width,
		"line": 0.020 + 0.00208 + 4 * pixel_seconds * width, "rows_per_line": 2}

MODES = {
	"Robot 36": {"vis": 8, "family": "robot36", "width": 320, "height": 240, "sync": 0.009, "line": 0.150, "rows_per_line": 1},
	"Robot 72": {"vis": 12, "family": "robot72", "width": 320, "height": 240, "sync": 0.009, "line": 0.300, "rows_per_line": 1},
	"PD 50": _pd(93, 320, 256, 0.000286),
	"PD 90": _pd(99, 320, 256, 0.000532),
	"PD 120": _pd(95, 640, 496, 0.000190),
	"PD 160": _pd(98, 512, 400, 0.000382),
	"PD 180": _pd(96, 640, 496, 0.000286),
	"PD 240": _pd(97, 640, 496, 0.000382),
	"PD 290": _pd(94, 800, 616, 0.000286),
}

# ---------------------------------------------------------------------------
# Finding transmissions in a recording
# ---------------------------------------------------------------------------

def _wav_info(path):
	with wave.open(path, "rb") as file:
		if file.getsampwidth() != 2:
			raise controls.ProcessingError("Only 16-bit WAV audio can be decoded.")
		return file.getframerate(), file.getnchannels(), file.getnframes()

def read_wav(path, start_seconds=0.0, seconds=None):
	"""Load (part of) a 16-bit WAV file as mono float samples. Returns (samples, sample_rate)."""
	rate, channels, frames = _wav_info(path)
	first = min(frames, max(0, int(start_seconds * rate)))
	count = frames - first if seconds is None else min(frames - first, int(seconds * rate))
	with wave.open(path, "rb") as file:
		file.setpos(first)
		data = numpy.frombuffer(file.readframes(count), dtype="<i2").astype(numpy.float32)
	if channels > 1:
		data = data.reshape(-1, channels).mean(axis=1)
	return data, rate

def tone_fraction(samples, rate):
	"""For each half-second block, the share of audio energy inside the SSTV tone range."""
	block = int(rate * BLOCK_SECONDS)
	count = len(samples) // block
	if count == 0:
		return numpy.zeros(0)
	frames = samples[:count * block].reshape(count, block) * numpy.hanning(block).astype(numpy.float32)
	power = numpy.abs(numpy.fft.rfft(frames, axis=1)) ** 2
	frequencies = numpy.fft.rfftfreq(block, 1.0 / rate)
	tone = power[:, (frequencies >= TONE_BAND[0]) & (frequencies <= TONE_BAND[1])].sum(axis=1)
	reference = power[:, (frequencies >= REFERENCE_BAND[0]) & (frequencies <= min(REFERENCE_BAND[1], rate / 2))].sum(axis=1)
	return tone / numpy.maximum(reference, 1e-9)

def find_transmissions(path):
	"""Locate SSTV transmissions in a WAV file. Returns a list of (start_seconds, end_seconds)."""
	rate, _channels, frames = _wav_info(path)
	total = frames / rate
	fractions = []
	for chunk_start in range(0, int(total) + 1, 60):  # a minute at a time keeps memory use small
		samples, _rate = read_wav(path, chunk_start, 60)
		fractions.append(tone_fraction(samples, rate))
	active = numpy.concatenate(fractions) > TONE_FRACTION if fractions else numpy.zeros(0, dtype=bool)
	runs, start, last_active = [], None, None
	for index, is_active in enumerate(active):
		if is_active:
			if start is None:
				start = index
			last_active = index
		elif start is not None and (index - last_active) * BLOCK_SECONDS > MAX_GAP_SECONDS:
			runs.append((start, last_active))
			start = None
	if start is not None:
		runs.append((start, last_active))
	transmissions = []
	for first, last in runs:
		begin, end = first * BLOCK_SECONDS, (last + 1) * BLOCK_SECONDS
		if end - begin >= MIN_TRANSMISSION_SECONDS:
			begin, end = max(0.0, begin - LEAD_SECONDS), min(total, end + TAIL_SECONDS)
			transmissions.append((begin, min(end, begin + MAX_TRANSMISSION_SECONDS)))
	return transmissions

# ---------------------------------------------------------------------------
# Demodulation: audio -> tone frequency over time
# ---------------------------------------------------------------------------

def demodulate(samples, rate):
	"""Measure the audio tone frequency over time. Returns (frequency_hz_array, its_sample_rate).

	The audio is band-limited to the SSTV range and shifted down to "baseband"
	in the frequency domain, which also lowers the sample rate. The frequency
	is then the speed at which the phase of that signal turns.
	"""
	size = 1 << max(10, (len(samples) - 1).bit_length())  # FFTs are fastest on powers of two
	spectrum = numpy.fft.rfft(samples, size)
	shift = 0
	while rate / (2 << shift) >= DEMOD_MIN_RATE:
		shift += 1
	out_size, out_rate = size >> shift, rate / (1 << shift)
	hz_per_bin = rate / size
	low, high = int(DEMOD_BAND[0] / hz_per_bin), min(int(DEMOD_BAND[1] / hz_per_bin), len(spectrum) - 1)
	centre = (low + high) // 2
	band = spectrum[low:high + 1].copy()
	edge = max(1, int(100 / hz_per_bin))  # soften the band edges so sharp tone changes do not ring
	if len(band) > 2 * edge:
		ramp = 0.5 - 0.5 * numpy.cos(numpy.pi * numpy.arange(edge) / edge)
		band[:edge] *= ramp
		band[-edge:] *= ramp[::-1]
	baseband = numpy.zeros(out_size, dtype=numpy.complex128)
	baseband[(numpy.arange(low, high + 1) - centre) % out_size] = band
	del spectrum
	signal = numpy.fft.ifft(baseband)[:int(len(samples) * out_rate / rate)]
	turn = numpy.angle(signal[1:] * numpy.conj(signal[:-1]))
	return centre * hz_per_bin + turn * out_rate / (2 * numpy.pi), out_rate

class Signal:
	"""A demodulated transmission with fast "average over a time window" lookups."""

	def __init__(self, frequency, rate):
		self.rate = rate
		self.length = len(frequency)
		sync_like = numpy.clip((BLACK_HZ - frequency) / (BLACK_HZ - SYNC_HZ), 0.0, 1.0)  # 1 at 1200 Hz, 0 from 1500 Hz up
		leader_like = (numpy.abs(frequency - LEADER_HZ) < 120).astype(numpy.float64)
		code_like = (frequency < 1400).astype(numpy.float64)  # VIS code bits are sent at 1100, 1200 and 1300 Hz
		self._frequency = numpy.concatenate(([0.0], numpy.cumsum(frequency)))
		self._sync = numpy.concatenate(([0.0], numpy.cumsum(sync_like)))
		self._leader = numpy.concatenate(([0.0], numpy.cumsum(leader_like)))
		self._code = numpy.concatenate(([0.0], numpy.cumsum(code_like)))
		self._positions = numpy.arange(self.length + 1, dtype=numpy.float64)

	def _mean(self, cumulative, start, end):
		"""Average between sample positions `start` and `end` (arrays, may be fractional)."""
		start = numpy.clip(start, 0, self.length)
		end = numpy.clip(end, 0, self.length)
		total = numpy.interp(end, self._positions, cumulative) - numpy.interp(start, self._positions, cumulative)
		return total / numpy.maximum(end - start, 1e-9)

	def frequency(self, start, end):
		return self._mean(self._frequency, start, end)

	def sync(self, start, end):
		return self._mean(self._sync, start, end)

	def leader(self, start, end):
		return self._mean(self._leader, start, end)

	def code(self, start, end):
		return self._mean(self._code, start, end)

	def sync_curve(self, sync_seconds):
		"""For every sample: how much the following `sync_seconds` look like a sync pulse (0..1)."""
		length = max(1, int(round(sync_seconds * self.rate)))
		if self.length <= length:
			return numpy.zeros(1)
		return (self._sync[length:] - self._sync[:-length]) / length

# ---------------------------------------------------------------------------
# Mode detection and line timing
# ---------------------------------------------------------------------------

def _fold(curve, period):
	"""Stack the sync curve at one line period. Returns (score, offset of the line start in samples)."""
	lines = int((len(curve) - 1) / period)
	if lines < MIN_LINES or period < 2:
		return 0.0, 0
	offsets = numpy.arange(int(period))
	index = (offsets[None, :] + (numpy.arange(lines) * period)[:, None]).astype(numpy.int64)
	profile = curve[index]
	column = int(numpy.argmax(profile.mean(axis=0)))
	# The picture may fill only part of the stretch, so score the best-covered half of the lines.
	# Odd and even lines are scored separately: a mode with twice the line time would otherwise
	# look like a perfect match on every second line.
	def best_half(values):
		values = numpy.sort(values)
		return float(values[len(values) // 2:].mean())
	return min(best_half(profile[0::2, column]), best_half(profile[1::2, column])), column

def detect_mode(signal, hint=""):
	"""Identify the SSTV mode from the spacing of the line sync pulses.

	Returns (name, offset of a line start in samples, samples per line), or None.
	"""
	# Sender and receiver clocks never agree exactly. The nominal timing is tried first; only
	# when nothing fits are slightly faster and slower clocks tried as well.
	for stretches in ([1.0], [1 + step * CLOCK_STEP for step in range(-CLOCK_STEPS, CLOCK_STEPS + 1) if step]):
		scores = {}
		for name, mode in MODES.items():
			curve = signal.sync_curve(mode["sync"])
			for stretch in stretches:
				period = mode["line"] * signal.rate * stretch
				score, offset = _fold(curve, period)
				if name not in scores or score > scores[name][0]:
					scores[name] = (score, offset, period)
		best = max(score for score, _offset, _period in scores.values())
		if best >= MIN_SYNC_SCORE:
			break
	else:
		return None
	strong = [name for name, (score, _offset, _period) in scores.items() if score >= 0.8 * best]
	# A slow mode also "fits" a faster one with half its line time, so prefer the fastest that fits.
	name = hint if hint in strong else min(strong, key=lambda candidate: MODES[candidate]["line"])
	return name, scores[name][1], scores[name][2]

def fit_lines(signal, mode, offset, period):
	"""Find where every line starts. Returns (first_line_start, samples_per_line, per-line sync scores).

	A straight line is fitted through the measured sync pulse positions, so a few
	lines lost to noise do not matter and a slanted picture is straightened.
	"""
	nominal = mode["line"] * signal.rate
	curve = signal.sync_curve(mode["sync"])
	lines = int((len(curve) - 1 - offset) / period)
	reach = max(2, int(mode["sync"] * signal.rate))
	numbers = numpy.arange(lines)
	window = numpy.arange(-reach, reach + 1)
	start, step = float(offset), float(period)
	for _round in range(3):
		expected = start + numbers * step
		index = numpy.clip((expected[:, None] + window[None, :]).astype(numpy.int64), 0, len(curve) - 1)
		local = curve[index]
		peak = local.argmax(axis=1)
		found = index[numbers, peak].astype(numpy.float64)
		good = (local[numbers, peak] >= 0.6) & (peak > 0) & (peak < len(window) - 1)  # a peak on the window edge is not a real peak
		if good.sum() < MIN_LINES:
			break
		slope, intercept = numpy.polyfit(numbers[good], found[good], 1)
		if abs(slope / nominal - 1) > MAX_CLOCK_ERROR:
			break
		start, step = float(intercept), float(slope)
	# Lines may also exist before the folded offset (the fold only finds the phase).
	start -= int(start // step) * step
	total = int((signal.length - start) / step + 0.05)
	starts = start + numpy.arange(total) * step
	return start, step, signal.sync(starts, starts + mode["sync"] * signal.rate)

def find_header(signal, starts, step, mode):
	"""Look for the calibration header (1900 Hz leader, then the VIS code) that precedes the first line.

	Returns the index of the first picture line, or None when the header was not received.
	"""
	rate = signal.rate
	best_score, best_line = 0.0, None
	for line, start in enumerate(starts):
		if start < 0.85 * rate:  # the header takes 0.91 s, so it cannot have been received before this line
			continue
		leader = (signal.leader(start - 0.910 * rate, start - 0.615 * rate) + signal.leader(start - 0.595 * rate, start - 0.305 * rate)) / 2
		code = signal.code(start - 0.295 * rate, start - 0.005 * rate)  # start bit, 8 data bits and stop bit
		score = float(min(leader, code))
		if score > best_score:
			best_score, best_line = score, line
	return best_line if best_score >= 0.7 else None

def picture_lines(present, wanted):
	"""Choose which lines hold the picture when no header was found. Returns (first, count)."""
	received = numpy.flatnonzero(present)
	if len(received) == 0:
		return 0, 0
	first, last = int(received[0]), int(received[-1])
	return first, min(wanted, last - first + 1)

# ---------------------------------------------------------------------------
# Lines -> pixels -> image
# ---------------------------------------------------------------------------

def _scan(signal, starts, offset_seconds, scan_seconds, width):
	"""Brightness (0-255) of `width` pixels on every line, for one colour component."""
	pixel = scan_seconds * signal.rate / width
	begin = starts[:, None] + offset_seconds * signal.rate + numpy.arange(width)[None, :] * pixel
	frequency = signal.frequency(begin, begin + pixel)
	return numpy.clip((frequency - BLACK_HZ) / (WHITE_HZ - BLACK_HZ) * 255.0, 0, 255)

def _to_image(luma, red_difference, blue_difference):
	from PIL import Image
	# A two-dimensional array of 8-bit numbers becomes a greyscale ("L") picture by itself.
	planes = [Image.fromarray(numpy.rint(plane).astype(numpy.uint8)) for plane in (luma, blue_difference, red_difference)]
	return Image.merge("YCbCr", planes).convert("RGB")

def _decode_pd(signal, starts, mode):
	width, scan = mode["width"], mode["scan"]
	first = mode["sync"] + 0.00208
	luma_1 = _scan(signal, starts, first, scan, width)
	red = _scan(signal, starts, first + scan, scan, width)
	blue = _scan(signal, starts, first + 2 * scan, scan, width)
	luma_2 = _scan(signal, starts, first + 3 * scan, scan, width)
	# Each transmitted line carries two picture rows that share their colour information.
	luma = numpy.stack([luma_1, luma_2], axis=1).reshape(-1, width)
	return _to_image(luma, numpy.repeat(red, 2, axis=0), numpy.repeat(blue, 2, axis=0))

def _decode_robot72(signal, starts, mode):
	width = mode["width"]
	luma = _scan(signal, starts, 0.012, 0.138, width)
	red = _scan(signal, starts, 0.156, 0.069, width)
	blue = _scan(signal, starts, 0.231, 0.069, width)
	return _to_image(luma, red, blue)

def _decode_robot36(signal, starts, mode):
	width = mode["width"]
	luma = _scan(signal, starts, 0.012, 0.088, width)
	chroma = _scan(signal, starts, 0.106, 0.044, width)
	# Lines alternate between the red and the blue colour difference. A short tone before the
	# colour scan says which one this line carries: 1500 Hz for red, 2300 Hz for blue.
	separator = signal.frequency(starts + 0.1005 * signal.rate, starts + 0.104 * signal.rate)
	is_blue = separator > LEADER_HZ
	# Individual lines can be misjudged in noise; the alternation itself is reliable, so vote on it.
	rows = numpy.arange(len(starts))
	if numpy.sum(is_blue == (rows % 2 == 1)) >= len(rows) / 2:
		is_blue = rows % 2 == 1
	else:
		is_blue = rows % 2 == 0
	red = numpy.empty_like(chroma)
	blue = numpy.empty_like(chroma)
	for row in rows:
		# Take the missing colour from the partner line: the next one for a red line, the previous one for a blue line.
		partner = row - 1 if is_blue[row] else row + 1
		if partner < 0 or partner >= len(rows):
			partner = row + 1 if is_blue[row] else row - 1
		partner = min(max(partner, 0), len(rows) - 1)
		if is_blue[row]:
			blue[row], red[row] = chroma[row], chroma[partner]
		else:
			red[row], blue[row] = chroma[row], chroma[partner]
	return _to_image(luma, red, blue)

DECODERS = {"pd": _decode_pd, "robot36": _decode_robot36, "robot72": _decode_robot72}

def decode_samples(samples, rate, hint=""):
	"""Decode one SSTV picture from audio samples.

	Returns {"image": PIL image, "mode": name, "complete": bool, "lines": received, "of": expected},
	or None when no picture in a supported mode is found.
	"""
	frequency, demod_rate = demodulate(samples, rate)
	signal = Signal(frequency, demod_rate)
	del frequency
	detected = detect_mode(signal, hint)
	if detected is None:
		return None
	name, offset, period = detected
	mode = MODES[name]
	start, step, strength = fit_lines(signal, mode, offset, period)
	wanted = mode["height"] // mode["rows_per_line"]
	starts = start + numpy.arange(len(strength)) * step
	# Only lines that fit inside the audio can be decoded.
	usable = starts + 0.97 * step <= signal.length
	starts, strength = starts[usable], strength[usable]
	present = strength >= LINE_PRESENT
	header = find_header(signal, starts, step, mode)
	if header is not None:
		first, count = header, min(wanted, len(starts) - header)
		while count > 0 and not present[first + count - 1]:  # drop the silence after an interrupted picture
			count -= 1
	else:
		first, count = picture_lines(present, wanted)
	received = int(present[first:first + count].sum())
	if count < MIN_LINES or received < count / 2:
		return None
	image = DECODERS[mode["family"]](signal, starts[first:first + count], mode)
	return {"image": image, "mode": name, "complete": header is not None and count == wanted, "lines": count, "of": wanted}

# ---------------------------------------------------------------------------
# Optional external decoder
# ---------------------------------------------------------------------------

def external_command(input_path, output_path):
	"""The configured external decoder command, or None to use the built-in decoder."""
	configured = settings.load_settings()["sstv"]["decoder_command"].strip()
	if not configured:
		return None
	parts = shlex.split(configured)
	if not any("{input}" in part for part in parts) or not any("{output}" in part for part in parts):
		raise controls.ProcessingError("The SSTV decoder command must contain {input} and {output}.")
	if not shutil.which(parts[0]):
		raise controls.ProcessingError(f"The SSTV decoder command was not found: {parts[0]}")
	return [part.replace("{input}", input_path).replace("{output}", output_path) for part in parts]

def _decode_external(recording_id, wav_path, begin, end, output_dir):
	"""Cut one transmission out as a 44.1 kHz WAV and run the configured decoder on it."""
	from PIL import Image
	segment = os.path.join(output_dir, "segment.wav")
	bitmap = os.path.join(output_dir, "segment.bmp")
	try:
		controls._run([controls.SOX, wav_path, "-r", "44100", "-c", "1", "-b", "16", segment, "trim", f"{begin:.2f}", f"{end - begin:.2f}"], recording_id)
		try:
			controls._run(external_command(segment, bitmap), recording_id, timeout=300)
		except controls.ProcessingError:
			return None
		if not os.path.isfile(bitmap):
			return None
		with Image.open(bitmap) as picture:
			picture = picture.convert("RGB")
			low, high = picture.convert("L").getextrema()
			if high - low < 24:  # blank output: nothing was decoded
				return None
			return {"image": picture, "mode": "", "complete": True, "lines": picture.height, "of": picture.height}
	finally:
		for path in (segment, bitmap):
			if os.path.isfile(path):
				os.remove(path)

def decode(recording_id, wav_path, mode_hint=""):
	"""Decode every SSTV picture in a recording.

	Returns a list of {"path": "images/sstv/<id>/1.png", "mode": ..., "complete": ..., "lines": ..., "of": ...}.
	"""
	external = external_command("in.wav", "out.bmp") is not None  # also validates the setting early
	transmissions = find_transmissions(wav_path)[:MAX_IMAGES]
	if not transmissions:
		return []
	output_dir = os.path.join(settings.IMAGES_DIR, "sstv", recording_id)
	os.makedirs(output_dir, exist_ok=True)
	images = []
	for begin, end in transmissions:
		if external:
			result = _decode_external(recording_id, wav_path, begin, end, output_dir)
		else:
			samples, rate = read_wav(wav_path, begin, end - begin)
			result = decode_samples(samples, rate, mode_hint)
			del samples
		if result is None:
			continue
		name = f"{len(images) + 1}.png"
		result.pop("image").save(os.path.join(output_dir, name))
		result["path"] = f"images/sstv/{recording_id}/{name}"
		images.append(result)
	if not images:
		shutil.rmtree(output_dir, ignore_errors=True)
	return images
