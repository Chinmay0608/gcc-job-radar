/**
 * content.js — HireLens Apply Extension Content Script
 *
 * Security & Safety Guarantees:
 * - Zero hardcoded personal data (PII) or localhost bridge calls.
 * - Zero background tracking badges on arbitrary websites.
 * - Extracts visible job descriptions and ATS form schemas only on explicit user action.
 * - Halts immediately if a CAPTCHA / Cloudflare Turnstile / reCAPTCHA / hCaptcha challenge is detected.
 * - Fills ONLY fields explicitly returned by HireLens in `fillableFields`.
 * - NEVER clicks any submit, apply, or navigation button.
 */

const BOT_CHALLENGE_SELECTORS = [
  "iframe[src*='recaptcha']",
  "iframe[src*='hcaptcha']",
  "iframe[src*='challenges.cloudflare.com']",
  "iframe[src*='arkoselabs']",
  "iframe[src*='funcaptcha']",
  ".g-recaptcha",
  ".h-captcha",
  ".cf-turnstile",
  "[data-sitekey]",
  "[id*='captcha' i]",
  "[class*='captcha' i]",
  "[id*='turnstile' i]",
  "[class*='turnstile' i]",
];

const BOT_CHALLENGE_TEXT_PATTERN =
  /\b(verify you are human|i am not a robot|human verification|complete the captcha|security check|cloudflare turnstile)\b/i;

function cleanText(text) {
  if (!text) return "";
  return String(text)
    .replace(/\r\n/g, "\n")
    .replace(/[ \t]+/g, " ")
    .replace(/\n\s*\n\s*\n+/g, "\n\n")
    .trim();
}

function detectProviderFromHost(hostname) {
  const host = (hostname || "").toLowerCase();
  if (host.includes("greenhouse.io")) return "GREENHOUSE";
  if (host.includes("lever.co")) return "LEVER";
  if (host.includes("ashbyhq.com")) return "ASHBY";
  if (host.includes("workdayjobs.com")) return "WORKDAY";
  if (host.includes("smartrecruiters.com")) return "SMARTRECRUITERS";
  if (host.includes("linkedin.com")) return "LINKEDIN";
  if (host.includes("indeed.com")) return "INDEED";
  if (host.includes("naukri.com")) return "NAUKRI";
  if (host.includes("wellfound.com")) return "WELLFOUND";
  if (host.includes("instahyre.com")) return "INSTAHYRE";
  return "EXTENSION_WEB";
}

function extractJsonLd() {
  try {
    const scripts = document.querySelectorAll("script[type='application/ld+json']");
    for (const s of scripts) {
      const raw = (s.innerText || s.textContent || "").trim();
      if (!raw) continue;
      const parsed = JSON.parse(raw);
      const items = Array.isArray(parsed)
        ? parsed
        : parsed["@graph"]
        ? parsed["@graph"]
        : [parsed];
      for (const item of items) {
        if (item && item["@type"] === "JobPosting") {
          const parsedDoc = new DOMParser().parseFromString(String(item.description || ""), "text/html");
          const hiringOrg = item.hiringOrganization;
          const companyName =
            typeof hiringOrg === "string"
              ? hiringOrg
              : hiringOrg && hiringOrg.name
              ? hiringOrg.name
              : "";
          const jobLoc = item.jobLocation;
          let location = "";
          if (jobLoc && jobLoc.address) {
            location = [jobLoc.address.addressLocality, jobLoc.address.addressCountry]
              .filter(Boolean)
              .join(", ");
          }
          return {
            title: item.title || "",
            company: companyName,
            location,
            jdText: cleanText((parsedDoc.body && parsedDoc.body.textContent) || ""),
          };
        }
      }
    }
  } catch {
    // Ignore malformed JSON-LD blocks
  }
  return null;
}

function queryText(selector) {
  const el = document.querySelector(selector);
  return el ? cleanText(el.innerText || el.textContent || "") : "";
}

function extractJobFromPage() {
  const host = (window.location.hostname || "").toLowerCase();
  const provider = detectProviderFromHost(host);
  let extracted = { title: "", company: "", location: "", jdText: "" };

  if (provider === "GREENHOUSE") {
    extracted = {
      title: queryText(".app-title, h1.app-title, #header h1, h1"),
      company: queryText(".company-name"),
      location: queryText(".location"),
      jdText: queryText("#content, #main_fields, .body"),
    };
  } else if (provider === "LEVER") {
    extracted = {
      title: queryText(".posting-headline h2, h2"),
      company: "",
      location: queryText(".posting-categories .location, .sort-by-time"),
      jdText: queryText(".section-wrapper.page-full-width, .content, .posting-page"),
    };
  } else if (provider === "ASHBY") {
    extracted = {
      title: queryText("h1.ashby-job-posting-heading, h1"),
      company: queryText(".ashby-job-posting-company-name"),
      location: queryText("[class*='location' i]"),
      jdText: queryText(".ashby-job-posting-description, [data-testid='job-description'], main"),
    };
  } else if (provider === "WORKDAY") {
    extracted = {
      title: queryText("[data-automation-id='jobPostingHeader'], h2"),
      company: "",
      location: queryText("[data-automation-id='locations']"),
      jdText: queryText("[data-automation-id='jobPostingDescription']"),
    };
  } else if (provider === "SMARTRECRUITERS") {
    extracted = {
      title: queryText(".job-title, h1.job-title"),
      company: queryText(".company-name, .job-company"),
      location: queryText(".job-location"),
      jdText: queryText(".job-sections, .job-detail, #st-jobDescription"),
    };
  } else if (provider === "LINKEDIN") {
    extracted = {
      title: queryText("h1.job-details-jobs-unified-top-card__job-title, .jobs-unified-top-card__job-title, h1"),
      company: queryText(".job-details-jobs-unified-top-card__company-name, .jobs-unified-top-card__company-name"),
      location: queryText(".job-details-jobs-unified-top-card__primary-description-container"),
      jdText: queryText("#job-details, .jobs-description__content, .jobs-description"),
    };
  } else if (provider === "INDEED") {
    extracted = {
      title: queryText(".jobsearch-JobInfoHeader-title, h1"),
      company: queryText("[data-testid='inlineHeader-companyName']"),
      location: queryText("[data-testid='inlineHeader-companyLocation']"),
      jdText: queryText("#jobDescriptionText"),
    };
  } else if (provider === "NAUKRI") {
    extracted = {
      title: queryText(".jd-header-title, h1"),
      company: queryText(".jd-header-comp-name, .comp-name"),
      location: queryText(".loc, .location"),
      jdText: queryText(".job-desc, .dang-inner-html"),
    };
  } else if (provider === "WELLFOUND") {
    extracted = {
      title: queryText("[data-test='JobTitle'], h1"),
      company: queryText("[data-test='CompanyName'], h2"),
      location: queryText("[data-test='JobLocation']"),
      jdText: queryText("[data-test='JobDescription'], main"),
    };
  } else if (provider === "INSTAHYRE") {
    extracted = {
      title: queryText(".job-title, h1"),
      company: queryText(".employer-name, .company-name"),
      location: queryText(".location"),
      jdText: queryText(".job-description, #job-description, main"),
    };
  }

  if (!extracted.jdText || extracted.jdText.length < 120) {
    const jsonLd = extractJsonLd();
    if (jsonLd) {
      extracted.title = extracted.title || jsonLd.title;
      extracted.company = extracted.company || jsonLd.company;
      extracted.location = extracted.location || jsonLd.location;
      if (jsonLd.jdText && jsonLd.jdText.length > extracted.jdText.length) {
        extracted.jdText = jsonLd.jdText;
      }
    }
  }

  if (!extracted.jdText || extracted.jdText.length < 120) {
    const fallbackEl =
      document.querySelector("main, article, [role='main'], .job-description") || document.body;
    if (fallbackEl) {
      extracted.jdText = cleanText(fallbackEl.innerText || fallbackEl.textContent || "");
    }
    if (!extracted.title) {
      extracted.title = queryText("h1") || (document.title || "").slice(0, 120);
    }
  }

  return {
    url: window.location.href || "",
    company: extracted.company,
    title: extracted.title,
    location: extracted.location,
    jdText: extracted.jdText,
    detectedProvider: provider,
  };
}

/**
 * Detects CAPTCHA / Turnstile / reCAPTCHA / hCaptcha / human-verification challenges.
 * Never attempts to solve, click, or bypass any challenge — strictly halts automation.
 */
function detectBotChallenge() {
  for (const selector of BOT_CHALLENGE_SELECTORS) {
    try {
      const match = document.querySelector(selector);
      if (match) {
        return {
          detected: true,
          reason: `Detected bot/CAPTCHA challenge element (${selector})`,
        };
      }
    } catch {
      // Ignore selector errors in lightweight DOM mocks
    }
  }

  const bodyText = (document.body && (document.body.innerText || document.body.textContent)) || "";
  if (BOT_CHALLENGE_TEXT_PATTERN.test(bodyText)) {
    return {
      detected: true,
      reason: "Detected human verification / CAPTCHA prompt text on page",
    };
  }

  return { detected: false, reason: null };
}

function extractFieldLabel(el) {
  if (el.id) {
    try {
      const escaped = typeof CSS !== "undefined" && CSS.escape ? CSS.escape(el.id) : el.id;
      const explicitLabel = document.querySelector(`label[for="${escaped}"]`);
      if (explicitLabel) {
        const text = cleanText(explicitLabel.innerText || explicitLabel.textContent || "");
        if (text) return text;
      }
    } catch {
      // ignore
    }
  }

  const ariaLabel = el.getAttribute && el.getAttribute("aria-label");
  if (ariaLabel && ariaLabel.trim()) {
    return cleanText(ariaLabel);
  }

  const container =
    el.closest &&
    el.closest("label, .form-group, .field, [class*='field'], [class*='question'], [class*='input-wrapper']");
  if (container && typeof container.cloneNode === "function") {
    const clone = container.cloneNode(true);
    if (clone.querySelectorAll) {
      clone.querySelectorAll("input, select, textarea, button").forEach((c) => c.remove());
    }
    const text = cleanText(clone.innerText || clone.textContent || "");
    if (text) return text;
  }

  const prev = el.previousElementSibling;
  if (prev && (prev.tagName === "LABEL" || prev.tagName === "SPAN" || prev.tagName === "DIV")) {
    const text = cleanText(prev.innerText || prev.textContent || "");
    if (text) return text;
  }

  if (el.placeholder && el.placeholder.trim()) {
    return cleanText(el.placeholder);
  }
  return cleanText(el.name || el.id || "");
}

function normalizeInputType(el) {
  const tag = (el.tagName || "").toUpperCase();
  if (tag === "TEXTAREA") return "TEXTAREA";
  if (tag === "SELECT") return "SELECT";
  const type = (el.type || "text").toLowerCase();
  if (type === "radio") return "RADIO";
  if (type === "checkbox") return "CHECKBOX";
  if (type === "number") return "NUMBER";
  if (type === "date" || type === "month") return "DATE";
  if (type === "url") return "URL";
  if (type === "file") return "FILE";
  return "TEXT";
}

function isSkippableInput(el) {
  const tag = (el.tagName || "").toUpperCase();
  if (tag !== "INPUT" && tag !== "TEXTAREA" && tag !== "SELECT") return true;
  if (el.disabled) return true;
  const type = (el.type || "").toLowerCase();
  if (
    type === "hidden" ||
    type === "submit" ||
    type === "button" ||
    type === "reset" ||
    type === "image" ||
    type === "password"
  ) {
    return true;
  }
  if (el.style && (el.style.display === "none" || el.style.visibility === "hidden")) {
    return true;
  }
  return false;
}

function buildStableFieldKey(el, label, idx) {
  const raw = el.id || el.name || label || `field_${idx + 1}`;
  const slug = String(raw)
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "_")
    .replace(/^_+|_+$/g, "");
  return slug ? `${slug}__${idx}` : `field__${idx}`;
}

/**
 * Scans visible ATS form controls and detects CAPTCHA / bot challenges.
 * Sends schema metadata only — never fills anything automatically.
 */
function scanFormSchema() {
  const challenge = detectBotChallenge();
  const controls = Array.from(document.querySelectorAll("input, textarea, select"));
  const fields = [];

  controls.forEach((el, idx) => {
    if (isSkippableInput(el)) return;
    const type = (el.type || "").toLowerCase();
    const inputType = normalizeInputType(el);
    const label = extractFieldLabel(el);
    const fieldKey = buildStableFieldKey(el, label, idx);

    if (typeof el.setAttribute === "function") {
      el.setAttribute("data-hirelens-field-key", fieldKey);
    }

    let options = [];
    if (inputType === "SELECT" && el.options) {
      options = Array.from(el.options)
        .map((o) => cleanText(o.text || o.value || ""))
        .filter(Boolean);
    }

    const required = Boolean(
      el.required || (el.getAttribute && el.getAttribute("aria-required") === "true")
    );

    fields.push({
      fieldKey,
      name: el.name || "",
      id: el.id || "",
      label: label || el.name || el.id || `Field ${idx + 1}`,
      inputType,
      required,
      options,
      isFileUpload: type === "file",
    });
  });

  return {
    pageUrl: window.location.href || "",
    hasCaptchaOrBotChallenge: challenge.detected,
    challengeReason: challenge.reason,
    fields,
  };
}

function setNativeInputValue(el, value) {
  if (!el || value === undefined || value === null) return false;
  const tag = (el.tagName || "").toLowerCase();
  try {
    if (typeof el.focus === "function") el.focus();
    const proto =
      tag === "textarea"
        ? window.HTMLTextAreaElement && window.HTMLTextAreaElement.prototype
        : window.HTMLInputElement && window.HTMLInputElement.prototype;
    const nativeSetter = proto ? Object.getOwnPropertyDescriptor(proto, "value")?.set : null;
    if (nativeSetter) {
      nativeSetter.call(el, String(value));
    } else {
      el.value = String(value);
    }
    el.dispatchEvent(new Event("input", { bubbles: true, cancelable: true }));
    el.dispatchEvent(new Event("change", { bubbles: true, cancelable: true }));
    el.dispatchEvent(new Event("blur", { bubbles: true, cancelable: true }));
    return true;
  } catch {
    el.value = String(value);
    return true;
  }
}

function setNativeSelectValue(el, targetValue) {
  if (!el || !el.options || !targetValue) return false;
  const target = String(targetValue).toLowerCase().trim();
  for (let i = 0; i < el.options.length; i++) {
    const opt = el.options[i];
    const text = (opt.text || "").toLowerCase().trim();
    const val = (opt.value || "").toLowerCase().trim();
    if (text === target || val === target || text.includes(target) || val.includes(target)) {
      el.selectedIndex = i;
      el.dispatchEvent(new Event("change", { bubbles: true, cancelable: true }));
      return true;
    }
  }
  return false;
}

function setNativeCheckboxValue(el, rawValue) {
  if (!el) return false;
  const normalized = String(rawValue).toLowerCase().trim();
  const shouldCheck =
    normalized === "true" || normalized === "yes" || normalized === "1" || normalized === "checked";
  el.checked = shouldCheck;
  el.dispatchEvent(new Event("input", { bubbles: true, cancelable: true }));
  el.dispatchEvent(new Event("change", { bubbles: true, cancelable: true }));
  el.dispatchEvent(new Event("blur", { bubbles: true, cancelable: true }));
  return true;
}

function findDomElementForField(field) {
  if (!field) return null;
  if (field.fieldKey) {
    const controls = Array.from(document.querySelectorAll("input, textarea, select"));
    const byAttr = controls.find(
      (el) => el.getAttribute && el.getAttribute("data-hirelens-field-key") === field.fieldKey
    );
    if (byAttr) return byAttr;
  }
  if (field.id) {
    const byId = document.getElementById(field.id);
    if (byId) return byId;
  }
  if (field.name) {
    const controls = Array.from(document.querySelectorAll("input, textarea, select"));
    const byName = controls.find((el) => el.name === field.name);
    if (byName) return byName;
  }
  return null;
}

/**
 * Fills ONLY fields explicitly approved and returned by HireLens in `fillableFields`.
 * Hard Guardrails:
 * 1. Immediately halts if `detectBotChallenge().detected === true`.
 * 2. Never fills file inputs, submit/button controls, or unapproved fields.
 * 3. NEVER clicks any submit or apply button.
 */
function fillApprovedFields(fillableFields) {
  const challenge = detectBotChallenge();
  if (challenge.detected) {
    return {
      blocked: true,
      blockReason: "CAPTCHA_OR_BOT_CHALLENGE_DETECTED",
      filledCount: 0,
      filledFields: [],
      skippedFields: [],
    };
  }

  if (!Array.isArray(fillableFields) || fillableFields.length === 0) {
    return {
      blocked: false,
      blockReason: null,
      filledCount: 0,
      filledFields: [],
      skippedFields: [],
    };
  }

  const filledFields = [];
  const skippedFields = [];

  for (const field of fillableFields) {
    if (!field || field.value === undefined || field.value === null || String(field.value).trim() === "") {
      continue;
    }
    const el = findDomElementForField(field);
    if (!el || isSkippableInput(el)) {
      skippedFields.push(field.label || field.fieldKey);
      continue;
    }

    const type = (el.type || "").toLowerCase();
    if (type === "file") {
      // File inputs require manual candidate upload for browser security
      skippedFields.push(field.label || field.fieldKey);
      continue;
    }

    let ok = false;
    const tag = (el.tagName || "").toUpperCase();
    if (tag === "SELECT") {
      ok = setNativeSelectValue(el, field.value);
    } else if (type === "checkbox") {
      ok = setNativeCheckboxValue(el, field.value);
    } else if (type === "radio") {
      const targetVal = String(field.value).toLowerCase().trim();
      const radioVal = String(el.value || "").toLowerCase().trim();
      if (radioVal === targetVal || radioVal.includes(targetVal)) {
        el.checked = true;
        el.dispatchEvent(new Event("change", { bubbles: true, cancelable: true }));
        ok = true;
      }
    } else {
      ok = setNativeInputValue(el, field.value);
    }

    if (ok) {
      filledFields.push(field.label || field.fieldKey);
    } else {
      skippedFields.push(field.label || field.fieldKey);
    }
  }

  return {
    blocked: false,
    blockReason: null,
    filledCount: filledFields.length,
    filledFields,
    skippedFields,
  };
}

if (typeof chrome !== "undefined" && chrome.runtime && chrome.runtime.onMessage) {
  chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
    if (!message || !message.action) return false;
    if (message.action === "extract_job_data") {
      sendResponse({ success: true, data: extractJobFromPage() });
      return true;
    }
    if (message.action === "scan_form_schema") {
      sendResponse({ success: true, data: scanFormSchema() });
      return true;
    }
    if (message.action === "fill_approved_fields") {
      const result = fillApprovedFields(message.fillableFields || []);
      sendResponse({ success: !result.blocked, data: result });
      return true;
    }
    return false;
  });
}

if (typeof module !== "undefined" && module.exports) {
  module.exports = {
    extractJobFromPage,
    detectBotChallenge,
    scanFormSchema,
    fillApprovedFields,
  };
}
