# StarStream

StarStream turns a Raspberry Pi, an RTL-SDR receiver and a USB GPS dongle into an unattended satellite ground station. It tracks satellites, records the ones you choose when they pass overhead, decodes what it can, and shows everything in a simple web dashboard.

<p align="center">
  <img src="static/img/screenshot_computer.png" alt="The StarStream dashboard on a computer" width="76%">
  <img src="static/img/screenshot_phone.png" alt="The StarStream dashboard on a phone" width="18%">
  <br>
  <img src="static/img/picture_device.png" alt="The StarStream device assembly" width="94%">
</p>

## What it does

- **Dashboard**: a live map of every tracked satellite, the next passes over your station, what the receiver is doing, and the health of the Pi.
- **Satellites**: a searchable catalog (space stations, weather, amateur radio, science and more) with pass predictions and known downlink frequencies for each satellite.
- **Radio**: recording profiles you can create, edit and switch on or off, a schedule of upcoming recordings, and a "record now" button. Profiles for the ISS voice repeater (437.800 MHz), ISS packet radio / APRS (145.825 MHz) and ISS SSTV are included.
- **Weather**: images from the Meteor-M satellites (LRPT on 137.9 MHz), decoded with [SatDump](https://www.satdump.org/). The NOAA APT satellites were switched off in 2025; images you captured from them remain in the gallery.
- **Recordings**: everything that was recorded, with audio, transcripts, decoded packets and images, filters and search.
- **SSTV Events**: upcoming ISS slow-scan television events, read from the official [ARISS](https://www.ariss.org/) announcements, with the passes you could receive and optional automatic recording.
- **Settings**: station location, receiver, tracking, email, remote access, password and system status.

Satellite positions and passes are calculated on the Pi from orbital elements ([CelesTrak](https://celestrak.org/)), so the map keeps working without an internet connection. Your GPS position stays on the Pi.

## What you need

- Raspberry Pi 4 (or newer) with [Raspberry Pi OS Lite (64-bit)](https://www.raspberrypi.com/software/). Use the current release: weather images need Raspberry Pi OS 12 (bookworm) or newer, and older releases no longer receive updates.
- An RTL-SDR receiver, for example the [RTL-SDR Blog kit](https://a.co/d/3p9rCar), and an antenna for the bands you want (2 m / 70 cm for the ISS, 137 MHz for weather satellites)
- Optional: a USB GPS receiver such as the [GlobalSat BU-353-S4](https://www.amazon.com/GlobalSat-BU-353-S4-Receiver-Black-Improved-New/dp/B098L799NH). Without one, enter your coordinates under Settings.

## Install

On the Raspberry Pi, as your normal user:

```
sudo apt install -y git make
git clone https://github.com/Un1xG0d/StarStream.git
cd StarStream
make install
```

`make install` installs the system packages ([rtl-sdr](https://osmocom.org/projects/rtl-sdr/wiki), [SoX](https://sox.sourceforge.net/), [multimon-ng](https://github.com/EliasOenal/multimon-ng), [gpsd](https://gpsd.gitlab.io/gpsd/), [SatDump](https://www.satdump.org/)), creates a Python environment in `.venv`, sets up three systemd services that start on boot, and asks you to choose the dashboard password. It works for any user name and folder, and it is safe to run again at any time: it never overwrites your settings, your `.env` or your recordings.

When it finishes, open `http://<name-of-your-pi>.local` from a device on the same network.

If the receiver was plugged in during the first install, restart the Pi once so the receiver driver change takes effect.

### Optional services

Three features need an account elsewhere. All are optional; StarStream works without any of them. Put the values in the `.env` file in the StarStream folder (`.env.example` explains each one), then run `make restart`.

| Variable | What it enables |
| --- | --- |
| `NGROK_AUTHTOKEN` | Remote access through an [ngrok](https://ngrok.com/) tunnel when the Pi is on a phone hotspot (Wi-Fi name containing "phone" or "hotspot") |
| `GMAIL_ADDRESS`, `GMAIL_APP_PASSWORD` | An email with the dashboard address when the Pi starts on a phone hotspot ([create an app password](https://myaccount.google.com/apppasswords)) |
| `OPENAI_API_KEY` | Speech-to-text transcripts of voice recordings ([OpenAI](https://platform.openai.com/)). Only the parts of a recording in which a transmission was heard are sent; a pass with nothing but hiss is not sent at all. |

`N2YO_API_KEY` from earlier installations is no longer used; you can leave it in place.

## Common commands

Run these in the StarStream folder on the Pi.

| Command | What it does |
| --- | --- |
| `make status` | Show whether the services are running |
| `make logs` | Follow the service logs |
| `make doctor` | Check the receiver, GPS, programs and configuration, with advice for anything that is wrong |
| `make restart` | Restart the services (after editing `.env`) |
| `make configure` | Change the dashboard password or station name |
| `make update` | Get the latest version and apply it |
| `make stop` / `make start` | Stop or start the services |
| `make lint` | Check Python style with Ruff (development) |

## Using it

**Location.** With a GPS receiver the station location is automatic. The last fix is saved, so after a restart indoors StarStream carries on with the saved position. Without GPS, enter coordinates under Settings > Station.

**Recording profiles.** A profile says what to record and how: satellite, frequency, mode, minimum elevation, and whether to record every pass, only during SSTV events, or only by hand. There is one receiver, so when two passes overlap the profile with the higher priority gets it; the Radio page shows what was skipped and why. A pass that only partly overlaps is shortened instead of dropped.

**ISS.** The voice repeater profile is on by default. Switch on the packet profile to decode APRS packets from 145.825 MHz. The SSTV profile records only while an event is active (see below).

**Weather images.** Switch on a Meteor-M profile on the Weather page. A pass above about 30 degrees with a 137 MHz antenna gives the best images. SatDump receives and decodes during the pass, and the images appear in the gallery a few minutes after it ends.

**SSTV events.** The ISS transmits pictures a few times a year. StarStream reads the announcements from [ARISS](https://www.ariss.org/upcoming-sstv-events.html) (Amateur Radio on the International Space Station) and lists each event with its dates, frequency and mode. Switch on "Record this event automatically" and enable the ISS SSTV profile, and every usable pass during the event is recorded and decoded. Events that are announced without complete details are listed but not recorded. You can also add an event yourself.

**Remote access.** With `NGROK_AUTHTOKEN` set, the ngrok tunnel and start-up email only run when the Pi joins a phone hotspot (the Wi-Fi name contains "phone" or "hotspot", for example an iPhone personal hotspot). On a normal home network, use `http://<pi-name>.local` instead. When the tunnel is up, the address is shown under Settings > Remote access and in the start-up email. That address changes when the tunnel restarts unless you reserve a domain in your ngrok account and set `NGROK_DOMAIN`.

## Security

- Every page, recording and control needs the dashboard password, at home and through the tunnel. The tunnel is not opened until a password has been set.
- The password can first be chosen only from your local network or with `make configure`, never through the tunnel.
- Repeated wrong passwords are slowed down, and failed attempts are written to the activity log.
- Credentials in `.env` are never shown in the dashboard or sent to the browser; the interface only shows whether each one is set.
- Settings that name programs StarStream runs (the SatDump path and an optional external SSTV decoder) can be changed only in `data/settings.json` on the Pi, not from the browser.

Choose a strong password if you enable remote access: it is the only thing between the internet and your station.

## How it works

```
web.py          the web application; also starts the three workers below
  station.py    reads the GPS through gpsd; falls back to the saved or manual location
  tracker.py    the scheduler: plans recordings, resolves conflicts, owns the receiver
  controls.py   the capture pipeline (rtl_fm or SatDump, then sox and the decoders) and the recording history
catalog.py      orbital elements from CelesTrak and transmitter data from SatNOGS, cached on disk
calculations.py positions and passes (SGP4 through skyfield)
events.py       SSTV events from the ARISS announcements
sstv.py         SSTV decoder (Robot 36/72 and the PD modes)
settings.py     settings, recording profiles and the dashboard password
tunnel.py       keeps the ngrok tunnel open            (starstream-tunnel service)
notify.py       sends the start-up email via mailer.py (starstream-notify service)
status.py       system health for the status panel
```

Orbital elements come from [CelesTrak](https://celestrak.org/); transmitter frequencies from [SatNOGS DB](https://db.satnogs.org/) (CC BY-SA 4.0). Positions and passes use [Skyfield](https://rhodesmill.org/skyfield/).

The interface is plain HTML, CSS and JavaScript served by [Flask](https://flask.palletsprojects.com/), with [Leaflet](https://leafletjs.com/) for the map and [satellite.js](https://github.com/shashwatak/satellite-js) for satellite positions in the browser. Both front-end libraries are included in the repository, so the dashboard needs no internet connection.

Where things are kept:

| Path | Contents |
| --- | --- |
| `.env` | Optional credentials |
| `data/` | Settings, recording profiles, password hash, cached satellite and event data |
| `logs/recordings.json` | Recording history |
| `logs/output.log` | Activity log (also under Settings > System) |
| `media/recordings/`, `media/images/` | Audio and images |

To back up a station, copy `.env`, `data/`, `logs/` and `media/`.

## Troubleshooting

Start with `make doctor`. It checks each part and says what to do about anything it finds.

| Problem | What to check |
| --- | --- |
| The dashboard does not open | `make status`, then `make logs`. The address is `http://<pi-name>.local`; try the Pi's IP address if `.local` names do not work on your network. |
| "No RTL-SDR receiver found" | Reseat the receiver, prefer a USB 2 port or a powered hub, then `make doctor`. After the first install, restart the Pi once. |
| Recordings fail with "usb_claim_interface" or "device busy" | Another program is using the receiver. Restart the Pi; if it persists, run `make install` again to remove leftovers of the original start-up script. |
| No GPS fix | The receiver needs a view of the sky and can take several minutes. Check `cgps`. StarStream uses the last saved position meanwhile. |
| No passes are listed | StarStream needs a location (GPS fix or manual coordinates) and satellite data (downloaded automatically when online; see Settings > System). |
| Weather passes record but give no image | Use a 137 MHz antenna with a clear view, prefer passes above 30 degrees, and try a fixed gain (around 35 to 40 dB) in the profile. The capture log in the recording's details shows whether SatDump locked onto the signal. |
| "SatDump is installed but cannot start" | The system is older than Raspberry Pi OS 12 (bookworm). Everything else keeps working. For weather images, back up the station (see above), put the current Raspberry Pi OS Lite (64-bit) on the SD card, install StarStream again and copy the backup back before running `make install`. |
| No remote address | Settings > Remote access shows the reason. The tunnel needs a phone-hotspot Wi-Fi name, `NGROK_AUTHTOKEN`, a dashboard password and an internet connection. Details: `journalctl -u starstream-tunnel -n 50`. |
| No start-up email | Start-up mail is only sent on a phone hotspot. Use "Send a test email" under Settings > Email to check Gmail; an app password is required, not your normal Gmail password. |
| Forgotten dashboard password | Run `make configure` on the Pi. |

## Development

StarStream runs on a Mac or Linux computer without a receiver or GPS; the dashboard then shows that they are missing.

```
make dev      # run the dashboard at http://localhost:8000 (port 8000 on a laptop; the Pi uses port 80)
make test     # run the automated tests
make lint     # check Python style with Ruff
```

The tests use saved copies of satellite data and ARISS announcements and stand-in programs for the receiver, so they need no hardware and no internet connection. `STARSTREAM_PORT` and `STARSTREAM_DATA_DIR` (see `settings.py`) let a development copy run next to a real one.

## References

- Orbital elements: [CelesTrak](https://celestrak.org/)
- Transmitter frequencies: [SatNOGS DB](https://db.satnogs.org/) (CC BY-SA 4.0)
- SSTV event announcements: [ARISS](https://www.ariss.org/)
- Map data: [Natural Earth](https://www.naturalearthdata.com/); optional detailed map tiles from OpenStreetMap contributors and CARTO
- Software: [Leaflet](https://leafletjs.com/), [satellite.js](https://github.com/shashwatak/satellite-js), [Skyfield](https://rhodesmill.org/skyfield/), [rtl-sdr](https://osmocom.org/projects/rtl-sdr/wiki), [SoX](https://sox.sourceforge.net/), [multimon-ng](https://github.com/EliasOenal/multimon-ng), [SatDump](https://www.satdump.org/), [gpsd](https://gpsd.gitlab.io/gpsd/), [noaa-apt](https://noaa-apt.mbernardi.com.ar/)
