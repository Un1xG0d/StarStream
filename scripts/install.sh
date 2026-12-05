#!/usr/bin/env bash
# StarStream installer for Raspberry Pi OS (and other Debian-based systems).
#
# Run it with `make install`. It is safe to run again at any time: every step
# checks what is already there, and it never overwrites your settings, your
# .env file, your recordings or your recording history.
#
#   make install          full install or repair
#   make update           same, after `git pull` (run by the Makefile)

set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
APP_USER="$(id -un)"
PYTHON="$APP_DIR/.venv/bin/python"
SERVICES=(starstream starstream-tunnel starstream-notify)
SATDUMP_VERSION="1.2.2"
SATDUMP_DEB_URL="https://github.com/SatDump/SatDump/releases/download/${SATDUMP_VERSION}/satdump_${SATDUMP_VERSION}_arm64.deb"
NOAA_APT_URL="https://github.com/martinber/noaa-apt/releases/download/v1.4.1/noaa-apt-1.4.1-aarch64-linux-gnu-nogui.zip"
WARNINGS=()

step() { printf '\n==> %s\n' "$*"; }
info() { printf '    %s\n' "$*"; }
warn() { printf '    WARNING: %s\n' "$*"; WARNINGS+=("$*"); }
die()  { printf '\nERROR: %s\n' "$*" >&2; exit 1; }

cd "$APP_DIR"

# ---------------------------------------------------------------------------
step "Checking the system"
# ---------------------------------------------------------------------------
[ "$(uname -s)" = "Linux" ] || die "The installer is for the Raspberry Pi (Linux). On a Mac or PC, see 'Development' in the README."
[ "$(id -u)" -ne 0 ] || die "Run the installer as your normal user, not with sudo. It asks for sudo itself when needed."
command -v apt-get >/dev/null || die "This installer needs a Debian-based system such as Raspberry Pi OS."
command -v systemctl >/dev/null || die "systemd was not found."
# `sudo -n true` succeeds without a prompt on a Pi where sudo needs no password;
# `sudo -v` would still ask there, so it is only the fallback for other setups.
sudo -n true 2>/dev/null || sudo -v || die "Your user needs sudo rights to install packages and services."

ARCH="$(dpkg --print-architecture)"
. /etc/os-release
info "System: ${PRETTY_NAME:-unknown} ($ARCH), user $APP_USER, folder $APP_DIR"
if [ "$ARCH" != "arm64" ]; then
	warn "This system is $ARCH, not 64-bit ARM. StarStream is tested on Raspberry Pi OS (64-bit); the weather decoder may have to be installed by hand."
fi
ONLINE=1
if ! curl -fsS -m 10 -o /dev/null https://deb.debian.org/ 2>/dev/null && ! timeout 10 bash -c '</dev/tcp/deb.debian.org/443' 2>/dev/null; then
	ONLINE=0
	warn "No internet connection. Steps that need downloads are skipped; run 'make install' again when the Pi is online."
fi

# ---------------------------------------------------------------------------
step "Stopping the old way of starting StarStream"
# ---------------------------------------------------------------------------
# The original version started three scripts from a cron entry that pointed at boot.sh.
# systemd does that job now; a leftover entry would start a second copy that fights over the receiver.
mkdir -p data/backups
STAMP="$(date +%Y%m%d-%H%M%S)"
if sudo grep -q 'StarStream/boot\.sh' /etc/crontab 2>/dev/null; then
	sudo cp -p /etc/crontab "/etc/crontab.starstream-backup-$STAMP"
	sudo sed -i '\#StarStream/boot\.sh#d' /etc/crontab
	info "Removed the old @reboot line from /etc/crontab (backup: /etc/crontab.starstream-backup-$STAMP)"
fi
if crontab -l 2>/dev/null | grep -q 'StarStream/boot\.sh'; then
	crontab -l > "data/backups/crontab-$STAMP.txt"
	crontab -l | grep -v 'StarStream/boot\.sh' | crontab -
	info "Removed the old @reboot line from your crontab (backup: data/backups/crontab-$STAMP.txt)"
fi
# Stop copies of the original scripts that are still running from this folder.
for pid in $(pgrep -u "$APP_USER" -f 'tracker_iss\.py|tracker_noaa\.py|python3 web\.py' || true); do
	if [ "$(readlink -f "/proc/$pid/cwd" 2>/dev/null)" = "$APP_DIR" ]; then
		if kill "$pid" 2>/dev/null; then
			info "Stopped an old StarStream process (pid $pid)"
			LEGACY_STOPPED=1
		fi
	fi
done
if [ "${LEGACY_STOPPED:-0}" -eq 1 ]; then
	pkill -u "$APP_USER" -x rtl_fm 2>/dev/null || true  # a recording the old scripts left running
fi

# ---------------------------------------------------------------------------
step "Installing system packages"
# ---------------------------------------------------------------------------
apt_install() {
	# --no-remove: never let an install take other packages off the system.
	sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-remove "$@"
}

# On an older system the python3-venv on offer can belong to a newer build of Python that
# can no longer be downloaded. The build that matches the installed Python usually still can.
install_matching_venv() {
	local name version
	name="python$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])')"
	version="$(dpkg-query -W -f='${Version}' "$name" 2>/dev/null)" || return 1
	[ -n "$version" ] || return 1
	apt_install "$name-venv=$version" python3-venv
}

PACKAGES=(python3 python3-venv python3-pip git curl unzip ca-certificates rtl-sdr sox libsox-fmt-mp3 multimon-ng gpsd gpsd-clients)
MISSING=()
for package in "${PACKAGES[@]}"; do
	dpkg -s "$package" >/dev/null 2>&1 || MISSING+=("$package")
done
if [ "${#MISSING[@]}" -eq 0 ]; then
	info "All packages are already installed."
elif [ "$ONLINE" -eq 1 ]; then
	info "Installing: ${MISSING[*]}"
	sudo apt-get update -qq || warn "The package lists could not be refreshed."
	if ! apt_install "${MISSING[@]}"; then
		# One package that cannot be downloaded should not hold back the others.
		info "That did not work in one go; installing the packages one at a time."
		for package in "${MISSING[@]}"; do
			if apt_install "$package"; then
				continue
			elif [ "$package" = "python3-venv" ] && install_matching_venv; then
				continue
			fi
			warn "The package $package could not be installed. Try: sudo apt install $package"
		done
	fi
else
	warn "Not installed yet (no internet): ${MISSING[*]}"
fi

# ---------------------------------------------------------------------------
step "Installing the weather-image decoder (SatDump)"
# ---------------------------------------------------------------------------
# Being installed is not enough: a package built for a newer system installs without complaint
# and then fails to start. Starting it without arguments makes it print its usage and leave.
satdump_runs() {
	command -v satdump >/dev/null || return 1
	local output status=0
	output="$(timeout 20 satdump </dev/null 2>&1)" || status=$?
	[ "$status" -ne 126 ] && [ "$status" -ne 127 ] && ! grep -Eq 'error while loading shared libraries|not found \(required by' <<<"$output"
}
# The package from SatDump's authors is built on Debian 12 and needs its C library (2.35 or newer).
C_LIBRARY="$( (getconf GNU_LIBC_VERSION || true) 2>/dev/null | awk '{print $2}')"
C_LIBRARY="${C_LIBRARY:-0}"
c_library_at_least() {
	[ "$(printf '%s\n%s\n' "$1" "$C_LIBRARY" | sort -V | head -1)" = "$1" ]
}
TOO_OLD="this system (${PRETTY_NAME:-unknown}) is older than Raspberry Pi OS 12 (bookworm), which SatDump needs. Everything except weather images works here. For weather images, put the current Raspberry Pi OS Lite (64-bit) on the SD card and run 'make install' again."

# Prefer the distro package when one exists (Debian 13+ / Raspberry Pi OS based on
# Trixie ship satdump in apt). The GitHub .deb targets Debian 12 and its library
# versions, so it often fails to install on newer systems.
satdump_in_apt() {
	apt-cache show satdump >/dev/null 2>&1
}

if satdump_runs; then
	info "SatDump is already installed."
elif command -v satdump >/dev/null; then
	warn "SatDump is installed but cannot start: $TOO_OLD"
elif [ "$ONLINE" -eq 0 ]; then
	warn "SatDump was not installed (no internet). Weather images need it."
elif satdump_in_apt; then
	info "Installing SatDump from the system package list."
	if apt_install satdump && satdump_runs; then
		info "SatDump installed."
	else
		warn "SatDump could not be installed with apt. Weather images will not work until it is installed."
	fi
elif [ "$ARCH" != "arm64" ]; then
	warn "No ready-made SatDump package for $ARCH. See https://www.satdump.org/ to build it; everything except weather images works without it."
elif ! c_library_at_least 2.35; then
	warn "SatDump was not installed: $TOO_OLD"
else
	info "Downloading SatDump $SATDUMP_VERSION (about 35 MB)."
	DEB="$(mktemp --suffix=.deb)"
	chmod 644 "$DEB"
	if curl -fL --retry 3 -o "$DEB" "$SATDUMP_DEB_URL" && apt_install "$DEB" && satdump_runs; then
		info "SatDump installed."
	elif satdump_in_apt && apt_install satdump && satdump_runs; then
		info "The downloaded package did not fit this system; installed SatDump from apt instead."
	else
		warn "SatDump could not be installed automatically. See https://www.satdump.org/ and install it by hand; everything except weather images works without it."
	fi
	rm -f "$DEB"
fi

# The original StarStream used noaa-apt for the NOAA satellites. They are retired, so it is
# only needed to decode old recordings again and is installed only where it was used before.
if [ ! -x /usr/local/bin/noaa-apt ] && [ "$ARCH" = "arm64" ] && [ "$ONLINE" -eq 1 ] && grep -Eq '"image": *"[^"]' logs/recordings.json 2>/dev/null; then
	info "Installing noaa-apt so existing NOAA recordings can be decoded again."
	TMP="$(mktemp -d)"
	ZIP="$TMP/noaa-apt.zip"
	if curl -fL --retry 3 -o "$ZIP" "$NOAA_APT_URL" && unzip -qo "$ZIP" -d "$TMP"; then
		BIN="$(find "$TMP" -type f -name noaa-apt | head -n 1)"
		if [ -n "$BIN" ]; then
			sudo install -m 755 "$BIN" /usr/local/bin/noaa-apt
			info "Installed noaa-apt to /usr/local/bin."
		else
			warn "noaa-apt could not be found in the download. Old NOAA recordings stay viewable but cannot be decoded again."
		fi
	else
		warn "noaa-apt could not be downloaded. Old NOAA recordings stay viewable but cannot be decoded again."
	fi
	rm -rf "$TMP"
fi
# The old project-local binary is no longer used.
if [ -e decoder ]; then
	rm -rf decoder
	info "Removed the old decoder/ folder (noaa-apt now lives in /usr/local/bin)."
fi

# ---------------------------------------------------------------------------
step "Setting up Python"
# ---------------------------------------------------------------------------
# A half-made environment (no pip inside) is left behind when the venv package is missing.
if [ -d .venv ] && ! "$PYTHON" -m pip --version >/dev/null 2>&1; then
	info "The Python environment in .venv is incomplete; making it again."
	rm -rf .venv
fi
if [ ! -x "$PYTHON" ]; then
	if ! python3 -m venv .venv; then
		rm -rf .venv
		die "Python could not create its environment. Run 'sudo apt install python3-venv', then 'make install' again."
	fi
	info "Created the Python environment in .venv"
fi
REQUIREMENTS_SUM="$(sha256sum requirements.txt | cut -d' ' -f1)"
if [ "$(cat .venv/.requirements-installed 2>/dev/null)" = "$REQUIREMENTS_SUM" ] && "$PYTHON" -c "import flask, waitress, skyfield, numpy, PIL, gps3, pyngrok, dotenv, requests, openai" 2>/dev/null; then
	info "Python packages are up to date."
elif [ "$ONLINE" -eq 1 ]; then
	info "Installing Python packages (this can take a few minutes the first time)."
	"$PYTHON" -m pip install --quiet --upgrade pip
	"$PYTHON" -m pip install --quiet -r requirements.txt
	echo "$REQUIREMENTS_SUM" > .venv/.requirements-installed
else
	warn "Python packages were not installed (no internet)."
fi
# ngrok is downloaded by pyngrok on first use; fetch it now so the first start does not have to.
if [ "$ONLINE" -eq 1 ]; then
	"$PYTHON" - <<'EOF' || true
import contextlib
import io
import os
from pyngrok import conf, installer
path = conf.get_default().ngrok_path
if not os.path.exists(path):
	with contextlib.redirect_stdout(io.StringIO()):  # hide the percent-by-percent progress
		installer.install_ngrok(path)
	print("    Downloaded the ngrok program.")
EOF
fi

# ---------------------------------------------------------------------------
step "Preparing folders and configuration"
# ---------------------------------------------------------------------------
mkdir -p data logs media/recordings media/images
chmod 700 data
# One-time move from the old static/ locations (pre-media/ layout).
for kind in recordings images; do
	if [ -d "static/$kind" ]; then
		moved=0
		for path in "static/$kind"/* "static/$kind"/.[!.]*; do
			[ -e "$path" ] || continue
			base="$(basename "$path")"
			[ "$base" = ".gitignore" ] && continue
			[ "$base" = ".DS_Store" ] && continue
			mv "$path" "media/$kind/"
			moved=1
		done
		if [ "$moved" -eq 1 ]; then
			info "Moved captures from static/$kind to media/$kind."
		fi
		rmdir "static/$kind" 2>/dev/null || true
	fi
done
if [ ! -f .env ]; then
	cp .env.example .env
	info "Created .env from .env.example. Add your tokens there (all optional)."
else
	info "Keeping your existing .env."
fi
chmod 600 .env

# ---------------------------------------------------------------------------
step "Giving StarStream access to the receiver and GPS"
# ---------------------------------------------------------------------------
# Linux loads a TV-tuner / SDR kernel driver for RTL-SDR dongles, which blocks rtl_fm
# and SatDump. Tell it not to. Debian 13 also ships rtl2832_sdr; keep that blacklisted too.
BLACKLIST=/etc/modprobe.d/starstream-rtlsdr.conf
BLACKLIST_BODY='# Added by StarStream: keep the kernel TV/SDR drivers away from the RTL-SDR receiver.
blacklist dvb_usb_rtl28xxu
blacklist dvb_usb_v2
blacklist rtl2832_sdr
blacklist rtl2832
blacklist rtl2830
'
if [ ! -f "$BLACKLIST" ] || ! grep -q 'rtl2832_sdr' "$BLACKLIST" 2>/dev/null; then
	printf '%s' "$BLACKLIST_BODY" | sudo tee "$BLACKLIST" >/dev/null
	info "Blocked the kernel RTL/DVB drivers ($BLACKLIST)."
fi
# Best-effort unload if the dongle was already claimed before the blacklist applied.
for module in rtl2832_sdr dvb_usb_rtl28xxu dvb_usb_v2 rtl2832 rtl2830; do
	sudo modprobe -r "$module" 2>/dev/null || true
done
# Re-apply the rtl-sdr udev rule so the device is group-writable by plugdev.
if [ -e /dev/bus/usb ]; then
	sudo udevadm control --reload-rules 2>/dev/null || true
	sudo udevadm trigger --subsystem-match=usb --attr-match=idVendor=0bda 2>/dev/null || true
fi
for group in plugdev dialout; do
	if getent group "$group" >/dev/null && ! id -nG "$APP_USER" | tr ' ' '\n' | grep -qx "$group"; then
		sudo usermod -aG "$group" "$APP_USER"
		info "Added $APP_USER to the $group group."
	fi
done

# gpsd: open the USB GPS at boot and keep reading without waiting for a client.
# The common GlobalSat BU-353-S4 appears as /dev/ttyUSB0 (PL2303). The original
# StarStream put that path in GPSD_OPTIONS; the correct place is DEVICES.
if [ -f /etc/default/gpsd ]; then
	GPSD_CHANGED=0
	if grep -q '^GPSD_OPTIONS=""' /etc/default/gpsd || grep -q '^GPSD_OPTIONS="/dev/ttyUSB0"' /etc/default/gpsd; then
		sudo cp -p /etc/default/gpsd "/etc/default/gpsd.starstream-backup-$STAMP"
		sudo sed -i 's|^GPSD_OPTIONS=.*|GPSD_OPTIONS="-n"|' /etc/default/gpsd
		GPSD_CHANGED=1
	fi
	if grep -q '^DEVICES=""' /etc/default/gpsd; then
		[ "$GPSD_CHANGED" -eq 0 ] && sudo cp -p /etc/default/gpsd "/etc/default/gpsd.starstream-backup-$STAMP"
		sudo sed -i 's|^DEVICES=""|DEVICES="/dev/ttyUSB0"|' /etc/default/gpsd
		GPSD_CHANGED=1
	fi
	if [ "$GPSD_CHANGED" -eq 1 ]; then
		info "Configured gpsd for /dev/ttyUSB0 with -n (backup: /etc/default/gpsd.starstream-backup-$STAMP)."
		sudo systemctl restart gpsd.socket 2>/dev/null || true
	else
		info "Keeping your existing gpsd settings."
	fi
	sudo systemctl enable --now gpsd.socket >/dev/null 2>&1 || warn "gpsd.socket could not be enabled."
fi

# ---------------------------------------------------------------------------
step "Installing the services"
# ---------------------------------------------------------------------------
CHANGED=0
for service in "${SERVICES[@]}"; do
	RENDERED="$(mktemp)"
	sed -e "s|@USER@|$APP_USER|g" -e "s|@APP_DIR@|$APP_DIR|g" "systemd/$service.service" > "$RENDERED"
	if ! sudo cmp -s "$RENDERED" "/etc/systemd/system/$service.service"; then
		sudo install -m 644 "$RENDERED" "/etc/systemd/system/$service.service"
		CHANGED=1
		info "Installed $service.service"
	fi
	rm -f "$RENDERED"
done
if [ "$CHANGED" -eq 0 ]; then
	info "The service files are up to date."
fi
sudo systemctl daemon-reload
sudo systemctl enable "${SERVICES[@]}" >/dev/null 2>&1

# ---------------------------------------------------------------------------
step "Dashboard password"
# ---------------------------------------------------------------------------
if "$PYTHON" -c "import settings, sys; sys.exit(0 if settings.password_is_set() else 1)" 2>/dev/null; then
	info "A dashboard password is already set."
elif [ -t 0 ] && [ -x "$PYTHON" ]; then
	"$PYTHON" scripts/configure.py --first-run || warn "No dashboard password was set. Run 'make configure' to set one."
else
	warn "No dashboard password is set yet. Run 'make configure', or open the dashboard from your home network to set one."
fi

# ---------------------------------------------------------------------------
step "Starting StarStream"
# ---------------------------------------------------------------------------
if [ -x "$PYTHON" ]; then
	sudo systemctl restart "${SERVICES[@]}"
	# Let the dashboard come up and the tunnel reconnect, so the check below sees the settled state.
	for _ in $(seq 1 15); do
		sleep 3
		TUNNEL_STATE="$("$PYTHON" -c 'import settings, status; print(settings.read_json(status.TUNNEL_FILE, {}).get("status", ""))' 2>/dev/null || true)"
		case "$TUNNEL_STATE" in
			""|waiting|stopped) ;;
			*) break ;;
		esac
	done
	"$PYTHON" scripts/doctor.py || true
else
	warn "StarStream was not started because the Python environment is missing."
fi

if [ "${#WARNINGS[@]}" -gt 0 ]; then
	printf '\nFinished with %d warning(s):\n' "${#WARNINGS[@]}"
	printf '  - %s\n' "${WARNINGS[@]}"
fi
PORT="$("$PYTHON" -c 'import settings; print(settings.PORT)' 2>/dev/null || echo 80)"
if [ "$PORT" = "80" ]; then
	printf '\nStarStream is installed. Open http://%s.local on your home network.\n' "$(hostname)"
else
	printf '\nStarStream is installed. Open http://%s.local:%s on your home network.\n' "$(hostname)" "$PORT"
fi
printf 'Useful commands: make status, make logs, make doctor, make configure\n'
if id -nG "$APP_USER" | grep -qw plugdev && ! id -nG | grep -qw plugdev; then
	printf 'Note: you were just added to the plugdev group. The services already use it; log out and in again to use rtl_test yourself.\n'
fi
