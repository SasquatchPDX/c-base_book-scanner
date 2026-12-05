// frontend/reading-tracker.ts
var e = {
	debounceMs: 1500,
	flushMs: 3e4,
	idleMs: 12e4,
	frameIdleMs: 6e5,
	tickMs: 5e3
}, t = class {
	position = 1;
	total = 0;
	deps;
	options;
	open = !0;
	runningSince = null;
	lastActivity;
	lastFlush;
	accumulatedMs = 0;
	dirty = !1;
	debounce = null;
	ticker;
	constructor(t, n = {}) {
		this.deps = t, this.options = {
			...e,
			...n
		}, this.lastActivity = t.now(), this.lastFlush = this.lastActivity, this.ticker = t.setInterval(() => this.tick(), this.options.tickMs), this.activity();
	}
	get pendingSeconds() {
		return Math.floor(this.currentMs() / 1e3);
	}
	get running() {
		return this.runningSince !== null;
	}
	setPosition(e, t) {
		let n = e !== this.position || t !== this.total;
		this.position = Math.max(1, Math.floor(e)), this.total = Math.max(0, Math.floor(t)), this.activity(), n && (this.dirty = !0, this.scheduleReport());
	}
	activity() {
		this.lastActivity = this.deps.now(), this.open && this.deps.isVisible() && this.runningSince === null && (this.runningSince = this.lastActivity);
	}
	visibilityChanged() {
		this.deps.isVisible() ? this.activity() : (this.stopClock(this.deps.now()), this.flush());
	}
	async close() {
		this.open = !1, this.deps.clearInterval(this.ticker), this.debounce !== null && (this.deps.clearTimeout(this.debounce), this.debounce = null), this.stopClock(this.deps.now()), await this.flush();
	}
	async flush() {
		let e = this.deps.now();
		this.runningSince !== null && (this.accumulatedMs += e - this.runningSince, this.runningSince = e);
		let t = Math.floor(this.accumulatedMs / 1e3);
		if (this.dirty || t !== 0) {
			this.accumulatedMs -= t * 1e3, this.dirty = !1, this.lastFlush = e;
			try {
				await this.deps.send({
					position: this.position,
					total: this.total,
					seconds: t
				});
			} catch {
				this.accumulatedMs += t * 1e3, this.dirty = !0;
			}
		}
	}
	tick() {
		let e = this.deps.now(), t = this.deps.focusInFrame() ? this.options.frameIdleMs : this.options.idleMs;
		this.runningSince !== null && e - this.lastActivity >= t && this.stopClock(this.lastActivity + t), e - this.lastFlush >= this.options.flushMs && this.flush();
	}
	stopClock(e) {
		this.runningSince !== null && (this.accumulatedMs += Math.max(e - this.runningSince, 0), this.runningSince = null);
	}
	currentMs() {
		return this.accumulatedMs + (this.runningSince === null ? 0 : this.deps.now() - this.runningSince);
	}
	scheduleReport() {
		this.debounce !== null && this.deps.clearTimeout(this.debounce), this.debounce = this.deps.setTimeout(() => {
			this.debounce = null, this.flush();
		}, this.options.debounceMs);
	}
}, n = (e, t, n) => {
	if (typeof IntersectionObserver > "u" || e.length === 0) return () => void 0;
	let r = /* @__PURE__ */ new Set(), i = -1, a = new IntersectionObserver((t) => {
		for (let n of t) {
			let t = e.indexOf(n.target);
			t < 0 || (n.isIntersecting ? r.add(t) : r.delete(t));
		}
		if (r.size === 0) return;
		let a = Math.min(...r);
		a !== i && (i = a, n(a));
	}, {
		root: t,
		threshold: 0
	});
	for (let t of e) a.observe(t);
	return () => a.disconnect();
};
function r(e) {
	e?.scrollIntoView?.({ block: "start" });
}
export { n, r, t };

//# sourceMappingURL=reading-tracker-5v2IhuzD.js.map