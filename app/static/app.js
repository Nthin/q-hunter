const state = {
  selectedEventId: null,
  events: [],
  eventsRequestToken: 0,
  detailRequestToken: 0,
};

const elements = {
  healthDot: document.getElementById("health-dot"),
  healthText: document.getElementById("health-text"),
  totalEvents: document.getElementById("total-events"),
  highSeverityEvents: document.getElementById("high-severity-events"),
  coveredSymbols: document.getElementById("covered-symbols"),
  strategyHintTitle: document.getElementById("strategy-hint-title"),
  strategyHintBody: document.getElementById("strategy-hint-body"),
  eventsTableBody: document.getElementById("events-table-body"),
  bootstrapButton: document.getElementById("bootstrap-button"),
  refreshButton: document.getElementById("refresh-button"),
  filterForm: document.getElementById("filter-form"),
  detailEmpty: document.getElementById("detail-empty"),
  detailContent: document.getElementById("detail-content"),
  detailEventType: document.getElementById("detail-event-type"),
  detailSymbol: document.getElementById("detail-symbol"),
  detailPolicy: document.getElementById("detail-policy"),
  detailBaselineScore: document.getElementById("detail-baseline-score"),
  detailBaselineStatus: document.getElementById("detail-baseline-status"),
  detailLobScore: document.getElementById("detail-lob-score"),
  detailLobStatus: document.getElementById("detail-lob-status"),
  detailRiskScore: document.getElementById("detail-risk-score"),
  detailWeakLabel: document.getElementById("detail-weak-label"),
  detailReasoning: document.getElementById("detail-reasoning"),
  detailTopFeatures: document.getElementById("detail-top-features"),
};

async function requestJson(url, options = {}) {
  const response = await fetch(url, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });

  if (!response.ok) {
    const payload = await response.json().catch(() => ({}));
    throw new Error(extractErrorMessage(payload, response.status));
  }

  return response.json();
}

async function loadHealth() {
  try {
    const payload = await requestJson("/health");
    elements.healthDot.classList.add("ok");
    elements.healthText.textContent = payload.status === "ok" ? "后台服务正常" : "后台服务异常";
  } catch (error) {
    elements.healthDot.classList.remove("ok");
    elements.healthText.textContent = error.message;
  }
}

async function loadSummary() {
  const payload = await requestJson("/api/dashboard/summary");
  elements.totalEvents.textContent = payload.total_events;
  elements.highSeverityEvents.textContent = payload.high_severity_events;
  elements.coveredSymbols.textContent = payload.covered_symbols;
  elements.strategyHintTitle.textContent = payload.top_event_type || "等待数据";
  elements.strategyHintBody.textContent = payload.strategy_hint;
}

function buildEventQuery() {
  const params = new URLSearchParams();
  const formData = new FormData(elements.filterForm);
  for (const [key, rawValue] of formData.entries()) {
    const value = String(rawValue).trim();
    if (value) {
      params.set(key, value);
    }
  }
  params.set("limit", "50");
  return params.toString();
}

async function loadEvents() {
  const requestToken = ++state.eventsRequestToken;
  const query = buildEventQuery();
  const payload = await requestJson(`/api/events?${query}`);

  if (requestToken !== state.eventsRequestToken) {
    return;
  }

  state.events = payload.items;
  renderEventsTable(payload.items);

  if (!payload.items.length) {
    clearDetail();
    return;
  }

  const preferredId = payload.items.some((item) => item.id === state.selectedEventId)
    ? state.selectedEventId
    : payload.items[0].id;
  await selectEvent(preferredId);
}

function renderEventsTable(events) {
  if (!events.length) {
    elements.eventsTableBody.innerHTML = '<tr><td colspan="6" class="empty-row">暂无事件，请先初始化演示数据。</td></tr>';
    return;
  }

  elements.eventsTableBody.innerHTML = events
    .map((event) => {
      const activeClass = event.id === state.selectedEventId ? "active" : "";
      const severity = event.severity == null ? "-" : Number(event.severity).toFixed(2);
      const eventType = escapeHtml(event.event_type);
      const symbol = escapeHtml(event.symbol);
      const sector = escapeHtml(event.sector || "-");
      const startTs = escapeHtml(event.start_ts);
      return `
        <tr class="${activeClass}" data-event-id="${event.id}">
          <td>${event.id}</td>
          <td>${eventType}</td>
          <td>${symbol}</td>
          <td>${sector}</td>
          <td>${startTs}</td>
          <td>${severity}</td>
        </tr>
      `;
    })
    .join("");

  for (const row of elements.eventsTableBody.querySelectorAll("tr[data-event-id]")) {
    row.addEventListener("click", () => {
      const eventId = Number(row.dataset.eventId);
      selectEvent(eventId).catch((error) => {
        showError(error.message);
      });
    });
  }
}

async function selectEvent(eventId) {
  state.selectedEventId = eventId;
  const requestToken = ++state.detailRequestToken;
  renderEventsTable(state.events);

  const [eventDetail, signal] = await Promise.all([
    requestJson(`/api/events/${eventId}`),
    requestJson(`/api/signals/from-event/${eventId}`),
  ]);

  if (requestToken !== state.detailRequestToken || state.selectedEventId !== eventId) {
    return;
  }

  elements.detailEmpty.classList.add("hidden");
  elements.detailContent.classList.remove("hidden");
  elements.detailEventType.textContent = eventDetail.event_type;
  elements.detailSymbol.textContent = `${eventDetail.symbol} · ${eventDetail.sector || "未分类行业"}`;
  elements.detailBaselineScore.textContent = formatScore(eventDetail.baseline_score);
  elements.detailBaselineStatus.textContent = eventDetail.baseline_status || "-";
  elements.detailLobScore.textContent = formatScore(eventDetail.lob_score);
  elements.detailLobStatus.textContent = eventDetail.lob_status || "-";
  elements.detailRiskScore.textContent = formatScore(signal.risk_score);
  elements.detailWeakLabel.textContent = eventDetail.weak_label_hit ? "命中弱标签" : "未命中弱标签";
  elements.detailReasoning.textContent = signal.reasoning;

  elements.detailPolicy.textContent = signal.policy_hint;
  elements.detailPolicy.className = `policy-pill ${signal.policy_hint.toLowerCase()}`;

  const features = eventDetail.top_features?.length ? eventDetail.top_features : signal.explain_topk;
  elements.detailTopFeatures.innerHTML = features.length
    ? features
        .map((item) => {
          const name = escapeHtml(item.name || item.feature || "-");
          const value = item.value ?? item.contribution;
          return `<li><span>${name}</span><strong>${Number(value).toFixed(4)}</strong></li>`;
        })
        .join("")
    : "<li><span>暂无解释特征</span><strong>-</strong></li>";
}

function clearDetail() {
  state.selectedEventId = null;
  elements.detailEmpty.classList.remove("hidden");
  elements.detailContent.classList.add("hidden");
}

function formatScore(value) {
  return value == null ? "-" : Number(value).toFixed(2);
}

async function bootstrap() {
  elements.bootstrapButton.disabled = true;
  elements.bootstrapButton.textContent = "初始化中…";
  try {
    await requestJson("/api/mvp/bootstrap", { method: "POST" });
    await Promise.all([loadSummary(), loadEvents()]);
  } catch (error) {
    showError(error.message);
  } finally {
    elements.bootstrapButton.disabled = false;
    elements.bootstrapButton.textContent = "初始化演示数据";
  }
}

async function refreshAll() {
  try {
    await Promise.all([loadHealth(), loadSummary(), loadEvents()]);
  } catch (error) {
    showError(error.message);
    throw error;
  }
}

elements.bootstrapButton.addEventListener("click", bootstrap);
elements.refreshButton.addEventListener("click", () => {
  refreshAll().catch(() => {});
});
elements.filterForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  try {
    await loadEvents();
  } catch (error) {
    showError(error.message);
  }
});

refreshAll().catch((error) => {
  showError(error.message);
});

function showError(message) {
  const safeMessage = escapeHtml(message || "发生未知错误");
  elements.eventsTableBody.innerHTML = `<tr><td colspan="6" class="empty-row">${safeMessage}</td></tr>`;
  elements.detailEmpty.classList.remove("hidden");
  elements.detailContent.classList.add("hidden");
  elements.detailEmpty.textContent = message || "发生未知错误";
  elements.healthDot.classList.remove("ok");
  elements.healthText.textContent = message || "发生未知错误";
}

function extractErrorMessage(payload, status) {
  const detail = payload?.detail;

  if (typeof detail === "string" && detail.trim()) {
    return detail;
  }

  if (Array.isArray(detail) && detail.length) {
    const parts = detail
      .map((item) => {
        if (typeof item === "string") {
          return item;
        }
        if (item && typeof item === "object" && typeof item.msg === "string") {
          return item.msg;
        }
        return null;
      })
      .filter(Boolean);

    if (parts.length) {
      return parts.join("；");
    }
  }

  if (detail && typeof detail === "object") {
    if (typeof detail.msg === "string" && detail.msg.trim()) {
      return detail.msg;
    }
    try {
      return JSON.stringify(detail);
    } catch {
      return `请求失败: ${status}`;
    }
  }

  return `请求失败: ${status}`;
}

function escapeHtml(value) {
  return String(value)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}
