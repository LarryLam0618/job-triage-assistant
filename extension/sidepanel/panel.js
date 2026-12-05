import { DEFAULT_SETTINGS, buildSections, panelUrl, statusLine } from "./panel_logic.js";

const $ = (id) => document.getElementById(id);
let current = null;

async function settings() {
  return chrome.storage.local.get(DEFAULT_SETTINGS);
}

async function api(path, init = {}) {
  const { apiBaseUrl, apiKey } = await settings();
  if (!apiKey) throw new Error("Set the API key in the extension options first.");
  const resp = await fetch(path.startsWith("http") ? path : `${apiBaseUrl}${path}`, {
    ...init,
    headers: { "X-API-Key": apiKey, "Content-Type": "application/json", ...(init.headers || {}) },
  });
  if (!resp.ok) {
    let detail = `HTTP ${resp.status}`;
    try { detail = (await resp.json()).detail || detail; } catch {}
    throw new Error(detail);
  }
  return resp.json();
}

function renderSections(data) {
  const root = $("sections");
  root.replaceChildren();
  for (const section of buildSections(data)) {
    const h = document.createElement("h2");
    h.textContent = section.heading;
    root.append(h);
    for (const item of section.items) {
      const box = document.createElement("div");
      box.className = "item";
      const label = document.createElement("div");
      label.className = "label";
      label.textContent = item.label;
      const text = document.createElement("div");
      text.className = "text";
      text.textContent = item.text;
      const copy = document.createElement("button");
      copy.textContent = "Copy";
      copy.addEventListener("click", async () => {
        await navigator.clipboard.writeText(item.text);
        copy.textContent = "Copied";
        setTimeout(() => { copy.textContent = "Copy"; }, 1200);
      });
      const row = document.createElement("div");
      row.className = "row";
      row.append(copy);
      box.append(label, text, row);
      root.append(box);
    }
  }
}

function renderPicker(data) {
  const select = $("recent");
  select.replaceChildren();
  const placeholder = document.createElement("option");
  placeholder.textContent = data.recent?.length ? "Choose a job…" : "No packs yet";
  placeholder.value = "";
  select.append(placeholder);
  for (const job of data.recent || []) {
    const option = document.createElement("option");
    option.value = String(job.job_id);
    option.textContent = `${job.title || "Untitled"} · ${job.company || "Unknown"}`;
    if (data.job && data.job.job_id === job.job_id) option.selected = true;
    select.append(option);
  }
  $("picker").hidden = false;
}

function render(data) {
  current = data;
  $("error").textContent = "";
  $("title").textContent = data.job ? data.job.title || "Untitled role" : "Application helper";
  $("company").textContent = data.job
    ? [data.job.company, data.job.tier].filter(Boolean).join(" · ")
    : "";
  $("status").textContent = statusLine(data);
  $("open-pack").hidden = !data.job;
  $("applied-box").hidden = !data.job || data.job.triage_status === "APPLIED";
  renderPicker(data);
  renderSections(data);
}

async function load(target) {
  try {
    const { apiBaseUrl } = await settings();
    render(await api(panelUrl(apiBaseUrl, target)));
  } catch (err) {
    $("error").textContent = err.message;
  }
}

async function loadFromPage() {
  const { panelTarget } = await chrome.storage.session.get({ panelTarget: null });
  await load(panelTarget ? { url: panelTarget.url } : {});
}

$("refresh").addEventListener("click", () =>
  current?.job ? load({ jobId: current.job.job_id }) : loadFromPage()
);
$("recent").addEventListener("change", (event) => {
  if (event.target.value) load({ jobId: Number(event.target.value) });
});
$("open-pack").addEventListener("click", async () => {
  const { apiBaseUrl } = await settings();
  chrome.tabs.create({ url: `${apiBaseUrl}/ui/jobs/${current.job.job_id}/pack` });
});
$("mark-applied").addEventListener("click", async () => {
  if (!current?.job) return;
  if (!confirm("Did you already submit this application yourself?")) return;
  try {
    await api(`/api/jobs/${current.job.job_id}/applied`, { method: "POST", body: "{}" });
    await load({ jobId: current.job.job_id });
  } catch (err) {
    $("error").textContent = err.message;
  }
});
chrome.storage.session.onChanged.addListener((changes) => {
  if (changes.panelTarget) loadFromPage();
});

loadFromPage();
