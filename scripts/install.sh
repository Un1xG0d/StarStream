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
sudo -v || die "Your user needs sudo rights to install packages and services."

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
PACKAGES=(python3 python3-venv python3-pip git curl unzip ca-certificates rtl-sdr sox libsox-fmt-mp3 multimon-ng gpsd gpsd-clients)
MISSING=()
for package in "${PACKAGES[@]}"; do
	dpkg -s "$package" >/dev/null 2>&1 || MISSING+=("$package")
done
if [ "${#MISSING[@]}" -eq 0 ]; then
	info "All packages are already installed."
elif [ "$ONLINE" -eq 1 ]; then
	info "Installing: ${MISSING[*]}"
	sudo apt-get update -qq
	sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "${MISSING[@]}"
else
	warn "Not installed yet (no internet): ${MISSING[*]}"
fi

# ---------------------------------------------------------------------------
step "Installing the weather-image decoder (SatDump)"
# ---------------------------------------------------------------------------
if command -v satdump >/dev/null; then
	info "SatDump is already installed."
elif [ "$ONLINE" -eq 0 ]; then
	warn "SatDump was not installed (no internet). Weather images need it."
elif apt-cache policy satdump 2>/dev/null | grep -q 'Candidate: [0-9]'; then
	info "Installing SatDump from the system package list."
	sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq satdump || warn "SatDump could not be installed with apt. Weather images will not work until it is installed."
elif [ "$ARCH" = "arm64" ]; then
	info "Downloading SatDump $SATDUMP_VERSION (about 35 MB)."
	DEB="$(mktemp --suffix=.deb)"
	chmod 644 "$DEB"
	if curl -fL --retry 3 -o "$DEB" "$SATDUMP_DEB_URL" && sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "$DEB"; then
		info "SatDump installed."
	else
		warn "SatDump could not be installed automatically. See https://www.satdump.org/ and install it by hand; everything except weather images works without it."
	fi
	rm -f "$DEB"
else
	warn "No ready-made SatDump package for $ARCH. See https://www.satdump.org/ to build it; everything except weather images works without it."
fi

# The original StarStream used noaa-apt for the NOAA satellites. They are retired, so it is
# only needed to decode old recordings again and is installed only where it was used before.
if [ ! -x decoder/noaa-apt ] && [ "$ARCH" = "arm64" ] && [ "$ONLINE" -eq 1 ] && grep -Eq '"image": *"[^"]' logs/recordings.json 2>/dev/null; then
	info "Installing noaa-apt so existing NOAA recordings can be decoded again."
	ZIP="$(mktemp --suffix=.zip)"
	if curl -fL --retry 3 -o "$ZIP" "$NOAA_APT_URL" && unzip -qo "$ZIP" -d decoder/; then
		chmod +x decoder/noaa-apt 2>/dev/null || true
	else
		warn "noaa-apt could not be downloaded. Old NOAA recordings stay viewable but cannot be decoded again."
	fi
	rm -f "$ZIP"
fi

# ---------------------------------------------------------------------------
step "Setting up Python"
# ---------------------------------------------------------------------------
if [ ! -x "$PYTHON" ]; then
	python3 -m venv .venv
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
import os
from pyngrok import conf, installer
path = conf.get_default().ngrok_path
if not os.path.exists(path):
	installer.install_ngrok(path)
	print("    Downloaded the ngrok program.")
EOF
fi

# ---------------------------------------------------------------------------
step "Preparing folders and configuration"
# ---------------------------------------------------------------------------
mkdir -p data logs static/recordings static/images
chmod 700 data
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
# Linux loads a TV-tuner driver for RTL-SDR dongles, which blocks rtl_fm. Tell it not to.
BLACKLIST=/etc/modprobe.d/starstream-rtlsdr.conf
if [ ! -f "$BLACKLIST" ]; then
	printf '# Added by StarStream: keep the DVB-T driver away from the RTL-SDR receiver.\nblacklist dvb_usb_rtl28xxu\nblacklist rtl2832\nblacklist rtl2830\n' | sudo tee "$BLACKLIST" >/dev/null
	sudo modprobe -r dvb_usb_rtl28xxu 2>/dev/null || true
	info "Blocked the DVB-T driver ($BLACKLIST)."
fi
for group in plugdev dialout; do
	if getent group "$group" >/dev/null && ! id -nG "$APP_USER" | tr ' ' '\n' | grep -qx "$group"; then
		sudo usermod -aG "$group" "$APP_USER"
		info "Added $APP_USER to the $group group."
	fi
done

# gpsd: start reading as soon as a GPS receiver is plugged in, without waiting for a program to ask.
if [ -f /etc/default/gpsd ]; then
	if grep -q '^GPSD_OPTIONS=""' /etc/default/gpsd; then
		sudo cp -p /etc/default/gpsd "/etc/default/gpsd.starstream-backup-$STAMP"
		sudo sed -i 's/^GPSD_OPTIONS=""/GPSD_OPTIONS="-n"/' /etc/default/gpsd
		info "Set gpsd to keep the GPS receiver active (backup: /etc/default/gpsd.starstream-backup-$STAMP)."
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
	sleep 4
	"$PYTHON" scripts/doctor.py || true
else
	warn "StarStream was not started because the Python environment is missing."
fi

if [ "${#WARNINGS[@]}" -gt 0 ]; then
	printf '\nFinished with %d warning(s):\n' "${#WARNINGS[@]}"
	printf '  - %s\n' "${WARNINGS[@]}"
fi
PORT="$("$PYTHON" -c 'import settings; print(settings.PORT)' 2>/dev/null || echo 8000)"
printf '\nStarStream is installed. Open http://%s.local:%s on your home network.\n' "$(hostname)" "$PORT"
printf 'Useful commands: make status, make logs, make doctor, make configure\n'
if id -nG "$APP_USER" | grep -qw plugdev && ! id -nG | grep -qw plugdev; then
	printf 'Note: you were just added to the plugdev group. The services already use it; log out and in again to use rtl_test yourself.\n'
fi
