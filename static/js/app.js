/* Shared code for every StarStream page: talking to the server, building page
   elements safely, formatting times, dialogs, and the status chips in the top bar.

   Debugging tip: run  localStorage.starstreamDebug = "1"  in the browser console
   and reload. Every request and status update is then printed with console.log. */

const SS = (() => {
	"use strict";

	const debugOn = localStorage.getItem("starstreamDebug") === "1";
	function debug(...parts) {
		if (debugOn) console.log("[StarStream]", ...parts);
	}

	let csrf = document.querySelector('meta[name="csrf-token"]')?.content || "";

	/* ---- Server requests ---------------------------------------------- */

	// Sends a request and returns the decoded JSON reply. On failure it throws an
	// Error whose .data holds the server's reply (for example field errors).
	async function api(method, url, body) {
		const options = { method, headers: { "Accept": "application/json" }, credentials: "same-origin" };
		if (method !== "GET") options.headers["X-CSRF-Token"] = csrf;
		if (body !== undefined) {
			options.headers["Content-Type"] = "application/json";
			options.body = JSON.stringify(body);
		}
		debug(method, url, body === undefined ? "" : body);
		let response;
		try {
			response = await fetch(url, options);
		} catch (networkError) {
			const error = new Error("StarStream cannot be reached. Check your connection.");
			error.offline = true;
			throw error;
		}
		let data = {};
		try {
			data = await response.json();
		} catch (parseError) {
			data = {};
		}
		debug(method, url, "->", response.status, data);
		if (response.status === 401 && data.login) {
			window.location.href = "/login";
			throw new Error("Signed out");
		}
		if (!response.ok) {
			const error = new Error(data.error || `The request failed (${response.status}).`);
			error.status = response.status;
			error.data = data;
			throw error;
		}
		if (data.csrf) csrf = data.csrf;
		return data;
	}

	/* ---- Building elements --------------------------------------------- */

	// h("div", {class: "card"}, "text", otherElement) creates an element. Text is
	// always inserted as text, never as HTML, so nothing received over the radio
	// (transcripts, packets) can inject markup into the page.
	function h(tag, attributes, ...children) {
		const element = document.createElement(tag);
		for (const [name, value] of Object.entries(attributes || {})) {
			if (value === null || value === undefined || value === false) continue;
			if (name === "class") element.className = value;
			else if (name === "dataset") Object.assign(element.dataset, value);
			else if (name.startsWith("on") && typeof value === "function") element.addEventListener(name.slice(2), value);
			else if (name in element && !["list", "form"].includes(name)) element[name] = value;
			else element.setAttribute(name, value === true ? "" : value);
		}
		append(element, children);
		return element;
	}

	function append(element, children) {
		for (const child of children.flat(Infinity)) {
			if (child === null || child === undefined || child === false) continue;
			element.append(child instanceof Node ? child : document.createTextNode(String(child)));
		}
	}

	function replace(element, ...children) {
		element.replaceChildren();
		append(element, children);
		return element;
	}

	const SVG = "http://www.w3.org/2000/svg";
	function icon(name, extraClass) {
		const svg = document.createElementNS(SVG, "svg");
		svg.setAttribute("class", "icon" + (extraClass ? " " + extraClass : ""));
		svg.setAttribute("aria-hidden", "true");
		const use = document.createElementNS(SVG, "use");
		use.setAttribute("href", "#i-" + name);
		svg.append(use);
		return svg;
	}

	function badge(text, kind) {
		return h("span", { class: "badge" + (kind ? " " + kind : "") }, text);
	}

	// Messages name commands between backticks, like `make install`. Show those parts as code.
	function rich(text) {
		if (typeof text !== "string" || !text.includes("`")) return text;
		return text.split("`").map((part, index) => (index % 2 ? h("code", {}, part) : part));
	}

	function notice(kind, ...content) {
		return h("div", { class: "notice " + kind }, icon(kind === "info" ? "info" : "alert"), h("div", { class: "grow" }, content.flat(Infinity).map(rich)));
	}

	function empty(iconName, text, extra) {
		return h("div", { class: "empty" }, icon(iconName), h("div", {}, text), extra || null);
	}

	/* ---- Times and numbers --------------------------------------------- */

	// Times arrive from the server as "epoch seconds" (seconds since 1970, UTC).
	// The browser converts them to the viewer's own time zone.
	const dayFormat = new Intl.DateTimeFormat(undefined, { weekday: "short", day: "numeric", month: "short" });
	const timeFormat = new Intl.DateTimeFormat(undefined, { hour: "2-digit", minute: "2-digit" });
	const secondsFormat = new Intl.DateTimeFormat(undefined, { hour: "2-digit", minute: "2-digit", second: "2-digit" });
	const utcFormat = new Intl.DateTimeFormat("en-GB", { hour: "2-digit", minute: "2-digit", timeZone: "UTC" });
	const utcDayFormat = new Intl.DateTimeFormat("en-GB", { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", timeZone: "UTC" });

	function clock(epoch) { return epoch ? timeFormat.format(new Date(epoch * 1000)) : "—"; }
	function clockSeconds(epoch) { return epoch ? secondsFormat.format(new Date(epoch * 1000)) : "—"; }
	function utc(epoch) { return epoch ? utcFormat.format(new Date(epoch * 1000)) + " UTC" : "—"; }
	function utcDay(epoch) { return epoch ? utcDayFormat.format(new Date(epoch * 1000)) + " UTC" : "—"; }

	function day(epoch) {
		if (!epoch) return "—";
		const date = new Date(epoch * 1000);
		const today = new Date();
		const tomorrow = new Date(Date.now() + 86400000);
		const yesterday = new Date(Date.now() - 86400000);
		if (date.toDateString() === today.toDateString()) return "Today";
		if (date.toDateString() === tomorrow.toDateString()) return "Tomorrow";
		if (date.toDateString() === yesterday.toDateString()) return "Yesterday";
		const text = dayFormat.format(date);
		return date.getFullYear() === today.getFullYear() ? text : text + " " + date.getFullYear();
	}

	function dateTime(epoch) { return epoch ? day(epoch) + ", " + clock(epoch) : "—"; }

	function duration(seconds) {
		if (seconds === null || seconds === undefined || isNaN(seconds)) return "—";
		seconds = Math.max(0, Math.round(seconds));
		if (seconds < 60) return seconds + " s";
		const minutes = Math.floor(seconds / 60);
		if (minutes < 60) return minutes + " min" + (seconds % 60 && minutes < 10 ? " " + (seconds % 60) + " s" : "");
		const hours = Math.floor(minutes / 60);
		if (hours < 48) return hours + " h" + (minutes % 60 ? " " + (minutes % 60) + " min" : "");
		return Math.floor(hours / 24) + " days";
	}

	function relative(epoch, now) {
		if (!epoch) return "—";
		const delta = epoch - (now || Date.now() / 1000);
		if (Math.abs(delta) < 45) return delta >= 0 ? "now" : "just now";
		return delta > 0 ? "in " + duration(delta) : duration(-delta) + " ago";
	}

	function countdown(seconds) {
		seconds = Math.max(0, Math.round(seconds));
		const hours = Math.floor(seconds / 3600);
		const minutes = Math.floor((seconds % 3600) / 60);
		const pad = (value) => String(value).padStart(2, "0");
		return (hours ? hours + ":" + pad(minutes) : minutes) + ":" + pad(seconds % 60);
	}

	function number(value, digits) {
		return value === null || value === undefined || isNaN(value) ? "—" : Number(value).toFixed(digits === undefined ? 0 : digits);
	}

	function megahertz(value) {
		return value === null || value === undefined || value === "" || isNaN(value) ? "—" : Number(value).toFixed(3) + " MHz";
	}

	function megabytes(value) {
		if (value === null || value === undefined) return "—";
		return value >= 1024 ? (value / 1024).toFixed(1) + " GB" : value + " MB";
	}

	const compass = ["N", "NE", "E", "SE", "S", "SW", "W", "NW"];
	function direction(degrees) {
		return degrees === null || degrees === undefined ? "—" : compass[Math.round(degrees / 45) % 8];
	}

	const TYPE_LABELS = { voice: "Voice", packet: "Packet", sstv: "SSTV", weather: "Weather", lrpt: "Weather", audio: "Audio" };
	const STATUS_KINDS = { complete: "good", done: "good", recording: "bad", processing: "accent", scheduled: "accent", failed: "bad", interrupted: "warn", missed: "warn", conflict: "warn" };
	const QUALITY = { good: ["Good pass", "good"], fair: ["Fair pass", "accent"], low: ["Low pass", ""] };

	// One predicted pass as two short lines of text.
	function passLines(pass, currentTime) {
		const when = pass.aos <= currentTime ? "In progress until " + clock(pass.los) : `${day(pass.aos)} ${clock(pass.aos)} – ${clock(pass.los)}`;
		const how = `Max ${Math.round(pass.max_elevation)}° · ${direction(pass.aos_azimuth)} → ${direction(pass.los_azimuth)} · ${duration(pass.duration)}`;
		return [when, how];
	}

	/* ---- Toasts and dialogs -------------------------------------------- */

	function toast(message, kind) {
		const element = h("div", { class: "toast" + (kind ? " " + kind : "") }, rich(message));
		// An open dialog covers the rest of the page, so messages are shown inside the topmost one.
		const holder = document.getElementById("toasts");
		const host = [...document.querySelectorAll("dialog[open]")].pop() || document.body;
		if (holder.parentElement !== host) host.append(holder);
		holder.append(element);
		setTimeout(() => element.remove(), kind === "bad" ? 7000 : 3500);
	}

	function fail(error) {
		if (error && error.message !== "Signed out") toast(error.message || String(error), "bad");
	}

	// Opens a dialog (a bottom sheet on phones). Returns { dialog, body, foot, close }.
	function sheet(title, options) {
		options = options || {};
		const body = h("div", { class: "sheet-body" });
		const foot = h("div", { class: "sheet-foot", hidden: true });
		const dialog = h("dialog", { "aria-label": title },
			h("div", { class: "sheet-head" }, h("h2", { class: "truncate" }, title),
				h("button", { class: "btn btn-ghost btn-icon", type: "button", "aria-label": "Close", onclick: () => dialog.close() }, icon("x"))),
			body, foot);
		document.body.append(dialog);
		dialog.addEventListener("close", () => {
			const holder = document.getElementById("toasts");
			if (dialog.contains(holder)) document.body.append(holder); // keep messages when the dialog goes away
			dialog.remove();
			if (options.onClose) options.onClose();
		});
		// Tapping the dimmed area outside the dialog closes it.
		dialog.addEventListener("click", (event) => { if (event.target === dialog) dialog.close(); });
		dialog.showModal();
		return {
			dialog, body, foot,
			close: () => dialog.close(),
			setTitle: (text) => { dialog.querySelector("h2").textContent = text; },
			buttons: (...buttons) => { foot.hidden = false; replace(foot, buttons); },
		};
	}

	function confirm(message, options) {
		options = options || {};
		return new Promise((resolve) => {
			let answer = false;
			const view = sheet(options.title || "Are you sure?", { onClose: () => resolve(answer) });
			append(view.body, [h("p", {}, message), options.detail ? h("p", { class: "muted small" }, options.detail) : null]);
			view.buttons(
				h("button", { class: "btn", type: "button", onclick: view.close }, "Cancel"),
				h("button", { class: "btn " + (options.danger ? "btn-danger" : "btn-primary"), type: "button", onclick: () => { answer = true; view.close(); } }, options.action || "Continue"));
		});
	}

	/* ---- Forms ---------------------------------------------------------- */

	function field(label, control, hint) {
		const id = control.id || "f" + Math.random().toString(36).slice(2, 9);
		control.id = id;
		return h("div", { class: "field", dataset: { field: control.name || "" } },
			h("label", { for: id }, label), control, hint ? h("div", { class: "hint" }, hint) : null, h("div", { class: "error", hidden: true }));
	}

	function toggle(label, attributes, hint) {
		const input = h("input", Object.assign({ type: "checkbox" }, attributes));
		return h("label", { class: "switch", dataset: { field: attributes.name || "" } },
			h("span", { class: "text" }, label, hint ? h("span", { class: "hint" }, hint) : null), input, h("span", { class: "track" }));
	}

	function select(attributes, choices, selected) {
		return h("select", attributes, choices.map(([value, label]) => h("option", { value, selected: String(value) === String(selected) }, label)));
	}

	// Shows the server's per-field messages next to the matching inputs.
	function showErrors(container, errors) {
		container.querySelectorAll(".field.invalid").forEach((element) => {
			element.classList.remove("invalid");
			element.querySelector(".error").hidden = true;
		});
		let first = null;
		const unplaced = [];
		for (const [name, message] of Object.entries(errors || {})) {
			const holder = container.querySelector(`.field[data-field="${CSS.escape(name)}"]`);
			if (!holder) { unplaced.push(name.replace(/[._]/g, " ") + " " + message); continue; }
			holder.classList.add("invalid");
			const text = holder.querySelector(".error");
			text.textContent = "This " + message + ".";
			text.hidden = false;
			first = first || holder;
		}
		if (first) first.scrollIntoView({ block: "center", behavior: "smooth" });
		if (unplaced.length) toast(unplaced.join("; "), "bad");
	}

	async function busy(button, action) {
		if (button.disabled) return;
		button.disabled = true;
		try {
			return await action();
		} catch (error) {
			fail(error);
			throw error;
		} finally {
			button.disabled = false;
		}
	}

	async function copyText(text) {
		try {
			await navigator.clipboard.writeText(text);
			toast("Copied.", "good");
		} catch (error) {
			window.prompt("Copy this address:", text);
		}
	}

	/* ---- Recording control ----------------------------------------------- */

	// Starts a recording now. The receiver can only do one thing at a time, so when
	// this would overlap a scheduled recording the server asks first (HTTP 409).
	async function recordNow(request) {
		try {
			await api("POST", "/api/record/manual", request);
		} catch (error) {
			if (!(error.data && error.data.conflict)) throw error;
			const job = error.data.conflict;
			const proceed = await confirm(`${job.satellite} (${job.profile_name}) is scheduled for ${clock(job.start)}. Recording now may shorten or skip it.`,
				{ title: "Scheduled recording", action: "Record anyway", danger: true });
			if (!proceed) return false;
			await api("POST", "/api/record/manual", Object.assign({}, request, { force: true }));
		}
		toast("Recording started.", "good");
		refreshStatus();
		return true;
	}

	async function stopRecording() {
		if (!await confirm("Stop the recording that is running now? What has been received so far is kept.", { action: "Stop recording", danger: true })) return false;
		await api("POST", "/api/record/stop");
		toast("Stopping the recording.");
		setTimeout(refreshStatus, 1500);
		return true;
	}

	/* ---- Station status -------------------------------------------------- */

	const STATUS_SECONDS = 15;
	let status = null;
	let statusTimer = null;
	const listeners = [];

	function onStatus(listener) {
		listeners.push(listener);
		if (status) listener(status);
	}

	async function refreshStatus() {
		clearTimeout(statusTimer);
		try {
			status = await api("GET", "/api/status");
			status.clockOffset = status.time - Date.now() / 1000; // the Pi's clock minus this device's clock
			document.body.classList.remove("offline");
			renderChips();
			listeners.forEach((listener) => listener(status));
		} catch (error) {
			if (error.offline) {
				document.body.classList.add("offline");
				setChip("chip-link", "bad", "Offline");
			}
		}
		// Stop polling while the tab is in the background to save the phone's battery.
		if (!document.hidden) statusTimer = setTimeout(refreshStatus, STATUS_SECONDS * 1000);
	}

	document.addEventListener("visibilitychange", () => { if (!document.hidden) refreshStatus(); });

	// "Now" according to the Raspberry Pi, so countdowns are right even if the phone's clock is off.
	function now() {
		return Date.now() / 1000 + (status ? status.clockOffset : 0);
	}

	function setChip(id, state, label) {
		const chip = document.getElementById(id);
		if (!chip) return;
		chip.dataset.state = state;
		chip.querySelector(".label").textContent = label;
		chip.title = label;
	}

	const LOCATION_SOURCES = { gps: "Live GPS", gps_cached: "Last GPS fix", manual: "Manual", none: "No location" };

	function gpsSummary(station) {
		const source = station.location.source;
		// A fixed station only needs an occasional fix; cached is fine (not a warning).
		if (source === "gps") return ["good", "GPS " + station.fix.toUpperCase()];
		if (source === "gps_cached" || station.fix === "cached") return ["good", "GPS"];
		if (source === "manual") return [station.fix === "3d" || station.fix === "2d" || station.fix === "cached" ? "good" : "warn", "Manual"];
		if (station.fix === "searching") return ["warn", "GPS searching"];
		if (station.fix === "no_device") return ["warn", "No GPS"];
		return ["bad", "No location"];
	}

	function sdrSummary(data) {
		if (data.current) return ["live", "Recording"];
		if (data.sdr.detected === false) return ["bad", "No SDR"];
		if (!data.sdr.owner) return ["warn", "SDR locked"];
		if (data.processing) return ["good", "Processing"];
		return [data.sdr.detected ? "good" : "", data.sdr.detected ? "SDR ready" : "SDR"];
	}

	function tunnelSummary(tunnel) {
		const map = { online: ["good", "Remote on"], waiting: ["warn", "Connecting"], blocked: ["warn", "Disabled"], error: ["bad", "Remote error"],
			stopped: ["warn", "Remote off"], not_configured: ["", "Local only"] };
		return map[tunnel.status] || ["", "Remote"];
	}

	function renderChips() {
		setChip("chip-gps", ...gpsSummary(status.station));
		setChip("chip-sdr", ...sdrSummary(status));
		setChip("chip-link", ...tunnelSummary(status.tunnel));
	}

	function kv(pairs) {
		return h("dl", { class: "kv" }, pairs.filter(Boolean).map(([name, value]) => [h("dt", {}, name), h("dd", {}, value)]));
	}

	function statusSheet() {
		if (!status) return;
		const view = sheet("Station status");
		const render = (data) => {
			const station = data.station;
			const location = station.location;
			const system = data.system;
			const tunnel = data.tunnel;
			const fixLabels = { "3d": "3D fix", "2d": "2D fix", cached: "Using last good fix", searching: "Searching for satellites", no_device: "Receiver not detected", unavailable: "gpsd not reachable" };
			replace(view.body,
				data.warnings.map((warning) => notice("warn", warning)),
				h("section", {}, h("h3", {}, "Location"), kv([
					["Source", badge(LOCATION_SOURCES[location.source], gpsSummary(station)[0])],
					location.lat !== null && ["Coordinates", `${location.lat.toFixed(4)}, ${location.lon.toFixed(4)}`],
					location.alt_m !== null && location.lat !== null && ["Altitude", Math.round(location.alt_m) + " m"],
					["GPS", fixLabels[station.fix] || station.fix],
					station.satellites_used !== null && ["GPS satellites", `${station.satellites_used} used` + (station.satellites_visible !== null ? ` of ${station.satellites_visible} in view` : "")],
					station.accuracy_m !== null && ["Accuracy", "±" + station.accuracy_m + " m"],
					location.source === "gps_cached" && location.time && ["Fix taken", relative(location.time, data.time)],
				])),
				h("section", {}, h("h3", {}, "Receiver"), kv([
					["SDR", data.sdr.detected === null ? "Unknown on this system" : (data.sdr.detected ? data.sdr.devices.map((device) => device.product).join(", ") : badge("Not detected", "bad"))],
					["State", data.current ? badge("Recording " + (data.current.satellite || "manual"), "bad") : (data.processing ? "Processing a recording" : "Idle")],
					data.current && ["Until", clockSeconds(data.current.end)],
					["Next recording", data.next ? `${data.next.satellite}, ${dateTime(data.next.start)}` : "Nothing scheduled"],
					data.queued > 0 && ["Waiting to be processed", String(data.queued)],
				])),
				h("section", {}, h("h3", {}, "Remote access"), kv([
					["Tunnel", badge(tunnelSummary(tunnel)[1], tunnelSummary(tunnel)[0])],
					tunnel.url && ["Address", h("span", { class: "row", style: "justify-content:flex-end" }, h("a", { href: tunnel.url, class: "break" }, tunnel.url.replace("https://", "")),
						h("button", { class: "btn btn-small btn-icon", type: "button", "aria-label": "Copy address", onclick: () => copyText(tunnel.url) }, icon("copy", "icon-sm")))],
					tunnel.error && ["Note", tunnel.error],
					["Internet", data.internet ? "Connected" : badge("Offline", "warn")],
				])),
				h("section", {}, h("h3", {}, "Raspberry Pi"), h("div", { class: "stats" },
					stat(system.cpu_temp_c === null ? "—" : system.cpu_temp_c.toFixed(0) + " °C", "CPU temp"),
					stat(system.cpu_percent === null ? (system.load_1m === null ? "—" : system.load_1m) : system.cpu_percent.toFixed(0) + " %", system.cpu_percent === null ? "Load" : "CPU"),
					stat(system.memory ? Math.round(100 * system.memory.used_mb / system.memory.total_mb) + " %" : "—", "Memory"),
					stat(system.disk ? megabytes(system.disk.free_mb) : "—", "Disk free"),
					stat(system.uptime_s === null ? "—" : duration(system.uptime_s), "Uptime"))),
				h("section", {}, h("h3", {}, "Data"), kv([
					["Orbital data", data.catalog.empty ? badge("Not downloaded yet", "warn") : (data.catalog.stale ? badge(`${Math.round(data.catalog.age_days)} days old`, "warn") : "Updated " + relative(data.catalog.fetched, data.time))],
					["SSTV events", data.events.active ? badge(data.events.active + " active", "event") : (data.events.upcoming ? data.events.upcoming + " upcoming" : "None announced")],
					data.services && ["Services", h("span", { class: "row-wrap", style: "justify-content:flex-end" }, Object.entries(data.services).map(([name, state]) => badge(name.replace("starstream-", "").replace("starstream", "app") + ": " + state, state === "active" ? "good" : "warn")))],
					data.version.commit && ["Version", `${data.version.commit} (${data.version.date})`],
				])),
				h("p", { class: "center" }, h("a", { href: "/settings#system" }, "System details and logs")));
		};
		render(status);
		const listener = (data) => { if (view.dialog.isConnected) render(data); };
		listeners.push(listener);
		view.dialog.addEventListener("close", () => listeners.splice(listeners.indexOf(listener), 1));
	}

	function stat(value, name) {
		return h("div", { class: "stat" }, h("div", { class: "value" }, value), h("div", { class: "name" }, name));
	}

	document.addEventListener("DOMContentLoaded", () => {
		const button = document.getElementById("status-button");
		if (button) {
			button.addEventListener("click", statusSheet);
			refreshStatus();
		}
	});

	return { api, h, append, replace, icon, badge, notice, empty, kv, stat, toast, fail, sheet, confirm, field, toggle, select, showErrors, busy, copyText,
		clock, clockSeconds, utc, utcDay, day, dateTime, duration, relative, countdown, number, megahertz, megabytes, direction,
		TYPE_LABELS, STATUS_KINDS, QUALITY, LOCATION_SOURCES, passLines, onStatus, refreshStatus, now, debug, recordNow, stopRecording, get status() { return status; } };
})();
