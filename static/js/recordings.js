/* Recordings: every capture, newest first, with search and filters. */

(() => {
	"use strict";
	const { h, api, replace } = SS;

	const PAGE = 20;
	const form = document.getElementById("rec-filters");
	const list = document.getElementById("rec-list");
	const more = document.getElementById("rec-more");
	const count = document.getElementById("rec-count");
	const clear = document.getElementById("rec-clear");

	let shown = [];      // the recordings on screen
	let total = 0;
	let request = 0;     // counts requests, so a slow old reply never overwrites a newer one
	let facetsLoaded = false;
	let wasBusy = false;

	function query(offset) {
		const parameters = new URLSearchParams();
		for (const name of ["q", "type", "satellite", "status", "has", "trigger"]) {
			const value = form.elements[name].value.trim();
			if (value) parameters.set(name, value);
		}
		const days = Number(form.elements.period.value);
		if (days) parameters.set("from", String(Math.floor(SS.now() - days * 86400)));
		clear.hidden = parameters.size === 0;
		parameters.set("offset", String(offset));
		parameters.set("limit", String(PAGE));
		return parameters;
	}

	function fillFacets(facets) {
		const fill = (name, values, label) => {
			const element = form.elements[name];
			const current = element.value;
			if (current && !values.includes(current)) values = values.concat(current); // keep the chosen filter visible
			replace(element, h("option", { value: "" }, element.options[0].textContent), values.map((value) => h("option", { value }, label(value))));
			element.value = current;
		};
		fill("type", facets.types, (value) => SS.TYPE_LABELS[value] || value);
		fill("satellite", facets.satellites, (value) => value);
		fill("status", facets.statuses, (value) => value[0].toUpperCase() + value.slice(1));
		facetsLoaded = true;
	}

	function render() {
		count.textContent = total ? `${total} recording${total === 1 ? "" : "s"}` : "";
		more.hidden = shown.length >= total;
		if (!shown.length) {
			replace(list, SS.empty("list", clear.hidden ? "Nothing has been recorded yet. Recordings appear here after the next pass." : "No recording matches these filters."));
			return;
		}
		replace(list, shown.map((record) => Media.card(record, { onChange: () => load(false) })));
	}

	// append=true adds the next page; otherwise the list is reloaded from the top.
	async function load(append) {
		const mine = ++request;
		try {
			const data = await api("GET", "/api/recordings?" + query(append ? shown.length : 0));
			if (mine !== request) return;
			if (!facetsLoaded || !append) fillFacets(data.facets);
			shown = append ? shown.concat(data.recordings) : data.recordings;
			total = data.total;
			render();
		} catch (error) {
			if (mine === request && !shown.length) replace(list, SS.notice("bad", error.message));
		}
	}

	let typing = null;
	form.addEventListener("input", (event) => {
		clearTimeout(typing);
		typing = setTimeout(() => load(false), event.target.name === "q" ? 350 : 0);
	});
	form.addEventListener("submit", (event) => { event.preventDefault(); load(false); });
	form.addEventListener("reset", () => setTimeout(() => load(false), 0));
	more.addEventListener("click", () => SS.busy(more, () => load(true)).catch(() => {}));

	// Opened from another page as /recordings?id=… : show that recording.
	const wanted = new URLSearchParams(location.search).get("id");
	if (wanted) {
		history.replaceState(null, "", "/recordings");
		Media.details(wanted, { onChange: () => load(false) });
	}
	// Links such as /recordings?type=sstv open the page with that filter already chosen.
	for (const name of ["type", "has", "trigger"]) {
		const value = new URLSearchParams(location.search).get(name);
		if (!value) continue;
		const element = form.elements[name];
		if (![...element.options].some((option) => option.value === value)) element.append(h("option", { value }, SS.TYPE_LABELS[value] || value));
		element.value = value;
	}

	// Reload when a recording or its processing finishes, so new results appear without
	// a manual refresh, but never while something is open or playing.
	SS.onStatus((status) => {
		const busy = Boolean(status.current || status.processing);
		const playing = [...document.querySelectorAll("audio")].some((audio) => !audio.paused);
		if (wasBusy && !busy && !document.querySelector("dialog[open]") && !playing) load(false);
		wasBusy = busy;
	});

	load(false);
})();
