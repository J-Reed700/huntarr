/* A small in-memory DOM for exercising the zero-build SPA under `node --test`.
   It implements only what music_scout/web/static uses: element trees, attributes,
   classList/dataset/style, events with bubbling, focus, and a CSS selector
   subset (tag, #id, .class, [attr], [attr=v], :not(), :scope, :first-of-type, descendant and
   child combinators, selector lists). */

export class FakeEvent {
  constructor(type, init = {}) {
    this.type = type;
    this.bubbles = !!init.bubbles;
    this.cancelable = init.cancelable !== false;
    Object.assign(this, init);
    this.defaultPrevented = false;
    this.target = null;
    this.currentTarget = null;
    this._stop = false;
  }
  preventDefault() { if (this.cancelable) this.defaultPrevented = true; }
  stopPropagation() { this._stop = true; }
}

export class FakeEventTarget {
  addEventListener(type, fn, opts) {
    if (!fn) return;
    this._listeners ??= {};
    (this._listeners[type] ??= []).push({ fn, once: !!(opts && opts.once) });
  }
  removeEventListener(type, fn) {
    const list = this._listeners?.[type];
    if (list) this._listeners[type] = list.filter((l) => l.fn !== fn);
  }
  _fire(ev) {
    ev.currentTarget = this;
    const prop = this["on" + ev.type];
    if (typeof prop === "function") prop.call(this, ev);
    for (const l of [...(this._listeners?.[ev.type] || [])]) {
      if (l.once) this.removeEventListener(ev.type, l.fn);
      l.fn.call(this, ev);
    }
  }
  dispatchEvent(ev) {
    ev.target ??= this;
    this._fire(ev);
    return !ev.defaultPrevented;
  }
}

export class FakeNode extends FakeEventTarget {
  constructor(doc) {
    super();
    this.ownerDocument = doc;
    this.parentNode = null;
    this.childNodes = [];
  }
  // A failed assert on a node must print a short tag, not walk the whole document graph.
  [Symbol.for("nodejs.util.inspect.custom")]() {
    if (!(this instanceof FakeElement)) return `#${this.nodeType === 3 ? "text" : "document"}`;
    const id = this.id ? `#${this.id}` : "";
    const cls = this.getAttribute("class") ? `.${this.getAttribute("class").trim().split(/\s+/).join(".")}` : "";
    return `<${this.tagName.toLowerCase()}${id}${cls}>`;
  }
  get parentElement() { return this.parentNode instanceof FakeElement ? this.parentNode : null; }
  get firstChild() { return this.childNodes[0] ?? null; }
  get lastChild() { return this.childNodes[this.childNodes.length - 1] ?? null; }
  get nextSibling() { const s = this.parentNode?.childNodes; return s ? s[s.indexOf(this) + 1] ?? null : null; }
  get isConnected() { for (let n = this; n; n = n.parentNode) if (n === this.ownerDocument) return true; return false; }
  get textContent() { return this.childNodes.map((c) => c.textContent).join(""); }
  set textContent(v) {
    for (const c of [...this.childNodes]) this.removeChild(c);
    if (v !== null && v !== undefined && v !== "") this.appendChild(this.ownerDocument.createTextNode(String(v)));
  }
  _adopt(n) { return typeof n === "string" ? this.ownerDocument.createTextNode(n) : n; }
  insertBefore(child, ref) {
    if (child.parentNode) child.parentNode.removeChild(child);
    child.parentNode = this;
    const i = ref ? this.childNodes.indexOf(ref) : -1;
    if (i < 0) this.childNodes.push(child); else this.childNodes.splice(i, 0, child);
    return child;
  }
  appendChild(child) { return this.insertBefore(child, null); }
  removeChild(child) {
    const i = this.childNodes.indexOf(child);
    if (i >= 0) { this.childNodes.splice(i, 1); child.parentNode = null; }
    const doc = this.ownerDocument;
    if (doc && doc.activeElement && child.contains(doc.activeElement)) doc.activeElement = doc.body;
    return child;
  }
  append(...nodes) { for (const n of nodes) this.appendChild(this._adopt(n)); }
  prepend(...nodes) { const ref = this.firstChild; for (const n of nodes) this.insertBefore(this._adopt(n), ref); }
  remove() { if (this.parentNode) this.parentNode.removeChild(this); }
  contains(n) { for (; n; n = n.parentNode) if (n === this) return true; return false; }
  dispatchEvent(ev) {
    ev.target ??= this;
    const path = [];
    for (let n = this; n; n = n.parentNode) path.push(n);
    if (path[path.length - 1] === this.ownerDocument && this.ownerDocument.defaultView) path.push(this.ownerDocument.defaultView);
    for (const n of ev.bubbles ? path : [this]) {
      n._fire(ev);
      if (ev._stop) break;
    }
    return !ev.defaultPrevented;
  }
}

export class FakeText extends FakeNode {
  constructor(doc, data) { super(doc); this.nodeType = 3; this.data = String(data); }
  get textContent() { return this.data; }
  set textContent(v) { this.data = String(v); }
}

class ClassList {
  constructor(el) { this.el = el; }
  _get() { return (this.el.getAttribute("class") || "").split(/\s+/).filter(Boolean); }
  _set(list) { this.el.setAttribute("class", list.join(" ")); }
  contains(c) { return this._get().includes(c); }
  add(...cs) { const l = this._get(); for (const c of cs) if (!l.includes(c)) l.push(c); this._set(l); }
  remove(...cs) { this._set(this._get().filter((c) => !cs.includes(c))); }
  toggle(c, force) {
    const on = force === undefined ? !this.contains(c) : !!force;
    if (on) this.add(c); else this.remove(c);
    return on;
  }
}

const kebab = (s) => s.replace(/[A-Z]/g, (m) => "-" + m.toLowerCase());
const FOCUSABLE_TAGS = new Set(["A", "BUTTON", "INPUT", "SELECT", "TEXTAREA"]);

export class FakeElement extends FakeNode {
  constructor(doc, tag) {
    super(doc);
    this.nodeType = 1;
    this.tagName = tag.toUpperCase();
    this.attributes = new Map();
    this.style = {};
    this.classList = new ClassList(this);
    this.dataset = new Proxy({}, {
      get: (_, k) => (typeof k === "string" ? this.getAttribute("data-" + kebab(k)) ?? undefined : undefined),
      set: (_, k, v) => { this.setAttribute("data-" + kebab(k), v); return true; },
      has: (_, k) => this.hasAttribute("data-" + kebab(k)),
      deleteProperty: (_, k) => { this.removeAttribute("data-" + kebab(k)); return true; },
    });
    this.scrollTop = 0; this.scrollLeft = 0;
  }
  get children() { return this.childNodes.filter((n) => n.nodeType === 1); }
  get localName() { return this.tagName.toLowerCase(); }
  getAttribute(k) { k = k.toLowerCase(); return this.attributes.has(k) ? this.attributes.get(k) : null; }
  setAttribute(k, v) { this.attributes.set(k.toLowerCase(), String(v)); }
  hasAttribute(k) { return this.attributes.has(k.toLowerCase()); }
  removeAttribute(k) { this.attributes.delete(k.toLowerCase()); }
  toggleAttribute(k, force) { const on = force === undefined ? !this.hasAttribute(k) : !!force; if (on) this.setAttribute(k, ""); else this.removeAttribute(k); return on; }
  get className() { return this.getAttribute("class") || ""; }
  set className(v) { this.setAttribute("class", v); }
  get id() { return this.getAttribute("id") || ""; }
  set id(v) { this.setAttribute("id", v); }
  get hidden() { return this.hasAttribute("hidden"); }
  set hidden(v) { this.toggleAttribute("hidden", !!v); }
  get disabled() { return this.hasAttribute("disabled"); }
  set disabled(v) { this.toggleAttribute("disabled", !!v); }
  get type() { return this.getAttribute("type") || (this.tagName === "INPUT" ? "text" : this.tagName === "BUTTON" ? "submit" : ""); }
  set type(v) { this.setAttribute("type", v); }
  get href() { return this.getAttribute("href") || ""; }
  set href(v) { this.setAttribute("href", v); }
  get placeholder() { return this.getAttribute("placeholder") || ""; }
  set placeholder(v) { this.setAttribute("placeholder", v); }
  get title() { return this.getAttribute("title") || ""; }
  set title(v) { this.setAttribute("title", v); }
  get value() {
    if (this._value !== undefined) return this._value;
    if (this.tagName === "SELECT") {
      const opts = this.querySelectorAll("option");
      const pick = opts.find((o) => o.selected) || opts[0];
      return pick ? pick.value : "";
    }
    if (this.tagName === "OPTION") return this.getAttribute("value") ?? this.textContent;
    if (this.tagName === "TEXTAREA") return this.textContent;
    return this.getAttribute("value") ?? "";
  }
  set value(v) {
    if (this.tagName === "SELECT") { for (const o of this.querySelectorAll("option")) o.selected = o.value === String(v); return; }
    this._value = String(v);
  }
  get selected() { return this._selected ?? this.hasAttribute("selected"); }
  set selected(v) { this._selected = !!v; }
  get checked() { return this._checked ?? this.hasAttribute("checked"); }
  set checked(v) { this._checked = !!v; }
  get tabIndex() {
    const t = this.getAttribute("tabindex");
    if (t !== null) return parseInt(t, 10);
    return FOCUSABLE_TAGS.has(this.tagName) ? 0 : -1;
  }
  set tabIndex(v) { this.setAttribute("tabindex", String(v)); }
  get offsetWidth() { return 0; }
  get offsetLeft() { return 0; }
  get scrollWidth() { return 0; }
  get scrollHeight() { return 0; }
  get clientWidth() { return 0; }
  get clientHeight() { return 0; }
  focus() {
    if (!this.isConnected) return;
    const doc = this.ownerDocument;
    if (doc.activeElement === this) return;
    doc.activeElement = this;
    this.dispatchEvent(new FakeEvent("focus"));
  }
  blur() { if (this.ownerDocument.activeElement === this) this.ownerDocument.activeElement = this.ownerDocument.body; }
  click() { this.dispatchEvent(new FakeEvent("click", { bubbles: true })); }
  select() {}
  scrollIntoView() {}
  getBoundingClientRect() { return { top: 0, left: 0, right: 0, bottom: 0, width: 0, height: 0 }; }
  matches(selector) { return matchesSelector(this, parseSelector(selector), null); }
  closest(selector) {
    const parsed = parseSelector(selector);
    for (let el = this; el; el = el.parentElement) if (matchesSelector(el, parsed, null)) return el;
    return null;
  }
  querySelectorAll(selector) {
    const parsed = parseSelector(selector);
    const out = [];
    const walk = (n) => { for (const c of n.children) { if (matchesSelector(c, parsed, this)) out.push(c); walk(c); } };
    walk(this);
    return out;
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] ?? null; }
}

export class FakeDocument extends FakeNode {
  constructor() {
    super(null);
    this.ownerDocument = this;
    this.nodeType = 9;
    this.documentElement = this.createElement("html");
    this.appendChild(this.documentElement);
    this.head = this.createElement("head");
    this.body = this.createElement("body");
    this.documentElement.append(this.head, this.body);
    this.activeElement = this.body;
    this.hidden = false;
    this.title = "";
    this.defaultView = null;
  }
  createElement(tag) { return new FakeElement(this, tag); }
  createTextNode(data) { return new FakeText(this, data); }
  getElementById(id) { return this.querySelector("#" + id); }
  querySelectorAll(selector) {
    const parsed = parseSelector(selector);
    const out = [];
    const walk = (n) => { for (const c of n.children) { if (matchesSelector(c, parsed, null)) out.push(c); walk(c); } };
    if (matchesSelector(this.documentElement, parsed, null)) out.push(this.documentElement);
    walk(this.documentElement);
    return out;
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] ?? null; }
}

// ---------- selectors ----------
const cache = new Map();

function splitTop(s, sep) {
  const parts = []; let depth = 0, quote = null, cur = "";
  for (const ch of s) {
    if (quote) { if (ch === quote) quote = null; cur += ch; continue; }
    if (ch === '"' || ch === "'") { quote = ch; cur += ch; continue; }
    if (ch === "(" || ch === "[") depth++;
    if (ch === ")" || ch === "]") depth--;
    if (ch === sep && depth === 0) { parts.push(cur); cur = ""; continue; }
    cur += ch;
  }
  parts.push(cur);
  return parts.map((p) => p.trim()).filter(Boolean);
}

function parseCompound(src) {
  const c = { tag: null, ids: [], classes: [], attrs: [], nots: [], scope: false, firstOfType: false };
  let i = 0;
  const ident = () => { const m = /^[-\w]+/.exec(src.slice(i)); if (!m) throw new Error(`bad selector near "${src.slice(i)}"`); i += m[0].length; return m[0]; };
  if (src[i] === "*") i++;
  else if (/[a-zA-Z]/.test(src[i] || "")) c.tag = ident().toUpperCase();
  while (i < src.length) {
    const ch = src[i];
    if (ch === "#") { i++; c.ids.push(ident()); }
    else if (ch === ".") { i++; c.classes.push(ident()); }
    else if (ch === "[") {
      const end = src.indexOf("]", i);
      const body = src.slice(i + 1, end); i = end + 1;
      const m = /^([-\w]+)\s*(?:=\s*(?:"([^"]*)"|'([^']*)'|([^\]]*)))?$/.exec(body.trim());
      c.attrs.push({ name: m[1], value: m[2] ?? m[3] ?? (m[4] !== undefined ? m[4].trim() : undefined) });
    } else if (src.startsWith(":not(", i)) {
      let depth = 0, j = i + 4;
      for (; j < src.length; j++) { if (src[j] === "(") depth++; else if (src[j] === ")" && --depth === 0) break; }
      c.nots.push(parseSelector(src.slice(i + 5, j))); i = j + 1;
    } else if (src.startsWith(":scope", i)) { c.scope = true; i += 6; }
    else if (src.startsWith(":first-of-type", i)) { c.firstOfType = true; i += 14; }
    else throw new Error(`unsupported selector "${src}"`);
  }
  return c;
}

function parseComplex(src) {
  const tokens = splitTop(src.replace(/\s*>\s*/g, " > ").trim(), " ");   // quote-aware: [aria-label='beet command']
  const parts = []; let comb = null;
  for (const t of tokens) {
    if (t === ">") { comb = ">"; continue; }
    parts.push({ comb: parts.length ? comb || " " : null, compound: parseCompound(t) });
    comb = null;
  }
  return parts;
}

export function parseSelector(selector) {
  if (!cache.has(selector)) cache.set(selector, splitTop(selector, ",").map(parseComplex));
  return cache.get(selector);
}

function matchCompound(el, c, scope) {
  if (c.scope && el !== scope) return false;
  if (c.firstOfType && el.parentElement?.children.find((s) => s.tagName === el.tagName) !== el) return false;
  if (c.tag && el.tagName !== c.tag) return false;
  for (const id of c.ids) if (el.id !== id) return false;
  for (const cls of c.classes) if (!el.classList.contains(cls)) return false;
  for (const a of c.attrs) {
    if (!el.hasAttribute(a.name)) return false;
    if (a.value !== undefined && el.getAttribute(a.name) !== a.value) return false;
  }
  for (const n of c.nots) if (matchesSelector(el, n, scope)) return false;
  return true;
}

function matchComplex(el, parts, i, scope) {
  if (!matchCompound(el, parts[i].compound, scope)) return false;
  if (i === 0) return true;
  if (parts[i].comb === ">") return !!el.parentElement && matchComplex(el.parentElement, parts, i - 1, scope);
  for (let p = el.parentElement; p; p = p.parentElement) if (matchComplex(p, parts, i - 1, scope)) return true;
  return false;
}

export function matchesSelector(el, parsed, scope) {
  return parsed.some((parts) => matchComplex(el, parts, parts.length - 1, scope));
}
