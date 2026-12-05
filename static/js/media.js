/* Shared pieces for pages that show recordings: the recording card, the detail
   sheet, and the full-screen image viewer (zoom, pan, rotate, download). */

const Media = (() => {
	"use strict";
	const { h, api, icon, badge, replace } = SS;

	const AUTO_LOAD_BYTES = 3 * 1024 * 1024; // larger images load in full only when asked (kind to mobile data)

	function megabytes(bytes) {
		return bytes >= 1048576 ? (bytes / 1048576).toFixed(1) + " MB" : Math.max(1, Math.round(bytes / 1024)) + " kB";
	}

	/* ---- Image viewer ----------------------------------------------------- */

	// products: [{url, thumb, label, bytes}]. Opens a full-screen viewer starting at products[index].
	function viewer(products, index, title) {
		let current = index || 0;
		const view = { scale: 1, rotation: 0, x: 0, y: 0, fit: 1 };
		const image = h("img", { alt: "", draggable: false });
		const stage = h("div", { class: "viewer-stage" }, image);
		const caption = h("div", { class: "title truncate" });
		const download = h("a", { class: "btn btn-small btn-icon", "aria-label": "Download image" }, icon("download", "icon-sm"));
		const full = h("button", { class: "btn btn-small", type: "button", hidden: true });
		const chips = h("div", { class: "viewer-products", hidden: products.length < 2 });
		const tool = (name, label, action) => h("button", { class: "btn btn-icon", type: "button", "aria-label": label, onclick: action }, icon(name));
		// A <dialog> opened with showModal() sits above everything else, including the recording details sheet.
		const root = h("dialog", { class: "viewer", "aria-label": title || "Image" },
			h("div", { class: "viewer-bar" }, caption, full, download, tool("x", "Close", () => root.close())),
			chips, stage,
			h("div", { class: "viewer-tools" },
				tool("zoom-out", "Zoom out", () => zoomBy(1 / 1.5)),
				tool("zoom-in", "Zoom in", () => zoomBy(1.5)),
				tool("rotate", "Rotate", () => { view.rotation = (view.rotation + 90) % 360; fit(); }),
				tool("expand", "Fit to screen", fit)));

		function apply() {
			image.style.transform = `translate(-50%, -50%) translate(${view.x}px, ${view.y}px) rotate(${view.rotation}deg) scale(${view.scale})`;
		}

		// Scale the picture so all of it is visible, whatever its rotation.
		function fit() {
			const turned = view.rotation % 180 !== 0;
			const width = turned ? image.naturalHeight : image.naturalWidth;
			const height = turned ? image.naturalWidth : image.naturalHeight;
			if (!width || !height) return;
			view.fit = Math.min(stage.clientWidth / width, stage.clientHeight / height);
			view.scale = view.fit;
			view.x = view.y = 0;
			apply();
		}

		function zoomBy(factor, centreX, centreY) {
			const next = Math.min(Math.max(view.scale * factor, view.fit * 0.5), Math.max(view.fit * 12, 4));
			const ratio = next / view.scale;
			// Keep the point under the finger (or cursor) in place while zooming.
			const offsetX = (centreX === undefined ? 0 : centreX - stage.clientWidth / 2);
			const offsetY = (centreY === undefined ? 0 : centreY - stage.clientHeight / 2);
			view.x = offsetX - (offsetX - view.x) * ratio;
			view.y = offsetY - (offsetY - view.y) * ratio;
			view.scale = next;
			apply();
		}

		function show(position) {
			current = position;
			const product = products[current];
			caption.textContent = [title, product.label].filter(Boolean).join(" · ");
			download.href = product.url + "?download=1";
			download.setAttribute("download", "");
			chips.querySelectorAll(".chip").forEach((chip, chipIndex) => chip.setAttribute("aria-pressed", String(chipIndex === current)));
			view.rotation = 0;
			const loadFull = () => {
				full.hidden = true;
				const picture = new Image();
				picture.onload = () => {
					if (products[current] !== product) return; // another image was chosen while this one loaded
					const previewWidth = image.naturalWidth;
					image.onload = () => {
						// The full image has more pixels than the preview; keep it the same size on screen.
						const ratio = previewWidth && image.naturalWidth ? previewWidth / image.naturalWidth : 1;
						if (Math.abs(view.scale - view.fit) < 1e-9) { fit(); return; }
						view.fit *= ratio;
						view.scale *= ratio;
						apply();
					};
					image.src = product.url;
				};
				picture.src = product.url;
			};
			image.onload = fit;
			image.src = product.thumb || product.url;
			if (product.thumb && (!product.bytes || product.bytes <= AUTO_LOAD_BYTES)) {
				loadFull();
			} else if (product.thumb) {
				full.hidden = false;
				full.textContent = `Full size (${megabytes(product.bytes)})`;
				full.onclick = loadFull;
			}
		}

		// Touch and mouse: drag with one pointer to move, pinch with two to zoom.
		const pointers = new Map();
		let pinchDistance = 0;
		let lastTap = 0;
		stage.addEventListener("pointerdown", (event) => {
			stage.setPointerCapture(event.pointerId);
			pointers.set(event.pointerId, { x: event.clientX, y: event.clientY });
			if (pointers.size === 2) {
				const [a, b] = [...pointers.values()];
				pinchDistance = Math.hypot(a.x - b.x, a.y - b.y);
			}
			if (pointers.size === 1) {
				const now = Date.now();
				if (now - lastTap < 300) {
					const box = stage.getBoundingClientRect();
					view.scale > view.fit * 1.05 ? fit() : zoomBy(2.5, event.clientX - box.left, event.clientY - box.top);
				}
				lastTap = now;
			}
		});
		stage.addEventListener("pointermove", (event) => {
			const previous = pointers.get(event.pointerId);
			if (!previous) return;
			pointers.set(event.pointerId, { x: event.clientX, y: event.clientY });
			if (pointers.size === 1) {
				view.x += event.clientX - previous.x;
				view.y += event.clientY - previous.y;
				apply();
			} else if (pointers.size === 2) {
				const [a, b] = [...pointers.values()];
				const distance = Math.hypot(a.x - b.x, a.y - b.y);
				const box = stage.getBoundingClientRect();
				if (pinchDistance) zoomBy(distance / pinchDistance, (a.x + b.x) / 2 - box.left, (a.y + b.y) / 2 - box.top);
				pinchDistance = distance;
			}
		});
		const release = (event) => { pointers.delete(event.pointerId); pinchDistance = 0; };
		stage.addEventListener("pointerup", release);
		stage.addEventListener("pointercancel", release);
		stage.addEventListener("wheel", (event) => {
			event.preventDefault();
			const box = stage.getBoundingClientRect();
			zoomBy(event.deltaY < 0 ? 1.2 : 1 / 1.2, event.clientX - box.left, event.clientY - box.top);
		}, { passive: false });

		// The Escape key closes a dialog by itself; the arrow keys step through the images of a pass.
		root.addEventListener("keydown", (event) => {
			if (event.key === "ArrowRight" && current < products.length - 1) show(current + 1);
			if (event.key === "ArrowLeft" && current > 0) show(current - 1);
		});
		root.addEventListener("close", () => {
			window.removeEventListener("resize", fit);
			const holder = document.getElementById("toasts");
			if (root.contains(holder)) document.body.append(holder);
			root.remove();
		});

		replace(chips, products.map((product, position) => h("button", { class: "chip", type: "button", onclick: () => show(position) }, product.label || "Image " + (position + 1))));
		window.addEventListener("resize", fit);
		document.body.append(root);
		root.showModal();
		show(current);
	}

	/* ---- Recording card ---------------------------------------------------- */

	function title(record) {
		return record.satellite || (record.trigger === "manual" ? "Manual recording" : "Recording");
	}

	function images(record) {
		const products = record.products.filter((product) => product.kind === "image");
		if (!products.length && record.image_url) products.push({ kind: "image", url: record.image_url, thumb: record.thumb_url, label: "" });
		return products;
	}

	function meta(record) {
		const parts = [SS.dateTime(record.start)];
		if (record.start && record.end) parts.push(SS.duration(record.end - record.start));
		if (record.frequency) parts.push(Number(record.frequency) ? SS.megahertz(record.frequency) : record.frequency);
		return parts.join(" · ");
	}

	function badges(record) {
		const result = [badge(SS.TYPE_LABELS[record.type] || record.type)];
		if (record.status !== "complete") result.push(badge(record.status[0].toUpperCase() + record.status.slice(1), SS.STATUS_KINDS[record.status] || ""));
		if (record.trigger === "manual") result.push(badge("Manual"));
		if (record.event_id) result.push(badge("SSTV event", "event"));
		return result;
	}

	function thumbs(record, limit) {
		const products = images(record);
		if (!products.length) return null;
		const shown = products.slice(0, limit || 4);
		return h("div", { class: "thumbs" }, shown.map((product, index) =>
			h("button", { class: "thumb", type: "button", "aria-label": "Open image " + (product.label || index + 1), onclick: () => viewer(products, index, title(record)) },
				h("img", { src: product.thumb || product.url, alt: "", loading: "lazy" }),
				index === shown.length - 1 && products.length > shown.length ? h("span", { class: "badge", style: "position:absolute;right:6px;bottom:6px" }, "+" + (products.length - shown.length)) : null)));
	}

	// One recording in a list. options.onChange runs after it was deleted or reprocessed.
	function card(record, options) {
		// Long transcripts are shortened to a few lines in the list; "Show all" reveals the rest.
		let transcript = null;
		if (record.transcript) {
			const text = h("div", { class: "transcript" + (record.transcript.length > 320 ? " clamp" : "") }, record.transcript);
			transcript = [text, record.transcript.length > 320 ? h("button", { class: "btn btn-ghost btn-small", type: "button", onclick: (event) => {
				const clamped = text.classList.toggle("clamp");
				event.currentTarget.textContent = clamped ? "Show all" : "Show less";
			} }, "Show all") : null];
		}
		return h("article", { class: "rec" },
			h("div", { class: "rec-head" },
				h("div", { class: "grow" },
					h("div", { class: "title truncate" }, title(record)),
					h("div", { class: "muted small" }, meta(record)),
					h("div", { class: "row-wrap", style: "margin-top:6px" }, badges(record))),
				h("button", { class: "btn btn-small", type: "button", onclick: () => details(record.id, options) }, "Details")),
			record.error ? h("div", { class: "small", style: "color:var(--bad);margin-top:8px" }, record.error) : null,
			record.audio_url ? h("audio", { controls: true, preload: "none", src: record.audio_url }) : null,
			thumbs(record),
			transcript,
			record.packet_count ? h("div", { class: "small muted", style: "margin-top:8px" }, `${record.packet_count} packet${record.packet_count === 1 ? "" : "s"} decoded`) : null);
	}

	async function details(id, options) {
		options = options || {};
		const view = SS.sheet("Recording");
		replace(view.body, h("div", { class: "empty" }, "Loading…"));
		let record;
		try {
			record = (await api("GET", "/api/recordings/" + encodeURIComponent(id))).recording;
		} catch (error) {
			replace(view.body, SS.notice("bad", error.message));
			return;
		}
		view.setTitle(title(record));
		const busyNow = record.status === "recording" || record.status === "processing";
		replace(view.body,
			h("div", { class: "row-wrap", style: "margin-bottom:10px" }, badges(record)),
			record.error ? SS.notice("bad", record.error) : null,
			record.audio_url ? h("audio", { controls: true, preload: "metadata", src: record.audio_url }) : null,
			thumbs(record, 12),
			record.transcript ? h("section", {}, h("h3", {}, "Transcript"), h("div", { class: "transcript", style: "margin-top:0" }, record.transcript)) : null,
			record.packets && record.packets.length ? h("section", {}, h("h3", {}, `Packets (${record.packets.length})`), h("pre", { class: "log" }, record.packets.join("\n"))) : null,
			h("section", {}, h("h3", {}, "Details"), SS.kv([
				["Started", record.start ? `${SS.dateTime(record.start)} (${SS.utcDay(record.start)})` : "—"],
				record.end && record.start ? ["Length", SS.duration(record.end - record.start)] : null,
				record.satellite ? ["Satellite", record.satellite + (record.norad ? ` (NORAD ${record.norad})` : "")] : null,
				record.frequency ? ["Frequency", Number(record.frequency) ? SS.megahertz(record.frequency) : record.frequency] : null,
				record.mode ? ["Mode", record.mode] : null,
				record.profile ? ["Profile", record.profile] : null,
				["Started by", { auto: "Schedule", manual: "Manual", event: "SSTV event" }[record.trigger] || record.trigger],
				record.max_elevation ? ["Highest point", Math.round(record.max_elevation) + "°"] : null,
				record.distance && record.distance !== "None" ? ["Distance at start", record.distance] : null,
				["Reference", record.id],
			])),
			record.notes.length ? h("section", {}, h("h3", {}, "Notes"), record.notes.map((note) => h("p", { class: "small" }, note))) : null,
			record.log ? h("section", {}, h("h3", {}, "Capture log"), h("pre", { class: "log" }, record.log)) : null,
			h("section", {}, h("h3", {}, "Files"), h("div", { class: "row-wrap" },
				record.audio_url ? h("a", { class: "btn btn-small", href: record.audio_url + "?download=1", download: "" }, icon("download", "icon-sm"), "Audio (MP3)") : null,
				images(record).map((product, index) => h("a", { class: "btn btn-small", href: product.url + "?download=1", download: "" }, icon("download", "icon-sm"), product.label || "Image " + (index + 1))),
				!record.audio_url && !images(record).length ? h("span", { class: "muted small" }, "No files are stored for this recording.") : null)));
		view.buttons(
			h("button", { class: "btn btn-danger", type: "button", disabled: busyNow, onclick: async () => {
				if (!await SS.confirm("Delete this recording and its files? This cannot be undone.", { action: "Delete", danger: true })) return;
				try {
					await api("DELETE", "/api/recordings/" + encodeURIComponent(id));
					view.close();
					SS.toast("Recording deleted.");
					if (options.onChange) options.onChange();
				} catch (error) { SS.fail(error); }
			} }, icon("trash"), "Delete"),
			h("button", { class: "btn", type: "button", disabled: busyNow, onclick: async (event) => {
				try {
					await SS.busy(event.currentTarget, () => api("POST", `/api/recordings/${encodeURIComponent(id)}/process`));
					view.close();
					SS.toast("Processing again. This can take a minute.");
					if (options.onChange) setTimeout(options.onChange, 2500);
				} catch (error) { /* already shown */ }
			} }, icon("refresh"), "Process again"));
	}

	return { viewer, card, details, images, title, meta, badges };
})();
