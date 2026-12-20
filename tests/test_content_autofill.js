/**
 * test_content_autofill.js
 * Phase 7 Security & Safe Schema-Driven Autofill Tests for HireLens Apply Chrome Extension.
 *
 * Verifies:
 * 1. Zero hardcoded personal PII across chrome-extension/ files.
 * 2. Zero 127.0.0.1:8765 / localhost:8765 bridge references and zero <all_urls> permissions.
 * 3. Zero localStorage token storage (strictly chrome.storage.session) and zero initFloatingRadarBadge.
 * 4. CAPTCHA / Turnstile / reCAPTCHA / hCaptcha detection halts autofill immediately.
 * 5. Schema-driven autofill fills ONLY explicitly approved fillableFields, skips file & unapproved inputs,
 *    dispatches React-compatible events, and NEVER clicks any submit/apply button.
 */

const fs = require("fs");
const path = require("path");
const assert = require("assert");

const extDir = path.resolve(__dirname, "../chrome-extension");
const manifestPath = path.join(extDir, "manifest.json");
const backgroundPath = path.join(extDir, "background.js");
const contentPath = path.join(extDir, "content.js");
const popupJsPath = path.join(extDir, "popup.js");
const popupHtmlPath = path.join(extDir, "popup.html");

const manifestRaw = fs.readFileSync(manifestPath, "utf8");
const backgroundRaw = fs.readFileSync(backgroundPath, "utf8");
const contentRaw = fs.readFileSync(contentPath, "utf8");
const popupJsRaw = fs.readFileSync(popupJsPath, "utf8");
const popupHtmlRaw = fs.readFileSync(popupHtmlPath, "utf8");
const allExtSources = [manifestRaw, backgroundRaw, contentRaw, popupJsRaw, popupHtmlRaw].join("\n");

console.log("--- Starting HireLens Apply Extension Security & Autofill Tests ---");

// Test 1: Manifest hardening (zero <all_urls>, zero 8765 bridge)
{
  const manifest = JSON.parse(manifestRaw);
  assert.strictEqual(manifest.name, "HireLens Apply Extension");
  assert(
    !manifest.host_permissions.includes("<all_urls>"),
    "host_permissions must not include <all_urls>"
  );
  for (const cs of manifest.content_scripts) {
    assert(
      !cs.matches.includes("<all_urls>"),
      "content_scripts.matches must not include <all_urls>"
    );
    assert(
      cs.matches.includes("*://*.greenhouse.io/*") && cs.matches.includes("*://*.lever.co/*"),
      "content_scripts.matches must cover supported ATS domains"
    );
  }
  assert(!allExtSources.includes("127.0.0.1:8765"), "Must have zero 127.0.0.1:8765 bridge references");
  assert(!allExtSources.includes("localhost:8765"), "Must have zero localhost:8765 bridge references");
  assert(!allExtSources.includes("extension_bridge.py"), "Must have zero extension_bridge.py references");
  console.log("✔ Test 1 Passed: Manifest hardened (no <all_urls>, no localhost:8765 bridge).");
}

// Test 2: Zero hardcoded PII, zero localStorage token persistence, zero background radar badge
{
  const forbiddenPiiPatterns = [
    /chinmay/i,
    /maheshwari/i,
    /9460449962/,
    /yinolite/i,
    /jaipur engineering college/i,
    /initFloatingRadarBadge/,
    /localStorage/,
  ];
  for (const pat of forbiddenPiiPatterns) {
    assert(!pat.test(allExtSources), `Forbidden pattern found in extension source: ${pat}`);
  }
  assert(popupJsRaw.includes("chrome.storage.session"), "popup.js must store JWT in chrome.storage.session");
  console.log("✔ Test 2 Passed: Zero hardcoded PII, zero localStorage, zero floating badge tracking.");
}

// Minimal DOM mock for behavioral tests of content.js
class MockNode {
  constructor(tag, attrs = {}) {
    this.tagName = tag.toUpperCase();
    this.type = attrs.type || (tag === "input" ? "text" : "");
    this.id = attrs.id || "";
    this.name = attrs.name || "";
    this.placeholder = attrs.placeholder || "";
    this.value = attrs.value || "";
    this.checked = Boolean(attrs.checked);
    this.required = Boolean(attrs.required);
    this.disabled = Boolean(attrs.disabled);
    this.options = attrs.options || [];
    this.selectedIndex = attrs.selectedIndex || 0;
    this._explicitText = attrs.innerText !== undefined ? attrs.innerText : "";
    this.className = attrs.className || "";
    this.attributes = { ...attrs };
    this.style = {};
    this.parentElement = null;
    this.children = [];
    this._dispatchedEvents = [];
    this._clickCount = 0;
  }

  get previousElementSibling() {
    if (!this.parentElement) return null;
    const idx = this.parentElement.children.indexOf(this);
    return idx > 0 ? this.parentElement.children[idx - 1] : null;
  }

  get innerText() {
    if (this.children.length === 0) return this._explicitText;
    const parts = [];
    if (this._explicitText) parts.push(this._explicitText);
    for (const c of this.children) {
      if (c.innerText) parts.push(c.innerText);
    }
    return parts.join(" ");
  }

  set innerText(val) {
    this._explicitText = val;
  }

  getAttribute(name) {
    return this.attributes[name] !== undefined ? this.attributes[name] : null;
  }

  setAttribute(name, val) {
    this.attributes[name] = val;
  }

  focus() {}

  dispatchEvent(ev) {
    this._dispatchedEvents.push(ev.type);
    return true;
  }

  click() {
    this._clickCount++;
  }

  appendChild(child) {
    child.parentElement = this;
    this.children.push(child);
    return child;
  }

  cloneNode(deep) {
    const copy = new MockNode(this.tagName.toLowerCase(), {
      ...this.attributes,
      type: this.type,
      id: this.id,
      name: this.name,
      placeholder: this.placeholder,
      value: this.value,
      checked: this.checked,
      className: this.className,
    });
    copy.innerText = this._explicitText;
    if (deep) {
      for (const c of this.children) copy.appendChild(c.cloneNode(true));
    }
    return copy;
  }

  remove() {
    if (this.parentElement) {
      const idx = this.parentElement.children.indexOf(this);
      if (idx !== -1) this.parentElement.children.splice(idx, 1);
    }
  }

  closest(selector) {
    let curr = this.parentElement;
    while (curr) {
      if (curr.matches(selector)) return curr;
      curr = curr.parentElement;
    }
    return null;
  }

  matches(selector) {
    if (!selector) return false;
    const parts = selector.split(",").map((s) => s.trim());
    for (const part of parts) {
      if (part.toLowerCase() === this.tagName.toLowerCase()) return true;
      if (part.startsWith(".")) {
        const cls = part.slice(1);
        if (this.className.split(/\s+/).includes(cls)) return true;
      }
      const attrContains = part.match(/^([a-z0-9_-]*)\[([a-z0-9_-]+)\*='([^']+)'(?:\s+i)?\]$/i);
      if (attrContains) {
        const [, tagPart, attrName, needle] = attrContains;
        if (tagPart && tagPart.toLowerCase() !== this.tagName.toLowerCase()) continue;
        const val =
          attrName === "class"
            ? this.className
            : attrName === "id"
            ? this.id
            : this.getAttribute(attrName) || "";
        if (String(val).toLowerCase().includes(needle.toLowerCase())) return true;
      }
      const attrExact = part.match(/^([a-z0-9_-]*)\[([a-z0-9_-]+)="([^"]+)"\]$/i);
      if (attrExact) {
        const [, tagPart, attrName, exact] = attrExact;
        if (tagPart && tagPart.toLowerCase() !== this.tagName.toLowerCase()) continue;
        const val = this.getAttribute(attrName) || "";
        if (val === exact) return true;
      }
      const attrPresent = part.match(/^\[([a-z0-9_-]+)\]$/i);
      if (attrPresent) {
        if (this.getAttribute(attrPresent[1]) !== null) return true;
      }
    }
    return false;
  }

  querySelectorAll(selector) {
    const res = [];
    function traverse(node) {
      for (const child of node.children) {
        if (child.matches(selector)) res.push(child);
        traverse(child);
      }
    }
    traverse(this);
    return res;
  }
}

const rootDoc = new MockNode("div");
global.document = {
  title: "Software Engineer — Acme",
  getElementById: (id) => {
    function find(node) {
      if (node.id === id) return node;
      for (const c of node.children) {
        const f = find(c);
        if (f) return f;
      }
      return null;
    }
    return find(rootDoc);
  },
  querySelector: (sel) => {
    const list = rootDoc.querySelectorAll(sel);
    return list.length > 0 ? list[0] : null;
  },
  querySelectorAll: (sel) => rootDoc.querySelectorAll(sel),
  createElement: (tag) => new MockNode(tag),
  body: rootDoc,
};
global.window = {
  location: {
    href: "https://boards.greenhouse.io/acme/jobs/12345",
    hostname: "boards.greenhouse.io",
  },
  HTMLInputElement: { prototype: {} },
  HTMLTextAreaElement: { prototype: {} },
};
global.Event = class Event {
  constructor(type, opts) {
    this.type = type;
    this.bubbles = opts?.bubbles || false;
    this.cancelable = opts?.cancelable || false;
  }
};
global.CSS = { escape: (s) => s };
global.chrome = { runtime: { onMessage: { addListener: () => {} } } };

const {
  extractJobFromPage,
  detectBotChallenge,
  scanFormSchema,
  fillApprovedFields,
} = require(contentPath);

function resetDOM() {
  rootDoc.children = [];
  rootDoc._explicitText = "";
}

// Test 3: Job DOM extraction on supported Greenhouse page
{
  resetDOM();
  rootDoc.appendChild(new MockNode("h1", { className: "app-title", innerText: "Java Backend Engineer" }));
  rootDoc.appendChild(new MockNode("div", { className: "company-name", innerText: "Acme Cloud" }));
  rootDoc.appendChild(new MockNode("div", { className: "location", innerText: "Bengaluru, India" }));
  rootDoc.appendChild(
    new MockNode("div", {
      id: "content",
      innerText:
        "We are hiring a Java 21 and Spring Boot 3 Backend Engineer with 0-1 years experience in Bengaluru. Compensation is ₹16 - 20 LPA with full benefits.",
    })
  );

  const job = extractJobFromPage();
  assert.strictEqual(job.detectedProvider, "GREENHOUSE");
  assert.strictEqual(job.company, "Acme Cloud");
  assert.strictEqual(job.title, "Java Backend Engineer");
  assert.strictEqual(job.location, "Bengaluru, India");
  assert(job.jdText.includes("Spring Boot 3"));
  console.log("✔ Test 3 Passed: Greenhouse DOM job extraction works cleanly.");
}

// Test 4: CAPTCHA / Cloudflare Turnstile detection halts autofill immediately
{
  resetDOM();
  const form = rootDoc.appendChild(new MockNode("form"));
  const emailInput = form.appendChild(new MockNode("input", { id: "email", name: "email", type: "email" }));
  form.appendChild(new MockNode("div", { className: "cf-turnstile" }));

  const schema = scanFormSchema();
  assert.strictEqual(schema.hasCaptchaOrBotChallenge, true, "Must detect Cloudflare Turnstile");

  const fillResult = fillApprovedFields([
    { fieldKey: schema.fields[0].fieldKey, id: "email", name: "email", label: "Email", value: "dev@example.com" },
  ]);
  assert.strictEqual(fillResult.blocked, true);
  assert.strictEqual(fillResult.blockReason, "CAPTCHA_OR_BOT_CHALLENGE_DETECTED");
  assert.strictEqual(fillResult.filledCount, 0);
  assert.strictEqual(emailInput.value, "", "Must never fill any field when CAPTCHA is present");
  console.log("✔ Test 4 Passed: CAPTCHA / Turnstile halts autofill with zero fields modified.");
}

// Test 5: Schema-driven autofill fills ONLY approved fillableFields and NEVER clicks submit
{
  resetDOM();
  const form = rootDoc.appendChild(new MockNode("form"));

  const emailGroup = form.appendChild(new MockNode("div", { className: "form-group" }));
  emailGroup.appendChild(new MockNode("label", { for: "email", innerText: "Email Address" }));
  const emailInput = emailGroup.appendChild(new MockNode("input", { id: "email", name: "email", type: "email", required: true }));

  const workAuthGroup = form.appendChild(new MockNode("div", { className: "form-group" }));
  workAuthGroup.appendChild(new MockNode("label", { for: "work_auth", innerText: "Legally authorized to work?" }));
  const workAuthInput = workAuthGroup.appendChild(new MockNode("input", { id: "work_auth", name: "work_auth", type: "text", required: true }));

  const resumeInput = form.appendChild(new MockNode("input", { id: "resume_file", name: "resume", type: "file" }));
  const submitBtn = form.appendChild(new MockNode("button", { id: "submit_app", type: "submit", innerText: "Submit Application" }));
  const submitInput = form.appendChild(new MockNode("input", { id: "submit_input", type: "submit", value: "Apply Now" }));

  const schema = scanFormSchema();
  assert.strictEqual(schema.hasCaptchaOrBotChallenge, false);
  assert.strictEqual(schema.fields.length, 3, "Should detect email, work_auth, and file input (skipping submit controls)");
  assert.strictEqual(schema.fields[2].isFileUpload, true);

  // Only approve Email (NOT work_auth and NOT resume_file)
  const fillRes = fillApprovedFields([
    {
      fieldKey: schema.fields[0].fieldKey,
      id: "email",
      name: "email",
      label: "Email Address",
      value: "fixture@example.com",
    },
  ]);

  assert.strictEqual(fillRes.blocked, false);
  assert.strictEqual(fillRes.filledCount, 1);
  assert.strictEqual(emailInput.value, "fixture@example.com");
  assert(emailInput._dispatchedEvents.includes("input"));
  assert(emailInput._dispatchedEvents.includes("change"));
  assert(emailInput._dispatchedEvents.includes("blur"));

  // Unapproved sensitive field & file input MUST remain untouched
  assert.strictEqual(workAuthInput.value, "", "Unapproved sensitive field must NOT be filled");
  assert.strictEqual(resumeInput.value, "", "File input must NOT be modified");

  // Submit controls MUST NEVER be clicked
  assert.strictEqual(submitBtn._clickCount, 0, "Submit button must NEVER be clicked");
  assert.strictEqual(submitInput._clickCount, 0, "Submit input must NEVER be clicked");
  console.log("✔ Test 5 Passed: Schema-driven autofill fills only approved fields and never clicks submit.");
}

console.log("\nALL 5 HIRELENS APPLY EXTENSION TESTS PASSED! 🎉");
