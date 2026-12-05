/* Dashboard: the live map, the selected satellite, the receiver state and upcoming passes. */

(() => {
	"use strict";
	const { h, api, icon, badge, notice, replace } = SS;

	const ISS = 25544;
	const state = {
		satellites: [],        // everything in the catalog
		byNorad: new Map(),
		categories: {},        // {name: label}
		shown: new Set(JSON.parse(localStorage.getItem("ss.categories") || '["stations","weather","amateur"]')),
		selected: Number(new URLSearchParams(location.search).get("sat")) || Number(localStorage.getItem("ss.selected")) || ISS,
		detail: null,          // server details (passes, transmitters) for the selected satellite
		follow: false,
		passes: [],
		schedule: null,
		markers: new Map(),
		tick: 0,
	};

	/* ---- Map ---------------------------------------------------------- */

	const WORLD = L.latLngBounds([[-85, -180], [85, 180]]);
	const map = L.map("map", { zoomControl: false, attributionControl: true, zoomSnap: 0.25, maxZoom: 9, maxBounds: WORLD, maxBoundsViscosity: 1, worldCopyJump: false });
	map.attributionControl.setPrefix(false);
	map.createPane("land").style.zIndex = 150;      // below the optional online map images
	map.createPane("track").style.zIndex = 410;
	const landRenderer = L.canvas({ pane: "land" });
	const dotRenderer = L.canvas({ pane: "overlayPane", tolerance: 12 }); // "tolerance" makes small dots easy to tap
	const trackLayer = L.layerGroup().addTo(map);
	let stationMarker = null;
	let selectedLabel = null;
	let tiles = null;

	function fitWorld() {
		const size = map.getSize();
		// One world is a 256 px square at zoom 0 and doubles each level. Use the larger
		// of the two axes so a tall pane is filled instead of showing empty bands.
		const zoom = Math.max(0, Math.floor(Math.max(Math.log2(size.x / 256), Math.log2(size.y / 256)) * 4) / 4);
		map.setMinZoom(zoom);
		map.setView([15, 0], zoom, { animate: false });
	}
	fitWorld();

	async function loadBasemap() {
		const [land, borders] = await Promise.all(["land", "borders"].map((name) =>
			fetch(`/static/vendor/naturalearth/${name}.geojson`).then((response) => response.json())));
		L.geoJSON(land, { pane: "land", renderer: landRenderer, interactive: false, style: { color: "#33486e", weight: 1, fillColor: "#16233b", fillOpacity: 1 } }).addTo(map);
		L.geoJSON(borders, { pane: "land", renderer: landRenderer, interactive: false, style: { color: "#263755", weight: 0.7, fill: false } }).addTo(map);
		map.attributionControl.addAttribution("Natural Earth");
	}

	function setTiles(on) {
		localStorage.setItem("ss.tiles", on ? "1" : "0");
		document.getElementById("map-tiles").setAttribute("aria-pressed", String(on));
		if (on && !tiles) {
			tiles = L.tileLayer("https://{s}.basemaps.cartocdn.com/dark_all/{z}/{x}/{y}{r}.png", {
				subdomains: "abcd", maxZoom: 9, noWrap: true, bounds: WORLD,
				attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> &copy; <a href="https://carto.com/attributions">CARTO</a>',
			});
		}
		if (tiles) on ? tiles.addTo(map) : tiles.remove();
	}

	document.getElementById("map-tiles").addEventListener("click", () => setTiles(localStorage.getItem("ss.tiles") !== "1"));
	document.getElementById("map-home").addEventListener("click", () => { setFollow(false); fitWorld(); });
	document.getElementById("map-follow").addEventListener("click", () => setFollow(!state.follow));
	document.getElementById("map-full").addEventListener("click", (event) => {
		const wrap = document.getElementById("map-wrap");
		const full = wrap.classList.toggle("full");
		event.currentTarget.setAttribute("aria-pressed", String(full));
		setTimeout(() => { map.invalidateSize(); if (map.getZoom() <= map.getMinZoom() + 0.5) fitWorld(); }, 60);
	});
	window.addEventListener("resize", () => { map.invalidateSize(); });
	map.on("dragstart", () => setFollow(false));

	function setFollow(on) {
		state.follow = on;
		document.getElementById("map-follow").setAttribute("aria-pressed", String(on));
		if (on) {
			const entry = state.byNorad.get(state.selected);
			const found = entry && Orbit.position(entry, new Date(SS.now() * 1000));
			if (found) map.setView([found.lat, found.lon], Math.max(map.getZoom(), 3));
		}
	}

	/* ---- Satellites on the map ---------------------------------------- */

	function isShown(entry) {
		return state.shown.has(entry.category) || entry.norad === state.selected || (entry.profile && entry.category === "profiles");
	}

	function markerStyle(entry) {
		const selected = entry.norad === state.selected;
		const color = Orbit.COLORS[entry.category] || Orbit.COLORS.other;
		return { renderer: dotRenderer, radius: selected ? 7 : (entry.norad === ISS || entry.profile ? 5 : 3.5), color: selected ? "#ffffff" : "#0a101c",
			weight: selected ? 2 : 1, fillColor: color, fillOpacity: 1 };
	}

	function updateMarkers(date, onlySelected) {
		for (const entry of state.satellites) {
			const selected = entry.norad === state.selected;
			if (onlySelected && !selected) continue;
			let marker = state.markers.get(entry.norad);
			if (!isShown(entry)) {
				if (marker) { marker.remove(); state.markers.delete(entry.norad); }
				continue;
			}
			const found = Orbit.position(entry, date);
			if (!found) {
				if (marker) { marker.remove(); state.markers.delete(entry.norad); }
				continue;
			}
			entry.now = found;
			if (!marker) {
				marker = L.circleMarker([found.lat, found.lon], markerStyle(entry)).addTo(map);
				marker.on("click", () => select(entry.norad));
				state.markers.set(entry.norad, marker);
			} else {
				marker.setLatLng([found.lat, found.lon]);
			}
			if (selected) {
				marker.bringToFront();
				if (selectedLabel) selectedLabel.setLatLng([found.lat, found.lon]);
				if (state.follow) map.panTo([found.lat, found.lon], { animate: true, duration: 0.5 });
			}
		}
	}

	function drawSelection() {
		trackLayer.clearLayers();
		selectedLabel = null;
		const entry = state.byNorad.get(state.selected);
		if (!entry || !entry.satrec) return;
		const now = new Date(SS.now() * 1000);
		const found = Orbit.position(entry, now);
		if (!found) return;
		// One orbit ahead and a quarter orbit behind; slow (high) orbits are capped at a day.
		const period = Math.min(entry.periodMinutes || 95, 1440);
		const step = Math.max(20, period * 60 / 180);
		const past = Orbit.track(entry, new Date(now - period * 0.25 * 60000), now, step);
		const future = Orbit.track(entry, now, new Date(now.getTime() + period * 60000), step);
		const color = Orbit.COLORS[entry.category] || Orbit.COLORS.other;
		L.polyline(past, { pane: "track", color, weight: 1.5, opacity: 0.35, interactive: false }).addTo(trackLayer);
		L.polyline(future, { pane: "track", color, weight: 2, opacity: 0.9, dashArray: "6 6", interactive: false }).addTo(trackLayer);
		L.polyline(Orbit.footprint(found), { pane: "track", color: "#e7edf8", weight: 1, opacity: 0.45, interactive: false }).addTo(trackLayer);
		selectedLabel = L.tooltip({ permanent: true, direction: "top", offset: [0, -8], className: "sat-label", pane: "track" })
			.setLatLng([found.lat, found.lon]).setContent(document.createTextNode(entry.name)).addTo(trackLayer);
		state.trackDrawn = now.getTime();
	}

	function restyleMarkers() {
		for (const [norad, marker] of state.markers) marker.setStyle(markerStyle(state.byNorad.get(norad))).setRadius(markerStyle(state.byNorad.get(norad)).radius);
	}

	function select(norad, options) {
		if (!state.byNorad.has(norad)) return;
		state.selected = norad;
		state.detail = null;
		localStorage.setItem("ss.selected", String(norad));
		updateMarkers(new Date(SS.now() * 1000));
		restyleMarkers();
		drawSelection();
		renderSelected();
		loadDetail();
		const entry = state.byNorad.get(norad);
		if (options && options.pan && entry.now) map.panTo([entry.now.lat, entry.now.lon]);
	}

	async function loadDetail() {
		const norad = state.selected;
		try {
			const detail = await api("GET", "/api/satellites/" + norad);
			if (norad === state.selected) { state.detail = detail; renderSelected(); }
		} catch (error) {
			SS.debug("detail failed", error);
		}
	}

	/* ---- Station marker ------------------------------------------------- */

	function updateStation(status) {
		const location = status.station.location;
		if (location.lat === null) {
			if (stationMarker) { stationMarker.remove(); stationMarker = null; }
			return;
		}
		const stale = location.source !== "gps" && location.source !== "gps_cached" && location.source !== "manual";
		const markerIcon = L.divIcon({ className: "", html: `<div class="station-pin${stale ? " stale" : ""}"></div>`, iconSize: [16, 16], iconAnchor: [8, 8] });
		if (!stationMarker) {
			stationMarker = L.marker([location.lat, location.lon], { icon: markerIcon, zIndexOffset: 1000, keyboard: false }).addTo(map);
		} else {
			stationMarker.setLatLng([location.lat, location.lon]).setIcon(markerIcon);
		}
		stationMarker.bindTooltip("Station · " + SS.LOCATION_SOURCES[location.source], { className: "sat-label", direction: "top", offset: [0, -8] });
	}

	/* ---- Category chips -------------------------------------------------- */

	function renderChips() {
		const counts = {};
		for (const entry of state.satellites) counts[entry.category] = (counts[entry.category] || 0) + 1;
		replace(document.getElementById("category-chips"), Object.entries(state.categories).filter(([name]) => counts[name]).map(([name, label]) =>
			h("button", { class: "chip", type: "button", "aria-pressed": String(state.shown.has(name)), onclick: () => {
				state.shown.has(name) ? state.shown.delete(name) : state.shown.add(name);
				localStorage.setItem("ss.categories", JSON.stringify([...state.shown]));
				renderChips();
				updateMarkers(new Date(SS.now() * 1000));
			} }, h("span", { class: "dot", style: "background:" + (Orbit.COLORS[name] || Orbit.COLORS.other) }), label, h("span", { class: "count" }, counts[name]))));
	}

	/* ---- Selected satellite panel --------------------------------------- */

	const card = document.getElementById("selected-card");
	const live = {};

	function renderSelected() {
		const entry = state.byNorad.get(state.selected);
		if (!entry) {
			replace(card, SS.empty("satellite", state.satellites.length ? "Tap a satellite on the map to see where it is." : "No satellites to show yet."));
			return;
		}
		const detail = state.detail;
		const next = detail && detail.passes.length ? detail.passes[0] : null;
		for (const name of ["lat", "lon", "alt", "speed", "el", "az", "range"]) live[name] = h("div", { class: "value" }, "—");
		live.visible = h("span", {});
		const profile = detail && detail.profiles.find((item) => item.enabled) || (detail && detail.profiles[0]);
		replace(card,
			h("div", { class: "card-head" },
				h("span", { class: "dot", style: "background:" + (Orbit.COLORS[entry.category] || Orbit.COLORS.other) }),
				h("h2", { class: "truncate grow" }, entry.name), live.visible),
			h("div", { class: "muted small", style: "margin:-6px 0 10px" }, `${state.categories[entry.category] || entry.category} · NORAD ${entry.norad}` + (entry.docked.length ? ` · ${entry.docked.length} docked` : "")),
			entry.satrec ? h("div", { class: "stats" },
				h("div", { class: "stat" }, live.lat, h("div", { class: "name" }, "Latitude")),
				h("div", { class: "stat" }, live.lon, h("div", { class: "name" }, "Longitude")),
				h("div", { class: "stat" }, live.alt, h("div", { class: "name" }, "Altitude")),
				h("div", { class: "stat" }, live.speed, h("div", { class: "name" }, "Speed")),
				h("div", { class: "stat" }, live.el, h("div", { class: "name" }, "Elevation")),
				h("div", { class: "stat" }, live.az, h("div", { class: "name" }, "Direction")),
				h("div", { class: "stat" }, live.range, h("div", { class: "name" }, "Distance")))
				: notice("warn", "The orbital data for this satellite could not be used."),
			detail ? h("div", { style: "margin-top:12px" }, SS.kv([
				["Next pass", next ? (next.aos <= SS.now() ? "In progress, until " + SS.clock(next.los) : `${SS.dateTime(next.aos)} · max ${Math.round(next.max_elevation)}°`)
					: (detail.location_known ? "None in the next 2 days" : "Needs a station location")],
				["Known downlinks", detail.transmitters.length ? String(detail.transmitters.length) : "None listed"],
				detail.profiles.length ? ["Recording profile", detail.profiles.map((item) => item.name + (item.enabled ? "" : " (off)")).join(", ")] : null,
			])) : h("div", { class: "muted small", style: "margin-top:12px" }, "Loading passes…"),
			h("div", { class: "row-wrap", style: "margin-top:12px" },
				h("a", { class: "btn btn-small", href: "/satellites?sat=" + entry.norad }, "Details"),
				profile ? h("button", { class: "btn btn-small btn-record", type: "button", onclick: (event) => SS.busy(event.currentTarget, () => SS.recordNow({ profile_id: profile.id })) },
					icon("record", "icon-sm"), "Record now") : null));
		updateLive();
	}

	function updateLive() {
		const entry = state.byNorad.get(state.selected);
		if (!entry || !entry.now || !live.lat) return;
		const found = entry.now;
		live.lat.textContent = Math.abs(found.lat).toFixed(2) + "° " + (found.lat >= 0 ? "N" : "S");
		live.lon.textContent = Math.abs(found.lon).toFixed(2) + "° " + (found.lon >= 0 ? "E" : "W");
		live.alt.textContent = Math.round(found.alt_km).toLocaleString() + " km";
		live.speed.textContent = found.speed_km_s ? found.speed_km_s.toFixed(2) + " km/s" : "—";
		const location = SS.status && SS.status.station.location;
		if (location && location.lat !== null) {
			const angles = Orbit.look(found, location);
			live.el.textContent = angles.elevation.toFixed(1) + "°";
			live.az.textContent = Math.round(angles.azimuth) + "° " + SS.direction(angles.azimuth);
			live.range.textContent = Math.round(angles.range_km).toLocaleString() + " km";
			replace(live.visible, angles.elevation > 0 ? badge("Above horizon", "good") : null);
		} else {
			live.el.textContent = live.az.textContent = live.range.textContent = "—";
		}
	}

	/* ---- Receiver ("now") card ------------------------------------------- */

	const nowCard = document.getElementById("now-card");
	const nowLive = {};

	function renderNow(status) {
		const current = status.current;
		const next = status.next;
		nowLive.bar = nowLive.left = nowLive.nextIn = null;
		const rows = [];
		if (current) {
			nowLive.bar = h("div", {});
			nowLive.left = h("span", { class: "nowrap" });
			rows.push(
				h("div", { class: "card-head" }, badge("Recording", "bad"), h("h2", { class: "truncate grow" }, current.satellite || current.profile_name),
					h("button", { class: "btn btn-small btn-danger", type: "button", onclick: (event) => SS.busy(event.currentTarget, SS.stopRecording) }, icon("stop", "icon-sm"), "Stop")),
				h("div", { class: "progress rec" }, nowLive.bar),
				h("div", { class: "row small muted", style: "margin-top:6px" }, h("span", { class: "grow truncate" }, `${current.profile_name} · ${SS.megahertz(current.frequency_mhz)}`), nowLive.left));
		} else {
			rows.push(h("div", { class: "card-head" }, h("h2", { class: "grow" }, "Receiver"),
				status.sdr.detected === false ? badge("No SDR", "bad") : badge(status.processing ? "Processing" : "Idle", status.processing ? "accent" : "")));
		}
		if (status.processing) rows.push(h("div", { class: "small muted", style: "margin-top:6px" }, "Processing a recording: " + status.processing.step));
		if (next) {
			nowLive.nextIn = h("span", { class: "nowrap" });
			nowLive.nextAt = next.start;
			rows.push(h("div", { class: "row", style: "margin-top:10px" },
				h("div", { class: "grow" }, h("div", { class: "small muted" }, "Next recording"),
					h("div", { class: "truncate" }, h("strong", {}, next.satellite), " · " + next.profile_name),
					h("div", { class: "small muted" }, `${SS.dateTime(next.start)} · ${SS.utc(next.start)}` + (next.max_elevation ? ` · max ${Math.round(next.max_elevation)}°` : ""))),
				badge(nowLive.nextIn, "accent")));
		} else if (!current) {
			rows.push(h("div", { class: "small muted" }, "Nothing is scheduled. Recordings are planned from the profiles on the Radio page."));
		}
		rows.push(h("div", { style: "margin-top:10px" }, h("a", { href: "/radio", class: "small" }, "Schedule and manual recording")));
		replace(nowCard, rows);
		nowLive.current = current;
		tickNow();
	}

	function tickNow() {
		const now = SS.now();
		const current = nowLive.current;
		if (current && nowLive.bar) {
			const total = Math.max(1, current.end - current.start);
			nowLive.bar.style.width = Math.min(100, 100 * (now - current.start) / total) + "%";
			nowLive.left.textContent = SS.countdown(current.end - now) + " left";
		}
		if (nowLive.nextIn) nowLive.nextIn.textContent = nowLive.nextAt - now < 3600 ? SS.countdown(nowLive.nextAt - now) : SS.relative(nowLive.nextAt, now);
	}

	/* ---- Alerts ------------------------------------------------------------ */

	function renderAlerts(status) {
		const items = [];
		if (status.station.location.lat === null) {
			items.push(notice("warn", "No station location yet. Passes cannot be predicted until the GPS has a fix. ", h("a", { href: "/settings#station" }, "Enter coordinates manually")));
		}
		if (status.catalog.empty) {
			items.push(notice("warn", status.internet ? "Orbital data has not been downloaded yet. It is fetched automatically; this can take a minute after the first start."
				: "Orbital data has not been downloaded yet, and the Raspberry Pi has no internet connection right now."));
		} else if (status.catalog.stale) {
			items.push(notice("warn", `Orbital data is ${Math.round(status.catalog.age_days)} days old, so positions and pass times are less accurate. It updates automatically when the Pi is online.`));
		}
		if (status.sdr.detected === false) items.push(notice("bad", "No RTL-SDR receiver is connected. Recordings will fail until it is plugged in."));
		for (const warning of status.warnings) items.push(notice("warn", warning));
		replace(document.getElementById("alerts"), items.length ? h("div", { style: "margin-bottom:12px" }, items) : null);
	}

	/* ---- Upcoming passes --------------------------------------------------- */

	let showAllPasses = false;

	function willRecord(pass) {
		if (!state.schedule) return null;
		return state.schedule.jobs.find((job) => job.norad === pass.norad && job.start < pass.los && job.end > pass.aos) || null;
	}

	function renderPasses() {
		const list = document.getElementById("passes-list");
		const now = SS.now();
		const passes = state.passes.filter((pass) => pass.los > now);
		if (!passes.length) {
			replace(list, SS.empty("clock", state.passesKnown === false ? "Passes appear here once the station location is known." : "No passes above the minimum elevation in the look-ahead period."));
			return;
		}
		const visible = showAllPasses ? passes : passes.slice(0, 6);
		replace(list, h("div", { class: "list" }, visible.map((pass) => {
			const job = willRecord(pass);
			const [qualityLabel, qualityKind] = SS.QUALITY[pass.quality];
			return h("button", { class: "item", type: "button", onclick: () => { select(pass.norad, { pan: true }); window.scrollTo({ top: 0, behavior: "smooth" }); } },
				h("span", { class: "dot", style: "background:" + (Orbit.COLORS[pass.category] || Orbit.COLORS.other) }),
				h("div", { class: "grow" },
					h("div", { class: "title truncate" }, pass.satellite),
					h("div", { class: "sub" }, pass.aos <= now ? "In progress until " + SS.clock(pass.los) : `${SS.day(pass.aos)} ${SS.clock(pass.aos)} – ${SS.clock(pass.los)}`),
					h("div", { class: "sub" }, `Max ${Math.round(pass.max_elevation)}° · ${SS.direction(pass.aos_azimuth)} → ${SS.direction(pass.los_azimuth)} · ${SS.duration(pass.duration)}`)),
				h("div", { class: "stack", style: "gap:4px;align-items:flex-end" },
					job ? badge([icon("record", "icon-sm"), "Will record"], "bad") : null,
					badge(qualityLabel, qualityKind)));
		})), passes.length > visible.length ? h("button", { class: "btn btn-ghost btn-block", type: "button", onclick: () => { showAllPasses = true; renderPasses(); } }, `Show all ${passes.length}`) : null);
	}

	async function loadPasses() {
		try {
			const [passes, schedule] = await Promise.all([api("GET", "/api/passes"), api("GET", "/api/schedule")]);
			state.passes = passes.passes;
			state.passesKnown = passes.location_known;
			state.schedule = schedule;
			document.getElementById("passes-note").textContent = passes.location_known ? `above ${passes.min_elevation}°` : "";
			renderPasses();
		} catch (error) {
			SS.debug("passes failed", error);
		}
	}

	/* ---- Start-up ------------------------------------------------------------ */

	async function loadCatalog() {
		const data = await api("GET", "/api/catalog");
		state.categories = data.categories;
		state.satellites = data.satellites.map(Orbit.prepare);
		state.byNorad = new Map(state.satellites.map((entry) => [entry.norad, entry]));
		state.catalogFetched = data.summary.fetched;
		for (const marker of state.markers.values()) marker.remove();
		state.markers.clear();
		if (!state.byNorad.has(state.selected)) state.selected = state.byNorad.has(ISS) ? ISS : (state.satellites[0] ? state.satellites[0].norad : 0);
		document.getElementById("data-credit").textContent = state.satellites.length
			? `${state.satellites.length} satellites · orbits from CelesTrak, updated ${SS.relative(data.summary.fetched)} · positions computed on this device` : "";
		renderChips();
		updateMarkers(new Date(SS.now() * 1000));
		drawSelection();
		renderSelected();
		if (state.selected) loadDetail();
	}

	function everySecond() {
		if (document.hidden) return;
		const date = new Date(SS.now() * 1000);
		state.tick += 1;
		document.getElementById("map-clock").textContent = SS.clockSeconds(SS.now()) + " · " + SS.utc(SS.now());
		// The selected satellite moves every second; the rest every three seconds (plenty at map scale).
		updateMarkers(date, state.tick % 3 !== 0);
		updateLive();
		tickNow();
		if (state.trackDrawn && date.getTime() - state.trackDrawn > 120000) drawSelection();
		if (state.tick % 30 === 0) renderPasses();
	}

	SS.onStatus((status) => {
		updateStation(status);
		renderNow(status);
		renderAlerts(status);
		// New orbital data arrived on the server: reload it.
		if (state.catalogFetched !== undefined && status.catalog.fetched !== state.catalogFetched) loadCatalog().catch(SS.fail);
	});

	if (localStorage.getItem("ss.tiles") === "1") setTiles(true);
	loadBasemap().catch((error) => SS.debug("basemap failed", error));
	loadCatalog().catch(SS.fail);
	loadPasses();
	setInterval(everySecond, 1000);
	setInterval(loadPasses, 5 * 60 * 1000);
})();
