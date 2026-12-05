import { n as e, r as t, t as n } from "./reading-tracker-5v2IhuzD.js";
// frontend/review-reader.ts
var r = [
	"pdf",
	"text",
	"document",
	"images",
	"image"
];
function i(e) {
	return r.find((t) => t === e) ?? "none";
}
function a(e) {
	let t = e.dataset;
	return {
		key: t.readerSource ?? "",
		kind: i(t.kind),
		format: t.format ?? "",
		filename: t.filename ?? "",
		size: t.size ?? "",
		baseUrl: t.baseUrl ?? "",
		downloadUrl: t.downloadUrl ?? "",
		bookUrl: t.bookUrl ?? "",
		hint: t.hint ?? "",
		positionUrl: t.positionUrl ?? "",
		position: o(t.position)
	};
}
function o(e) {
	let t = Number(e);
	return e && Number.isInteger(t) && t >= 1 ? t : null;
}
function s(e, t) {
	return Math.min(Math.max(e.position ?? 1, 1), Math.max(t, 1));
}
function c(e, t) {
	return `${e.baseUrl}text/?page=${t}`;
}
function l(e, t) {
	return `${e.baseUrl}document/?part=${t}`;
}
function u(e, t) {
	return `${e.baseUrl}pages/${t}/`;
}
function d(e) {
	return `${e.baseUrl}file/`;
}
function f(e) {
	let t = e.format ? e.format.toUpperCase() : "this file";
	return `${e.hint || `There is no in-browser preview for ${t}.`} Download the file to check it locally${e.bookUrl ? ", or request a conversion from the book page" : ""}.`;
}
async function p(e) {
	let t = await fetch(e, {
		credentials: "same-origin",
		headers: { Accept: "application/json" }
	}), n = null;
	try {
		n = await t.json();
	} catch {
		n = null;
	}
	if (!t.ok) {
		let e = n && typeof n == "object" && "error" in n ? String(n.error) : `The preview could not be loaded (HTTP ${t.status}).`;
		throw Error(e);
	}
	if (n === null) throw Error("The preview response was not readable.");
	return n;
}
async function m(e, t, n, r = {}) {
	return (await import("./review-reader-pdf-C54NjI8U.js")).renderPdf(e, t, n, r);
}
async function h(e, t, n) {
	let r = await fetch(e, {
		method: "POST",
		credentials: "same-origin",
		keepalive: !0,
		headers: {
			"Content-Type": "application/json",
			"X-CSRFToken": n
		},
		body: JSON.stringify(t)
	});
	if (!r.ok) throw Error(`position not saved (HTTP ${r.status})`);
}
function g(e) {
	return typeof e == "object" && !!e && typeof e.text == "string" && typeof e.page == "number" && typeof e.page_count == "number";
}
function _(e) {
	return typeof e == "object" && !!e && Array.isArray(e.parts);
}
function v(e, t, n) {
	let r = document.createElement(e);
	return t && (r.className = t), n !== void 0 && (r.textContent = n), r;
}
var y = class {
	root;
	toggleButton;
	body;
	viewer;
	meta;
	tabs;
	deps;
	generation = 0;
	pdfHandle = null;
	disposeView = () => void 0;
	tracksReading;
	tracker = null;
	activeKey = null;
	constructor(t, n = {}) {
		this.root = t, this.deps = {
			fetchJson: n.fetchJson ?? p,
			renderPdf: n.renderPdf ?? m,
			postJson: n.postJson ?? h,
			observeVisible: n.observeVisible ?? e,
			trackerOptions: n.trackerOptions ?? {}
		}, this.tracksReading = t.dataset.trackReading !== void 0, this.toggleButton = t.querySelector("[data-reader-toggle]"), this.body = t.querySelector("[data-reader-body]"), this.viewer = t.querySelector("[data-reader-viewer]"), this.meta = t.querySelector("[data-reader-meta]"), this.tabs = Array.from(t.querySelectorAll("[data-reader-source]")), this.toggleButton?.addEventListener("click", () => this.toggle()), t.querySelector("[data-reader-close]")?.addEventListener("click", () => this.close()), t.addEventListener("keydown", (e) => {
			e.key === "Escape" && this.isOpen && this.close();
		});
		for (let e of this.tabs) e.addEventListener("click", () => {
			this.select(e.dataset.readerSource ?? "");
		});
		for (let e of document.querySelectorAll("[data-reader-open]")) e.addEventListener("click", () => this.open(e.dataset.readerOpen));
		if (this.tracksReading) {
			let e = () => this.tracker?.activity();
			for (let n of [
				"scroll",
				"wheel",
				"keydown",
				"pointerdown"
			]) t.addEventListener(n, e, {
				capture: !0,
				passive: !0
			});
			document.addEventListener("visibilitychange", () => this.tracker?.visibilityChanged()), window.addEventListener("pagehide", () => void this.tracker?.flush());
		}
		let r = t.dataset.initialSource;
		r && this.tabs.some((e) => e.dataset.readerSource === r) && this.open(r);
	}
	get isOpen() {
		return this.root.classList.contains("is-open");
	}
	open(e) {
		this.root.classList.add("is-open"), this.body && (this.body.hidden = !1), this.toggleButton?.setAttribute("aria-expanded", "true"), e && e !== this.activeKey ? this.select(e) : this.activeKey === null && this.tabs.length > 0 ? this.select(this.tabs[0]?.dataset.readerSource ?? "") : this.tracksReading && this.tracker === null && this.activeKey !== null ? this.select(this.activeKey) : this.tracker?.activity(), this.root.querySelector("[data-reader-close]")?.focus();
	}
	close() {
		this.tracker?.close(), this.tracker = null, this.root.classList.remove("is-open"), this.body && (this.body.hidden = !0), this.toggleButton?.setAttribute("aria-expanded", "false"), this.toggleButton?.focus();
	}
	toggle() {
		this.isOpen ? this.close() : this.open();
	}
	async select(e) {
		let t = this.tabs.find((t) => t.dataset.readerSource === e);
		if (!t || !this.viewer) return;
		let n = a(t);
		this.generation += 1;
		let r = this.generation;
		this.activeKey = e;
		for (let e of this.tabs) e.setAttribute("aria-selected", e === t ? "true" : "false");
		this.pdfHandle?.destroy(), this.pdfHandle = null, this.disposeView(), this.disposeView = () => void 0, this.tracker?.close(), this.tracker = this.tracksReading && n.positionUrl ? this.newTracker(n, t) : null, this.viewer.classList.remove("has-frame"), this.viewer.replaceChildren(v("p", "review-reader-message muted", "Loading…")), this.renderMeta(n);
		let i = () => r === this.generation;
		try {
			await this.renderSource(n, i);
		} catch (e) {
			if (i()) {
				let t = e instanceof Error ? e.message : String(e);
				this.showMessage(n, `The preview could not be shown: ${t}`);
			}
		}
	}
	newTracker(e, t) {
		let r = this.root.dataset.csrfToken ?? "";
		return new n({
			now: () => Date.now(),
			send: async (n) => {
				t.dataset.position = String(n.position), await this.deps.postJson(e.positionUrl, n, r);
			},
			isVisible: () => document.visibilityState !== "hidden",
			focusInFrame: () => {
				let e = document.activeElement;
				return e instanceof HTMLIFrameElement && this.root.contains(e);
			},
			setTimeout: (e, t) => window.setTimeout(e, t),
			clearTimeout: (e) => window.clearTimeout(e),
			setInterval: (e, t) => window.setInterval(e, t),
			clearInterval: (e) => window.clearInterval(e)
		}, this.deps.trackerOptions);
	}
	report(e, t, n) {
		n() && this.tracker?.setPosition(e, t);
	}
	renderMeta(e) {
		if (!this.meta) return;
		let t = [
			e.filename,
			e.format.toUpperCase(),
			e.size
		].filter(Boolean), n = v("a", void 0, "Download");
		n.href = e.downloadUrl, this.meta.replaceChildren(document.createTextNode(`${t.join(" · ")} · `), n);
	}
	showMessage(e, t) {
		if (!this.viewer) return;
		let n = v("div", "review-reader-message");
		n.append(v("p", void 0, t));
		let r = v("a", "button", "Download file");
		if (r.href = e.downloadUrl, n.append(r), e.bookUrl) {
			let t = v("a", void 0, "Open the book page (conversions)");
			t.href = e.bookUrl, n.append(t);
		}
		this.viewer.classList.remove("has-frame"), this.viewer.replaceChildren(n);
	}
	async renderSource(e, t) {
		let n = this.viewer;
		if (n) switch (e.kind) {
			case "text":
				await this.renderText(e, n, t);
				return;
			case "document":
				await this.renderDocument(e, n, t);
				return;
			case "images":
				await this.renderImages(e, n, t);
				return;
			case "image": {
				let r = v("div", "review-reader-pages"), i = v("img");
				i.src = d(e), i.alt = e.filename, r.append(i), n.replaceChildren(r), this.report(1, 1, t);
				return;
			}
			case "pdf": {
				let r = v("div");
				n.replaceChildren(r);
				let i = this.root.dataset.pdfWorker ?? "", a = await this.deps.renderPdf(n, d(e), i, {
					startPage: e.position ?? 1,
					onPage: (e, n) => this.report(e, n, t)
				});
				if (!t()) {
					a.destroy();
					return;
				}
				r.remove(), this.pdfHandle = a, this.meta && this.meta.prepend(document.createTextNode(`${a.pageCount} pages · `));
				return;
			}
			default: this.showMessage(e, f(e));
		}
	}
	async renderText(e, n, r) {
		let i = v("pre"), a = v("button", "secondary review-reader-more", "Load more");
		a.type = "button";
		let o = v("p", "review-reader-message muted"), l = [], u = 1, d = 1, f = () => {
			this.disposeView(), this.disposeView = this.deps.observeVisible(l, n, (e) => this.report(e + 1, d, r));
		}, p = async () => {
			let t = await this.deps.fetchJson(c(e, u));
			if (!r()) return;
			if (!g(t)) throw Error("unexpected text response");
			let n = v("span");
			n.dataset.textPage = String(t.page), n.append(document.createTextNode(t.text)), i.append(n), l.push(n), d = t.page_count, u = t.page + 1, a.hidden = t.page >= t.page_count, o.textContent = t.truncated && t.page >= t.page_count ? "The preview stops here; download the file for the complete text." : "";
		};
		for (a.addEventListener("click", () => {
			a.disabled = !0, p().then(() => {
				r() && f();
			}).catch((e) => {
				o.textContent = e instanceof Error ? e.message : String(e);
			}).finally(() => {
				a.disabled = !1;
			});
		}), await p(); r() && u <= s(e, d);) await p();
		if (!r()) return;
		n.replaceChildren(i, a, o);
		let m = s(e, d);
		t(l[m - 1]), this.report(m, d, r), f();
	}
	async fetchParts(e) {
		let t = await this.deps.fetchJson(`${e.baseUrl}parts/`);
		if (!_(t) || t.parts.length === 0) throw Error("the file has no readable parts");
		return t;
	}
	async renderDocument(e, t, n) {
		let { parts: r } = await this.fetchParts(e);
		if (!n()) return;
		let i = v("iframe");
		i.setAttribute("sandbox", ""), i.setAttribute("referrerpolicy", "no-referrer"), i.title = `Preview of ${e.filename}`;
		let a = 1, o = v("select");
		o.setAttribute("aria-label", "Chapter");
		for (let e of r) {
			let t = v("option", void 0, `${e.index}. ${e.label}`);
			t.value = String(e.index), o.append(t);
		}
		let c = v("button", "secondary small-button", "Previous"), u = v("button", "secondary small-button", "Next");
		c.type = "button", u.type = "button";
		let d = (t) => {
			a = Math.min(Math.max(t, 1), r.length), o.value = String(a), c.disabled = a <= 1, u.disabled = a >= r.length, i.src = l(e, a), this.report(a, r.length, n);
		};
		if (o.addEventListener("change", () => d(Number(o.value))), c.addEventListener("click", () => d(a - 1)), u.addEventListener("click", () => d(a + 1)), d(s(e, r.length)), t.classList.add("has-frame"), r.length > 1) {
			let e = v("div", "review-reader-nav");
			e.append(c, o, u), t.replaceChildren(e, i);
		} else t.replaceChildren(i);
	}
	async renderImages(e, n, r) {
		let { parts: i } = await this.fetchParts(e);
		if (!r()) return;
		let a = v("div", "review-reader-pages"), o = [];
		for (let t of i) {
			let n = v("img");
			n.loading = "lazy", n.decoding = "async", n.alt = `Page ${t.index}: ${t.label}`, n.src = u(e, t.index), a.append(n), o.push(n);
		}
		n.replaceChildren(a);
		let c = s(e, i.length);
		t(o[c - 1]), this.report(c, i.length, r), this.disposeView = this.deps.observeVisible(o, n, (e) => this.report(e + 1, i.length, r));
	}
};
function b(e = document, t = {}) {
	return Array.from(e.querySelectorAll("[data-review-reader]")).filter((e) => e.dataset.readerReady !== "true").map((e) => (e.dataset.readerReady = "true", new y(e, t)));
}
b();
export { y as ReviewReader, l as documentPartUrl, d as fileUrl, b as initReviewReaders, u as pageImageUrl, o as parsePosition, i as parsePreviewKind, s as resumeAt, a as sourceFromElement, c as textPageUrl, f as unsupportedMessage };

//# sourceMappingURL=review-reader.js.map