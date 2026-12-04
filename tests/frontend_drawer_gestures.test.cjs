const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

function createHarness() {
  const listeners = new Map();
  const timers = [];

  class FakeElement {
    constructor(classes = [], parent = null) {
      this._classes = new Set(classes);
      this.parentElement = parent;
      this.dataset = {};
      this.open = false;
      this.offsetWidth = 400;
      this.scrollWidth = 400;
      this.clientWidth = 400;
      this._styles = new Map();
      this.style = {
        setProperty: (k, v) => this._styles.set(k, v),
        removeProperty: (k) => this._styles.delete(k),
        get transform() { return this._parent._styles.get("transform") || ""; },
        set transform(v) { this._parent._styles.set("transform", v); },
        get transition() { return this._parent._styles.get("transition") || ""; },
        set transition(v) { this._parent._styles.set("transition", v); },
        get opacity() { return this._parent._styles.get("opacity") || ""; },
        set opacity(v) { this._parent._styles.set("opacity", v); },
        _parent: this,
      };
      this.classList = {
        contains: (c) => this._classes.has(c),
        add: (c) => this._classes.add(c),
        remove: (c) => this._classes.delete(c),
      };
      this.cancelled = 0;
      this.closed = 0;
    }
    getBoundingClientRect() { return { left: 0, top: 0, width: this.offsetWidth, height: 600 }; }
    closest(selector) {
      const tokens = selector.split(",").map((s) => s.trim());
      let cur = this;
      while (cur) {
        for (const token of tokens) {
          if (token.startsWith(".") && cur.classList.contains(token.slice(1))) return cur;
        }
        cur = cur.parentElement;
      }
      return null;
    }
    dispatchEvent(event) {
      if (event.type === "cancel") this.cancelled += 1;
      return true;
    }
    close() {
      this.open = false;
      this.closed += 1;
    }
  }

  const dialogs = [];
  const doc = {
    body: new FakeElement(["body"]),
    activeElement: null,
    querySelectorAll(sel) {
      if (sel === "dialog[open]") return dialogs.filter((d) => d.open);
      return [];
    },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
  };

  const sandbox = {
    Element: FakeElement,
    Event: class { constructor(type, init = {}) { this.type = type; this.cancelable = !!init.cancelable; this.defaultPrevented = false; } preventDefault() { this.defaultPrevented = true; } },
    document: doc,
    performance: { now: () => 1000 },
    window: {
      innerWidth: 800,
      getComputedStyle: () => ({ overflowX: "visible" }),
      setTimeout: (fn) => { timers.push(fn); return timers.length; },
    },
  };
  sandbox.window.document = doc;
  const code = fs.readFileSync(path.join(__dirname, "..", "app", "static", "drawer-gestures.js"), "utf8");
  vm.runInNewContext(code, sandbox);

  function emit(type, event) {
    for (const fn of listeners.get(type) || []) fn(event);
  }
  function flushTimers() {
    while (timers.length) timers.shift()();
  }
  return { FakeElement, dialogs, emit, flushTimers, api: sandbox.window.DrawerGestures };
}

test("left-anchored drawers close on left swipe and ignore paper-tape strips", () => {
  const { FakeElement, dialogs, emit, flushTimers } = createHarness();
  const drawer = new FakeElement(["quick-score-drawer"]);
  drawer.open = true;
  dialogs.push(drawer);
  const header = new FakeElement(["quick-score-head"], drawer);
  const strip = new FakeElement(["score-strip"], drawer);

  // Touching inside .score-strip must not dismiss the drawer
  emit("touchstart", { touches: [{ clientX: 250, clientY: 120 }], target: strip, timeStamp: 100 });
  emit("touchmove", { touches: [{ clientX: 60, clientY: 120 }], timeStamp: 160, cancelable: true, preventDefault() {} });
  emit("touchend", {});
  flushTimers();
  assert.equal(drawer.open, true);
  assert.equal(drawer.cancelled, 0);

  // Swiping left on the drawer header dismisses it
  emit("touchstart", { touches: [{ clientX: 280, clientY: 40 }], target: header, timeStamp: 200 });
  emit("touchmove", { touches: [{ clientX: 120, clientY: 42 }], timeStamp: 260, cancelable: true, preventDefault() {} });
  emit("touchend", {});
  flushTimers();
  assert.equal(drawer.cancelled, 1);
  assert.equal(drawer.open, false);
});

test("right-anchored detail drawer closes on right swipe, not left swipe", () => {
  const { FakeElement, dialogs, emit, flushTimers } = createHarness();
  const detail = new FakeElement(["detail-drawer"]);
  detail.open = true;
  dialogs.push(detail);
  const content = new FakeElement(["detail-drawer-content"], detail);

  // Left swipe on a right drawer does not dismiss
  emit("touchstart", { touches: [{ clientX: 300, clientY: 100 }], target: content, timeStamp: 100 });
  emit("touchmove", { touches: [{ clientX: 100, clientY: 102 }], timeStamp: 160, cancelable: true, preventDefault() {} });
  emit("touchend", {});
  flushTimers();
  assert.equal(detail.open, true);

  // Right swipe dismisses the right drawer naturally
  emit("touchstart", { touches: [{ clientX: 100, clientY: 100 }], target: content, timeStamp: 300 });
  emit("touchmove", { touches: [{ clientX: 260, clientY: 105 }], timeStamp: 360, cancelable: true, preventDefault() {} });
  emit("touchend", {});
  flushTimers();
  assert.equal(detail.cancelled, 1);
  assert.equal(detail.open, false);
});
