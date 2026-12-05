/* Settings: station preferences, password, remote access, system health and logs. */

(() => {
	"use strict";
	const { h, api, badge, notice, replace, field, toggle, select } = SS;

	const form = document.getElementById("settings-form");
	const saveBar = document.getElementById("save-bar");
	let loaded = null; // the reply of GET /api/settings

	// Text for every setting, keyed by its path in the settings file.
	const TEXT = {
		"station.name": ["Station name", "Shown at the top of the page and in emails, for example your call sign."],
		"station.location_mode": ["Where is the station?", "", { auto: "Use the GPS receiver", manual: "Use the coordinates below" }],
		"station.manual_lat": ["Latitude (°)", "North is positive, for example 42.3601."],
		"station.manual_lon": ["Longitude (°)", "East is positive; the Americas are negative, for example -71.0589."],
		"station.manual_alt_m": ["Height above sea level (m)", ""],
		"sdr.device_index": ["Receiver number", "0 unless more than one RTL-SDR is plugged in."],
		"sdr.gain": ["Gain", "\"auto\", or a number of dB such as 38.6. Profiles can override it."],
		"sdr.ppm": ["Frequency correction (ppm)", "0 for receivers with a TCXO, such as the RTL-SDR Blog V3 and V4."],
		"sdr.bias_tee": ["Power an antenna amplifier (bias tee)", "Only switch on if an LNA is connected that needs power through the antenna cable."],
		"tracking.catalog_refresh_hours": ["Update orbital data every (hours)", "CelesTrak asks for no more than one download every two hours."],
		"tracking.transmitter_refresh_days": ["Update frequency lists every (days)", ""],
		"tracking.pass_min_elevation": ["Show passes above (°)", "Passes lower than this are left out of pass lists. Each recording profile has its own limit."],
		"tracking.lookahead_hours": ["Plan ahead (hours)", ""],
		"recording.keep_wav": ["Keep WAV files", "WAV files are large (about 6 MB per minute). The MP3 is always kept."],
		"recording.retention_days": ["Delete recordings after (days)", "0 keeps them until you delete them."],
		"recording.min_free_mb": ["Stop recording below (MB free)", "Protects the SD card from filling up."],
		"weather.satdump_path": ["SatDump program", ""],
		"weather.keep_raw_frames": ["Keep SatDump's raw data files", "Only needed for reprocessing with SatDump by hand. They are large."],
		"weather.image_retention_days": ["Delete weather images after (days)", "0 keeps them until you delete them."],
		"sstv.discover_events": ["Look for SSTV event announcements", "Reads the ARISS website when the Pi is online."],
		"sstv.events_refresh_hours": ["Check every (hours)", ""],
		"sstv.auto_record": ["Record announced events automatically", "Each event can also be switched on or off on the SSTV Events page."],
		"sstv.decoder_command": ["External SSTV decoder", ""],
		"notifications.startup_email": ["Email me when StarStream starts", "Sent once per start-up on a phone hotspot (Wi-Fi name containing phone or hotspot), with the dashboard address and a short status report. Skipped on a normal home network."],
	};

	/* ---- Building the form from the schema ------------------------------- */

	function get(object, path) {
		return path.split(".").reduce((value, key) => (value === undefined || value === null ? undefined : value[key]), object);
	}

	function isLeaf(node) {
		return typeof node.type === "string";
	}

	function control(path, spec, value) {
		const [label, hint, choices] = TEXT[path] || [path, ""];
		if (spec.local_only) {
			return h("div", { class: "field" }, h("div", { class: "label" }, label), h("code", { class: "break" }, value || "Built-in decoder"),
				h("div", { class: "hint" }, "Can only be changed in data/settings.json on the Raspberry Pi."));
		}
		if (spec.type === "bool") return toggle(label, { name: path, checked: Boolean(value) }, hint);
		if (spec.type === "choice") return field(label, select({ name: path }, spec.choices.map((choice) => [choice, (choices && choices[choice]) || choice]), value), hint);
		if (spec.type === "int" || spec.type === "float") {
			return field(label, h("input", { name: path, type: "number", inputMode: spec.type === "int" && !(spec.min < 0) ? "numeric" : "text", step: spec.type === "int" ? "1" : "any",
				min: spec.min, max: spec.max, value: value === null || value === undefined ? "" : String(value) }), hint);
		}
		return field(label, h("input", { name: path, type: "text", value: value === null || value === undefined ? "" : String(value), maxLength: spec.max || 200, autocapitalize: "off", autocomplete: "off" }), hint);
	}

	function renderForm() {
		for (const holder of form.querySelectorAll("[data-group]")) {
			const group = holder.dataset.group;
			const schema = get(loaded.schema, group);
			const switches = [];
			const inputs = [];
			for (const [key, spec] of Object.entries(schema)) {
				if (!isLeaf(spec)) continue;
				const path = `${group}.${key}`;
				let element;
				if (group === "tracking.categories") element = toggle(loaded.categories[key] || key, { name: path, checked: get(loaded.settings, path) }, countNote(key));
				else element = control(path, spec, get(loaded.settings, path));
				(spec.type === "bool" ? switches : inputs).push(element);
			}
			replace(holder, inputs.length ? h("div", { class: "fields" }, inputs) : null, switches);
		}
		syncLocationMode();
		updateDirty();
	}

	function countNote(category) {
		const info = loaded.catalog.categories[category];
		return info && info.count ? `${info.count} satellites` : "";
	}

	// The manual coordinates only matter in manual mode; dim them otherwise.
	function syncLocationMode() {
		const manual = form.elements["station.location_mode"].value === "manual";
		for (const name of ["station.manual_lat", "station.manual_lon", "station.manual_alt_m"]) {
			form.elements[name].closest(".field").style.opacity = manual ? "" : "0.55";
		}
	}

	// The value of one input in the type the server expects.
	function read(element) {
		if (element.type === "checkbox") return element.checked;
		return element.value.trim();
	}

	function same(typed, stored) {
		if (typeof typed === "boolean") return typed === Boolean(stored);
		if (stored === null || stored === undefined) return typed === "";
		if (typeof stored === "number") return typed !== "" && Number(typed) === stored;
		return typed === String(stored);
	}

	// A nested object holding only the settings that were changed, e.g. {station: {name: "KC1THB"}}.
	function changes() {
		const patch = {};
		let count = 0;
		for (const element of form.elements) {
			if (!element.name || !element.name.includes(".")) continue;
			const typed = read(element);
			if (same(typed, get(loaded.settings, element.name))) continue;
			const keys = element.name.split(".");
			let target = patch;
			for (const key of keys.slice(0, -1)) target = target[key] = target[key] || {};
			target[keys[keys.length - 1]] = typed;
			count += 1;
		}
		return { patch, count };
	}

	function updateDirty() {
		saveBar.hidden = !loaded || changes().count === 0;
	}

	form.addEventListener("input", () => { syncLocationMode(); updateDirty(); });
	form.addEventListener("submit", (event) => {
		event.preventDefault();
		const { patch, count } = changes();
		if (!count) return;
		SS.debug("saving settings", patch);
		SS.showErrors(form, {});
		SS.busy(document.getElementById("settings-save"), async () => {
			try {
				await api("PUT", "/api/settings", patch);
			} catch (error) {
				if (error.data && error.data.errors) SS.showErrors(form, error.data.errors);
				throw error;
			}
			SS.toast("Settings saved.", "good");
			await load();
			SS.refreshStatus();
		}).catch(() => {});
	});
	document.getElementById("settings-discard").addEventListener("click", () => { SS.showErrors(form, {}); renderForm(); });

	// Warn before leaving the page with unsaved changes.
	window.addEventListener("beforeunload", (event) => { if (!saveBar.hidden) event.preventDefault(); });

	document.getElementById("use-gps").addEventListener("click", () => {
		const location = SS.status.station.location;
		form.elements["station.manual_lat"].value = location.lat.toFixed(5);
		form.elements["station.manual_lon"].value = location.lon.toFixed(5);
		form.elements["station.manual_alt_m"].value = Math.round(location.alt_m || 0);
		updateDirty();
		SS.toast("Filled in. Choose \"Use the coordinates below\" and save to keep this position.");
	});

	/* ---- Parts that follow the live status ---------------------------------- */

	function renderStatus(status) {
		const station = status.station;
		const location = station.location;
		const fixLabels = { "3d": "GPS has a 3D fix", "2d": "GPS has a 2D fix", cached: "GPS is using the last good fix", searching: "GPS is searching for satellites", no_device: "No GPS receiver detected", unavailable: "The GPS service (gpsd) is not reachable" };
		replace(document.getElementById("station-now"),
			h("div", {}, "Now using: ", h("strong", { style: "color:var(--text)" }, SS.LOCATION_SOURCES[location.source]),
				location.lat !== null ? ` (${location.lat.toFixed(4)}, ${location.lon.toFixed(4)})` : "",
				location.source === "gps_cached" && location.time ? `, fix from ${SS.relative(location.time, status.time)}` : ""),
			h("div", {}, fixLabels[station.fix] || station.fix, station.satellites_used !== null && station.satellites_used !== undefined ? ` · ${station.satellites_used} satellites used` : ""));
		document.getElementById("use-gps").hidden = !(location.lat !== null && (location.source === "gps" || location.source === "gps_cached"));

		replace(document.getElementById("sdr-now"), status.sdr.detected === null ? "Receiver detection is only available on the Raspberry Pi."
			: (status.sdr.detected ? "Connected: " + status.sdr.devices.map((device) => [device.manufacturer, device.product, device.serial && "#" + device.serial].filter(Boolean).join(" ")).join(", ")
				: h("span", { style: "color:var(--bad)" }, "No RTL-SDR receiver is connected.")));

		renderRemote(status);
		renderSystem(status);
	}

	function renderRemote(status) {
		const tunnel = status.tunnel;
		const labels = { online: ["Online", "good"], waiting: ["Connecting", "warn"], blocked: ["Disabled", "warn"], error: ["Error", "bad"], stopped: ["Not running", "warn"], not_configured: ["Off", ""] };
		const [label, kind] = labels[tunnel.status] || [tunnel.status, ""];
		const parts = [SS.kv([
			["ngrok tunnel", badge(label, kind)],
			tunnel.url && ["Address", h("span", { class: "row", style: "justify-content:flex-end" }, h("a", { class: "break", href: tunnel.url }, tunnel.url.replace("https://", "")),
				h("button", { class: "btn btn-small btn-icon", type: "button", "aria-label": "Copy address", onclick: () => SS.copyText(tunnel.url) }, SS.icon("copy", "icon-sm")))],
			tunnel.since && tunnel.status === "online" && ["Online since", SS.dateTime(tunnel.since)],
			["On your home network", h("span", { class: "break" }, status.system.local_url)],
		])];
		if (tunnel.error) parts.push(h("div", { style: "margin-top:10px" }, notice(tunnel.status === "error" ? "bad" : "warn", tunnel.error)));
		if (tunnel.status === "not_configured") {
			parts.push(h("p", { class: "small muted", style: "margin-top:10px" }, "To reach StarStream from a phone hotspot, add your ngrok token as NGROK_AUTHTOKEN in the .env file on the Raspberry Pi, then run ", h("code", {}, "make restart"), ". The token is never shown here."));
		} else {
			parts.push(h("p", { class: "small muted", style: "margin-top:10px" }, "The tunnel and start-up email only run when the Pi is on a phone hotspot (Wi-Fi name containing \"phone\" or \"hotspot\"). On a home network, use the local address above. Everyone who opens the dashboard must sign in with the password."));
		}
		replace(document.getElementById("remote-body"), parts);
	}

	function renderSystem(status) {
		const system = status.system;
		const tools = status.sdr.tools;
		const toolNames = { rtl_fm: "rtl_fm (receiver)", sox: "SoX (audio)", multimon_ng: "multimon-ng (packets)", satdump: "SatDump (weather)", noaa_apt: "noaa-apt (old NOAA recordings)" };
		replace(document.getElementById("system-body"),
			status.warnings.map((warning) => notice("warn", warning)),
			h("div", { class: "stats", style: "margin:10px 0" },
				SS.stat(system.cpu_temp_c === null ? "—" : system.cpu_temp_c.toFixed(0) + " °C", "CPU temp"),
				SS.stat(system.cpu_percent === null ? (system.load_1m === null ? "—" : system.load_1m) : system.cpu_percent.toFixed(0) + " %", system.cpu_percent === null ? "Load" : "CPU"),
				SS.stat(system.memory ? Math.round(100 * system.memory.used_mb / system.memory.total_mb) + " %" : "—", "Memory"),
				SS.stat(system.disk ? SS.megabytes(system.disk.free_mb) : "—", "Disk free"),
				SS.stat(system.uptime_s === null ? "—" : SS.duration(system.uptime_s), "Uptime")),
			SS.kv([
				["Computer", system.hostname],
				["Internet", status.internet ? badge("Connected", "good") : badge("Offline", "warn")],
				["Receiver", status.current ? badge("Recording", "bad") : (status.sdr.detected === false ? badge("Not connected", "bad") : (status.sdr.detected ? badge("Ready", "good") : "Unknown on this system"))],
				["Services", status.services ? h("span", { class: "row-wrap", style: "justify-content:flex-end" }, Object.entries(status.services).map(([name, state]) =>
					badge((name === "starstream" ? "app" : name.replace("starstream-", "")) + ": " + state, state === "active" ? "good" : "warn"))) : "Not managed by systemd here"],
				["Programs", h("span", { class: "row-wrap", style: "justify-content:flex-end" }, Object.entries(toolNames).map(([key, name]) => badge(name, tools[key] ? "good" : (key === "noaa_apt" ? "" : "warn"))))],
			]),
			Object.entries(toolNames).some(([key]) => !tools[key] && key !== "noaa_apt")
				? h("p", { class: "small muted", style: "margin-top:8px" }, "Programs shown in yellow are missing or cannot start. On the Raspberry Pi, ", h("code", {}, "make install"), " adds them and ", h("code", {}, "make doctor"), " checks the whole setup.") : null);

		replace(document.getElementById("about-version"),
			status.version.commit ? [h("dt", {}, "Version"), h("dd", {}, `${status.version.commit} (${status.version.date})`)] : null);
	}

	/* ---- Data sources and log --------------------------------------------------- */

	function renderData() {
		const summary = loaded.catalog;
		const rows = Object.values(summary.categories).map((info) => [info.label,
			h("span", {}, info.fetched ? `${info.count} satellites, updated ${SS.relative(info.fetched)}` : "Not downloaded yet", info.error ? h("div", { style: "color:var(--warn)" }, info.error) : null)]);
		rows.push(["Frequency lists", h("span", {}, summary.transmitters.fetched ? `Updated ${SS.relative(summary.transmitters.fetched)}` : "Not downloaded yet",
			summary.transmitters.error ? h("div", { style: "color:var(--warn)" }, summary.transmitters.error) : null)]);
		replace(document.getElementById("data-body"),
			summary.stale ? notice("warn", `The orbital data is ${Math.round(summary.age_days)} days old. Predictions get less accurate with age; they are refreshed when the Pi is online.`) : null,
			summary.empty ? notice("warn", "No orbital data has been downloaded yet. StarStream downloads it as soon as the Pi is online.") : null,
			h("div", { class: "small", style: "margin-top:8px" }, SS.kv(rows)));
	}

	async function loadLog() {
		const view = document.getElementById("log-view");
		try {
			const data = await api("GET", "/api/logs?lines=200");
			view.textContent = data.lines.length ? data.lines.join("\n") : "Nothing has been logged yet.";
			view.scrollTop = view.scrollHeight;
		} catch (error) {
			view.textContent = error.message;
		}
	}

	document.getElementById("log-refresh").addEventListener("click", (event) => SS.busy(event.currentTarget, loadLog).catch(() => {}));
	document.getElementById("data-refresh").addEventListener("click", (event) => SS.busy(event.currentTarget, async () => {
		const reply = await api("POST", "/api/catalog/refresh");
		SS.toast(reply.message);
		setTimeout(async () => { if (saveBar.hidden) await load(); loadLog(); }, 8000);
	}).catch(() => {}));

	/* ---- Email and password --------------------------------------------------------- */

	function renderCredentials() {
		const { gmail, openai } = loaded.credentials;
		const test = document.getElementById("test-email");
		test.hidden = !gmail;
		replace(document.getElementById("email-note"), gmail
			? h("p", { class: "small muted" }, "Email is set up. Messages go from your Gmail address to the same address. The app password is stored only in .env on the Raspberry Pi and is never shown.")
			: notice("info", "Email is not set up. Add GMAIL_ADDRESS and GMAIL_APP_PASSWORD (a Gmail app password) to the .env file on the Raspberry Pi, then run `make restart`."));
		replace(document.getElementById("transcription-note"), h("p", { class: "small muted", style: "margin-top:10px" }, openai
			? "Speech-to-text is available: an OpenAI API key is configured. Switch on \"Transcribe speech\" in a voice profile to use it."
			: "Speech-to-text is optional and currently off: no OpenAI API key is configured. Recording works without it."));
	}

	document.getElementById("test-email").addEventListener("click", (event) => SS.busy(event.currentTarget, async () => {
		const reply = await api("POST", "/api/notifications/test");
		SS.toast(reply.message, "good");
	}).catch(() => {}));

	const passwordForm = document.getElementById("password-form");
	passwordForm.addEventListener("submit", (event) => {
		event.preventDefault();
		SS.showErrors(passwordForm, {});
		SS.busy(passwordForm.querySelector("button[type=submit]"), async () => {
			let reply;
			try {
				reply = await api("POST", "/api/password", { current: passwordForm.elements.current.value, new: passwordForm.elements.new.value });
			} catch (error) {
				if (error.data && error.data.errors) SS.showErrors(passwordForm, error.data.errors);
				throw error;
			}
			// The server issued a new security token with the new session; the sign-out form needs it too.
			document.querySelector('form[action="/logout"] input[name="csrf_token"]').value = reply.csrf;
			passwordForm.reset();
			SS.toast("Password changed. Other devices have been signed out.", "good");
		}).catch(() => {});
	});

	/* ---- Start ---------------------------------------------------------------------- */

	async function load() {
		loaded = await api("GET", "/api/settings");
		renderForm();
		renderCredentials();
		renderData();
	}

	// The section chips show which part of the page you are in.
	const chips = [...document.querySelectorAll(".settings-nav .chip")];
	const sections = [...document.querySelectorAll(".settings-section")];
	const chipRow = document.querySelector(".settings-nav");
	let activeId = null;
	function markSection() {
		// The current section is the last one whose top edge has passed the sticky chip row.
		const line = chipRow.getBoundingClientRect().bottom + 24;
		let current = sections[0];
		for (const section of sections) if (section.getBoundingClientRect().top <= line) current = section;
		// At the very bottom of the page the last section may never reach the line.
		if (window.innerHeight + window.scrollY >= document.documentElement.scrollHeight - 4) current = sections[sections.length - 1];
		if (current.id === activeId) return;
		activeId = current.id;
		for (const chip of chips) {
			const active = chip.getAttribute("href") === "#" + activeId;
			chip.setAttribute("aria-pressed", String(active));
			if (active) chipRow.scrollTo({ left: chip.offsetLeft - chipRow.clientWidth / 2 + chip.offsetWidth / 2, behavior: "smooth" });
		}
	}
	let scrollQueued = false;
	window.addEventListener("scroll", () => {
		if (scrollQueued) return;
		scrollQueued = true;
		requestAnimationFrame(() => { scrollQueued = false; markSection(); });
	}, { passive: true });
	markSection();

	load().then(() => {
		SS.onStatus(renderStatus);
		// The page grew while loading; go to the section named in the address (e.g. /settings#system).
		if (location.hash.length > 1) {
			const target = document.getElementById(location.hash.slice(1));
			if (target) setTimeout(() => target.scrollIntoView(), 50);
		}
	}).catch(SS.fail);
	loadLog();
})();
