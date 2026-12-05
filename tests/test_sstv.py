"""The built-in SSTV decoder, checked against pictures encoded by an independent program (PySSTV)."""
import os
import wave

import numpy
import pytest
from PIL import Image, ImageDraw

import controls
import settings
import sstv

pysstv = pytest.importorskip("pysstv.color", reason="PySSTV (requirements-dev.txt) creates the test signals")

RATE = 48000

def card(width, height):
	"""A picture with colour bars, a gradient and sharp edges, so mistakes show up clearly."""
	image = Image.new("RGB", (width, height))
	draw = ImageDraw.Draw(image)
	colours = [(255, 255, 255), (255, 255, 0), (0, 255, 255), (0, 255, 0), (255, 0, 255), (255, 0, 0), (0, 0, 255), (0, 0, 0)]
	for index, colour in enumerate(colours):
		draw.rectangle([index * width // 8, 0, (index + 1) * width // 8 - 1, height // 2], fill=colour)
	for x in range(width):
		level = int(255 * x / (width - 1))
		draw.line([x, height // 2, x, height - 1], fill=(level, level, level))
	draw.rectangle([width // 4, height * 5 // 8, width * 3 // 4, height * 7 // 8], outline=(255, 0, 0), width=3)
	return image

def transmit(encoder_class, image, noise=0.0, lead_seconds=3.0, tail_seconds=3.0, seed=7):
	"""Encode a picture as SSTV audio, with silence (or noise) before and after, as float samples."""
	encoder = encoder_class(image, RATE, 16)
	tones = numpy.fromiter(encoder.gen_values(), dtype=numpy.float32) * 8000  # gen_values() yields samples between -1 and 1
	generator = numpy.random.default_rng(seed)
	audio = numpy.concatenate([numpy.zeros(int(lead_seconds * RATE), numpy.float32), tones, numpy.zeros(int(tail_seconds * RATE), numpy.float32)])
	# A little background hiss everywhere, like an open FM receiver; more when asked for.
	audio += generator.normal(0, 8000 * max(noise, 0.01), len(audio)).astype(numpy.float32)
	return audio

def write_wav(path, samples, rate=RATE):
	with wave.open(path, "wb") as file:
		file.setnchannels(1)
		file.setsampwidth(2)
		file.setframerate(rate)
		file.writeframes(numpy.clip(samples, -32767, 32767).astype("<i2").tobytes())

def difference(decoded, original):
	"""Average difference per colour channel (0 = identical, 255 = opposite)."""
	original = original.resize(decoded.size)
	return float(numpy.abs(numpy.asarray(decoded.convert("RGB"), dtype=numpy.int16) - numpy.asarray(original, dtype=numpy.int16)).mean())

MODES = [("Robot 36", "Robot36"), ("PD 90", "PD90"), ("PD 120", "PD120"), ("PD 160", "PD160"), ("PD 180", "PD180")]

@pytest.mark.parametrize("name, encoder", MODES)
def test_modes_are_recognised_and_decoded(name, encoder):
	encoder_class = getattr(pysstv, encoder)
	original = card(encoder_class.WIDTH, encoder_class.HEIGHT)
	result = sstv.decode_samples(transmit(encoder_class, original), RATE)
	assert result is not None, f"{name} was not recognised"
	assert result["mode"] == name
	assert result["complete"] and result["lines"] == result["of"]
	assert result["image"].size == (encoder_class.WIDTH, encoder_class.HEIGHT)
	assert difference(result["image"], original) < 12

def test_noisy_signal_still_gives_a_picture():
	original = card(320, 240)
	result = sstv.decode_samples(transmit(pysstv.Robot36, original, noise=0.35), RATE)
	assert result is not None and result["mode"] == "Robot 36"
	assert difference(result["image"], original) < 40

def test_receiver_running_slightly_fast_is_corrected():
	"""Sound cards and SDRs are never exactly on rate; slanted pictures are the classic symptom."""
	original = card(320, 240)
	audio = transmit(pysstv.Robot36, original)
	positions = numpy.arange(0, len(audio) - 1, 1.0012)  # 0.12 % off
	skewed = numpy.interp(positions, numpy.arange(len(audio)), audio).astype(numpy.float32)
	result = sstv.decode_samples(skewed, RATE)
	assert result is not None and result["mode"] == "Robot 36"
	assert difference(result["image"], original) < 16

def test_a_pass_that_ends_mid_picture_gives_a_partial_image():
	original = card(320, 240)
	audio = transmit(pysstv.Robot36, original, tail_seconds=0)
	cut = audio[:int(len(audio) * 0.6)]
	result = sstv.decode_samples(numpy.concatenate([cut, numpy.zeros(RATE * 2, numpy.float32)]), RATE)
	assert result is not None
	assert result["complete"] is False and 100 <= result["lines"] < 240
	top = original.crop((0, 0, 320, 100))
	assert difference(result["image"].crop((0, 0, 320, 100)), top) < 16

def test_voice_and_noise_are_not_turned_into_pictures(tmp_path):
	generator = numpy.random.default_rng(3)
	noise = generator.normal(0, 4000, RATE * 40).astype(numpy.float32)
	assert sstv.decode_samples(noise, RATE) is None
	path = str(tmp_path / "noise.wav")
	write_wav(path, noise)
	assert sstv.find_transmissions(path) == []
	assert sstv.decode("noise", path) == []
	assert not os.path.exists(os.path.join(settings.IMAGES_DIR, "sstv", "noise"))

def test_a_recording_with_two_pictures_gives_two_images(tmp_path):
	"""A whole ISS pass: noise, a picture, the pause between transmissions, a second picture."""
	first, second = card(320, 240), card(320, 240).transpose(Image.FLIP_LEFT_RIGHT)
	generator = numpy.random.default_rng(5)
	gap = generator.normal(0, 3000, RATE * 20).astype(numpy.float32)
	audio = numpy.concatenate([gap, transmit(pysstv.Robot36, first), gap, transmit(pysstv.Robot36, second), gap])
	path = str(tmp_path / "pass.wav")
	write_wav(path, audio)
	transmissions = sstv.find_transmissions(path)
	assert len(transmissions) == 2
	images = sstv.decode("1796000100", path, "Robot 36")
	assert [image["path"] for image in images] == ["images/sstv/1796000100/1.png", "images/sstv/1796000100/2.png"]
	assert all(image["complete"] and image["mode"] == "Robot 36" for image in images)
	for image, original in zip(images, (first, second)):
		with Image.open(os.path.join(settings.IMAGES_DIR, image["path"].split("/", 1)[1])) as decoded:
			assert difference(decoded, original) < 12

def test_sstv_recording_is_processed_into_products(tmp_path):
	"""The full step the scheduler runs after an SSTV pass: audio in, image products out."""
	recording_id = "1796000200"
	original = card(320, 240)
	write_wav(os.path.join(settings.RECORDINGS_DIR, recording_id + ".wav"), transmit(pysstv.Robot36, original))
	controls.add_recording({"id": recording_id, "timestamp": "12-05-2026 00:00:00", "frequency": "437.55", "type": "sstv", "mode": "Robot 36",
		"satellite": "ISS (ZARYA)", "status": "processing", "start": 1796000200, "audio_file": "", "transcript": "", "image": "", "event_id": "ariss-25544-series-35"})
	controls.process_recording(recording_id)
	record = controls.get_recording(recording_id)
	assert record["status"] == "complete"
	assert record["image"] == f"images/sstv/{recording_id}/1.png"
	assert record["products"][0]["label"] == "SSTV image 1 (Robot 36)"
	assert record["audio_file"] == f"recordings/{recording_id}.mp3"

def test_external_decoder_setting_is_checked():
	settings.write_json(settings.SETTINGS_FILE, {"sstv": {"decoder_command": "some-decoder --in {input}"}})
	with pytest.raises(controls.ProcessingError, match="must contain"):
		sstv.external_command("a.wav", "b.bmp")
	settings.write_json(settings.SETTINGS_FILE, {"sstv": {"decoder_command": "decoder-that-is-not-installed {input} {output}"}})
	with pytest.raises(controls.ProcessingError, match="was not found"):
		sstv.external_command("a.wav", "b.bmp")
