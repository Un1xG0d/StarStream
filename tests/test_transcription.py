"""
Speech-to-text is only given the parts of a recording in which a station was heard.

Found with the real receiver: given nothing but the hiss of an empty channel, the
speech-to-text service still returned a sentence. These tests use made-up audio with the
same character as the receiver's: loud hiss when nobody transmits, a quiet background with
tones in the voice range when somebody does.
"""
import os
import wave

import numpy
import pytest

import controls
import settings

RATE = 55000  # the audio rate of the voice profiles

def hiss(seconds, seed):
	"""An empty FM channel: loud noise across the whole audio range."""
	return numpy.random.default_rng(seed).normal(0, 3000, int(seconds * RATE))

def transmission(seconds, seed):
	"""Somebody talking: tones in the voice range that rise and fall like syllables, over a faint background."""
	moments = numpy.arange(int(seconds * RATE)) / RATE
	syllables = 0.6 + 0.4 * numpy.sin(2 * numpy.pi * 3 * moments)
	voice = sum(numpy.sin(2 * numpy.pi * tone * moments) for tone in (450, 1100, 1900, 2600)) * 1500 * syllables
	return voice + numpy.random.default_rng(seed).normal(0, 40, len(moments))

def write_wav(path, *parts):
	samples = numpy.clip(numpy.concatenate(parts), -32000, 32000).astype("<i2")
	with wave.open(path, "wb") as handle:
		handle.setnchannels(1)
		handle.setsampwidth(2)
		handle.setframerate(RATE)
		handle.writeframes(samples.tobytes())

def new_recording(recording_id, **fields):
	record = {"id": recording_id, "timestamp": "12-05-2026 00:00:00", "frequency": "437.8", "type": "voice", "mode": "FM",
		"satellite": "ISS (ZARYA)", "status": "processing", "start": float(recording_id), "audio_file": "", "transcript": "", "image": "", "transcribe": True}
	record.update(fields)
	controls.add_recording(record)
	return os.path.join(settings.RECORDINGS_DIR, recording_id + ".wav")

@pytest.fixture
def speech_service(monkeypatch):
	"""Stands in for the speech-to-text service and remembers what it was sent."""
	sent = []
	def fake(path):
		with wave.open(path) as handle:
			sent.append({"name": os.path.basename(path), "seconds": handle.getnframes() / handle.getframerate()})
		return "NA1SS this is a test"
	monkeypatch.setenv("OPENAI_API_KEY", "test-key")
	monkeypatch.setattr(controls, "transcribe_audio", fake)
	return sent

def test_an_empty_channel_has_no_heard_segments(tmp_path):
	path = str(tmp_path / "hiss.wav")
	write_wav(path, hiss(20, seed=1))
	assert controls.heard_segments(path) == []

def test_transmissions_are_found_where_they_happened(tmp_path):
	path = str(tmp_path / "pass.wav")
	write_wav(path, hiss(10, 1), transmission(6, 2), hiss(12, 3), transmission(4, 4), hiss(8, 5))
	segments = controls.heard_segments(path)
	assert len(segments) == 2
	(first_start, first_end), (second_start, second_end) = segments
	assert 8.5 <= first_start <= 10 and 16 <= first_end <= 17.5     # the first, with a little kept either side
	assert 26.5 <= second_start <= 28 and 32 <= second_end <= 33.5  # the second

def test_short_pauses_stay_inside_one_segment_and_clicks_are_ignored(tmp_path):
	path = str(tmp_path / "pauses.wav")
	write_wav(path, hiss(5, 1), transmission(3, 2), hiss(1, 3), transmission(3, 4), hiss(5, 5), transmission(0.2, 6), hiss(5, 7))
	segments = controls.heard_segments(path)
	assert len(segments) == 1 and segments[0][0] <= 5 and segments[0][1] >= 12

def test_recordings_that_cannot_be_judged_are_left_alone(tmp_path):
	path = str(tmp_path / "narrow.wav")
	with wave.open(path, "wb") as handle:  # 11,025 samples a second cannot show the hiss above the voice range
		handle.setnchannels(1)
		handle.setsampwidth(2)
		handle.setframerate(11025)
		handle.writeframes(numpy.zeros(11025, dtype="<i2").tobytes())
	assert controls.heard_segments(path) is None
	assert controls.heard_segments(str(tmp_path / "missing.wav")) is None

def test_hiss_is_never_sent_for_transcription(speech_service):
	write_wav(new_recording("1796100001"), hiss(20, seed=1))
	controls.process_recording("1796100001")
	record = controls.get_recording("1796100001")
	assert speech_service == []  # nothing left the Pi
	assert record["status"] == "complete" and record["transcript"] == ""
	assert any("No transmission was heard" in note for note in record["notes"])

def test_only_the_heard_part_is_transcribed(speech_service):
	write_wav(new_recording("1796100002"), hiss(30, 1), transmission(8, 2), hiss(30, 3))
	controls.process_recording("1796100002")
	record = controls.get_recording("1796100002")
	assert len(speech_service) == 1 and speech_service[0]["name"] == "1796100002.excerpt.wav"
	assert 8 <= speech_service[0]["seconds"] <= 10.5  # 8 s of talking plus the margin, not the 68 s pass
	assert record["transcript"] == "NA1SS this is a test"
	assert any("heard for about" in note for note in record["notes"])
	assert not os.path.exists(os.path.join(settings.RECORDINGS_DIR, "1796100002.excerpt.wav"))  # the excerpt is temporary
	assert os.path.isfile(os.path.join(settings.RECORDINGS_DIR, "1796100002.mp3"))              # the full recording is kept

def test_without_an_api_key_nothing_is_sent(monkeypatch):
	monkeypatch.delenv("OPENAI_API_KEY", raising=False)
	monkeypatch.setattr(controls, "transcribe_audio", lambda path: pytest.fail("the speech-to-text service must not be called"))
	write_wav(new_recording("1796100003"), hiss(5, 1), transmission(5, 2), hiss(5, 3))
	controls.process_recording("1796100003")
	record = controls.get_recording("1796100003")
	assert record["status"] == "complete" and record["transcript"] == ""
	assert any("no OpenAI API key" in note for note in record["notes"])

def test_manual_recording_explains_when_transcription_is_off(speech_service):
	write_wav(new_recording("1796100004", trigger="manual", transcribe=False), hiss(5, 1), transmission(5, 2), hiss(5, 3))
	controls.process_recording("1796100004")
	assert speech_service == []
	record = controls.get_recording("1796100004")
	assert record["transcript"] == ""
	assert any("Transcribe speech" in note and "switched off" in note for note in record["notes"])
