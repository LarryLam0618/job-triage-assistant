async function setBadge(tabId, text, color) {
  await chrome.action.setBadgeText({ tabId, text });
  await chrome.action.setBadgeBackgroundColor({ tabId, color });
}

async function captureActiveTab(tab) {
  if (!tab || !tab.id) return;

  const { apiBaseUrl, apiKey } = await chrome.storage.local.get({
    apiBaseUrl: "http://127.0.0.1:8000",
    apiKey: "",
  });

  if (!apiKey) {
    await setBadge(tab.id, "KEY", "#f59e0b");
    chrome.runtime.openOptionsPage();
    return;
  }

  try {
    await chrome.scripting.executeScript({
      target: { tabId: tab.id },
      files: ["content/extractor.js"],
    });
    const results = await chrome.scripting.executeScript({
      target: { tabId: tab.id },
      func: () => window.__jobTriageExtract(),
    });
    const payload = results?.[0]?.result;
    if (!payload) {
      await setBadge(tab.id, "ERR", "#ef4444");
      return;
    }

    const resp = await fetch(`${apiBaseUrl}/api/jobs/capture`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-API-Key": apiKey,
      },
      body: JSON.stringify(payload),
    });

    if (resp.status === 202) {
      const data = await resp.json();
      await setBadge(tab.id, data.is_possible_duplicate ? "DUP?" : "Q+", "#22c55e");
    } else if (resp.status === 200) {
      await setBadge(tab.id, "DUP", "#38bdf8");
    } else {
      await setBadge(tab.id, "ERR", "#ef4444");
    }
  } catch {
    await setBadge(tab.id, "ERR", "#ef4444");
  }
}

chrome.action.onClicked.addListener(async (tab) => {
  await captureActiveTab(tab);
});

function openApplyPanel(tab) {
  if (!tab?.id) return;
  // Open first: sidePanel.open must run while the shortcut still counts as a user gesture.
  chrome.sidePanel.open({ tabId: tab.id }).catch(() => {});
  // The shortcut grants activeTab, so tab.url is readable here without the "tabs" permission.
  chrome.storage.session.set({ panelTarget: { url: tab.url || "", at: Date.now() } });
}

chrome.commands.onCommand.addListener(async (command, tab) => {
  if (command === "open-apply-panel") {
    openApplyPanel(tab);
    return;
  }
  if (command !== "capture-job") return;
  const [activeTab] = await chrome.tabs.query({ active: true, currentWindow: true });
  await captureActiveTab(activeTab);
});
