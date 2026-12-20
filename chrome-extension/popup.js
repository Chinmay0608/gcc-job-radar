/**
 * popup.js — HireLens Apply Extension Side Panel Controller
 *
 * Security & Privacy Rules:
 * - Zero hardcoded PII and zero unauthenticated localhost bridge calls.
 * - API Base URL stored in chrome.storage.local (default http://localhost:8080).
 * - Scoped Extension JWT stored strictly in chrome.storage.session (session memory only).
 * - Fills ONLY fields explicitly returned by HireLens in `fillableFields`.
 * - Never triggers form submission; halts immediately on CAPTCHA / bot challenges.
 */

const DEFAULT_API_BASE = "http://localhost:8080";
const STORAGE_KEY_API_BASE = "hirelens_api_base_url";
const SESSION_KEY_TOKEN = "hirelens_extension_jwt";

const connectionStatus = document.getElementById("connection-status");
const inputApiBase = document.getElementById("input-api-base");
const inputExtToken = document.getElementById("input-ext-token");
const btnConnect = document.getElementById("btn-connect");
const btnDisconnect = document.getElementById("btn-disconnect");
const statusBanner = document.getElementById("status-banner");
const captchaBanner = document.getElementById("captcha-banner");

const btnExtractJob = document.getElementById("btn-extract-job");
const extractResult = document.getElementById("extract-result");
const extractCompanyTitle = document.getElementById("extract-company-title");
const extractMetrics = document.getElementById("extract-metrics");
const linkOpenHirelensJob = document.getElementById("link-open-hirelens-job");

const selectDraft = document.getElementById("select-draft");
const btnRefreshDrafts = document.getElementById("btn-refresh-drafts");
const btnScanForm = document.getElementById("btn-scan-form");

const fillableSection = document.getElementById("fillable-section");
const fillableHeading = document.getElementById("fillable-heading");
const fillableList = document.getElementById("fillable-list");
const btnFillApproved = document.getElementById("btn-fill-approved");

const blockedSection = document.getElementById("blocked-section");
const blockedHeading = document.getElementById("blocked-heading");
const blockedList = document.getElementById("blocked-list");
const linkReviewDraft = document.getElementById("link-review-draft");

const resumeUploadSection = document.getElementById("resume-upload-section");
const resumeUploadInfo = document.getElementById("resume-upload-info");
const btnDownloadBoundResume = document.getElementById("btn-download-bound-resume");

let apiBaseUrl = DEFAULT_API_BASE;
let extensionToken = "";
let activeDrafts = [];
let lastSchemaResponse = null;

function normalizeBaseUrl(raw) {
  const trimmed = (raw || "").trim().replace(/\/+$/, "");
  return trimmed || DEFAULT_API_BASE;
}

function showStatus(message, isError = false) {
  if (!statusBanner) return;
  statusBanner.textContent = message;
  statusBanner.className = `status-banner ${isError ? "banner-dismiss" : "banner-autofill"}`;
  statusBanner.classList.remove("hidden");
}

function clearStatus() {
  if (statusBanner) statusBanner.classList.add("hidden");
}

function setConnectedBadge(connected) {
  if (!connectionStatus) return;
  connectionStatus.className = `status-badge ${connected ? "status-online" : "status-offline"}`;
  const textEl = connectionStatus.querySelector(".status-text");
  if (textEl) textEl.textContent = connected ? "Connected" : "Disconnected";
  if (btnDisconnect) btnDisconnect.classList.toggle("hidden", !connected);
}

async function loadStoredConfig() {
  const localData = await chrome.storage.local.get([STORAGE_KEY_API_BASE]);
  apiBaseUrl = normalizeBaseUrl(localData[STORAGE_KEY_API_BASE]);
  if (inputApiBase) inputApiBase.value = apiBaseUrl;

  if (chrome.storage.session) {
    const sessionData = await chrome.storage.session.get([SESSION_KEY_TOKEN]);
    extensionToken = sessionData[SESSION_KEY_TOKEN] || "";
    if (inputExtToken && extensionToken) {
      inputExtToken.value = extensionToken;
    }
  }
}

async function saveConfig(nextBase, nextToken) {
  apiBaseUrl = normalizeBaseUrl(nextBase);
  extensionToken = (nextToken || "").trim();
  await chrome.storage.local.set({ [STORAGE_KEY_API_BASE]: apiBaseUrl });
  if (chrome.storage.session) {
    await chrome.storage.session.set({ [SESSION_KEY_TOKEN]: extensionToken });
  }
}

async function clearSessionToken() {
  extensionToken = "";
  if (inputExtToken) inputExtToken.value = "";
  if (chrome.storage.session) {
    await chrome.storage.session.remove([SESSION_KEY_TOKEN]);
  }
  activeDrafts = [];
  lastSchemaResponse = null;
  renderDraftOptions();
  hidePreviewSections();
  setConnectedBadge(false);
}

async function hirelensFetch(path, options = {}) {
  if (!extensionToken) {
    throw new Error("Paste your scoped HireLens Extension Token and click Connect first.");
  }
  const url = `${apiBaseUrl}${path}`;
  const res = await fetch(url, {
    ...options,
    headers: {
      Accept: "application/json",
      ...(options.body ? { "Content-Type": "application/json" } : {}),
      ...(options.headers || {}),
      Authorization: `Bearer ${extensionToken}`,
    },
  });

  if (res.status === 401 || res.status === 403) {
    setConnectedBadge(false);
    let detail = `Authentication rejected (HTTP ${res.status}). Generate a fresh Extension Token in HireLens.`;
    try {
      const errJson = await res.json();
      if (errJson && errJson.detail) detail = errJson.detail;
    } catch {
      // ignore
    }
    throw new Error(detail);
  }

  if (!res.ok) {
    let detail = `Request failed (HTTP ${res.status}).`;
    try {
      const errJson = await res.json();
      if (errJson && errJson.detail) detail = errJson.detail;
    } catch {
      // ignore
    }
    throw new Error(detail);
  }

  return res.json();
}

function renderDraftOptions() {
  if (!selectDraft) return;
  selectDraft.innerHTML = "";
  if (!activeDrafts.length) {
    const opt = document.createElement("option");
    opt.value = "";
    opt.textContent = "No active drafts found in HireLens";
    selectDraft.appendChild(opt);
    return;
  }
  for (const draft of activeDrafts) {
    const opt = document.createElement("option");
    opt.value = draft.id;
    opt.textContent = `${draft.company} — ${draft.jobTitle} (${draft.workflowStatus}, v${draft.version})`;
    selectDraft.appendChild(opt);
  }
}

function hidePreviewSections() {
  if (captchaBanner) captchaBanner.classList.add("hidden");
  if (fillableSection) fillableSection.classList.add("hidden");
  if (blockedSection) blockedSection.classList.add("hidden");
  if (resumeUploadSection) resumeUploadSection.classList.add("hidden");
}

async function refreshActiveDrafts() {
  clearStatus();
  const data = await hirelensFetch("/api/v1/apply/extension/drafts", { method: "GET" });
  activeDrafts = Array.isArray(data.items) ? data.items : [];
  setConnectedBadge(true);
  renderDraftOptions();
  showStatus(`Connected. Loaded ${activeDrafts.length} active draft(s).`);
}

async function queryActiveTabMessage(payload) {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  if (!tab || !tab.id) {
    throw new Error("No active browser tab found.");
  }
  return new Promise((resolve, reject) => {
    chrome.tabs.sendMessage(tab.id, payload, (response) => {
      if (chrome.runtime.lastError) {
        reject(
          new Error(
            "This page is not a supported HireLens ATS/job domain or needs a quick reload."
          )
        );
        return;
      }
      if (!response || !response.success) {
        reject(new Error("Could not read page content from active tab."));
        return;
      }
      resolve(response.data);
    });
  });
}

async function handleExtractJob() {
  clearStatus();
  try {
    const domJob = await queryActiveTabMessage({ action: "extract_job_data" });
    const data = await hirelensFetch("/api/v1/apply/extension/extract-job", {
      method: "POST",
      body: JSON.stringify(domJob),
    });

    if (extractResult) extractResult.classList.remove("hidden");
    const evalSummary = data.evaluationSummary || {};
    if (extractCompanyTitle) {
      extractCompanyTitle.textContent = `${evalSummary.company || domJob.company} — ${evalSummary.title || domJob.title}`;
    }
    if (extractMetrics) {
      extractMetrics.textContent = `Fit ${evalSummary.fitScore ?? 0}/100 · ${evalSummary.eligibilityStatus || "EVALUATED"} · ${evalSummary.salaryClassification || "UNDISCLOSED"}`;
    }
    if (linkOpenHirelensJob) {
      const targetPath = data.existingDraftId ? `/apply/drafts/${data.existingDraftId}` : "/apply";
      linkOpenHirelensJob.href = `${apiBaseUrl}${targetPath}`;
      linkOpenHirelensJob.textContent = data.existingDraftId
        ? "Open Existing Draft in HireLens →"
        : "Prepare Draft in HireLens →";
    }
    showStatus("Job extracted and evaluated in HireLens.");
  } catch (err) {
    showStatus(err.message, true);
  }
}

async function handleScanForm() {
  clearStatus();
  hidePreviewSections();
  const draftId = selectDraft ? selectDraft.value : "";
  const draft = activeDrafts.find((d) => d.id === draftId);
  if (!draft) {
    showStatus("Select an active Application Draft first.", true);
    return;
  }

  try {
    const schema = await queryActiveTabMessage({ action: "scan_form_schema" });
    const response = await hirelensFetch("/api/v1/apply/extension/form-schema", {
      method: "POST",
      body: JSON.stringify({
        draftId: draft.id,
        expectedVersion: draft.version,
        pageUrl: schema.pageUrl,
        hasCaptchaOrBotChallenge: Boolean(schema.hasCaptchaOrBotChallenge),
        fields: schema.fields || [],
      }),
    });

    lastSchemaResponse = response;

    if (response.blocked) {
      if (captchaBanner) captchaBanner.classList.remove("hidden");
      showStatus(`Autofill halted: ${response.blockReason}`, true);
      return;
    }

    const fillable = response.fillableFields || [];
    const blocked = response.blockedFieldsRequiringReview || [];
    const fileUploads = response.fileUploadFields || [];

    if (fillableSection && fillableHeading && fillableList) {
      fillableHeading.textContent = `Ready to Fill (${fillable.length})`;
      fillableList.innerHTML = "";
      fillable.forEach((f) => {
        const li = document.createElement("li");
        li.textContent = `${f.label}: ${f.value} [${f.source}]`;
        fillableList.appendChild(li);
      });
      fillableSection.classList.remove("hidden");
      if (btnFillApproved) btnFillApproved.disabled = fillable.length === 0;
    }

    if (blocked.length > 0 && blockedSection && blockedHeading && blockedList) {
      blockedHeading.textContent = `Blocked — Needs Confirmation in HireLens (${blocked.length})`;
      blockedList.innerHTML = "";
      blocked.forEach((b) => {
        const li = document.createElement("li");
        li.textContent = `${b.label} (${b.sensitivityLevel}) — ${b.reason}`;
        blockedList.appendChild(li);
      });
      if (linkReviewDraft) {
        linkReviewDraft.href = `${apiBaseUrl}/apply/drafts/${draft.id}`;
      }
      blockedSection.classList.remove("hidden");
    }

    if (fileUploads.length > 0 && resumeUploadSection && resumeUploadInfo) {
      const firstUpload = fileUploads[0];
      resumeUploadInfo.textContent = `Bound resume: ${firstUpload.resumeFilename || "resume.pdf"}. Download and attach manually to "${firstUpload.label}".`;
      resumeUploadSection.classList.remove("hidden");
    }

    const approvalTag = response.isApproved
      ? `APPROVED (v${response.approvedVersion})`
      : "UNAPPROVED (Preview/Fill Only)";
    showStatus(
      `${approvalTag} · ${fillable.length} fillable, ${blocked.length} blocked for review.`
    );
  } catch (err) {
    showStatus(err.message, true);
  }
}

async function handleFillApproved() {
  clearStatus();
  if (!lastSchemaResponse || lastSchemaResponse.blocked) {
    showStatus("Scan the form first before filling.", true);
    return;
  }
  const fillable = lastSchemaResponse.fillableFields || [];
  if (!fillable.length) {
    showStatus("No approved fillable fields to insert.", true);
    return;
  }

  try {
    const result = await queryActiveTabMessage({
      action: "fill_approved_fields",
      fillableFields: fillable,
    });
    if (result.blocked) {
      if (captchaBanner) captchaBanner.classList.remove("hidden");
      showStatus(`Autofill halted: ${result.blockReason}`, true);
      return;
    }
    showStatus(
      `Filled ${result.filledCount} approved field(s). Submit manually after reviewing.`
    );
  } catch (err) {
    showStatus(err.message, true);
  }
}

async function handleDownloadBoundResume() {
  clearStatus();
  const draftId = selectDraft ? selectDraft.value : "";
  const draft = activeDrafts.find((d) => d.id === draftId);
  if (!draft) return;

  try {
    const res = await fetch(`${apiBaseUrl}/api/v1/apply/drafts/${encodeURIComponent(draft.id)}/resume-file`, {
      method: "GET",
      headers: { Authorization: `Bearer ${extensionToken}` },
    });
    if (!res.ok) {
      throw new Error(`Could not download bound resume (HTTP ${res.status}).`);
    }
    const blob = await res.blob();
    const url = URL.createObjectURL(blob);
    const filename = draft.resumeFilename || "resume.pdf";
    if (chrome.downloads && chrome.downloads.download) {
      await chrome.downloads.download({ url, filename, saveAs: false });
    } else {
      const a = document.createElement("a");
      a.href = url;
      a.download = filename;
      a.click();
    }
    showStatus(`Downloaded bound resume: ${filename}`);
  } catch (err) {
    showStatus(err.message, true);
  }
}

document.addEventListener("DOMContentLoaded", async () => {
  await loadStoredConfig();
  if (extensionToken) {
    try {
      await refreshActiveDrafts();
    } catch {
      setConnectedBadge(false);
    }
  }

  if (btnConnect) {
    btnConnect.addEventListener("click", async () => {
      try {
        await saveConfig(inputApiBase.value, inputExtToken.value);
        await refreshActiveDrafts();
      } catch (err) {
        showStatus(err.message, true);
      }
    });
  }

  if (btnDisconnect) {
    btnDisconnect.addEventListener("click", () => clearSessionToken());
  }

  if (btnExtractJob) {
    btnExtractJob.addEventListener("click", handleExtractJob);
  }

  if (btnRefreshDrafts) {
    btnRefreshDrafts.addEventListener("click", async () => {
      try {
        await refreshActiveDrafts();
      } catch (err) {
        showStatus(err.message, true);
      }
    });
  }

  if (btnScanForm) {
    btnScanForm.addEventListener("click", handleScanForm);
  }

  if (btnFillApproved) {
    btnFillApproved.addEventListener("click", handleFillApproved);
  }

  if (btnDownloadBoundResume) {
    btnDownloadBoundResume.addEventListener("click", handleDownloadBoundResume);
  }
});
