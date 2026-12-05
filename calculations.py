import math
from datetime import datetime, timedelta, timezone

from skyfield.api import EarthSatellite, load, wgs84

def earth_radius_in_meters(latitude_radians):
	# latitudeRadians is geodetic, i.e. that reported by GPS.
	# http:#en.wikipedia.org/wiki/Earth_radius
	a = 6378137.0 # equatorial radius in meters
	b = 6356752.3 # polar radius in meters
	cos = math.cos(latitude_radians)
	sin = math.sin(latitude_radians)
	t1 = a * a * cos
	t2 = b * b * sin
	t3 = a * cos
	t4 = b * sin
	return math.sqrt((t1*t1 + t2*t2) / (t3*t3 + t4*t4))

def geocentric_latitude(lat):
	# Convert geodetic latitude "lat" to a geocentric latitude "clat".
	# Geodetic latitude is the latitude as given by GPS.
	# Geocentric latitude is the angle measured from center of Earth between a point and the equator.
	# https:#en.wikipedia.org/wiki/Latitude#Geocentric_latitude
	e2 = 0.00669437999014
	return math.atan((1.0 - e2) * math.tan(lat))


def location_to_point(c):
	d = {}
	# Convert (lat, lon, elv) to (x, y, z).
	lat = c["lat"] * math.pi / 180.0 
	lon = c["lon"] * math.pi / 180.0
	radius = earth_radius_in_meters(lat)
	geo_centric_lat   = geocentric_latitude(lat)

	cos_lon = math.cos(lon)
	sin_lon = math.sin(lon)
	cos_lat = math.cos(geo_centric_lat)
	sin_lat = math.sin(geo_centric_lat)
	x = radius * cos_lon * cos_lat
	y = radius * sin_lon * cos_lat
	z = radius * sin_lat

	# We used geocentric latitude to calculate (x,y,z) on the Earth"s ellipsoid.
	# Now we use geodetic latitude to calculate normal vector from the surface, to correct for elevation.
	cos_glat = math.cos(lat)
	sin_glat = math.sin(lat)
	nx = cos_glat * cos_lon
	ny = cos_glat * sin_lon
	nz = sin_glat

	x = x + (c["elv"] * nx)
	y = y + (c["elv"] * ny)
	z = z + (c["elv"] * nz)

	d["x"] = x
	d["y"] = y
	d["z"] = z
	d["radius"] = radius
	d["nx"] = nx
	d["ny"] = ny
	d["nz"] = nz
	return d

def distance(ap, bp):
	dx = ap["x"] - bp["x"]
	dy = ap["y"] - bp["y"]
	dz = ap["z"] - bp["z"]
	return math.sqrt (dx*dx + dy*dy + dz*dz)

def rotate_globe (b, a, bradius, aradius):
	d = {}
	# Get modified coordinates of "b" by rotating the globe so that "a" is at lat=0, lon=0.
	br = {"lat": b["lat"], "lon": (b["lon"] - a["lon"] ), "elv": b["elv"]}
	brp = location_to_point(br)

	# Rotate brp cartesian coordinates around the z-axis by a.lon degrees,
	# then around the y-axis by a.lat degrees.
	# Though we are decreasing by a.lat degrees, as seen above the y-axis,
	# this is a positive (counterclockwise) rotation (if B"s longitude is east of A"s).
	# However, from this point of view the x-axis is pointing left.
	# So we will look the other way making the x-axis pointing right, the z-axis
	# pointing up, and the rotation treated as negative.

	alat = geocentric_latitude(-a["lat"] * math.pi / 180.0)
	acos = math.cos(alat)
	asin = math.sin(alat)

	d["x"]  = (brp["x"] * acos) - (brp["z"] * asin)
	d["y"] =  brp["y"]
	d["z"] = (brp["x"] * asin) + (brp["z"] * acos)
	d["radius"] = bradius
	return d 

def normalize_vector_diff(b, a):
	d = {}
	# Calculate norm(b-a), where norm divides a vector by its length to produce a unit vector.
	dx = b["x"] - a["x"]
	dy = b["y"] - a["y"]
	dz = b["z"] - a["z"]
	dist2 = dx*dx + dy*dy + dz*dz
	if (dist2 == 0):
		return 
	dist = math.sqrt(dist2)
	d["x"] = dx/dist
	d["y"] = dy/dist
	d["z"] = dz/dist
	d["radius"] = 1.0
	return d

def calculate(a, b):
	d = {}
	ap = location_to_point(a)
	bp = location_to_point(b)
	distkm = 0.001 * distance(ap,bp)
	d["distkm"] = distkm

	# Let"s use a trick to calculate azimuth:
	# Rotate the globe so that point A looks like latitude 0, longitude 0.
	# We keep the actual radii calculated based on the oblate geoid,
	# but use angles based on subtraction.
	# Point A will be at x=radius, y=0, z=0.
	# Vector difference B-A will have dz = N/S component, dy = E/W component.
	br = rotate_globe (b, a, bp["radius"], ap["radius"])
	azimuth = 0.0
	if (br["z"]*br["z"] + br["y"]*br["y"] > 1.0e-6):
		theta = math.atan2(br["z"], br["y"]) * 180.0 / math.pi
		azimuth = 90.0 - theta
		if (azimuth < 0.0):
			azimuth = azimuth + 360.0
		if (azimuth > 360.0):
			azimuth = azimuth - 360.0
	d["azimuth"] = azimuth

	bma = normalize_vector_diff(bp, ap)
	# Calculate altitude, which is the angle above the horizon of B as seen from A.
	# Almost always, B will actually be below the horizon, so the altitude will be negative.
	# The dot product of bma and norm = cos(zenith_angle), and zenith_angle = (90 deg) - altitude.
	# So altitude = 90 - acos(dotprod).
	altitude = 90.0 - (180.0 / math.pi)*math.acos(bma["x"]*ap["nx"] + bma["y"]*ap["ny"] + bma["z"]*ap["nz"])
	d["altitude"] = altitude
	return d


def get_home_location(coords, elevation_m=0.0):
	d = {}
	d["lat"] = coords[0]
	d["lon"] = coords[1]
	d["elv"] = elevation_m or 0.0
	return d

def get_iss_location(coords):
	d = {}
	d["lat"] = coords[0]
	d["lon"] = coords[1]
	d["elv"] = coords[2] * 1000
	return d

def get_distance_and_elevation_angle(coords_1, coords_2, elevation_m=0.0):
	"""Distance (km) and elevation angle (degrees) from a ground point to a satellite.

	coords_1 is [lat, lon] of the station, coords_2 is [lat, lon, altitude_km] of the
	satellite. The station altitude now comes from the GPS or the settings instead of
	an online elevation lookup, so no coordinates leave the Raspberry Pi.
	"""
	a = get_home_location(coords_1, elevation_m)
	b = get_iss_location(coords_2)
	data = calculate(a, b)
	return data["distkm"], data["altitude"]

# ---------------------------------------------------------------------------
# Orbit propagation (SGP4 through skyfield), all computed locally
# ---------------------------------------------------------------------------

KM_PER_MILE = 1.609344
SPEED_OF_LIGHT_KM_S = 299792.458
MIN_PASS_MEAN_MOTION = 2.0  # revolutions per day; slower objects (e.g. geostationary) have no "passes"

_timescale = None

def timescale():
	global _timescale
	if _timescale is None:
		# builtin=True uses the timing data shipped with skyfield: nothing is downloaded.
		_timescale = load.timescale(builtin=True)
	return _timescale

def make_satellite(omm):
	"""Build a skyfield satellite from one OMM record (a dict of CelesTrak GP fields)."""
	return EarthSatellite.from_omm(timescale(), omm)

def _time(when):
	"""Accept epoch seconds or a datetime and return a skyfield Time."""
	if isinstance(when, (int, float)):
		when = datetime.fromtimestamp(when, timezone.utc)
	return timescale().from_datetime(when)

def element_age_days(satellite, when=None):
	return float(_time(when if when is not None else datetime.now(timezone.utc)).tt - satellite.epoch.tt)

def subpoint(satellite, when):
	"""Where the satellite is over the Earth: latitude, longitude, altitude and speed."""
	geocentric = satellite.at(_time(when))
	position = wgs84.geographic_position_of(geocentric)
	velocity = geocentric.velocity.km_per_s
	return {
		"lat": float(position.latitude.degrees),
		"lon": float(position.longitude.degrees),
		"alt_km": float(position.elevation.km),
		"velocity_km_s": float(math.sqrt(sum(component * component for component in velocity))),
	}

def look(satellite, lat, lon, alt_m, when):
	"""Where the satellite appears from the station: elevation, azimuth, range and range rate."""
	station = wgs84.latlon(lat, lon, elevation_m=alt_m or 0.0)
	topocentric = (satellite - station).at(_time(when))
	_, _, slant_range, _, _, range_rate = topocentric.frame_latlon_and_rates(station)
	elevation, azimuth, _ = topocentric.altaz()
	return {
		"elevation": float(elevation.degrees),
		"azimuth": float(azimuth.degrees),
		"range_km": float(slant_range.km),
		"range_rate_km_s": float(range_rate.km_per_s),
	}

def doppler_shift_hz(frequency_hz, range_rate_km_s):
	"""Received-frequency shift: positive while the satellite approaches."""
	return -frequency_hz * range_rate_km_s / SPEED_OF_LIGHT_KM_S

def find_passes(satellite, lat, lon, alt_m, start, end, min_elevation=0.0):
	"""List the passes above `min_elevation` between two epoch times.

	Each pass is a dict with aos/los/tca (epoch seconds), max_elevation and the
	azimuths at rise and set. A pass already in progress at `start` begins at `start`.
	"""
	if satellite.model.no_kozai * 1440.0 / (2.0 * math.pi) < MIN_PASS_MEAN_MOTION:
		return []
	station = wgs84.latlon(lat, lon, elevation_m=alt_m or 0.0)
	times, events = satellite.find_events(station, _time(start), _time(end), altitude_degrees=float(min_elevation))
	difference = satellite - station
	passes = []
	current = None
	for time_value, event in zip(times, events):
		epoch = time_value.utc_datetime().timestamp()
		if event == 0:
			current = {"aos": epoch, "tca": None, "max_elevation": None, "partial": False}
		else:
			if current is None:
				# The pass was already under way when the search began.
				current = {"aos": float(start), "tca": None, "max_elevation": None, "partial": True}
			if event == 1:
				elevation = float(difference.at(time_value).altaz()[0].degrees)
				if current["max_elevation"] is None or elevation > current["max_elevation"]:
					current["max_elevation"] = elevation
					current["tca"] = epoch
			elif event == 2:
				current["los"] = epoch
				passes.append(current)
				current = None
	if current is not None:
		current["los"] = float(end)
		current["partial"] = True
		passes.append(current)
	for found in passes:
		if found["max_elevation"] is None:
			# No culmination inside the window: use the higher of the two ends.
			ends = [look(satellite, lat, lon, alt_m, found["aos"]), look(satellite, lat, lon, alt_m, found["los"])]
			best = 0 if ends[0]["elevation"] >= ends[1]["elevation"] else 1
			found["max_elevation"] = ends[best]["elevation"]
			found["tca"] = found["aos"] if best == 0 else found["los"]
		found["max_elevation"] = round(found["max_elevation"], 1)
		found["aos_azimuth"] = round(look(satellite, lat, lon, alt_m, found["aos"])["azimuth"])
		found["los_azimuth"] = round(look(satellite, lat, lon, alt_m, found["los"])["azimuth"])
		found["duration"] = round(found["los"] - found["aos"])
	return passes

def limit_to_distance(satellite, lat, lon, alt_m, start, end, max_distance_miles, step=5):
	"""Shrink a time window to the part where the satellite is within a distance of the station.

	Uses the original StarStream distance calculation. Returns (start, end) or None.
	"""
	inside = []
	moment = start
	while moment <= end:
		point = subpoint(satellite, moment)
		distance_km, _ = get_distance_and_elevation_angle([lat, lon], [point["lat"], point["lon"], point["alt_km"]], alt_m)
		if distance_km / KM_PER_MILE <= max_distance_miles:
			inside.append(moment)
		moment += step
	if not inside:
		return None
	return inside[0], min(inside[-1] + step, end)
