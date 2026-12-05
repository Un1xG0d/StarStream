/* Satellites: the searchable catalog and the detail view of one satellite. */

(() => {
	"use strict";
	const { h, api, icon, badge, notice, replace } = SS;

	const PAGE_SIZE = 60;
	const state = {
		satellites: [],
		byNorad: new Map(),
		categories: {},
		category: "",       // "" shows every category
		above: false,       // only satellites above the horizon right now
		downlinks: false,   // only satellites with known downlink frequencies
		query: "",
		limit: PAGE_SIZE,
		open: null,         // the detail sheet that is open, if any
	};

	function observer() {
		const location = SS.status && SS.status.station.location;
		return location && location.lat !== null ? location : null;
	}

	// Work out where every satellite is, and how high it stands above the station's horizon.
	function updatePositions() {
		const date = new Date(SS.now() * 1000);
		const place = observer();
		for (const entry of state.satellites) {
			entry.now = Orbit.position(entry, date);
			entry.look = entry.now && place ? Orbit.look(entry.now, place) : null;
		}
	}

	function matches(entry) {
		if (state.category && entry.category !== state.category) return false;
		if (state.above && !(entry.look && entry.look.elevation > 0)) return false;
		if (state.downlinks && !entry.transmitters) return false;
		if (state.query) {
			const text = state.query.toLowerCase();
			return entry.name.toLowerCase().includes(text) || String(entry.norad).includes(text) || entry.docked.some((name) => name.toLowerCase().includes(text));
		}
		return true;
	}

	function renderFilters() {
		const chip = (label, pressed, action, color) => h("button", { class: "chip", type: "button", "aria-pressed": String(pressed), onclick: () => { action(); state.limit = PAGE_SIZE; renderFilters(); renderList(); } },
			color ? h("span", { class: "dot", style: "background:" + color }) : null, label);
		const counts = {};
		for (const entry of state.satellites) counts[entry.category] = (counts[entry.category] || 0) + 1;
		replace(document.getElementById("sat-filters"),
			chip("Above horizon", state.above, () => { state.above = !state.above; }),
			chip("Known downlinks", state.downlinks, () => { state.downlinks = !state.downlinks; }),
			chip("All", state.category === "", () => { state.category = ""; }),
			Object.entries(state.categories).filter(([name]) => counts[name]).map(([name, label]) =>
				chip(label, state.category === name, () => { state.category = state.category === name ? "" : name; }, Orbit.COLORS[name])));
	}

	function renderList() {
		const list = document.getElementById("sat-list");
		if (!state.satellites.length) {
			replace(list, SS.empty("satellite", "No orbital data has been downloaded yet. It is fetched automatically when the Raspberry Pi is online."));
			return;
		}
		let found = state.satellites.filter(matches);
		// Above-horizon view: highest first. Otherwise recording targets first, then by name.
		if (state.above) found.sort((a, b) => b.look.elevation - a.look.elevation);
		else found.sort((a, b) => (b.profile - a.profile) || a.name.localeCompare(b.name));
		document.getElementById("sat-count").textContent = `${found.length} of ${state.satellites.length}`;
		if (!found.length) {
			replace(list, SS.empty("search", state.above && !observer() ? "The station location is not known yet, so StarStream cannot tell what is overhead." : "No satellites match."));
			return;
		}
		replace(list, h("div", { class: "list" }, found.slice(0, state.limit).map((entry) =>
			h("button", { class: "item", type: "button", onclick: () => openDetail(entry.norad) },
				h("span", { class: "dot", style: "background:" + (Orbit.COLORS[entry.category] || Orbit.COLORS.other) }),
				h("div", { class: "grow" },
					h("div", { class: "title truncate" }, entry.name),
					h("div", { class: "sub truncate" }, `NORAD ${entry.norad} · ${state.categories[entry.category] || entry.category}` + (entry.transmitters ? ` · ${entry.transmitters} downlink${entry.transmitters === 1 ? "" : "s"}` : ""))),
				entry.profile ? badge("Profile", "accent") : null,
				entry.look && entry.look.elevation > 0 ? badge(`${Math.round(entry.look.elevation)}° up`, "good") : null,
				icon("chevron", "icon-sm muted")))),
			found.length > state.limit ? h("button", { class: "btn btn-ghost btn-block", type: "button", onclick: () => { state.limit += PAGE_SIZE; renderList(); } }, `Show more (${found.length - state.limit} left)`) : null);
	}

	/* ---- Detail sheet ---------------------------------------------------- */

	function profileLink(entry, transmitter) {
		const parameters = new URLSearchParams({ new: "1", norad: entry.norad, name: entry.name });
		if (transmitter) {
			parameters.set("freq", transmitter.downlink_mhz);
			parameters.set("label", transmitter.description);
			parameters.set("mode", transmitter.mode);
		}
		return "/radio?" + parameters;
	}

	async function openDetail(norad) {
		const entry = state.byNorad.get(norad);
		if (!entry) return;
		const view = SS.sheet(entry.name, { onClose: () => { state.open = null; history.replaceState(null, "", "/satellites"); } });
		history.replaceState(null, "", "/satellites?sat=" + norad);
		const live = {};
		for (const name of ["lat", "lon", "alt", "el", "az", "range"]) live[name] = h("div", { class: "value" }, "—");
		const visible = h("span", {});
		const rest = h("div", {}, h("div", { class: "empty" }, "Loading passes and frequencies…"));
		replace(view.body,
			h("div", { class: "row-wrap", style: "margin-bottom:12px" },
				badge(state.categories[entry.category] || entry.category), h("span", { class: "muted small" }, `NORAD ${entry.norad}` + (entry.intl_id ? ` · ${entry.intl_id}` : "")), visible),
			h("div", { class: "stats" },
				h("div", { class: "stat" }, live.lat, h("div", { class: "name" }, "Latitude")),
				h("div", { class: "stat" }, live.lon, h("div", { class: "name" }, "Longitude")),
				h("div", { class: "stat" }, live.alt, h("div", { class: "name" }, "Altitude")),
				h("div", { class: "stat" }, live.el, h("div", { class: "name" }, "Elevation")),
				h("div", { class: "stat" }, live.az, h("div", { class: "name" }, "Direction")),
				h("div", { class: "stat" }, live.range, h("div", { class: "name" }, "Distance"))),
			h("div", { class: "row-wrap", style: "margin:12px 0" },
				h("a", { class: "btn btn-small", href: "/?sat=" + entry.norad }, icon("globe", "icon-sm"), "Show on map"),
				h("a", { class: "btn btn-small", href: profileLink(entry) }, icon("plus", "icon-sm"), "New recording profile")),
			rest);
		state.open = {
			update() {
				const date = new Date(SS.now() * 1000);
				const found = Orbit.position(entry, date);
				if (!found) return;
				live.lat.textContent = Math.abs(found.lat).toFixed(2) + "° " + (found.lat >= 0 ? "N" : "S");
				live.lon.textContent = Math.abs(found.lon).toFixed(2) + "° " + (found.lon >= 0 ? "E" : "W");
				live.alt.textContent = Math.round(found.alt_km).toLocaleString() + " km";
				const place = observer();
				if (!place) return;
				const angles = Orbit.look(found, place);
				live.el.textContent = angles.elevation.toFixed(1) + "°";
				live.az.textContent = Math.round(angles.azimuth) + "° " + SS.direction(angles.azimuth);
				live.range.textContent = Math.round(angles.range_km).toLocaleString() + " km";
				replace(visible, angles.elevation > 0 ? badge("Above horizon", "good") : null);
			},
		};
		state.open.update();

		let detail;
		try {
			detail = await api("GET", "/api/satellites/" + norad);
		} catch (error) {
			replace(rest, notice("bad", error.message));
			return;
		}
		const now = SS.now();
		const stale = detail.element_age_days !== null && detail.element_age_days > 3;
		replace(rest,
			detail.profiles.length ? h("section", {}, h("h3", {}, "Recording profiles"), h("div", { class: "list" }, detail.profiles.map((profile) =>
				h("div", { class: "item", style: "padding-left:0;padding-right:0" },
					h("div", { class: "grow" }, h("div", { class: "title truncate" }, profile.name),
						h("div", { class: "sub" }, `${SS.megahertz(profile.frequency_mhz)} · ${profile.enabled ? "records automatically" : "switched off"}`)),
					h("button", { class: "btn btn-small btn-record", type: "button", onclick: (event) => SS.busy(event.currentTarget, () => SS.recordNow({ profile_id: profile.id })) }, icon("record", "icon-sm"), "Record"))))) : null,
			h("section", {}, h("h3", {}, "Passes over the station"),
				!detail.location_known ? notice("warn", "The station location is not known yet, so passes cannot be predicted.")
					: (detail.passes.length ? h("div", { class: "list" }, detail.passes.map((pass) => {
						const [when, how] = SS.passLines(pass, now);
						const [qualityLabel, qualityKind] = SS.QUALITY[pass.quality];
						return h("div", { class: "item", style: "padding-left:0;padding-right:0" },
							h("div", { class: "grow" }, h("div", { class: "title" }, when), h("div", { class: "sub" }, how + " · " + SS.utc(pass.aos))),
							badge(qualityLabel, qualityKind));
					})) : h("p", { class: "muted" }, "No passes above the minimum elevation in the next two days."))),
			h("section", {}, h("h3", {}, "Known downlinks"),
				detail.transmitters.length ? h("div", { class: "list" }, detail.transmitters.map((transmitter) =>
					h("div", { class: "item", style: "padding-left:0;padding-right:0" },
						h("div", { class: "grow" },
							h("div", { class: "title" }, SS.megahertz(transmitter.downlink_mhz), transmitter.mode ? " · " + transmitter.mode : ""),
							h("div", { class: "sub break" }, transmitter.description + (transmitter.baud ? ` · ${transmitter.baud} baud` : "")),
							(!transmitter.alive || transmitter.unconfirmed) ? h("div", { class: "sub" }, !transmitter.alive ? "Reported inactive" : "Unconfirmed") : null),
						transmitter.downlink_mhz >= 24 && transmitter.downlink_mhz <= 1766
							? h("a", { class: "btn btn-small", href: profileLink(entry, transmitter) }, "Use")
							: h("span", { class: "muted small nowrap" }, "Out of range"))))
					: h("p", { class: "muted" }, "No downlink frequencies are listed for this satellite."),
				detail.transmitters.length ? h("p", { class: "muted small", style: "margin-top:8px" }, "Frequencies from the SatNOGS database (CC BY-SA). StarStream only receives; it never transmits.") : null),
			h("section", {}, h("h3", {}, "Orbital data"), SS.kv([
				["Elements from", detail.epoch ? detail.epoch.replace("T", " ").slice(0, 16) + " UTC" : "—"],
				["Age", detail.element_age_days === null ? "—" : (stale ? badge(detail.element_age_days.toFixed(1) + " days", "warn") : detail.element_age_days.toFixed(1) + " days")],
				entry.periodMinutes ? ["Orbit period", entry.periodMinutes.toFixed(1) + " min"] : null,
				detail.docked.length ? ["Docked", detail.docked.join(", ")] : null,
			])));
	}

	/* ---- Start-up ------------------------------------------------------------ */

	async function load() {
		const data = await api("GET", "/api/catalog");
		state.categories = data.categories;
		state.satellites = data.satellites.map(Orbit.prepare);
		state.byNorad = new Map(state.satellites.map((entry) => [entry.norad, entry]));
		updatePositions();
		renderFilters();
		renderList();
		const summary = data.summary;
		replace(document.getElementById("sat-alerts"),
			summary.stale ? notice("warn", `Orbital data is ${Math.round(summary.age_days)} days old. Positions and pass times are less accurate until it can be updated.`) : null,
			summary.errors.map((message) => notice("warn", message)));
		document.getElementById("sat-credit").textContent = summary.fetched ? `Orbits from CelesTrak, updated ${SS.relative(summary.fetched)}. Frequencies from SatNOGS DB.` : "";
		const wanted = Number(new URLSearchParams(location.search).get("sat"));
		if (wanted) openDetail(wanted);
	}

	let searchTimer = null;
	document.getElementById("sat-search").addEventListener("input", (event) => {
		clearTimeout(searchTimer);
		searchTimer = setTimeout(() => { state.query = event.target.value.trim(); state.limit = PAGE_SIZE; renderList(); }, 150);
	});

	let positionsReady = false;
	SS.onStatus(() => {
		// The first status tells us where the station is; elevations can be shown from then on.
		if (!positionsReady && state.satellites.length) { positionsReady = true; updatePositions(); renderList(); }
	});

	setInterval(() => {
		if (document.hidden) return;
		if (state.open) state.open.update();
	}, 1000);
	setInterval(() => {
		if (document.hidden || state.open || !state.satellites.length) return;
		updatePositions();
		renderList();
	}, 10000);

	load().then(() => { if (SS.status) { positionsReady = true; updatePositions(); renderList(); } }).catch(SS.fail);
})();
