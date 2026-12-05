"""Interactive setup for StarStream: `make configure`.

Sets the dashboard password and the station name, and shows which optional
credentials are present in .env (never their values). Run it again whenever
you want to change something; nothing else is touched.
"""
import argparse
import getpass
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import settings  # noqa: E402  (must come after the path change above)

CREDENTIALS = [
	("GMAIL_ADDRESS", "start-up email"),
	("GMAIL_APP_PASSWORD", "start-up email"),
	("NGROK_AUTHTOKEN", "remote access"),
	("OPENAI_API_KEY", "speech-to-text"),
]

def ask(prompt, default=""):
	try:
		answer = input(f"{prompt}{f' [{default}]' if default else ''}: ").strip()
	except EOFError:
		return default
	return answer or default

def set_password():
	"""Ask for a new password twice and store its hash. Returns True when one was set."""
	print(f"\nChoose the dashboard password (at least {settings.MIN_PASSWORD_LENGTH} characters).")
	print("You need it to open StarStream, at home and over the internet. Nothing is shown while you type.")
	for _attempt in range(3):
		try:
			first = getpass.getpass("New password: ")
			if not first:
				print("No password entered; leaving it unchanged.")
				return False
			second = getpass.getpass("Repeat it: ")
		except (EOFError, KeyboardInterrupt):
			print()
			return False
		if first != second:
			print("The two entries are different. Try again.")
			continue
		try:
			settings.set_password(first)
		except settings.ValidationError as error:
			print("That password " + error.errors["password"] + ". Try again.")
			continue
		print("Password saved. Devices that were signed in have been signed out.")
		return True
	return False

def set_station_name():
	current = settings.load_settings()["station"]["name"]
	name = ask("\nStation name, for example your call sign (Enter to keep)", current)
	if name != current:
		try:
			settings.update_settings({"station": {"name": name}})
			print("Station name saved.")
		except settings.ValidationError as error:
			print("Not saved: " + "; ".join(error.errors.values()))

def show_credentials():
	print("\nOptional credentials in .env:")
	for key, purpose in CREDENTIALS:
		print(f"  {'set    ' if os.getenv(key) else 'not set'}  {key}  ({purpose})")
	print(f"Edit them with:  nano {os.path.join(settings.BASE_DIR, '.env')}   then run:  make restart")

def main():
	parser = argparse.ArgumentParser(description="Set up StarStream.")
	parser.add_argument("--first-run", action="store_true", help="only ask for what is still missing (used by the installer)")
	parser.add_argument("--password", action="store_true", help="only change the dashboard password")
	arguments = parser.parse_args()

	if hasattr(os, "geteuid") and os.geteuid() == 0:
		sys.exit("Run this as your normal user, not with sudo, so StarStream can read its own settings.")
	settings.ensure_dirs()

	if arguments.first_run:
		if not settings.password_is_set() and not set_password():
			return 1
		return 0
	if arguments.password:
		return 0 if set_password() else 1

	print("StarStream setup")
	if settings.password_is_set():
		if ask("\nA dashboard password is set. Change it? (y/N)", "n").lower().startswith("y"):
			set_password()
	else:
		set_password()
	set_station_name()
	show_credentials()
	print("\nEverything else (location, receiver, recording profiles) is under Settings and Radio in the dashboard.")
	return 0

if __name__ == "__main__":
	try:
		sys.exit(main())
	except KeyboardInterrupt:
		print()
		sys.exit(1)
