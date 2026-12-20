/**
 * background.js — HireLens Apply Extension MV3 Service Worker
 * Manages Side Panel opening and selection context menu without background page tracking.
 */

if (chrome.sidePanel && chrome.sidePanel.setPanelBehavior) {
  chrome.sidePanel
    .setPanelBehavior({ openPanelOnActionClick: true })
    .catch((error) => console.warn("Side panel behavior warning:", error));
}

chrome.runtime.onInstalled.addListener(() => {
  chrome.contextMenus.removeAll(() => {
    chrome.contextMenus.create({
      id: "hirelens_extract_selection",
      title: "Evaluate Selected Job Description in HireLens Apply",
      contexts: ["selection"],
    });
  });
});

chrome.contextMenus.onClicked.addListener(async (info, tab) => {
  if (info.menuItemId === "hirelens_extract_selection" && tab && tab.id) {
    const storageArea = chrome.storage.session || chrome.storage.local;
    await storageArea.set({
      hirelens_selected_jd_text: info.selectionText,
      hirelens_page_url: tab.url || "",
      hirelens_page_title: tab.title || "",
    });

    if (chrome.sidePanel && chrome.sidePanel.open && tab.windowId) {
      try {
        await chrome.sidePanel.open({ windowId: tab.windowId });
      } catch (err) {
        console.warn("Could not open side panel programmatically:", err);
      }
    }
  }
});

chrome.action.onClicked.addListener(async (tab) => {
  if (chrome.sidePanel && chrome.sidePanel.open && tab && tab.windowId) {
    try {
      await chrome.sidePanel.open({ windowId: tab.windowId });
    } catch (err) {
      console.warn("Side panel open fallback error:", err);
    }
  }
});
