/* Radio: the receiver, manual recording, the schedule, and recording profiles. */

(() => {
	"use strict";
	const { h, api, icon, badge, notice, replace, field, toggle, select } = SS;

	const state = { profiles: [], types: {}, fields: {}, defaults: {}, tools: {}, schedule: null, catalog: null };

	const SCHEDULES = { passes: "Every pass", events: "Only during SSTV events", manual: "Only when I start it" };
	const MODULATIONS = { fm: "Narrow FM", wbfm: "Wide FM", am: "AM", usb: "Upper sideband", lsb: "Lower sideband" };

	// Label and help text for every profile setting. The server decides which ones a profile type uses.
	const LABELS = {
		name: ["Name", ""],
		type: ["What to receive", ""],
		enabled: ["Record automatically", "Switch off to keep the profile for manual recording only."],
		priority: ["Priority (1–10)", "When two recordings overlap, the higher number gets the receiver."],
		frequency_mhz: ["Frequency (MHz)", ""],
		schedule: ["When to record", ""],
		min_elevation: ["Minimum pass height (°)", "Passes that stay lower than this above the horizon are skipped. Low passes are usually too weak."],
		max_duration_s: ["Longest recording (seconds)", "0 records the whole pass."],
		max_distance_miles: ["Only within (miles)", "Record only while the satellite is this close. 0 means no limit."],
		frequency_offset_hz: ["Tuning correction (Hz)", "Added to the frequency, to correct a receiver that is slightly off."],
		gain: ["Gain", "Leave empty to use the station setting. \"auto\" or a number of dB."],
		modulation: ["Modulation", ""],
		bandwidth_hz: ["Audio sample rate (Hz)", "How wide a slice of spectrum is demodulated. 55000 matches the original StarStream."],
		squelch: ["Squelch", "0 records continuously, including noise between transmissions."],
		deemphasis: ["FM de-emphasis", "Makes FM voice sound natural. Leave off for data and SSTV."],
		doppler: ["Follow the Doppler shift", "Retunes during the pass as the satellite approaches and recedes. Mostly useful on 70 cm (430–440 MHz)."],
		doppler_step_hz: ["Retune when off by (Hz)", ""],
		sample_rate: ["Receiver sample rate (Hz)", "1024000 suits an RTL-SDR for LRPT."],
		pipeline: ["SatDump pipeline", "Use the 80k pipeline if the satellite is transmitting at 80 kilosymbols per second."],
		file_prefix: ["File name prefix", "Optional. Letters, numbers, - and _."],
		keep_wav: ["Keep the WAV file", "WAV files are large. The MP3 is always kept."],
		retention_days: ["Delete after (days)", "0 uses the station setting."],
		transcribe: ["Transcribe speech", "Uses the OpenAI API when a key is configured. Skipped otherwise."],
		auto_process: ["Decode automatically", "Convert and decode as soon as the recording ends."],
		retries: ["Retries", "How often to restart the receiver if it stops during a pass."],
	};
	const BASIC = ["name", "type", "enabled", "frequency_mhz", "schedule", "priority", "min_elevation", "max_duration_s"];

	/* ---- Receiver card ---------------------------------------------------- */

	const receiverLive = {};

	function renderReceiver(status) {
		const current = status.current;
		const rows = [];
		// A recording started or ended since the last update: the schedule and its history changed too.
		if ((receiverLive.current ? receiverLive.current.id : null) !== (current ? current.id : null) && state.schedule) loadSchedule();
		receiverLive.current = current;
		receiverLive.bar = receiverLive.left = null;
		if (current) {
			receiverLive.bar = h("div", {});
			receiverLive.left = h("span", { class: "nowrap" });
			rows.push(
				h("div", { class: "card-head" }, badge("Recording", "bad"), h("h2", { class: "grow truncate" }, current.satellite || current.profile_name)),
				h("div", { class: "progress rec" }, receiverLive.bar),
				h("div", { class: "row small muted", style: "margin:6px 0 12px" },
					h("span", { class: "grow truncate" }, `${current.profile_name} · ${SS.megahertz(current.tuned_hz ? current.tuned_hz / 1e6 : current.frequency_mhz)}`), receiverLive.left),
				h("button", { class: "btn btn-danger btn-block", type: "button", onclick: (event) => SS.busy(event.currentTarget, SS.stopRecording) }, icon("stop"), "Stop recording"));
		} else {
			rows.push(h("div", { class: "card-head" }, h("h2", { class: "grow" }, "Receiver"),
				status.sdr.detected === false ? badge("Not connected", "bad") : badge("Idle")));
			rows.push(h("div", { class: "small muted" }, status.sdr.detected
				? status.sdr.devices.map((device) => [device.manufacturer, device.product].filter(Boolean).join(" ")).join(", ")
				: (status.sdr.detected === false ? "No RTL-SDR receiver was found on USB." : "Receiver detection is only available on the Raspberry Pi.")));
		}
		if (status.processing) rows.push(h("div", { class: "small muted", style: "margin-top:8px" }, "Processing a recording: " + status.processing.step + (status.queued ? ` (${status.queued} more waiting)` : "")));
		replace(document.getElementById("receiver-card"), rows);
		tick();

		const alerts = [];
		if (!status.sdr.owner) alerts.push(notice("bad", "Another StarStream process controls the receiver, so this one cannot record."));
		if (!status.sdr.tools.rtl_fm) alerts.push(notice("bad", "rtl_fm is not installed. Run `make install` on the Raspberry Pi."));
		if (!status.sdr.tools.sox) alerts.push(notice("bad", "sox is not installed. Run `make install` on the Raspberry Pi."));
		for (const warning of status.warnings) alerts.push(notice("warn", warning));
		replace(document.getElementById("radio-alerts"), alerts.length ? h("div", { style: "margin-bottom:12px" }, alerts) : null);
	}

	function tick() {
		const current = receiverLive.current;
		if (!current || !receiverLive.bar) return;
		const now = SS.now();
		receiverLive.bar.style.width = Math.min(100, 100 * (now - current.start) / Math.max(1, current.end - current.start)) + "%";
		receiverLive.left.textContent = SS.countdown(current.end - now) + " left";
	}

	/* ---- Manual recording -------------------------------------------------- */

	function renderManual() {
		const form = document.getElementById("manual-form");
		const previous = form.elements.source ? form.elements.source.value : (state.profiles[0] ? state.profiles[0].id : "custom");
		const source = select({ name: "source" }, state.profiles.map((profile) => [profile.id, `${profile.name} · ${SS.megahertz(profile.frequency_mhz)}`]).concat([["custom", "Another frequency…"]]), previous);
		const transcribe = toggle("Transcribe speech", { name: "transcribe", checked: true }, "Uses the OpenAI API when a key is configured.");
		const custom = h("div", { class: "fields", hidden: true },
			field("Frequency (MHz)", h("input", { name: "frequency_mhz", type: "number", inputMode: "decimal", step: "0.001", min: "24", max: "1766", placeholder: "145.800" })),
			field("What to receive", select({ name: "type" }, Object.entries(state.types).filter(([kind]) => kind !== "lrpt"), "voice")),
			transcribe);
		const minutes = h("input", { name: "minutes", type: "number", inputMode: "decimal", min: "0.5", max: "60", step: "0.5", value: "5" });
		const sync = () => {
			const profile = state.profiles.find((item) => item.id === source.value);
			custom.hidden = Boolean(profile);
			if (profile) minutes.value = String(Math.round((profile.max_duration_s || 600) / 30) / 2);
			const kind = form.elements.type ? form.elements.type.value : "voice";
			transcribe.hidden = Boolean(profile) || (kind !== "voice" && kind !== "audio");
		};
		source.addEventListener("change", sync);
		custom.querySelector('[name="type"]').addEventListener("change", sync);
		replace(form,
			field("Record with", source),
			custom,
			field("For how long (minutes)", minutes, "The receiver is busy for this long; scheduled recordings that overlap are skipped or shortened."),
			h("button", { class: "btn btn-record btn-block", type: "submit" }, icon("record"), "Start recording"));
		sync();
	}

	document.getElementById("manual-form").addEventListener("submit", (event) => {
		event.preventDefault();
		const form = event.currentTarget;
		const request = { duration_s: Math.round(Number(form.elements.minutes.value) * 60) };
		if (form.elements.source.value === "custom") {
			request.custom = {
				type: form.elements.type.value,
				frequency_mhz: form.elements.frequency_mhz.value,
				name: "Manual recording",
				transcribe: Boolean(form.elements.transcribe && form.elements.transcribe.checked),
			};
		} else {
			request.profile_id = form.elements.source.value;
		}
		SS.showErrors(form, {});
		SS.busy(form.querySelector("button[type=submit]"), async () => {
			try {
				if (await SS.recordNow(request)) loadSchedule();
			} catch (error) {
				if (error.data && error.data.errors) {
					const errors = Object.assign({}, error.data.errors);
					if (errors.duration_s) { errors.minutes = errors.duration_s; delete errors.duration_s; }
					SS.showErrors(form, errors);
				}
				throw error;
			}
		}).catch(() => {});
	});

	/* ---- Schedule ---------------------------------------------------------- */

	function jobRow(job) {
		const now = SS.now();
		const kind = SS.STATUS_KINDS[job.status] || "";
		const labels = { scheduled: SS.relative(job.start, now), conflict: "Skipped", done: "Recorded", failed: "Failed", missed: "Missed", recording: "Recording" };
		return h("div", { class: "item" },
			h("div", { class: "grow" },
				h("div", { class: "title truncate" }, job.satellite || job.profile_name),
				h("div", { class: "sub truncate" }, `${job.profile_name} · ${SS.megahertz(job.frequency_mhz)}` + (job.mode ? ` · ${job.mode}` : "")),
				h("div", { class: "sub" }, `${SS.day(job.start)} ${SS.clock(job.start)} – ${SS.clock(job.end)}` + (job.max_elevation ? ` · max ${Math.round(job.max_elevation)}°` : "")),
				job.note ? h("div", { class: "sub", style: "color:var(--warn)" }, job.note) : null,
				job.event_title ? h("div", { class: "sub", style: "color:var(--event)" }, job.event_title) : null),
			badge(labels[job.status] || job.status, job.status === "scheduled" ? "accent" : kind));
	}

	function renderSchedule() {
		const schedule = state.schedule;
		const list = document.getElementById("schedule-list");
		if (!schedule) return;
		document.getElementById("schedule-note").textContent = schedule.planned_at ? "planned " + SS.relative(schedule.planned_at) : "";
		const upcoming = schedule.jobs.concat(schedule.conflicts).sort((a, b) => a.start - b.start);
		replace(list,
			upcoming.length ? h("div", { class: "list" }, upcoming.slice(0, 12).map(jobRow))
				: SS.empty("clock", "Nothing is scheduled. Switch on a profile below, or check that the station location and orbital data are available."),
			upcoming.length > 12 ? h("div", { class: "muted small center", style: "padding:8px" }, `and ${upcoming.length - 12} more`) : null,
			schedule.history.length ? [h("div", { class: "section-title", style: "margin:14px 14px 0" }, "Recent"), h("div", { class: "list" }, schedule.history.slice(0, 6).map(jobRow))] : null);
	}

	async function loadSchedule() {
		try {
			state.schedule = await api("GET", "/api/schedule");
			renderSchedule();
		} catch (error) {
			SS.debug("schedule failed", error);
		}
	}

	/* ---- Profiles ---------------------------------------------------------- */

	function describe(profile) {
		const parts = [state.types[profile.type] || profile.type, SS.megahertz(profile.frequency_mhz)];
		if (profile.satellite_name || profile.satellite_norad) parts.unshift(profile.satellite_name || "NORAD " + profile.satellite_norad);
		return parts.join(" · ");
	}

	function renderProfiles() {
		const list = document.getElementById("profiles-list");
		if (!state.profiles.length) {
			replace(list, SS.empty("radio", "No profiles yet. Add one to start recording automatically."));
			return;
		}
		replace(list, h("div", { class: "list" }, state.profiles.map((profile) => {
			const unavailable = profile.type === "lrpt" && !state.tools.satdump;
			const input = h("input", { type: "checkbox", checked: profile.enabled, "aria-label": "Record automatically: " + profile.name, onchange: async (event) => {
				try {
					await api("PUT", "/api/profiles/" + encodeURIComponent(profile.id), { enabled: event.target.checked });
					SS.toast(event.target.checked ? `${profile.name} will record automatically.` : `${profile.name} is switched off.`);
					await loadProfiles();
					setTimeout(loadSchedule, 1500);
				} catch (error) {
					event.target.checked = !event.target.checked;
					SS.fail(error);
				}
			} });
			return h("div", { class: "item" },
				h("label", { class: "switch", style: "min-height:0" }, input, h("span", { class: "track" })),
				h("button", { class: "grow", type: "button", style: "background:none;border:0;color:inherit;font:inherit;text-align:left;padding:0;cursor:pointer;min-width:0", onclick: () => editProfile(profile) },
					h("div", { class: "title truncate" }, profile.name),
					h("div", { class: "sub truncate" }, describe(profile)),
					h("div", { class: "sub truncate" }, `${SCHEDULES[profile.schedule]} · priority ${profile.priority}` + (profile.schedule !== "manual" ? ` · above ${profile.min_elevation}°` : "")),
					unavailable ? h("div", { class: "sub", style: "color:var(--warn)" }, "SatDump cannot be used on this system") : null),
				h("button", { class: "btn btn-small btn-icon", type: "button", "aria-label": "Edit " + profile.name, onclick: () => editProfile(profile) }, icon("edit", "icon-sm")));
		})));
	}

	async function loadProfiles() {
		const data = await api("GET", "/api/profiles");
		Object.assign(state, { profiles: data.profiles, types: data.types, fields: data.fields, defaults: data.defaults, tools: data.tools });
		renderProfiles();
		renderManual();
	}

	async function catalog() {
		if (!state.catalog) state.catalog = (await api("GET", "/api/catalog")).satellites.map((entry) => ({ norad: entry.norad, name: entry.name, docked: entry.docked }));
		return state.catalog;
	}

	function control(name, spec, value) {
		const [label, hint] = LABELS[name] || [name, ""];
		if (spec.type === "bool") return toggle(label, { name, checked: Boolean(value) }, hint);
		if (name === "type") return field(label, select({ name }, Object.entries(state.types), value), hint);
		if (name === "schedule") return field(label, select({ name }, Object.entries(SCHEDULES), value), hint);
		if (name === "modulation") return field(label, select({ name }, Object.entries(MODULATIONS), value), hint);
		if (spec.type === "choice") return field(label, select({ name }, spec.choices.map((choice) => [choice, choice]), value), hint);
		if (spec.type === "int" || spec.type === "float") {
			return field(label, h("input", { name, type: "number", inputMode: spec.type === "int" ? "numeric" : "decimal", step: spec.type === "int" ? "1" : "any",
				min: spec.min, max: spec.max, value: value === null || value === undefined ? "" : String(value) }), hint);
		}
		return field(label, h("input", { name, type: "text", value: value === null || value === undefined ? "" : String(value), maxLength: spec.max || 200, autocapitalize: "off", autocomplete: "off" }), hint);
	}

	function editProfile(existing, preset) {
		const isNew = !existing;
		let profile = Object.assign({}, existing || state.defaults[(preset && preset.type) || "voice"], preset || {});
		const view = SS.sheet(isNew ? "New recording profile" : profile.name);
		const form = h("form", { novalidate: true });
		view.body.append(form);

		// Read the current form values back into `profile`, so switching type keeps what was typed.
		function collect() {
			for (const element of form.elements) {
				if (!element.name || !(element.name in state.fields)) continue;
				profile[element.name] = element.type === "checkbox" ? element.checked : element.value;
			}
		}

		function satellitePicker() {
			const chosen = h("div", {});
			const search = h("input", { type: "search", placeholder: "Search by name or NORAD number", autocomplete: "off", autocapitalize: "off" });
			const results = h("div", { class: "list" });
			const downlinks = h("div", { class: "row-wrap", style: "margin-top:6px" });
			const set = (norad, name) => {
				profile.satellite_norad = norad;
				profile.satellite_name = name;
				search.value = "";
				replace(results);
				show();
			};
			async function showDownlinks() {
				replace(downlinks);
				if (!profile.satellite_norad) return;
				try {
					const detail = await api("GET", "/api/satellites/" + profile.satellite_norad);
					// Frequencies an RTL-SDR can tune, with the bands satellites use for amateur radio and weather first.
					const common = (mhz) => ((mhz >= 137 && mhz <= 138) || (mhz >= 144 && mhz <= 148) || (mhz >= 430 && mhz <= 440) ? 0 : 1);
					const usable = detail.transmitters.filter((item) => item.downlink_mhz >= 24 && item.downlink_mhz <= 1766 && item.alive)
						.sort((a, b) => common(a.downlink_mhz) - common(b.downlink_mhz) || a.downlink_mhz - b.downlink_mhz).slice(0, 10);
					if (usable.length) {
						replace(downlinks, h("span", { class: "muted small" }, "Known downlinks:"), usable.map((item) =>
							h("button", { class: "chip", type: "button", title: item.description, onclick: () => { form.elements.frequency_mhz.value = item.downlink_mhz; } }, `${item.downlink_mhz.toFixed(3)} ${item.mode}`)));
					}
				} catch (error) {
					SS.debug("no transmitter list", error);
				}
			}
			function show() {
				replace(chosen, profile.satellite_norad
					? h("div", { class: "row" }, h("div", { class: "grow" }, h("strong", {}, profile.satellite_name || "Satellite"), h("span", { class: "muted" }, ` · NORAD ${profile.satellite_norad}`)),
						h("button", { class: "btn btn-small", type: "button", onclick: () => set(null, "") }, "Clear"))
					: h("div", { class: "muted small" }, "No satellite chosen. Needed for automatic recording."));
				search.hidden = Boolean(profile.satellite_norad);
				showDownlinks();
			}
			search.addEventListener("input", async () => {
				const text = search.value.trim().toLowerCase();
				if (text.length < 2) { replace(results); return; }
				const all = await catalog();
				const found = all.filter((entry) => entry.name.toLowerCase().includes(text) || String(entry.norad).startsWith(text) || entry.docked.some((name) => name.toLowerCase().includes(text))).slice(0, 8);
				const rows = found.map((entry) => h("button", { class: "item", type: "button", style: "padding-left:0;padding-right:0", onclick: () => set(entry.norad, entry.name) },
					h("div", { class: "grow" }, h("div", { class: "title truncate" }, entry.name), h("div", { class: "sub" }, "NORAD " + entry.norad))));
				if (/^\d{3,9}$/.test(text) && !found.some((entry) => String(entry.norad) === text)) {
					rows.push(h("button", { class: "item", type: "button", style: "padding-left:0;padding-right:0", onclick: () => set(Number(text), "NORAD " + text) },
						h("div", { class: "grow" }, h("div", { class: "title" }, "Use NORAD " + text), h("div", { class: "sub" }, "Not in the catalog yet; its orbit is downloaded on the next update."))));
				}
				replace(results, rows.length ? rows : h("div", { class: "muted small", style: "padding:8px 0" }, "No match."));
			});
			show();
			return h("div", { class: "field wide", dataset: { field: "satellite_norad" } }, h("div", { class: "label" }, "Satellite"), chosen, search, results, downlinks, h("div", { class: "error", hidden: true }));
		}

		function render() {
			const applies = (name) => !state.fields[name].only || state.fields[name].only.includes(profile.type);
			const advanced = Object.keys(state.fields).filter((name) => !BASIC.includes(name) && !name.startsWith("satellite_") && applies(name));
			replace(form,
				h("div", { class: "fields" },
					control("name", state.fields.name, profile.name),
					control("type", state.fields.type, profile.type),
					satellitePicker(),
					control("frequency_mhz", state.fields.frequency_mhz, profile.frequency_mhz),
					control("schedule", state.fields.schedule, profile.schedule),
					control("priority", state.fields.priority, profile.priority),
					control("min_elevation", state.fields.min_elevation, profile.min_elevation),
					control("max_duration_s", state.fields.max_duration_s, profile.max_duration_s)),
				control("enabled", state.fields.enabled, profile.enabled),
				profile.type === "lrpt" && !state.tools.satdump ? notice("warn", state.tools.satdump_note || "SatDump is not available on this system, so this profile cannot record yet.") : null,
				profile.type === "sstv" ? notice("info", "During an SSTV event the frequency and mode come from the event announcement; the frequency above is used for manual recordings.") : null,
				h("details", { style: "margin-top:14px" }, h("summary", { style: "cursor:pointer;font-weight:600;min-height:44px;display:flex;align-items:center" }, "Advanced settings"),
					h("div", { class: "fields", style: "margin-top:8px" }, advanced.map((name) => control(name, state.fields[name], profile[name])))),
				h("button", { type: "submit", hidden: true }));
			form.elements.type.addEventListener("change", () => {
				collect();
				// Take the new type's defaults for the settings that differ between types.
				const defaults = state.defaults[profile.type];
				for (const name of ["bandwidth_hz", "deemphasis", "schedule", "min_elevation"]) profile[name] = defaults[name];
				if (profile.type === "lrpt") profile.frequency_mhz = defaults.frequency_mhz;
				render();
			});
		}

		async function save(button) {
			collect();
			const payload = {};
			for (const name of Object.keys(state.fields)) {
				if (state.fields[name].only && !state.fields[name].only.includes(profile.type)) continue;
				payload[name] = profile[name];
			}
			SS.showErrors(form, {});
			await SS.busy(button, async () => {
				try {
					await (isNew ? api("POST", "/api/profiles", payload) : api("PUT", "/api/profiles/" + encodeURIComponent(existing.id), payload));
				} catch (error) {
					if (error.data && error.data.errors) {
						form.querySelector("details").open = true;
						SS.showErrors(form, error.data.errors);
					}
					throw error;
				}
				view.close();
				SS.toast("Profile saved.", "good");
				await loadProfiles();
				setTimeout(loadSchedule, 1500);
			}).catch(() => {});
		}

		form.addEventListener("submit", (event) => { event.preventDefault(); save(saveButton); });
		const saveButton = h("button", { class: "btn btn-primary", type: "button", onclick: (event) => save(event.currentTarget) }, "Save");
		const buttons = [h("button", { class: "btn", type: "button", onclick: view.close }, "Cancel"), saveButton];
		if (!isNew) {
			buttons.unshift(
				h("button", { class: "btn btn-icon btn-danger", type: "button", "aria-label": "Delete profile", style: "flex:none;min-width:0", onclick: async () => {
					if (!await SS.confirm(`Delete the profile "${existing.name}"? Recordings already made with it are kept.`, { action: "Delete", danger: true })) return;
					try {
						await api("DELETE", "/api/profiles/" + encodeURIComponent(existing.id));
						view.close();
						SS.toast("Profile deleted.");
						await loadProfiles();
						loadSchedule();
					} catch (error) { SS.fail(error); }
				} }, icon("trash")),
				h("button", { class: "btn btn-icon", type: "button", "aria-label": "Duplicate profile", style: "flex:none;min-width:0;margin-right:auto", onclick: async () => {
					try {
						const copy = (await api("POST", `/api/profiles/${encodeURIComponent(existing.id)}/duplicate`)).profile;
						view.close();
						await loadProfiles();
						SS.toast("Copy created (switched off).");
						editProfile(state.profiles.find((item) => item.id === copy.id));
					} catch (error) { SS.fail(error); }
				} }, icon("copy")));
		}
		view.buttons(buttons);
		render();
	}

	document.getElementById("profile-new").addEventListener("click", () => editProfile(null));

	// Opened from the Satellites page: "/radio?new=1&norad=…&freq=…" starts a new profile for that satellite.
	function presetFromAddress() {
		const parameters = new URLSearchParams(location.search);
		if (parameters.get("new") !== "1") return;
		const mode = (parameters.get("mode") || "").toUpperCase();
		const label = (parameters.get("label") || "").toUpperCase();
		let type = "voice";
		if (mode.includes("LRPT")) type = "lrpt";
		else if (label.includes("SSTV") || mode.includes("SSTV")) type = "sstv";
		else if (mode.includes("AFSK") || mode.includes("APRS") || label.includes("APRS") || label.includes("PACKET")) type = "packet";
		else if (mode && !mode.startsWith("FM")) type = "audio";
		const preset = { type, satellite_norad: Number(parameters.get("norad")) || null, satellite_name: parameters.get("name") || "", name: (parameters.get("name") || "New profile") + (parameters.get("label") ? " " + parameters.get("label") : "") };
		preset.name = preset.name.slice(0, 60);
		if (parameters.get("freq")) preset.frequency_mhz = Number(parameters.get("freq"));
		history.replaceState(null, "", "/radio");
		editProfile(null, Object.assign({}, state.defaults[type], preset));
	}

	SS.onStatus(renderReceiver);
	setInterval(() => { if (!document.hidden) tick(); }, 1000);
	setInterval(() => { if (!document.hidden) loadSchedule(); }, 30000);
	loadProfiles().then(presetFromAddress).catch(SS.fail);
	loadSchedule();
})();
