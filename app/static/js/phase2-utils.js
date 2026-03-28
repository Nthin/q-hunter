/* ═══════════════════════════════════════════════════════
   Shared Phase-2 Utilities
   Toast notifications, cross-page navigation helpers.
   ═══════════════════════════════════════════════════════ */

(function Phase2Utils() {
  "use strict";

  /* ─────────────────────────────────────────────────
     Toast Notification System
     Usage: window._toast.show("message")
            window._toast.show("error message", "error")
            window._toast.show("success!", "success", 5000)
     ───────────────────────────────────────────────── */
  const TOAST_CONTAINER_ID = "p2-toast-container";

  function ensureContainer() {
    let container = document.getElementById(TOAST_CONTAINER_ID);
    if (!container) {
      container = document.createElement("div");
      container.id = TOAST_CONTAINER_ID;
      container.className = "p2-toast-container";
      document.body.appendChild(container);
    }
    return container;
  }

  function showToast(message, type = "info", durationMs = 3500) {
    const container = ensureContainer();
    const toast = document.createElement("div");
    toast.className = `p2-toast p2-toast--${type}`;

    const icons = {
      info: "ℹ️",
      success: "✅",
      warning: "⚠️",
      error: "❌",
    };
    const icon = icons[type] || icons.info;

    toast.innerHTML = `
      <span class="p2-toast__icon">${icon}</span>
      <span class="p2-toast__message">${message}</span>
      <button class="p2-toast__close" type="button" aria-label="关闭">×</button>
    `;

    // Close button
    toast.querySelector(".p2-toast__close").addEventListener("click", () => {
      dismissToast(toast);
    });

    container.appendChild(toast);

    // Trigger entrance animation
    requestAnimationFrame(() => {
      toast.classList.add("p2-toast--visible");
    });

    // Auto-dismiss
    if (durationMs > 0) {
      setTimeout(() => dismissToast(toast), durationMs);
    }

    return toast;
  }

  function dismissToast(toast) {
    if (!toast || toast._dismissing) return;
    toast._dismissing = true;
    toast.classList.remove("p2-toast--visible");
    toast.classList.add("p2-toast--exit");
    toast.addEventListener("transitionend", () => {
      toast.remove();
    });
    // Fallback removal
    setTimeout(() => toast.remove(), 500);
  }

  /* ─────────────────────────────────────────────────
     Cross-Page Navigation Helpers
     Allows modules to navigate between pages
     without direct coupling to app.js internals.
     ───────────────────────────────────────────────── */
  function navigateToPage(pageName) {
    if (typeof handlePageSwitchRequest === "function") {
      handlePageSwitchRequest(pageName);
    } else if (typeof activatePage === "function") {
      activatePage(pageName);
    }
  }

  function navigateToSettings() {
    navigateToPage("settings");
  }

  function navigateToStrategies() {
    navigateToPage("strategies");
  }

  function navigateToSimulatorConsole() {
    navigateToPage("simulator-console");
  }

  function navigateToHistoricalEval() {
    navigateToPage("historical-eval");
  }

  /* ── Public API ── */
  window._toast = {
    show: showToast,
    info: (msg, dur) => showToast(msg, "info", dur),
    success: (msg, dur) => showToast(msg, "success", dur),
    warning: (msg, dur) => showToast(msg, "warning", dur),
    error: (msg, dur) => showToast(msg, "error", dur),
  };

  window._p2Nav = {
    to: navigateToPage,
    toSettings: navigateToSettings,
    toStrategies: navigateToStrategies,
    toSimulator: navigateToSimulatorConsole,
    toHistorical: navigateToHistoricalEval,
  };
})();
