/* SSTV events: announcements, automatic recording, passes during an event, and received images. */

(() => {
	"use strict";
	const { h, api, icon, badge, notice, replace, field, select } = SS;

	let data = null;
	let wasBusy = false;

	const STATES = { active: ["Happening now", "event"], upcoming: ["Upcoming", "accent"], unknown: ["Dates not announced", "warn"], ended: ["Ended", ""] };

	function period(event) {
		if (!event.start) return "Dates not announced yet";
		const start = `${SS.dateTime(event.start)}`;
		return event.end ? `${start} – ${SS.dateTime(event.end)}` : `From ${start}`;
	}

	function periodUtc(event) {
		if (!event.start) return null;
		return event.end ? `${SS.utcDay(event.start)} – ${SS.utcDay(event.end)}` : SS.utcDay(event.start);
	}

	// Dates of a past event with the year, e.g. "9 Nov 2026 – 16 Nov 2026".
	const utcDate = new Intl.DateTimeFormat("en-GB", { day: "numeric", month: "short", year: "numeric", timeZone: "UTC" });
	function pastDates(event) {
		if (!event.start) return "Dates unknown";
		const start = utcDate.format(new Date(event.start * 1000));
		const end = event.end ? utcDate.format(new Date(event.end * 1000)) : null;
		return end && end !== start ? `${start} – ${end}` : start;
	}

	/* ---- One event ----------------------------------------------------- */

	function recordingControl(event) {
		if (event.state === "ended") return null;
		if (!event.confirmed) {
			return notice("warn", "The announcement does not give the dates, frequency or mode yet, so this event cannot be recorded automatically. StarStream keeps checking for the details.");
		}
		const parts = [];
		const input = h("input", { type: "checkbox", checked: event.auto_record, onchange: async () => {
			try {
				await api("PUT", "/api/events/" + encodeURIComponent(event.id), { auto_record: input.checked });
				SS.toast(input.checked ? "Passes during this event will be recorded." : "This event will not be recorded.");
				setTimeout(load, 1200);
			} catch (error) {
				input.checked = !input.checked;
				SS.fail(error);
			}
		} });
		parts.push(h("label", { class: "switch" }, h("span", { class: "text" }, "Record this event automatically", h("span", { class: "hint" }, "Uses the receiver for every usable pass while the event runs.")), input, h("span", { class: "track" })));
		if (event.auto_record && !event.profile) {
			const link = "/radio?" + new URLSearchParams({ new: "1", norad: event.norad, name: event.satellite, freq: event.frequency_mhz, label: "SSTV", mode: "SSTV" });
			parts.push(notice("warn", `No SSTV profile exists for ${event.satellite}, so nothing will be recorded. `, h("a", { href: link }, "Create one")));
		} else if (event.auto_record && !event.profile.enabled) {
			parts.push(notice("warn", `The profile "${event.profile.name}" is switched off, so nothing will be recorded. `,
				h("button", { class: "btn btn-small", type: "button", style: "margin-top:6px", onclick: async (click) => {
					try {
						await SS.busy(click.currentTarget, () => api("PUT", "/api/profiles/" + encodeURIComponent(event.profile.id), { enabled: true }));
						SS.toast("Profile switched on.", "good");
						setTimeout(load, 1200);
					} catch (error) { /* already shown */ }
				} }, "Switch it on")));
		}
		if (event.mode && !data.decodable.includes(event.mode)) {
			parts.push(notice("info", `Pictures in ${event.mode} are not decoded automatically. The audio is still recorded, so you can decode it with another program.`));
		}
		if (!event.tracked) parts.push(notice("warn", `Orbital data for ${event.satellite} has not been downloaded yet, so its passes are not known.`));
		return parts;
	}

	function passList(event) {
		if (event.state === "ended" || !event.confirmed) return null;
		const now = SS.now();
		if (!data.location_known) return h("div", { class: "muted small" }, "Passes are shown once the station location is known.");
		const passes = event.passes.filter((pass) => pass.los > now);
		if (!passes.length) return h("div", { class: "muted small" }, event.tracked ? "No usable pass over this station during the event." : "");
		const good = passes.filter((pass) => pass.quality === "good").length;
		const rows = passes.slice(0, 8).map((pass) => {
			const [when, how] = SS.passLines(pass, now);
			const [label, kind] = SS.QUALITY[pass.quality];
			return h("div", { class: "item", style: "padding-left:0;padding-right:0" }, h("div", { class: "grow" }, h("div", { class: "title" }, when), h("div", { class: "sub" }, how)), badge(label, kind));
		});
		return [
			h("h3", { style: "margin:14px 0 2px" }, `Passes over your station (${passes.length}${good ? `, ${good} good` : ""})`),
			h("div", { class: "list" }, rows),
			passes.length > 8 ? h("div", { class: "muted small" }, `and ${passes.length - 8} more`) : null,
			h("div", { class: "muted small", style: "margin-top:6px" }, "Higher passes give clearer pictures. With a simple antenna, passes above 30° work best."),
		];
	}

	function eventCard(event) {
		const [label, kind] = STATES[event.state];
		const facts = [
			["When", h("span", {}, period(event), periodUtc(event) ? h("div", { class: "muted small" }, periodUtc(event)) : null)],
			["Satellite", event.satellite + (event.norad ? ` (NORAD ${event.norad})` : "")],
			["Frequency", event.frequency_mhz ? SS.megahertz(event.frequency_mhz) + " FM" : "Not announced"],
			["Mode", event.mode || "Not announced"],
			event.recordings.length ? ["Recorded", h("a", { href: "/recordings?type=sstv" }, `${event.recordings.length} pass${event.recordings.length === 1 ? "" : "es"}, ${event.recordings.reduce((sum, record) => sum + record.images, 0)} images`)] : null,
		];
		return h("section", { class: "card" },
			h("div", { class: "row-wrap", style: "margin-bottom:8px" }, badge(label, kind), badge(event.kind_label, event.kind === "official" ? "good" : "warn")),
			h("h2", { style: "margin-bottom:10px" }, event.title),
			SS.kv(facts),
			event.description ? h("details", { style: "margin-top:10px" }, h("summary", { class: "small", style: "cursor:pointer;color:var(--accent);min-height:32px" }, "Announcement text"), h("p", { class: "small muted break" }, event.description)) : null,
			event.sources && event.sources.length ? h("div", { class: "small", style: "margin-top:8px" }, "Source: ", event.sources.map((source, index) => [index ? ", " : "", h("a", { href: source.url, target: "_blank", rel: "noopener noreferrer" }, source.name || "link")])) : null,
			h("div", { style: "margin-top:12px" }, recordingControl(event)),
			passList(event),
			event.kind !== "official" ? h("div", { style: "margin-top:12px" }, h("button", { class: "btn btn-small btn-danger", type: "button", onclick: async () => {
				if (!await SS.confirm(`Remove the event "${event.title}"? Recordings already made are kept.`, { action: "Remove", danger: true })) return;
				try {
					await api("DELETE", "/api/events/" + encodeURIComponent(event.id));
					SS.toast("Event removed.");
					load();
				} catch (error) { SS.fail(error); }
			} }, icon("trash", "icon-sm"), "Remove this event")) : null);
	}

	/* ---- Page ------------------------------------------------------------- */

	function render() {
		const alerts = [];
		if (!data.settings.discover_events) alerts.push(notice("info", "Looking for announcements is switched off. Switch it on under ", h("a", { href: "/settings#sstv" }, "Settings"), ", or add events yourself."));
		else if (data.error) alerts.push(notice("warn", "The last check for announcements did not fully succeed: " + data.error));
		replace(document.getElementById("sstv-alerts"), alerts.length ? h("div", { style: "margin-bottom:12px" }, alerts) : null);

		replace(document.getElementById("sstv-current"), data.current.length
			? data.current.map(eventCard)
			: h("div", { class: "card" }, SS.empty("image", "No SSTV event is announced right now.",
				h("div", { class: "muted small", style: "margin-top:6px" }, data.fetched ? "Last checked " + SS.relative(data.fetched) + "." : (data.settings.discover_events ? "The announcements have not been checked yet." : "")))));

		document.getElementById("sstv-past-wrap").hidden = !data.past.length;
		replace(document.getElementById("sstv-past"), h("div", { class: "list" }, data.past.map((event) => h("div", { class: "item" },
			h("div", { class: "grow" },
				h("div", { class: "title truncate" }, event.title),
				h("div", { class: "sub" }, pastDates(event)),
				h("div", { class: "sub truncate" }, [event.satellite, event.frequency_mhz ? SS.megahertz(event.frequency_mhz) : null, event.mode, event.kind === "official" ? null : event.kind_label].filter(Boolean).join(" · "))),
			event.recordings.length ? h("a", { class: "badge accent", href: "/recordings?type=sstv" }, `${event.recordings.length} recorded`) : null))));

		replace(document.getElementById("sstv-sources"),
			"Announcements come from ", data.sources.map((source, index) => [index ? " and " : "", h("a", { href: source.url, target: "_blank", rel: "noopener noreferrer" }, source.name)]), ". ",
			data.fetched ? `Last checked ${SS.relative(data.fetched)}. ` : "",
			"SSTV events are occasional; between events the ISS sends no pictures. Events you add yourself are marked as unverified.");
	}

	async function load() {
		try {
			data = await api("GET", "/api/events");
			render();
		} catch (error) {
			if (!data) replace(document.getElementById("sstv-current"), notice("bad", error.message));
		}
	}

	async function loadImages() {
		try {
			const found = await api("GET", "/api/recordings?type=sstv&has=image&limit=12");
			const wrap = document.getElementById("sstv-images-wrap");
			wrap.hidden = !found.recordings.length;
			const tiles = [];
			for (const record of found.recordings) {
				const products = Media.images(record);
				products.forEach((product, index) => tiles.push(h("button", { class: "tile", type: "button", onclick: () => Media.viewer(products, index, Media.title(record)) },
					h("img", { src: product.thumb || product.url, alt: product.label || "SSTV image", loading: "lazy" }),
					h("div", { class: "cap" }, h("div", { class: "truncate", style: "font-weight:600" }, product.label || "SSTV image"), h("div", { class: "muted small truncate" }, SS.dateTime(record.start))))));
			}
			replace(document.getElementById("sstv-images"), h("div", { class: "gallery" }, tiles.slice(0, 24)),
				found.total > found.recordings.length ? h("p", { class: "center small", style: "margin-top:10px" }, h("a", { href: "/recordings?type=sstv&has=image" }, "All SSTV recordings")) : null);
		} catch (error) {
			SS.debug("no sstv images", error);
		}
	}

	/* ---- Adding an event ----------------------------------------------------- */

	// <input type="datetime-local"> has no time zone. Event times are announced in UTC, so the form asks for UTC.
	function utcInput(name) {
		return h("input", { name, type: "datetime-local", required: true });
	}

	function addEvent() {
		const view = SS.sheet("Add an SSTV event");
		const form = h("form", { novalidate: true },
			notice("info", "Use this for an event you have read about that is not listed. Enter the times in UTC, as announcements give them. Events added here are marked as unverified."),
			h("div", { class: "fields", style: "margin-top:12px" },
				h("div", { class: "wide" }, field("Title", h("input", { name: "title", type: "text", maxLength: 120, placeholder: "ARISS SSTV Series 36" }))),
				field("Starts (UTC)", utcInput("start")),
				field("Ends (UTC)", utcInput("end")),
				field("Frequency (MHz)", h("input", { name: "frequency_mhz", type: "number", inputMode: "decimal", step: "0.001", value: "437.550" })),
				field("SSTV mode", select({ name: "mode" }, data.modes.map((mode) => [mode, mode + (data.decodable.includes(mode) ? "" : " (audio only)")]), "Robot 36")),
				field("Satellite name", h("input", { name: "satellite", type: "text", maxLength: 40, value: "ISS" })),
				field("NORAD number", h("input", { name: "norad", type: "number", inputMode: "numeric", value: "25544" }), "25544 is the ISS."),
				h("div", { class: "wide" }, field("Where you read about it (web address, optional)", h("input", { name: "source_url", type: "url", inputMode: "url", maxLength: 300, placeholder: "https://", autocapitalize: "off" })))),
			h("button", { type: "submit", hidden: true }));
		view.body.append(form);
		const save = h("button", { class: "btn btn-primary", type: "button" }, "Add event");
		const submit = () => SS.busy(save, async () => {
			const body = { kind: "community" };
			for (const name of ["title", "start", "end", "frequency_mhz", "mode", "satellite", "norad", "source_url"]) body[name] = form.elements[name].value;
			SS.showErrors(form, {});
			try {
				await api("POST", "/api/events", body);
			} catch (error) {
				if (error.data && error.data.errors) SS.showErrors(form, error.data.errors);
				throw error;
			}
			view.close();
			SS.toast("Event added.", "good");
			load();
		}).catch(() => {});
		save.addEventListener("click", submit);
		form.addEventListener("submit", (event) => { event.preventDefault(); submit(); });
		view.buttons(h("button", { class: "btn", type: "button", onclick: view.close }, "Cancel"), save);
	}

	document.getElementById("sstv-add").addEventListener("click", () => { if (data) addEvent(); });
	document.getElementById("sstv-refresh").addEventListener("click", (event) => SS.busy(event.currentTarget, async () => {
		const reply = await api("POST", "/api/events/refresh");
		SS.toast(reply.message);
		setTimeout(load, 6000);
	}).catch(() => {}));

	SS.onStatus((status) => {
		const busy = Boolean(status.current || status.processing);
		if (wasBusy && !busy && !document.querySelector(".viewer, dialog[open]")) { load(); loadImages(); }
		wasBusy = busy;
	});

	load();
	loadImages();
})();
