/* Weather: Meteor-M reception status, coming passes, and the image gallery. */

(() => {
	"use strict";
	const { h, api, badge, notice, replace } = SS;

	const PAGE = 24;
	const gallery = document.getElementById("wx-gallery");
	const more = document.getElementById("wx-more");
	const filters = document.getElementById("wx-filters");

	let records = [];
	let total = 0;
	let satellite = "";
	let wasBusy = false;

	/* ---- Reception status --------------------------------------------- */

	async function loadReception() {
		const [profileData, schedule] = await Promise.all([api("GET", "/api/profiles"), api("GET", "/api/schedule")]);
		const profiles = profileData.profiles.filter((profile) => profile.type === "lrpt");
		// Ask for the passes of just these satellites, so none are lost among the many other satellites' passes.
		const norads = [...new Set(profiles.map((profile) => profile.satellite_norad).filter(Boolean))];
		const passData = norads.length ? await api("GET", "/api/passes?norad=" + norads.join(",")) : await api("GET", "/api/passes");
		const alerts = [];
		if (!profileData.tools.satdump) {
			alerts.push(notice("warn", "SatDump is not installed on this system, so new weather images cannot be received. On the Raspberry Pi, `make install` sets it up."));
		} else if (!profiles.some((profile) => profile.enabled)) {
			alerts.push(notice("info", "No weather profile is switched on. Switch one on under Radio to receive images automatically."));
		}
		replace(document.getElementById("wx-alerts"), alerts.length ? h("div", { style: "margin-bottom:12px" }, alerts) : null);

		replace(document.getElementById("wx-profiles"), profiles.length
			? h("div", { class: "list" }, profiles.map((profile) => h("a", { class: "item", href: "/radio" },
				h("div", { class: "grow" },
					h("div", { class: "title truncate" }, profile.name),
					h("div", { class: "sub truncate" }, `${SS.megahertz(profile.frequency_mhz)} · passes above ${profile.min_elevation}° · priority ${profile.priority}`)),
				profile.enabled ? badge("On", "good") : badge("Off"))))
			: SS.empty("cloud", "There is no weather profile. Add a Meteor-M LRPT profile under Radio."));

		// Passes of the satellites that have a weather profile, marked when they are on the schedule.
		const targets = new Set(profiles.map((profile) => profile.satellite_norad));
		const planned = new Map(schedule.jobs.concat(schedule.conflicts).filter((job) => job.type === "lrpt").map((job) => [`${job.norad}:${Math.round(job.tca / 600)}`, job]));
		const now = SS.now();
		const passes = passData.passes.filter((pass) => targets.has(pass.norad) && pass.los > now).slice(0, 6);
		const target = document.getElementById("wx-passes");
		if (!passData.location_known) {
			replace(target, SS.empty("crosshair", "Passes are shown once the station location is known."));
		} else if (!passes.length) {
			replace(target, SS.empty("clock", profiles.length ? "No pass in the coming hours." : "Add a weather profile to see its passes."));
		} else {
			replace(target, h("div", { class: "list" }, passes.map((pass) => {
				const job = planned.get(`${pass.norad}:${Math.round(pass.tca / 600)}`);
				const [when, how] = SS.passLines(pass, now);
				const [label, kind] = SS.QUALITY[pass.quality] || ["", ""];
				return h("div", { class: "item" },
					h("div", { class: "grow" }, h("div", { class: "title truncate" }, pass.satellite), h("div", { class: "sub" }, when), h("div", { class: "sub" }, how),
						job && job.note ? h("div", { class: "sub", style: "color:var(--warn)" }, job.note) : null),
					h("div", { style: "display:flex;flex-direction:column;gap:4px;align-items:flex-end" },
						job ? (job.status === "conflict" ? badge("Skipped", "warn") : badge("Will record", "accent")) : null,
						label ? badge(label, kind) : null));
			})));
		}
	}

	/* ---- Gallery ---------------------------------------------------------- */

	function tile(record) {
		const products = Media.images(record);
		return h("button", { class: "tile", type: "button", onclick: () => Media.viewer(products, 0, Media.title(record)) },
			h("img", { src: products[0].thumb || products[0].url, alt: `${Media.title(record)}, ${SS.dateTime(record.start)}`, loading: "lazy" }),
			h("div", { class: "cap" },
				h("div", { class: "truncate", style: "font-weight:600" }, Media.title(record)),
				h("div", { class: "muted small truncate" }, SS.day(record.start)),
				h("div", { class: "muted small truncate" }, [SS.clock(record.start), record.max_elevation ? `max ${Math.round(record.max_elevation)}°` : null, products.length > 1 ? `${products.length} images` : null].filter(Boolean).join(" · "))));
	}

	function renderGallery() {
		document.getElementById("wx-count").textContent = total ? `${total} pass${total === 1 ? "" : "es"} with images` : "";
		more.hidden = records.length >= total;
		const withImages = records.filter((record) => Media.images(record).length);
		if (!withImages.length) {
			replace(gallery, h("div", { class: "card" }, SS.empty("cloud", satellite ? "No images from this satellite." : "No weather images yet. They appear here after the first successful Meteor-M pass.")));
			return;
		}
		replace(gallery, h("div", { class: "gallery" }, withImages.map(tile)),
			h("p", { class: "muted small center", style: "margin-top:10px" }, "Tap an image to zoom, rotate or download it. Details and deleting are under ", h("a", { href: "/recordings?type=weather" }, "Recordings"), "."));
	}

	function renderFilters(names) {
		const chip = (value, label) => h("button", { class: "chip", type: "button", "aria-pressed": String(satellite === value), onclick: () => { satellite = value; loadGallery(false); } }, label);
		filters.hidden = names.length < 2;
		replace(filters, chip("", "All"), names.map((name) => chip(name, name)));
	}

	async function loadGallery(append) {
		const parameters = new URLSearchParams({ type: "weather", has: "image", limit: String(PAGE), offset: String(append ? records.length : 0) });
		if (satellite) parameters.set("satellite", satellite);
		try {
			const data = await api("GET", "/api/recordings?" + parameters);
			records = append ? records.concat(data.recordings) : data.recordings;
			total = data.total;
			renderFilters(data.facets.satellites); // the satellites that have weather recordings
			renderGallery();
		} catch (error) {
			if (!records.length) replace(gallery, notice("bad", error.message));
		}
	}

	more.addEventListener("click", () => SS.busy(more, () => loadGallery(true)).catch(() => {}));

	SS.onStatus((status) => {
		const busy = Boolean(status.current || status.processing);
		if (wasBusy && !busy && !document.querySelector(".viewer")) { loadGallery(false); loadReception().catch(SS.debug); }
		wasBusy = busy;
	});

	loadReception().catch(SS.fail);
	loadGallery(false);
})();
