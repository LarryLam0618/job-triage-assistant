document.addEventListener("DOMContentLoaded", async () => {
  const form = document.getElementById("options-form");
  const baseUrlInput = document.getElementById("apiBaseUrl");
  const apiKeyInput = document.getElementById("apiKey");
  const statusEl = document.getElementById("status");

  const stored = await chrome.storage.local.get({
    apiBaseUrl: "http://127.0.0.1:8000",
    apiKey: "",
  });
  baseUrlInput.value = stored.apiBaseUrl;
  apiKeyInput.value = stored.apiKey;

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const apiBaseUrl = baseUrlInput.value.trim().replace(/\/+$/, "");
    const apiKey = apiKeyInput.value.trim();
    await chrome.storage.local.set({ apiBaseUrl, apiKey });
    statusEl.textContent = "Saved.";
  });
});
