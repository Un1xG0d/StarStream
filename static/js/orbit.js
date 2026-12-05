/* Satellite positions in the browser.

   The server sends each satellite's orbital elements (the "OMM" record from
   CelesTrak). satellite.js runs the standard SGP4 model on them, so the map can
   show where every satellite is right now without asking the server or any
   outside service. The server uses the same elements for pass predictions. */

const Orbit = (() => {
	"use strict";

	const DEGREES = 180 / Math.PI;
	const EARTH_RADIUS_KM = 6371;

	// Turn the orbital elements into satellite.js's working format (a "satrec").
	function prepare(entry) {
		try {
			entry.satrec = satellite.json2satrec(entry.omm);
			if (!entry.satrec || entry.satrec.error) entry.satrec = null;
		} catch (error) {
			entry.satrec = null;
		}
		// satrec.no is the orbital speed in radians per minute; one orbit is 2π radians.
		entry.periodMinutes = entry.satrec ? (2 * Math.PI) / entry.satrec.no : null;
		return entry;
	}

	function wrapLongitude(degrees) {
		return ((degrees + 540) % 360) - 180;
	}

	// Where a satellite is at `date`: the point on the ground below it, its height and speed.
	function position(entry, date) {
		if (!entry.satrec) return null;
		let result;
		try {
			result = satellite.propagate(entry.satrec, date);
		} catch (error) {
			return null;
		}
		if (!result || !result.position || typeof result.position.x !== "number" || isNaN(result.position.x)) return null;
		const gmst = satellite.gstime(date);
		const ground = satellite.eciToGeodetic(result.position, gmst);
		const velocity = result.velocity;
		return {
			lat: ground.latitude * DEGREES,
			lon: wrapLongitude(ground.longitude * DEGREES),
			alt_km: ground.height,
			speed_km_s: velocity ? Math.hypot(velocity.x, velocity.y, velocity.z) : null,
			eci: result.position,
			gmst,
		};
	}

	// Where to point an antenna: compass direction (azimuth), height above the horizon (elevation), distance.
	function look(found, observer) {
		const place = {
			latitude: observer.lat / DEGREES,
			longitude: observer.lon / DEGREES,
			height: (observer.alt_m || 0) / 1000,
		};
		const angles = satellite.ecfToLookAngles(place, satellite.eciToEcf(found.eci, found.gmst));
		return { azimuth: (angles.azimuth * DEGREES + 360) % 360, elevation: angles.elevation * DEGREES, range_km: angles.rangeSat };
	}

	// Split a path into pieces wherever it jumps across the ±180° line, so the map does not draw a line across the world.
	function splitAtDateLine(points) {
		const pieces = [];
		let piece = [];
		for (const point of points) {
			if (piece.length && Math.abs(point[1] - piece[piece.length - 1][1]) > 180) {
				pieces.push(piece);
				piece = [];
			}
			piece.push(point);
		}
		if (piece.length) pieces.push(piece);
		return pieces;
	}

	// The ground track between two moments, as pieces of [lat, lon] points.
	function track(entry, fromDate, toDate, stepSeconds) {
		const points = [];
		for (let time = fromDate.getTime(); time <= toDate.getTime(); time += stepSeconds * 1000) {
			const found = position(entry, new Date(time));
			if (found) points.push([found.lat, found.lon]);
		}
		return splitAtDateLine(points);
	}

	// The edge of the area on the ground from which the satellite is above the horizon.
	function footprint(found) {
		if (found.alt_km <= 0) return [];
		const radius = Math.acos(EARTH_RADIUS_KM / (EARTH_RADIUS_KM + found.alt_km)); // angle at the Earth's centre
		const lat = found.lat / DEGREES;
		const lon = found.lon / DEGREES;
		const points = [];
		for (let step = 0; step <= 72; step++) {
			const bearing = (step * 5) / DEGREES;
			const pointLat = Math.asin(Math.sin(lat) * Math.cos(radius) + Math.cos(lat) * Math.sin(radius) * Math.cos(bearing));
			const pointLon = lon + Math.atan2(Math.sin(bearing) * Math.sin(radius) * Math.cos(lat), Math.cos(radius) - Math.sin(lat) * Math.sin(pointLat));
			points.push([pointLat * DEGREES, wrapLongitude(pointLon * DEGREES)]);
		}
		return splitAtDateLine(points);
	}

	const COLORS = { stations: "#facc15", weather: "#38bdf8", amateur: "#34d399", science: "#a78bfa", earth: "#fb923c", other: "#94a3b8", profiles: "#f87171" };

	return { prepare, position, look, track, footprint, COLORS };
})();
