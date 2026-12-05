"""Settings and recording profiles: validation, safe defaults, and files that survive damage."""
import os
import stat

import pytest

import settings


def errors_of(call, *arguments, **keywords):
	with pytest.raises(settings.ValidationError) as caught:
		call(*arguments, **keywords)
	return caught.value.errors

# -- settings -----------------------------------------------------------------

def test_defaults_are_used_when_nothing_is_saved():
	config = settings.load_settings()
	assert config["sdr"]["gain"] == "auto"
	assert config["tracking"]["pass_min_elevation"] == 10
	assert config["sstv"]["auto_record"] is False

def test_update_saves_only_valid_values():
	updated = settings.update_settings({"sdr": {"gain": "38.6", "ppm": 2}, "station": {"name": "  KC1THB  "}})
	assert updated["sdr"] == {"device_index": 0, "gain": 38.6, "ppm": 2, "bias_tee": False}
	assert settings.load_settings()["station"]["name"] == "KC1THB"

def test_invalid_update_changes_nothing():
	errors = errors_of(settings.update_settings, {"sdr": {"ppm": 5000, "gain": "loud"}, "tracking": {"lookahead_hours": 1}, "nonsense": 1})
	assert set(errors) == {"sdr.ppm", "sdr.gain", "tracking.lookahead_hours", "nonsense"}
	assert settings.load_settings()["sdr"]["ppm"] == 0

def test_manual_location_needs_both_coordinates():
	assert "station.location_mode" in errors_of(settings.update_settings, {"station": {"location_mode": "manual"}})
	assert "station.manual_lat" in errors_of(settings.update_settings, {"station": {"manual_lat": 42.0}})
	updated = settings.update_settings({"station": {"location_mode": "manual", "manual_lat": 42.0, "manual_lon": -71.0}})
	assert updated["station"]["location_mode"] == "manual"

def test_program_paths_cannot_be_changed_through_an_update():
	"""Settings that name programs StarStream runs are editable only in the file on the Pi."""
	for patch in ({"sstv": {"decoder_command": "sh -c 'id > /tmp/x' {input} {output}"}}, {"weather": {"satdump_path": "/tmp/evil"}}):
		errors = errors_of(settings.update_settings, patch)
		assert "can only be changed in data/settings.json" in list(errors.values())[0]
	config = settings.load_settings()
	assert config["sstv"]["decoder_command"] == "" and config["weather"]["satdump_path"] == "satdump"
	# Sending the unchanged value back (as a form that posts every field does) is fine.
	settings.update_settings({"weather": {"satdump_path": "satdump", "keep_raw_frames": True}})

def test_damaged_settings_file_falls_back_to_defaults():
	with open(settings.SETTINGS_FILE, "w") as file:
		file.write("{ this is not JSON")
	assert settings.load_settings()["recording"]["min_free_mb"] == 500
	settings.write_json(settings.SETTINGS_FILE, {"sdr": {"ppm": "abc", "gain": 20}, "unknown": True})
	config = settings.load_settings()
	assert config["sdr"]["ppm"] == 0 and config["sdr"]["gain"] == 20

# -- profiles -----------------------------------------------------------------

def test_starting_profiles_cover_the_iss_modes():
	profiles = {profile["id"]: profile for profile in settings.load_profiles()}
	assert profiles["iss-voice"]["frequency_mhz"] == 437.8 and profiles["iss-voice"]["enabled"]
	assert profiles["iss-packet"]["frequency_mhz"] == 145.825 and profiles["iss-packet"]["type"] == "packet"
	assert profiles["iss-sstv"]["schedule"] == "events" and not profiles["iss-sstv"]["enabled"]
	assert profiles["meteor-m2-4"]["type"] == "lrpt" and profiles["meteor-m2-4"]["frequency_mhz"] == 137.9
	# No profile uses the ISS uplink frequency: StarStream only receives.
	assert all(profile["frequency_mhz"] != 145.99 for profile in profiles.values())

def test_profiles_persist_and_keep_user_changes():
	created = settings.save_profile({"name": "SO-50 voice", "type": "voice", "satellite_norad": 27607, "frequency_mhz": 436.795, "enabled": True})
	assert created["id"] == "so-50-voice"
	settings.save_profile({"min_elevation": 30}, "iss-voice")
	profiles = {profile["id"]: profile for profile in settings.load_profiles()}
	assert profiles["so-50-voice"]["frequency_mhz"] == 436.795
	assert profiles["iss-voice"]["min_elevation"] == 30 and profiles["iss-voice"]["max_distance_miles"] == 750

def test_profile_validation_reports_each_field():
	errors = errors_of(settings.save_profile, {"name": "", "frequency_mhz": 5, "priority": 11, "file_prefix": "../x", "colour": "red"})
	assert set(errors) == {"name", "frequency_mhz", "priority", "file_prefix", "colour"}

def test_profile_rules():
	assert "satellite_norad" in errors_of(settings.validate_profile, {"name": "No satellite", "schedule": "passes"})
	assert "schedule" in errors_of(settings.validate_profile, {"name": "Voice on events", "schedule": "events", "satellite_norad": 25544})
	assert "frequency_mhz" in errors_of(settings.validate_profile, {"name": "LRPT", "type": "lrpt", "satellite_norad": 59051, "frequency_mhz": 145.8})
	manual = settings.validate_profile({"name": "Scanner", "type": "audio", "schedule": "manual", "frequency_mhz": 162.55})
	assert manual["max_duration_s"] == 300  # a manual recording always has an end

def test_duplicate_and_delete():
	copy = settings.duplicate_profile("iss-voice")
	assert copy["name"] == "ISS voice repeater copy" and copy["enabled"] is False and copy["id"] != "iss-voice"
	settings.delete_profile(copy["id"])
	assert settings.get_profile(copy["id"]) is None
	with pytest.raises(KeyError):
		settings.delete_profile("does-not-exist")

def test_deleted_starting_profiles_do_not_come_back():
	settings.delete_profile("iss-packet")
	assert settings.get_profile("iss-packet") is None
	assert settings.get_profile("iss-voice") is not None

# -- password -----------------------------------------------------------------

def test_password_is_stored_as_a_hash_in_a_private_file():
	assert not settings.password_is_set()
	assert "password" in errors_of(settings.set_password, "short")
	settings.set_password("correct-horse-battery")
	assert settings.check_password("correct-horse-battery") and not settings.check_password("wrong")
	with open(settings.AUTH_FILE) as file:
		assert "correct-horse-battery" not in file.read()
	assert stat.S_IMODE(os.stat(settings.AUTH_FILE).st_mode) == 0o600

def test_changing_the_password_replaces_the_session_key():
	settings.set_password("correct-horse-battery")
	before, token = settings.secret_key(), settings.internal_token()
	settings.set_password("another-long-password")
	assert settings.secret_key() != before
	assert settings.internal_token() == token  # the services keep working
