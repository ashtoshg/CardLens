/* CardLens Frontend Application */

const state = {
  months: 12,
  msCapOffset: null,
  msFilter: "all",
  msCapAutoSwitched: false,
  milestonesData: null,
  overview: null,
  auditData: null,
  charts: {},
  selectedFiles: [],
  syncPollTimer: null,
  lastSyncedTxns: 0,
  aiStatus: null,
  aiMessages: [],
  aiBusy: false,
  theme: document.documentElement.getAttribute("data-theme") || "light",
};

function isDarkTheme() {
  return document.documentElement.getAttribute("data-theme") === "dark";
}

function chartTheme() {
  const dark = isDarkTheme();
  return {
    grid: dark ? "rgba(148, 163, 184, 0.14)" : "#f1f5f9",
    tick: dark ? "#94a3b8" : "#64748b",
    legend: dark ? "#cbd5e1" : "#334155",
    cardBar: dark ? "#6366f1" : "#0f172a",
    donutBorder: dark ? "#111827" : "#ffffff",
  };
}

function applyChartDefaults() {
  if (typeof Chart === "undefined") return;
  const ct = chartTheme();
  Chart.defaults.color = ct.tick;
  Chart.defaults.borderColor = ct.grid;
  Chart.defaults.font.family = "'Inter', -apple-system, BlinkMacSystemFont, sans-serif";
}

function applyTheme(theme, rerender = true) {
  const t = theme === "dark" ? "dark" : "light";
  state.theme = t;
  document.documentElement.setAttribute("data-theme", t);
  try { localStorage.setItem("cardlens_theme", t); } catch (_) {}
  const btn = document.getElementById("btn-theme-toggle");
  if (btn) {
    btn.textContent = t === "dark" ? "☀️" : "🌙";
    btn.title = t === "dark" ? "Switch to Light Mode" : "Switch to Dark Mode";
  }
  applyChartDefaults();
  if (rerender && state.overview && !state.overview.empty) {
    renderMonthlyChart(state.overview.monthly_trend);
    renderUpiSplitChart(state.overview.kpis);
    renderCategoryChart(state.overview.categories);
    renderCardChart(state.overview.cards);
    renderCategoryStackChart(state.overview.monthly_category_stack);
    renderYearlyChart(state.overview.yearly_evolution);
    renderHeatmap(state.overview.heatmap);
    renderBarbellChart(state.overview.barbell);
    renderDowChart(state.overview.day_of_week);
    if (state.currentView === "credit") loadCreditScore();
    if (state.currentView === "recommender") loadRecommendations("auto", false);
  }
}

const VIEW_META = {
  overview: ["Dashboard", "Your complete credit card spending snapshot in plain English"],
  journey: ["Card Journey", "How your monthly categories, yearly spend, and card wallet evolved over time"],
  insights: ["Spend Insights", "Card × Category heatmap, ticket-size barbell, and weekly spending rhythm"],
  transactions: ["Transactions Explorer", "Search, filter, and audit every parsed debit and refund"],
  points: ["Reward Points Tracker", "Unredeemed points parsed directly from your latest PDF statements"],
  audit: ["Reward Audit & Dispute Checker", "Verify whether banks credited your full points/cashback and draft claim emails"],
  milestones: ["Milestones, Caps & Fee Waivers", "Track monthly 10%/5% caps, quarterly milestones, and annual renewal fee waivers"],
  credit: ["Credit Score & Bureau Reports", "Track CIBIL, Experian, CRIF High Mark & Equifax scores, hard enquiries, and utilization"],
  recommender: ["Best Cards For You", "Dynamic AI card stack & ROI optimizer grounded in your actual spend"],
  connect: ["Connect & Import", "Connect Gmail via OAuth 2.0 or drag-and-drop password-protected statement PDFs"],
};

const VIEW_TO_PATH = {
  overview: "/",
  journey: "/journey",
  insights: "/insights",
  transactions: "/transactions",
  points: "/points",
  audit: "/reward-audit",
  milestones: "/milestones",
  credit: "/credit-score",
  recommender: "/best-cards",
  connect: "/connect",
};

const PATH_TO_VIEW = {
  "/": "overview",
  "/dashboard": "overview",
  "/journey": "journey",
  "/insights": "insights",
  "/transactions": "transactions",
  "/points": "points",
  "/reward-audit": "audit",
  "/milestones": "milestones",
  "/credit-score": "credit",
  "/best-cards": "recommender",
  "/connect": "connect",
};

function viewFromLocation() {
  const cleanPath = (window.location.pathname || "/").replace(/\/+$/, "") || "/";
  return PATH_TO_VIEW[cleanPath] || "overview";
}

function fmtINR(n) {
  const num = Number(n || 0);
  return "₹" + Math.round(num).toLocaleString("en-IN");
}

function fmtCompactINR(n) {
  const num = Number(n || 0);
  if (Math.abs(num) >= 100000) return "₹" + (num / 100000).toFixed(2) + "L";
  if (Math.abs(num) >= 1000) return "₹" + (num / 1000).toFixed(1) + "k";
  return "₹" + Math.round(num);
}

function escapeHtml(s) {
  return String(s ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function showToast(msg, type = "info") {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.className = `toast ${type}`;
  el.classList.remove("hidden");
  setTimeout(() => el.classList.add("hidden"), 6000);
}

function switchView(viewName, { pushHistory = true } = {}) {
  if (!VIEW_META[viewName]) viewName = "overview";
  state.currentView = viewName;
  document.querySelectorAll(".nav-item").forEach((b) => {
    b.classList.toggle("active", b.dataset.view === viewName);
  });
  document.querySelectorAll(".view").forEach((v) => {
    v.classList.toggle("active", v.id === `view-${viewName}`);
  });
  const [title, sub] = VIEW_META[viewName] || ["CardLens", ""];
  document.getElementById("page-title").textContent = title;
  document.getElementById("page-subtitle").textContent = sub;
  document.title = `${title} — CardLens`;

  if (pushHistory && window.history?.pushState) {
    const targetPath = VIEW_TO_PATH[viewName] || "/";
    const curPath = (window.location.pathname || "/").replace(/\/+$/, "") || "/";
    if (curPath !== targetPath) {
      window.history.pushState({ view: viewName }, "", targetPath);
    }
  }

  // Show the 6M/12M/24M/All window picker ONLY on views that actually filter by it
  const wp = document.getElementById("window-picker");
  if (wp) {
    const usesWindow = viewName === "overview" || viewName === "insights";
    wp.classList.toggle("hidden", !usesWindow);
  }

  // Only show the "Statements loaded" coverage banner on Dashboard & Connect tabs
  if (state.overview && state.overview.data_coverage) {
    renderCoverageBanner(state.overview.data_coverage);
  }

  if (viewName === "transactions") loadTransactions();
  if (viewName === "points") loadPoints();
  if (viewName === "audit") loadAudit();
  if (viewName === "milestones") loadMilestones();
  if (viewName === "credit") loadCreditScore();
  if (viewName === "recommender") loadRecommendations();
  renderContextStarterChips(viewName);
  if (viewName === "connect") {
    loadGmailStatus();
    loadStatementCoverage();
  }
}

function destroyChart(key) {
  if (state.charts[key]) {
    state.charts[key].destroy();
    delete state.charts[key];
  }
}

async function loadOverview() {
  const res = await fetch(`/api/overview?months=${state.months}`);
  const data = await res.json();
  state.overview = data;

  const emptyEl = document.getElementById("empty-state");
  if (data.empty) {
    emptyEl.classList.remove("hidden");
    return;
  }
  emptyEl.classList.add("hidden");

  renderCoverageBanner(data.data_coverage);
  renderKPIs(data.kpis, data.window_months);
  renderPlainInsights(data.plain_insights);
  renderMonthlyChart(data.monthly_trend);
  renderUpiSplitChart(data.kpis);
  renderCategoryChart(data.categories);
  renderCardChart(data.cards);
  renderTopMerchants(data.top_merchants);
  renderCategoryStackChart(data.monthly_category_stack);
  renderYearlyChart(data.yearly_evolution);
  renderYearlyTable(data.yearly_evolution);
  renderCardTimeline(data.card_timeline, data.data_coverage);
  renderHeatmap(data.heatmap);
  renderBarbellChart(data.barbell);
  renderDowChart(data.day_of_week);
  populateTxFilters(data);
}

function renderPlainInsights(list) {
  const card = document.getElementById("plain-insights-card");
  const ul = document.getElementById("plain-insights-list");
  if (!card || !ul) return;
  if (!list || !list.length) {
    card.classList.add("hidden");
    return;
  }
  card.classList.remove("hidden");
  ul.innerHTML = list.map((txt) => `<li>${escapeHtml(txt)}</li>`).join("");
}

function renderCategoryStackChart(stack) {
  destroyChart("catStack");
  const ctx = document.getElementById("chart-cat-stack");
  if (!ctx || !stack || !stack.months || !stack.months.length) return;
  const palette = ["#2563eb", "#7c3aed", "#059669", "#f59e0b", "#ec4899", "#94a3b8"];
  state.charts.catStack = new Chart(ctx, {
    type: "bar",
    data: {
      labels: stack.months,
      datasets: stack.series.map((s, idx) => ({
        label: s.name,
        data: s.values,
        backgroundColor: palette[idx % palette.length],
        borderRadius: 3,
      })),
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      plugins: {
        legend: { position: "top" },
        tooltip: { callbacks: { label: (c) => `${c.dataset.label}: ${fmtINR(c.raw)}` } },
      },
      scales: {
        x: { stacked: true, grid: { display: false } },
        y: { stacked: true, ticks: { callback: (v) => fmtCompactINR(v) }, grid: { color: chartTheme().grid } },
      },
    },
  });
}

function renderYearlyChart(years) {
  destroyChart("yearly");
  const ctx = document.getElementById("chart-yearly");
  if (!ctx || !years || !years.length) return;
  state.charts.yearly = new Chart(ctx, {
    type: "bar",
    data: {
      labels: years.map((y) => y.year),
      datasets: [
        {
          type: "bar",
          label: "Monthly Avg Spend (₹)",
          data: years.map((y) => y.monthly_avg),
          backgroundColor: "#3b82f6",
          borderRadius: 6,
          yAxisID: "y",
        },
        {
          type: "line",
          label: "Active Cards",
          data: years.map((y) => y.active_cards),
          borderColor: "#f59e0b",
          backgroundColor: "#f59e0b",
          borderWidth: 3,
          pointRadius: 5,
          tension: 0.25,
          yAxisID: "y1",
        },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      plugins: {
        legend: { position: "top" },
        tooltip: {
          callbacks: {
            label: (c) =>
              c.dataset.yAxisID === "y"
                ? `${c.dataset.label}: ${fmtINR(c.raw)}`
                : `${c.dataset.label}: ${c.raw} cards`,
          },
        },
      },
      scales: {
        y: { position: "left", ticks: { callback: (v) => fmtCompactINR(v) }, grid: { color: chartTheme().grid } },
        y1: { position: "right", beginAtZero: true, grid: { drawOnChartArea: false }, ticks: { stepSize: 2 } },
        x: { grid: { display: false } },
      },
    },
  });
}

function renderYearlyTable(years) {
  const tbody = document.getElementById("yearly-table-body");
  if (!tbody || !years) return;
  tbody.innerHTML = years
    .map(
      (y) => `
      <tr>
        <td><strong>${escapeHtml(y.year)}</strong></td>
        <td class="num">${y.active_months}</td>
        <td class="num"><span class="badge badge-blue">${y.active_cards} cards</span></td>
        <td class="num">${fmtINR(y.avg_ticket)}</td>
        <td class="num">${fmtINR(y.monthly_avg)}</td>
        <td class="num"><strong>${fmtINR(y.net_spend)}</strong></td>
      </tr>`
    )
    .join("");
}

function renderCardTimeline(list, cov) {
  const container = document.getElementById("card-timeline-container");
  if (!container || !list || !list.length || !cov) return;

  const toIdx = (ym) => {
    const [y, m] = ym.split("-").map(Number);
    return y * 12 + (m - 1);
  };
  const minIdx = toIdx(cov.earliest_month);
  const maxIdx = Math.max(toIdx(cov.latest_month), minIdx + 1);
  const span = maxIdx - minIdx + 1;

  container.innerHTML = list
    .map((c) => {
      const startPct = ((toIdx(c.first_month) - minIdx) / span) * 100;
      const endPct = ((toIdx(c.last_month) - minIdx + 1) / span) * 100;
      const widthPct = Math.max(endPct - startPct, 4);
      return `
      <div class="tl-row">
        <div class="tl-card-name" title="${escapeHtml(c.card)}">${escapeHtml(c.card)}</div>
        <div class="tl-track">
          <div class="tl-bar" style="left:${startPct.toFixed(1)}%;width:${widthPct.toFixed(1)}%;" title="${escapeHtml(c.first_month)} → ${escapeHtml(c.last_month)} (${c.active_months} active months)">
            ${fmtMonth(c.first_month)} – ${fmtMonth(c.last_month)}
          </div>
        </div>
        <div class="tl-meta">
          <strong>${fmtCompactINR(c.net_spend)}</strong>
          <span>${c.tx_count} txns</span>
        </div>
      </div>`;
    })
    .join("");
}

function fmtMonth(ym) {
  if (!ym || !/^\d{4}-\d{2}/.test(ym)) return ym || "—";
  const [y, m] = ym.split("-");
  const names = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
  return `${names[Number(m) - 1] || m} ${y}`;
}

function renderCoverageBanner(cov) {
  const banner = document.getElementById("coverage-banner");
  const curView = state.currentView || "overview";
  const showOnThisTab = curView === "overview" || curView === "connect";
  if (!banner || !showOnThisTab || !cov || !cov.earliest_date || !cov.latest_date) {
    if (banner) banner.classList.add("hidden");
    return;
  }
  banner.classList.remove("hidden");
  document.getElementById("coverage-range").textContent =
    `Statements loaded: ${fmtMonth(cov.earliest_month)} → ${fmtMonth(cov.latest_month)} (${cov.total_months} months)`;
  document.getElementById("coverage-next").textContent =
    `Latest transaction: ${cov.latest_date} · Next sync will only fetch missing statements after ${fmtMonth(cov.latest_month)}.`;
}

function renderKPIs(k, winMonths) {
  const cards = [
    {
      label: `Net Spend (${winMonths}M)`,
      value: fmtINR(k.ltm_net_spend),
      sub: `${fmtINR(k.monthly_avg)} / mo avg • ${k.ltm_txns.toLocaleString("en-IN")} txns`,
    },
    {
      label: "All-Time Tracked",
      value: fmtINR(k.all_time_net),
      sub: `${k.total_txns.toLocaleString("en-IN")} clean txns across ${k.distinct_cards} cards`,
    },
    {
      label: "True Local UPI QR",
      value: fmtINR(k.local_upi_qr_spend),
      sub: `${fmtINR(k.local_upi_qr_monthly)} / mo • ${k.upi_all_tx_pct}% of all txns via UPI`,
    },
    {
      label: "Refunds & Credits",
      value: fmtINR(k.ltm_refunds),
      sub: `Gross billed: ${fmtINR(k.ltm_gross_spend)}`,
    },
  ];
  document.getElementById("kpi-grid").innerHTML = cards
    .map(
      (c) => `
      <div class="kpi-card">
        <div class="kpi-label">${escapeHtml(c.label)}</div>
        <div class="kpi-value">${escapeHtml(c.value)}</div>
        <div class="kpi-sub">${escapeHtml(c.sub)}</div>
      </div>`
    )
    .join("");
}

function renderMonthlyChart(trend) {
  destroyChart("monthly");
  const ctx = document.getElementById("chart-monthly");
  state.charts.monthly = new Chart(ctx, {
    type: "bar",
    data: {
      labels: trend.map((d) => d.month),
      datasets: [
        {
          label: "Net Spend (₹)",
          data: trend.map((d) => d.net),
          backgroundColor: "#2563eb",
          borderRadius: 6,
        },
        {
          label: "Refunds (₹)",
          data: trend.map((d) => d.refunds),
          backgroundColor: "#10b981",
          borderRadius: 6,
        },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      plugins: {
        legend: { position: "top" },
        tooltip: {
          callbacks: { label: (c) => `${c.dataset.label}: ${fmtINR(c.raw)}` },
        },
      },
      scales: {
        y: { ticks: { callback: (v) => fmtCompactINR(v) }, grid: { color: chartTheme().grid } },
        x: { grid: { display: false } },
      },
    },
  });
}

function renderUpiSplitChart(k) {
  destroyChart("upiSplit");
  const onlineUpi = Math.max((k.upi_all_spend || 0) - (k.local_upi_qr_spend || 0), 0);
  const ctx = document.getElementById("chart-upi-split");
  state.charts.upiSplit = new Chart(ctx, {
    type: "doughnut",
    data: {
      labels: ["Standard Card", "Local UPI QR", "Online UPI"],
      datasets: [
        {
          data: [k.standard_card_spend || 0, k.local_upi_qr_spend || 0, onlineUpi],
          backgroundColor: ["#2563eb", "#f59e0b", "#8b5cf6"],
          borderWidth: 2,
          borderColor: chartTheme().donutBorder,
        },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      cutout: "64%",
      plugins: {
        legend: { position: "bottom" },
        tooltip: { callbacks: { label: (c) => `${c.label}: ${fmtINR(c.raw)}` } },
      },
    },
  });
}

function renderCategoryChart(categories) {
  destroyChart("categories");
  const top = categories.filter((c) => c.net > 0).slice(0, 10);
  const ctx = document.getElementById("chart-categories");
  state.charts.categories = new Chart(ctx, {
    type: "bar",
    data: {
      labels: top.map((c) => c.category),
      datasets: [
        {
          label: "Net Spend",
          data: top.map((c) => c.net),
          backgroundColor: "#3b82f6",
          borderRadius: 5,
        },
      ],
    },
    options: {
      indexAxis: "y",
      responsive: true,
      maintainAspectRatio: false,
      plugins: {
        legend: { display: false },
        tooltip: { callbacks: { label: (c) => `${fmtINR(c.raw)} (${top[c.dataIndex].count} txns)` } },
      },
      scales: {
        x: { ticks: { callback: (v) => fmtCompactINR(v) }, grid: { color: chartTheme().grid } },
        y: { grid: { display: false } },
      },
    },
  });
}

function renderCardChart(cards) {
  destroyChart("cards");
  const top = cards.filter((c) => c.net > 0).slice(0, 10);
  const ctx = document.getElementById("chart-cards");
  state.charts.cards = new Chart(ctx, {
    type: "bar",
    data: {
      labels: top.map((c) => c.card),
      datasets: [
        {
          label: "Net Spend",
          data: top.map((c) => c.net),
          backgroundColor: chartTheme().cardBar,
          borderRadius: 5,
        },
      ],
    },
    options: {
      indexAxis: "y",
      responsive: true,
      maintainAspectRatio: false,
      plugins: {
        legend: { display: false },
        tooltip: { callbacks: { label: (c) => `${fmtINR(c.raw)} (${top[c.dataIndex].count} txns)` } },
      },
      scales: {
        x: { ticks: { callback: (v) => fmtCompactINR(v) }, grid: { color: chartTheme().grid } },
        y: { grid: { display: false } },
      },
    },
  });
}

function renderTopMerchants(list) {
  document.getElementById("top-merchants-body").innerHTML = list
    .map(
      (m, i) => `
      <tr>
        <td>${i + 1}</td>
        <td><strong>${escapeHtml(m.merchant)}</strong></td>
        <td><span class="badge badge-slate">${escapeHtml(m.category)}</span></td>
        <td class="num">${m.count}</td>
        <td class="num"><strong>${fmtINR(m.net)}</strong></td>
      </tr>`
    )
    .join("");
}

function renderHeatmap(hm) {
  const container = document.getElementById("heatmap-container");
  if (!hm || !hm.categories.length) {
    container.innerHTML = "<p class='muted'>Not enough data for heatmap.</p>";
    return;
  }
  const flat = hm.values.flat();
  const maxVal = Math.max(...flat, 1);

  let html = `<table class="heatmap-table"><thead><tr><th>Category \\ Card</th>`;
  hm.cards.forEach((c) => (html += `<th>${escapeHtml(c)}</th>`));
  html += `</tr></thead><tbody>`;

  hm.categories.forEach((cat, rIdx) => {
    html += `<tr><td>${escapeHtml(cat)}</td>`;
    hm.values[rIdx].forEach((val) => {
      const ratio = val / maxVal;
      const alpha = val > 0 ? 0.1 + ratio * 0.78 : 0;
      const dark = isDarkTheme();
      const bg = val > 0 ? `rgba(${dark ? "59, 130, 246" : "37, 99, 235"}, ${alpha.toFixed(2)})` : (dark ? "#182234" : "#f8fafc");
      const color = ratio > 0.45 ? "#ffffff" : (dark ? "#e2e8f0" : "#0f172a");
      html += `<td><div class="hm-cell" style="background:${bg};color:${color};padding:6px 4px;">${val > 0 ? fmtCompactINR(val) : "—"}</div></td>`;
    });
    html += `</tr>`;
  });
  html += `</tbody></table>`;
  container.innerHTML = html;
}

function renderBarbellChart(barbell) {
  destroyChart("barbell");
  const ctx = document.getElementById("chart-barbell");
  state.charts.barbell = new Chart(ctx, {
    type: "bar",
    data: {
      labels: barbell.map((b) => b.bucket),
      datasets: [
        {
          label: "% of Transactions",
          data: barbell.map((b) => b.tx_pct),
          backgroundColor: "#94a3b8",
          borderRadius: 5,
        },
        {
          label: "% of Total Spend",
          data: barbell.map((b) => b.spend_pct),
          backgroundColor: "#2563eb",
          borderRadius: 5,
        },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      plugins: { legend: { position: "top" } },
      scales: {
        y: { ticks: { callback: (v) => v + "%" }, grid: { color: chartTheme().grid } },
        x: { grid: { display: false } },
      },
    },
  });
}

function renderDowChart(dow) {
  destroyChart("dow");
  const ctx = document.getElementById("chart-dow");
  state.charts.dow = new Chart(ctx, {
    type: "bar",
    data: {
      labels: dow.map((d) => d.day),
      datasets: [
        {
          label: "Debit Spend (₹)",
          data: dow.map((d) => d.spend),
          backgroundColor: dow.map((d) => (d.day === "Sat" || d.day === "Sun" ? "#8b5cf6" : "#3b82f6")),
          borderRadius: 6,
        },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      plugins: {
        legend: { display: false },
        tooltip: { callbacks: { label: (c) => `${fmtINR(c.raw)} (${dow[c.dataIndex].count} txns)` } },
      },
      scales: {
        y: { ticks: { callback: (v) => fmtCompactINR(v) }, grid: { color: chartTheme().grid } },
        x: { grid: { display: false } },
      },
    },
  });
}

function populateTxFilters(data) {
  const mSel = document.getElementById("tx-month");
  const cSel = document.getElementById("tx-card");
  const catSel = document.getElementById("tx-category");

  if (mSel.options.length <= 1) {
    data.available_months.forEach((m) => mSel.add(new Option(m, m)));
  }
  if (cSel.options.length <= 1) {
    data.cards.forEach((c) => cSel.add(new Option(c.card, c.card)));
  }
  if (catSel.options.length <= 1) {
    data.categories.forEach((c) => catSel.add(new Option(c.category, c.category)));
  }
}

async function loadTransactions() {
  const params = new URLSearchParams();
  const month = document.getElementById("tx-month").value;
  const card = document.getElementById("tx-card").value;
  const category = document.getElementById("tx-category").value;
  const txType = document.getElementById("tx-type").value;
  const search = document.getElementById("tx-search").value.trim();

  if (month) params.set("month", month);
  if (card) params.set("card", card);
  if (category) params.set("category", category);
  if (txType) params.set("tx_type", txType);
  if (search) params.set("search", search);
  params.set("limit", "250");

  const res = await fetch(`/api/transactions?${params.toString()}`);
  const data = await res.json();
  document.getElementById("tx-count-label").textContent = `Showing ${data.count} matching transactions (max 250 displayed; use Export CSV for full history)`;

  document.getElementById("tx-body").innerHTML = data.transactions
    .map(
      (t) => `
      <tr>
        <td>${escapeHtml(t.tx_date)}</td>
        <td>${escapeHtml(t.bank)}</td>
        <td><strong>${escapeHtml(t.merchant_clean)}</strong></td>
        <td><span class="badge badge-slate">${escapeHtml(t.category)}</span></td>
        <td><span class="badge ${t.tx_type === "CREDIT" ? "badge-green" : "badge-blue"}">${escapeHtml(t.tx_type)}</span></td>
        <td class="num"><strong>${t.tx_type === "CREDIT" ? "-" : ""}${fmtINR(t.amount)}</strong></td>
      </tr>`
    )
    .join("");
}

async function loadPoints(forceRefresh = false) {
  const body = document.getElementById("points-body");
  body.innerHTML = `<tr><td colspan="6" class="muted">Loading reward points...</td></tr>`;
  const res = await fetch(forceRefresh ? "/api/points?refresh=true" : "/api/points");
  const data = await res.json();

  document.getElementById("points-total").textContent = fmtINR(data.total_value_inr || 0);
  if (!data.cards || !data.cards.length) {
    body.innerHTML = `<tr><td colspan="6" class="muted">No statement PDFs found in card_statement/ yet.</td></tr>`;
    return;
  }

  body.innerHTML = data.cards
    .map(
      (c) => `
      <tr>
        <td>
          <strong>${escapeHtml(c.card_name || c.card)}</strong>
          <div class="muted" style="font-size:11.5px;">${escapeHtml(c.reward_type || "")}${c.expiry ? ` · ${escapeHtml(c.expiry)}` : ""}</div>
        </td>
        <td>${escapeHtml(c.statement_month)}</td>
        <td class="num">
          <strong>${Number(c.closing ?? c.closing_points ?? 0).toLocaleString("en-IN")}</strong>
          <button type="button" class="btn-icon-close" style="font-size:12px;margin-left:4px;" title="Update exact balance from bank app" onclick="editPointsBalance('${escapeHtml(c.card_name || c.card)}', ${Number(c.closing ?? 0)})">✏️</button>
        </td>
        <td class="num">₹${Number(c.value_per_pt ?? c.point_value_inr ?? 0).toFixed(2)}</td>
        <td class="num"><strong>${fmtINR(c.est_value_inr)}</strong></td>
        <td class="muted">${escapeHtml(c.best_action || c.notes || "")}</td>
      </tr>`
    )
    .join("");
}

async function editPointsBalance(cardName, currentVal) {
  const raw = window.prompt(`Enter exact closing points for ${cardName} (from your bank app):`, String(currentVal));
  if (raw === null) return;
  const num = Number(raw.replace(/,/g, "").trim());
  if (Number.isNaN(num) || num < 0) {
    showToast("Please enter a valid non-negative number.", "error");
    return;
  }
  const res = await fetch("/api/points/override", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ card_name: cardName, closing_points: num, note: "Verified from bank app" }),
  });
  if (!res.ok) {
    showToast("Failed to save points balance.", "error");
    return;
  }
  showToast(`Updated ${cardName} balance to ${num.toLocaleString("en-IN")} pts!`, "success");
  await loadPoints(true);
}

async function loadAudit(forceRefresh = false) {
  const body = document.getElementById("audit-body");
  const rollupBody = document.getElementById("audit-rollup-body");
  if (!state.auditData || forceRefresh) {
    body.innerHTML = `<tr><td colspan="8" class="muted">Auditing monthly statements against bank reward policies...</td></tr>`;
    if (rollupBody) rollupBody.innerHTML = `<tr><td colspan="7" class="muted">Computing multi-month card reconciliations...</td></tr>`;
    const res = await fetch(forceRefresh ? "/api/reward-audit?months_per_card=5&refresh=true" : "/api/reward-audit?months_per_card=5");
    state.auditData = await res.json();

    // Populate card filter dropdown
    const cSel = document.getElementById("audit-card-filter");
    const uniqueCards = [...new Set((state.auditData.rows || []).map((r) => r.card))].sort();
    cSel.innerHTML = `<option value="">All Cards</option>` + uniqueCards.map((c) => `<option value="${escapeHtml(c)}">${escapeHtml(c)}</option>`).join("");
  }

  const s = state.auditData.summary || {};
  document.getElementById("audit-kpi-grid").innerHTML = [
    { label: "Cycles Audited", value: s.audited || 0, sub: `${(state.auditData.card_rollups || []).length} active cards checked` },
    { label: "Verified OK", value: s.verified || 0, sub: "Matched policy & credit timing" },
    { label: "Shortfalls / Lag", value: `${s.shortfalls || 0} / ${s.pending_lag || 0}`, sub: "Confirmed shortfalls vs 1–2 mo bonus lag" },
    { label: "Net Claimable Value", value: fmtINR(s.potential_claim_inr || 0), sub: "Rolling multi-month shortfall total" },
  ]
    .map(
      (k) => `
      <div class="kpi-card">
        <div class="kpi-label">${escapeHtml(k.label)}</div>
        <div class="kpi-value">${escapeHtml(k.value)}</div>
        <div class="kpi-sub">${escapeHtml(k.sub)}</div>
      </div>`
    )
    .join("");

  if (rollupBody) {
    const rollups = state.auditData.card_rollups || [];
    rollupBody.innerHTML = rollups
      .map((r) => {
        const badge =
          r.status === "shortfall"
            ? `<span class="badge badge-red">⚠️ Net Shortfall</span>`
            : r.status === "pending_lag"
            ? `<span class="badge badge-amber">⏳ Pending Lag</span>`
            : r.status === "bonus"
            ? `<span class="badge badge-blue">✨ Net Bonus</span>`
            : `<span class="badge badge-green">✅ Reconciled OK</span>`;
        const diffColor =
          r.status === "pending_lag"
            ? "color:#b45309;"
            : r.net_diff_inr < -99
            ? "color:#dc2626;"
            : r.net_diff_inr > 99
            ? "color:#059669;"
            : "";
        const diffSign = r.net_diff_inr > 0 ? "+" : "";
        return `
        <tr>
          <td>
            <strong>${escapeHtml(r.card)}</strong>
            <span class="badge badge-slate" style="margin-left:6px;">${escapeHtml(r.timing_label)}</span>
            <div class="muted" style="font-size:11.5px;margin-top:2px;">${escapeHtml(r.timing_note)}</div>
            ${r.variance_note ? `<div style="font-size:11.5px;color:var(--text-secondary);margin-top:3px;">ℹ️ ${escapeHtml(r.variance_note)}</div>` : ""}
          </td>
          <td>${escapeHtml(r.period_label)}<div class="muted" style="font-size:11px;">${r.cycles_audited} cycles</div></td>
          <td class="num">${fmtINR(r.total_spend_inr)}</td>
          <td class="num">${Number(r.total_expected_pts).toLocaleString("en-IN")}</td>
          <td class="num"><strong>${Number(r.total_actual_pts).toLocaleString("en-IN")}</strong></td>
          <td class="num" style="font-weight:700;${diffColor}">${diffSign}${fmtINR(r.net_diff_inr)}</td>
          <td>${badge}</td>
        </tr>`;
      })
      .join("");
  }

  renderAuditTable();
}

function renderAuditTable() {
  const body = document.getElementById("audit-body");
  const rows = (state.auditData && state.auditData.rows) || [];
  const statusF = document.getElementById("audit-status-filter")?.value || "";
  const cardF = document.getElementById("audit-card-filter")?.value || "";

  const filtered = rows.filter((r) => (!statusF || r.status === statusF) && (!cardF || r.card === cardF));
  if (!filtered.length) {
    body.innerHTML = `<tr><td colspan="8" class="muted">No audited statements match the selected filter.</td></tr>`;
    return;
  }

  body.innerHTML = filtered
    .map((r) => {
      const badge =
        r.status === "shortfall"
          ? `<span class="badge badge-red">⚠️ Shortfall</span>`
          : r.status === "pending_lag"
          ? `<span class="badge badge-amber">⏳ Pending Lag</span>`
          : r.status === "bonus"
          ? `<span class="badge badge-blue">✨ Bonus / Extra</span>`
          : `<span class="badge badge-green">✅ Verified</span>`;
      const diffColor = r.diff_inr < -39 ? "color:#dc2626;" : r.diff_inr > 39 ? "color:#059669;" : "";
      const diffSign = r.diff_inr > 0 ? "+" : "";
      const globalIdx = rows.indexOf(r);
      return `
      <tr>
        <td>
          <strong>${escapeHtml(r.card)}</strong>
          <div class="muted" style="font-size:11.5px;">${escapeHtml(r.policy_summary)}</div>
          <div class="muted" style="font-size:11px;color:#64748b;">${escapeHtml(r.breakdown)}</div>
          ${r.variance_note ? `<div style="font-size:11px;color:var(--muted);margin-top:2px;">ℹ️ ${escapeHtml(r.variance_note)}</div>` : ""}
        </td>
        <td>
          <strong>${escapeHtml(r.spend_month)}</strong> → ${escapeHtml(r.statement_month)}
          <div class="muted" style="font-size:11px;">${escapeHtml(r.timing_label)}</div>
        </td>
        <td class="num">${fmtINR(r.spend_inr)}</td>
        <td class="num">
          <button type="button" class="btn btn-outline btn-sm" onclick="openBreakdownModal(${globalIdx})" title="Click to inspect transaction-by-transaction reward calculation">
            🔍 ${Number(r.expected_pts).toLocaleString("en-IN")}
          </button>
        </td>
        <td class="num"><strong>${Number(r.actual_pts).toLocaleString("en-IN")}</strong></td>
        <td class="num" style="font-weight:700;${diffColor}">${diffSign}${fmtINR(r.diff_inr)}</td>
        <td>${badge}</td>
        <td>
          <button type="button" class="btn btn-outline btn-sm" onclick="openDisputeModal(${globalIdx})">
            ✉️ Draft Dispute
          </button>
        </td>
      </tr>`;
    })
    .join("");
}

function openBreakdownModal(rowIndex) {
  const r = state.auditData?.rows?.[rowIndex];
  if (!r) return;
  document.getElementById("bd-modal-title").textContent = `Expected Reward Math — ${r.card} (${r.spend_month} → ${r.statement_month})`;
  document.getElementById("bd-modal-policy").textContent = r.policy_summary;
  const pdfLink = document.getElementById("bd-modal-pdf-link");
  if (pdfLink) {
    if (r.folder && r.pdf_filename) {
      pdfLink.href = `/api/statements/${encodeURIComponent(r.folder)}/${encodeURIComponent(r.pdf_filename)}`;
      pdfLink.classList.remove("hidden");
    } else {
      pdfLink.classList.add("hidden");
    }
  }
  document.getElementById("bd-modal-summary").innerHTML =
    `<strong>Summary:</strong> ${escapeHtml(r.breakdown)} &nbsp;|&nbsp; ` +
    `<strong>Expected:</strong> ${Number(r.expected_pts).toLocaleString("en-IN")} &nbsp;|&nbsp; ` +
    `<strong>Bank Credited:</strong> ${Number(r.actual_pts).toLocaleString("en-IN")} &nbsp;|&nbsp; ` +
    `<strong>Diff:</strong> ${r.diff_inr > 0 ? "+" : ""}${fmtINR(r.diff_inr)}`;

  const thead = document.getElementById("bd-modal-head");
  if (thead) {
    thead.innerHTML =
      `<th>Date</th><th>Merchant</th><th>Category</th><th class="num">Amount</th><th>Rule / Tier</th><th class="num">Expected</th>`;
  }
  const list = r.tx_breakdown || [];
  const tbody = document.getElementById("bd-modal-body");
  if (!list.length) {
    tbody.innerHTML = `<tr><td colspan="6" class="muted">No debit transactions recorded for ${escapeHtml(r.spend_month)}.</td></tr>`;
  } else {
    tbody.innerHTML = list
      .map((t) => {
        const isZero = Number(t.expected) === 0;
        const badgeCls = isZero ? "badge-red" : "badge-green";
        return `
        <tr style="${isZero ? "opacity:0.75;" : ""}">
          <td>${escapeHtml(t.date)}</td>
          <td>
            <strong>${escapeHtml(t.merchant)}</strong>
            ${t.note ? `<div class="muted" style="font-size:11px;">${escapeHtml(t.note)}</div>` : ""}
          </td>
          <td><span class="badge badge-slate">${escapeHtml(t.category)}</span></td>
          <td class="num">${fmtINR(t.amount)}</td>
          <td><span class="badge ${badgeCls}">${escapeHtml(t.tier)} (${escapeHtml(t.rate)})</span></td>
          <td class="num"><strong>${Number(t.expected).toFixed(1)}</strong></td>
        </tr>`;
      })
      .join("");
  }
  document.getElementById("breakdown-modal").classList.remove("hidden");
}

function openDisputeModal(rowIndex) {
  const r = state.auditData?.rows?.[rowIndex];
  if (!r) return;
  document.getElementById("modal-title").textContent = `Dispute Email — ${r.card} (${r.spend_month} → ${r.statement_month})`;
  document.getElementById("modal-to").textContent = `To: ${r.support_email}`;
  document.getElementById("modal-subject").value = r.dispute_subject;
  document.getElementById("modal-body").value = r.dispute_body;
  document.getElementById("btn-mailto-dispute").href =
    `mailto:${encodeURIComponent(r.support_email)}?subject=${encodeURIComponent(r.dispute_subject)}&body=${encodeURIComponent(r.dispute_body)}`;
  document.getElementById("dispute-modal").classList.remove("hidden");
}

const MS_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

function msShortTierName(name) {
  const s = String(name || "");
  if (/fee waiver/i.test(s)) return "Fee Waiver";
  const m = s.match(/flight.*tier\s*(\d+)/i);
  if (m) return `Flight T${m[1]}`;
  return s.replace(/^Annual\s+/i, "");
}

function msShortReward(reward) {
  const s = String(reward || "");
  if (/waives/i.test(s)) return "Fee waived";
  const amt = s.match(/₹[\d,]+/);
  if (amt) return `${/extra/i.test(s) ? "+" : ""}${amt[0]}`;
  return s.slice(0, 22);
}

function msBarHtml(color, pctBar, pacePct = null) {
  const showTick = pacePct != null && pacePct > 2 && pacePct < 98;
  const tick = showTick
    ? `<div class="ms-pace-tick" style="left:${Math.min(98, Math.max(2, pacePct))}%;" title="${pacePct}% of period elapsed"></div>`
    : "";
  return `<div class="ms-bar-track"><div class="ms-bar-clip"><div class="ms-bar-fill ${color}" style="width:${pctBar}%;"></div></div>${tick}</div>`;
}

function setMilestonesFilter(filterMode) {
  state.msFilter = filterMode || "all";
  document.querySelectorAll("#ms-view-filters .pill").forEach((p) => {
    p.classList.toggle("active", p.dataset.msFilter === state.msFilter);
  });
  renderMilestonesView();
}

async function loadMilestones(requestedOffset = state.msCapOffset, { userInitiated = false } = {}) {
  let capOffset = requestedOffset;
  let autoSwitched = false;

  if (capOffset === null || capOffset === undefined) {
    // Smart default: inspect current cycle first; if ₹0 across all caps but last cycle has spend, auto-show Last Billed Cycle
    const probeRes = await fetch("/api/milestones?cap_offset=0");
    const probe = await probeRes.json();
    const caps0 = probe.monthly_caps || [];
    const hasCurrentSpend = caps0.some((c) => Number(c.spent || 0) > 0);
    const hasPrevSpend = caps0.some((c) => Number(c.prev_spent || 0) > 0);
    if (!hasCurrentSpend && hasPrevSpend) {
      capOffset = 1;
      autoSwitched = true;
    } else {
      capOffset = 0;
      state.msCapOffset = 0;
      state.msCapAutoSwitched = false;
      state.milestonesData = probe;
      renderMilestonesView();
      return;
    }
  } else if (userInitiated) {
    autoSwitched = false;
  } else {
    autoSwitched = state.msCapAutoSwitched;
  }

  state.msCapOffset = capOffset;
  state.msCapAutoSwitched = autoSwitched;

  const res = await fetch(`/api/milestones?cap_offset=${capOffset}`);
  const data = await res.json();
  state.milestonesData = data;
  renderMilestonesView();
}

function renderMilestonesView() {
  const data = state.milestonesData;
  if (!data) return;

  const capOffset = state.msCapOffset ?? 0;
  const filterMode = state.msFilter || "all";
  const s = data.summary || {};

  document.querySelectorAll("#ms-cap-toggle .pill").forEach((p) => {
    p.classList.toggle("active", Number(p.dataset.capOffset) === capOffset);
  });
  document.querySelectorAll("#ms-view-filters .pill").forEach((p) => {
    p.classList.toggle("active", p.dataset.msFilter === filterMode);
  });

  const allBtn = document.getElementById("ms-filter-all-btn");
  if (allBtn) {
    allBtn.textContent = s.cards_tracked ? `All (${s.cards_tracked})` : "All";
  }

  const hintEl = document.getElementById("ms-cycle-hint");
  if (hintEl) {
    if (state.msCapAutoSwitched && capOffset === 1) {
      hintEl.textContent = "Auto-showing Last Billed (Current ₹0)";
      hintEl.classList.remove("hidden");
    } else {
      hintEl.classList.add("hidden");
    }
  }

  // 1. Compact Horizontal KPI Strip
  const kpiEl = document.getElementById("ms-kpi-grid");
  if (kpiEl) {
    kpiEl.innerHTML = `
      <div class="ms-kpi-card">
        <div>
          <div class="ms-kpi-label">Cards Tracked</div>
          <div class="ms-kpi-sub">${s.total_trackers || 0} active rules</div>
        </div>
        <div class="ms-kpi-value">${s.cards_tracked || 0}</div>
      </div>
      <div class="ms-kpi-card">
        <div>
          <div class="ms-kpi-label">Achieved / Waived</div>
          <div class="ms-kpi-sub">Current cycle/year</div>
        </div>
        <div class="ms-kpi-value" style="color:var(--success,#10b981);">${s.milestones_achieved || 0}</div>
      </div>
      <div class="ms-kpi-card">
        <div>
          <div class="ms-kpi-label">Fee Waivers Behind</div>
          <div class="ms-kpi-sub">Paid cards below pace</div>
        </div>
        <div class="ms-kpi-value" style="color:${(s.waivers_at_risk || 0) > 0 ? "var(--warning,#f59e0b)" : "var(--success,#10b981)"};">${s.waivers_at_risk || 0}</div>
      </div>
      <div class="ms-kpi-card">
        <div>
          <div class="ms-kpi-label">Monthly Caps ≥80%</div>
          <div class="ms-kpi-sub">${capOffset === 0 ? "Current cycle" : "Last billed cycle"}</div>
        </div>
        <div class="ms-kpi-value" style="color:${(s.caps_near_limit || 0) > 0 ? "var(--danger,#ef4444)" : "var(--primary)"};">${s.caps_near_limit || 0}</div>
      </div>`;
  }

  const matchesFilter = ({ isAction, isPaid, isLtf }) => {
    if (filterMode === "action") return isAction;
    if (filterMode === "paid") return isPaid;
    if (filterMode === "no-ltf") return !isLtf;
    return true;
  };

  // 2. Left Panel: Monthly Reward Caps (grouped by card, zero duplicate boxes!)
  const capsEl = document.getElementById("ms-caps-grid");
  if (capsEl) {
    const rawCaps = data.monthly_caps || [];
    if (!rawCaps.length) {
      capsEl.innerHTML = `<p class="muted">No monthly reward cap rules matched your imported cards yet.</p>`;
    } else {
      const groupedMap = new Map();
      rawCaps.forEach((cap, origIdx) => {
        if (!groupedMap.has(cap.card_key)) {
          groupedMap.set(cap.card_key, {
            card_key: cap.card_key,
            card: cap.card,
            is_ltf: Boolean(cap.is_ltf),
            caps: [],
          });
        }
        groupedMap.get(cap.card_key).caps.push({ ...cap, _origIdx: origIdx });
      });

      const groups = Array.from(groupedMap.values()).map((g) => {
        const maxPct = Math.max(...g.caps.map((c) => Number(c.pct || 0)));
        const hasRed = g.caps.some((c) => c.color === "red");
        const hasAmber = g.caps.some((c) => c.color === "amber");
        const totalSpent = g.caps.reduce((acc, c) => acc + Number(c.spent || 0), 0);
        const totalPrev = g.caps.reduce((acc, c) => acc + Number(c.prev_spent || 0), 0);
        return {
          ...g,
          maxPct,
          hasRed,
          hasAmber,
          isAction: hasRed || hasAmber,
          isPaid: !g.is_ltf,
          isLtf: g.is_ltf,
          totalSpent,
          totalPrev,
        };
      });

      groups.sort((a, b) => {
        if (a.hasRed !== b.hasRed) return a.hasRed ? -1 : 1;
        if (a.hasAmber !== b.hasAmber) return a.hasAmber ? -1 : 1;
        if (b.maxPct !== a.maxPct) return b.maxPct - a.maxPct;
        return b.totalPrev - a.totalPrev;
      });

      const visibleGroups = groups.filter(matchesFilter);
      const allZeroInView = visibleGroups.length > 0 && visibleGroups.every((g) => g.totalSpent === 0);

      const renderCapGroup = (g) => {
        const urgencyCls = g.hasRed ? "critical" : g.hasAmber ? "urgent" : "";
        // Ultra-compact row when ALL caps on this card have ₹0 spend
        if (g.totalSpent === 0) {
          if (g.caps.length === 1) {
            const c = g.caps[0];
            const prevTxt =
              capOffset === 0 && c.prev_spent > 0
                ? ` · Last: ${fmtCompactINR(c.prev_spent)}`
                : "";
            return `
            <div class="ms-bento-item ms-clickable" role="button" tabindex="0" onclick="openMilestoneBreakdown('cap', ${c._origIdx})" onkeydown="if(event.key==='Enter'||event.key===' '){event.preventDefault();openMilestoneBreakdown('cap', ${c._origIdx});}">
              <div class="ms-item-head">
                <div>
                  <div class="ms-card-title">${escapeHtml(g.card)}</div>
                  <div class="ms-card-sub">${escapeHtml(c.window_label)} · ${escapeHtml(c.name)}</div>
                </div>
                <span class="badge badge-green">0% Used</span>
              </div>
              <div class="ms-item-meta">
                <span><strong>₹0</strong> / ${fmtINR(c.target)} (0%)${prevTxt}</span>
                <span class="ms-drill-hint">Details →</span>
              </div>
            </div>`;
          }
          const winLabel = g.caps[0].window_label;
          const chips = g.caps
            .map((c) => {
              const shortCap = c.name.replace(/\s*Cap$/i, "");
              return `<button type="button" class="ms-zero-chip" onclick="openMilestoneBreakdown('cap', ${c._origIdx})">${escapeHtml(shortCap)}: ₹0 / ${fmtCompactINR(c.target)}</button>`;
            })
            .join("");
          return `
          <div class="ms-bento-item">
            <div class="ms-item-head">
              <div>
                <div class="ms-card-title">${escapeHtml(g.card)}</div>
                <div class="ms-card-sub">${escapeHtml(winLabel)} · ${g.caps.length} monthly caps</div>
              </div>
              <span class="badge badge-green">0% Used</span>
            </div>
            <div class="ms-zero-chips">${chips}</div>
          </div>`;
        }

        // Single active cap on card
        if (g.caps.length === 1) {
          const c = g.caps[0];
          const drillText = c.tx_count > 0 ? `View ${c.tx_count} txns →` : "Details →";
          return `
          <div class="ms-bento-item ${urgencyCls} ms-clickable" role="button" tabindex="0" onclick="openMilestoneBreakdown('cap', ${c._origIdx})" onkeydown="if(event.key==='Enter'||event.key===' '){event.preventDefault();openMilestoneBreakdown('cap', ${c._origIdx});}">
            <div class="ms-item-head">
              <div>
                <div class="ms-card-title">${escapeHtml(g.card)}</div>
                <div class="ms-card-sub">${escapeHtml(c.name)} · ${escapeHtml(c.window_label)}</div>
              </div>
              <span class="badge badge-${c.color}">${escapeHtml(c.status)}</span>
            </div>
            ${msBarHtml(c.color, c.pct_bar)}
            <div class="ms-item-meta">
              <span><strong>${fmtINR(c.spent)}</strong> / ${fmtINR(c.target)} (${c.pct}%)</span>
              <span>${c.remaining > 0 ? `${fmtINR(c.remaining)} left` : "Cap reached"}</span>
            </div>
            <div class="ms-item-meta">
              <span>${escapeHtml(c.reward)}</span>
              <span class="ms-drill-hint">${drillText}</span>
            </div>
          </div>`;
        }

        // Grouped multi-cap card (e.g. SBI PhonePe SELECT, HDFC PhonePe Ultimo)
        const topBadgeColor = g.hasRed ? "red" : g.hasAmber ? "amber" : "green";
        const topBadgeText = g.hasRed ? "Cap Hit" : g.hasAmber ? "Near Cap" : "Headroom Open";
        const winLabel = g.caps[0].window_label;
        const subRows = g.caps
          .map((c) => {
            const drillText = c.tx_count > 0 ? `View ${c.tx_count} txns →` : "Details →";
            return `
            <div class="ms-sub-rule ms-clickable" role="button" tabindex="0" onclick="openMilestoneBreakdown('cap', ${c._origIdx})" onkeydown="if(event.key==='Enter'||event.key===' '){event.preventDefault();openMilestoneBreakdown('cap', ${c._origIdx});}">
              <div class="ms-item-meta">
                <span>${escapeHtml(c.name)}</span>
                <strong>${c.pct}%</strong>
              </div>
              ${msBarHtml(c.color, c.pct_bar)}
              <div class="ms-item-meta">
                <span><strong>${fmtINR(c.spent)}</strong> / ${fmtINR(c.target)}</span>
                <span class="ms-drill-hint">${drillText}</span>
              </div>
            </div>`;
          })
          .join("");

        return `
        <div class="ms-bento-item ${urgencyCls}">
          <div class="ms-item-head">
            <div>
              <div class="ms-card-title">${escapeHtml(g.card)}</div>
              <div class="ms-card-sub">${escapeHtml(winLabel)} · ${g.caps.length} active caps</div>
            </div>
            <span class="badge badge-${topBadgeColor}">${topBadgeText}</span>
          </div>
          ${subRows}
        </div>`;
      };

      if (!visibleGroups.length) {
        capsEl.innerHTML = `<div class="ms-empty-cycle"><strong>No monthly caps match "${escapeHtml(filterMode)}"</strong><span class="muted">Try switching the View filter above to All.</span></div>`;
      } else if (capOffset === 0 && allZeroInView) {
        const hasAnyPrev = groups.some((g) => g.totalPrev > 0);
        capsEl.innerHTML = `
          <div class="ms-empty-cycle">
            <strong style="font-size:13.5px;">₹0 Spend Recorded in Current Cycle</strong>
            <div class="muted">${hasAnyPrev ? "Statements arrive at cycle end — switch to Last Billed Cycle to see your recent cap utilization." : "Import your latest monthly statements to track live cap usage."}</div>
            ${hasAnyPrev ? `<button type="button" class="btn btn-primary btn-sm" onclick="loadMilestones(1, { userInitiated: true })">Switch to Last Billed Cycle →</button>` : ""}
          </div>
          <details class="ms-empty-details">
            <summary>Show all ${visibleGroups.length} cards at 0% in Current Cycle</summary>
            <div class="ms-stack">${visibleGroups.map(renderCapGroup).join("")}</div>
          </details>`;
      } else {
        capsEl.innerHTML = visibleGroups.map(renderCapGroup).join("");
      }
    }
  }

  // 3. Right Panel: Annual Fee Waivers & Spend Milestones
  const cardsEl = document.getElementById("ms-cards-grid");
  if (cardsEl) {
    const rawCards = data.cards || [];
    if (!rawCards.length) {
      cardsEl.innerHTML = `<p class="muted">Upload statement PDFs or try Demo Mode to track annual fee waivers &amp; quarterly/annual milestones.</p>`;
    } else {
      const enriched = rawCards.map((card, cIdx) => {
        const trackers = (card.trackers || []).map((t, tIdx) => ({ ...t, _tIdx: tIdx }));
        const hasRed = trackers.some((t) => t.color === "red");
        const hasAmber = trackers.some((t) => t.color === "amber");
        const hasNonWaiver = trackers.some((t) => t.kind !== "waiver");
        return {
          ...card,
          _cIdx: cIdx,
          trackers,
          hasRed,
          hasAmber,
          isAction: hasRed || hasAmber,
          isPaid: !card.is_ltf,
          isLtf: Boolean(card.is_ltf),
          isCompactLtf: Boolean(card.is_ltf) && !hasNonWaiver && trackers.length === 1,
        };
      });

      const visibleCards = enriched.filter(matchesFilter);
      if (!visibleCards.length) {
        cardsEl.innerHTML = `<div class="ms-empty-cycle"><strong>No cards match this filter</strong><span class="muted">Switch View back to All to inspect all tracked waivers &amp; milestones.</span></div>`;
        return;
      }

      const primaryCards = visibleCards.filter((c) => !c.isCompactLtf);
      const ltfCards = visibleCards.filter((c) => c.isCompactLtf);

      const renderCardControls = (card) => {
        const monthOpts = MS_MONTHS.map(
          (m, i) => `<option value="${i + 1}" ${card.anniversary_month === i + 1 ? "selected" : ""}>Anniv: ${m}</option>`
        ).join("");
        return `
          <div class="ms-card-controls" onclick="event.stopPropagation()">
            <select class="ms-ann-select" title="Card anniversary / renewal month" onchange="updateMilestoneSetting('${escapeHtml(card.card_key)}', { anniversary_month: Number(this.value) })">
              ${monthOpts}
            </select>
            <button type="button" class="ms-ltf-btn ${card.is_ltf ? "is-ltf" : ""}" title="Toggle Lifetime Free vs Paid card" onclick="updateMilestoneSetting('${escapeHtml(card.card_key)}', { is_ltf: ${!card.is_ltf} })">
              ${card.is_ltf ? "✓ LTF" : "Paid Card"}
            </button>
          </div>`;
      };

      const renderPrimaryCard = (card) => {
        const urgencyCls = card.hasRed ? "critical" : card.hasAmber ? "urgent" : "";
        const annualTrackers = card.trackers.filter((t) => t.period === "anniversary_year");
        const otherTrackers = card.trackers.filter((t) => t.period !== "anniversary_year");
        const primaryAnnual = annualTrackers[0] || card.trackers[0];
        const daysText = primaryAnnual.days_left > 0 ? `${primaryAnnual.days_left}d left` : "Ends today";
        const headerSub =
          primaryAnnual.period === "anniversary_year"
            ? `${primaryAnnual.window_label} · ${daysText} (${Math.round(primaryAnnual.pace_pct)}% yr)`
            : `${primaryAnnual.window_label} · ${daysText}`;

        // Single-tracker card (e.g. HSBC Live+, HDFC PhonePe Ultimo, SBI PhonePe SELECT, IDFC Wealth)
        if (card.trackers.length === 1) {
          const t = card.trackers[0];
          const drillText = t.tx_count > 0 ? `View ${t.tx_count} txns →` : "Details →";
          const paceTick = t.period === "anniversary_year" ? t.pace_pct : null;
          return `
          <div class="ms-bento-item ${urgencyCls} ms-clickable" role="button" tabindex="0" onclick="openMilestoneBreakdown('card', ${card._cIdx}, ${t._tIdx})" onkeydown="if(event.key==='Enter'||event.key===' '){event.preventDefault();openMilestoneBreakdown('card', ${card._cIdx}, ${t._tIdx});}">
            <div class="ms-item-head">
              <div>
                <div class="ms-card-title">${escapeHtml(card.card)} <span class="ms-card-fee">· ${escapeHtml(card.annual_fee)}</span></div>
                <div class="ms-card-sub">${escapeHtml(t.name)} · ${escapeHtml(headerSub)}</div>
              </div>
              <div class="ms-card-controls" onclick="event.stopPropagation()">
                <span class="badge badge-${t.color}">${escapeHtml(t.status)}</span>
                ${renderCardControls(card)}
              </div>
            </div>
            ${msBarHtml(t.color, t.pct_bar, paceTick)}
            <div class="ms-item-meta">
              <span><strong>${fmtINR(t.spent)}</strong> / ${fmtINR(t.target)} (${t.pct}%)${t.remaining > 0 ? ` · ${fmtINR(t.remaining)} left` : " · Target hit"}</span>
              <span class="ms-drill-hint">${drillText}</span>
            </div>
          </div>`;
        }

        // Multi-tracker card (e.g. HDFC Regalia Gold: Quarterly sub-rule + 3-tier compact annual bento!)
        const otherHtml = otherTrackers
          .map((t) => {
            const dTxt = t.days_left > 0 ? `${t.days_left}d left` : "Ends today";
            const drillText = t.tx_count > 0 ? `View ${t.tx_count} txns →` : "Details →";
            return `
            <div class="ms-sub-rule ms-clickable" role="button" tabindex="0" onclick="openMilestoneBreakdown('card', ${card._cIdx}, ${t._tIdx})" onkeydown="if(event.key==='Enter'||event.key===' '){event.preventDefault();openMilestoneBreakdown('card', ${card._cIdx}, ${t._tIdx});}">
              <div class="ms-item-meta">
                <strong>${escapeHtml(t.name)} (${escapeHtml(t.window_label)} · ${dTxt})</strong>
                <span class="badge badge-${t.color}">${escapeHtml(t.status)} · ${t.pct}%</span>
              </div>
              ${msBarHtml(t.color, t.pct_bar)}
              <div class="ms-item-meta">
                <span><strong>${fmtINR(t.spent)}</strong> / ${fmtINR(t.target)}${t.remaining > 0 ? ` · ${fmtINR(t.remaining)} → ${escapeHtml(msShortReward(t.reward))}` : ""}</span>
                <span class="ms-drill-hint">${drillText}</span>
              </div>
            </div>`;
          })
          .join("");

        let annualHtml = "";
        if (annualTrackers.length >= 2) {
          const chips = annualTrackers
            .map((t) => {
              const pctColor =
                t.color === "red"
                  ? "color:var(--danger,#ef4444);"
                  : t.color === "amber"
                  ? "color:var(--warning,#f59e0b);"
                  : t.color === "green"
                  ? "color:var(--success,#10b981);"
                  : "";
              const subNote =
                t.kind === "waiver"
                  ? `${fmtCompactINR(t.spent)} / ${fmtCompactINR(t.target)} · ${t.status.replace(/\s*✓/, "")}`
                  : `${fmtCompactINR(t.spent)} / ${fmtCompactINR(t.target)} · ${msShortReward(t.reward)}`;
              return `
              <div class="ms-tier-chip ms-clickable" role="button" tabindex="0" title="${escapeHtml(t.name)} — ${escapeHtml(t.reward)}" onclick="openMilestoneBreakdown('card', ${card._cIdx}, ${t._tIdx})" onkeydown="if(event.key==='Enter'||event.key===' '){event.preventDefault();openMilestoneBreakdown('card', ${card._cIdx}, ${t._tIdx});}">
                <div class="ms-item-meta">
                  <strong>${escapeHtml(msShortTierName(t.name))}</strong>
                  <span style="font-weight:700;${pctColor}">${t.pct}%</span>
                </div>
                ${msBarHtml(t.color, t.pct_bar, t.pace_pct)}
                <div class="ms-tier-sub">${escapeHtml(subNote)}</div>
              </div>`;
            })
            .join("");
          const refAnnual = annualTrackers[0];
          annualHtml = `
            <div class="ms-tiers-grid">${chips}</div>
            <div class="ms-item-meta">
              <span>Annual spend: <strong>${fmtINR(refAnnual.spent)}</strong></span>
              <span class="ms-drill-hint ms-clickable" role="button" tabindex="0" onclick="openMilestoneBreakdown('card', ${card._cIdx}, ${refAnnual._tIdx})">View ${refAnnual.tx_count} annual txns →</span>
            </div>`;
        } else if (annualTrackers.length === 1) {
          const t = annualTrackers[0];
          const drillText = t.tx_count > 0 ? `View ${t.tx_count} txns →` : "Details →";
          annualHtml = `
            <div class="ms-sub-rule ms-clickable" role="button" tabindex="0" onclick="openMilestoneBreakdown('card', ${card._cIdx}, ${t._tIdx})">
              <div class="ms-item-meta">
                <strong>${escapeHtml(t.name)}</strong>
                <span class="badge badge-${t.color}">${escapeHtml(t.status)} · ${t.pct}%</span>
              </div>
              ${msBarHtml(t.color, t.pct_bar, t.pace_pct)}
              <div class="ms-item-meta">
                <span><strong>${fmtINR(t.spent)}</strong> / ${fmtINR(t.target)}</span>
                <span class="ms-drill-hint">${drillText}</span>
              </div>
            </div>`;
        }

        return `
        <div class="ms-bento-item ${urgencyCls}">
          <div class="ms-item-head">
            <div>
              <div class="ms-card-title">${escapeHtml(card.card)} <span class="ms-card-fee">· ${escapeHtml(card.annual_fee)}</span></div>
              <div class="ms-card-sub">${escapeHtml(headerSub)}</div>
            </div>
            ${renderCardControls(card)}
          </div>
          ${otherHtml}
          ${annualHtml}
        </div>`;
      };

      const renderCompactLtfCard = (card) => {
        const t = card.trackers[0];
        const drillText = t.tx_count > 0 ? `${t.tx_count} txns →` : "Details →";
        return `
        <div class="ms-bento-item ms-clickable" role="button" tabindex="0" onclick="openMilestoneBreakdown('card', ${card._cIdx}, ${t._tIdx})" onkeydown="if(event.key==='Enter'||event.key===' '){event.preventDefault();openMilestoneBreakdown('card', ${card._cIdx}, ${t._tIdx});}">
          <div class="ms-item-head">
            <div class="ms-card-title">${escapeHtml(card.card)}</div>
            ${renderCardControls(card)}
          </div>
          ${msBarHtml("slate", t.pct_bar)}
          <div class="ms-item-meta">
            <span><strong>${fmtINR(t.spent)}</strong> / ${fmtCompactINR(t.target)} (${t.pct}%)</span>
            <span class="ms-drill-hint">${drillText}</span>
          </div>
        </div>`;
      };

      let outHtml = primaryCards.map(renderPrimaryCard).join("");
      if (ltfCards.length) {
        outHtml += `<div class="ms-ltf-divider">Lifetime Free (LTF) Cards — No Annual Fee</div>`;
        outHtml += `<div class="ms-ltf-2col">${ltfCards.map(renderCompactLtfCard).join("")}</div>`;
      }
      cardsEl.innerHTML = outHtml;
    }
  }
}

function openMilestoneBreakdown(source, idx1, idx2 = 0) {
  const data = state.milestonesData;
  if (!data) return;
  const item =
    source === "cap"
      ? data.monthly_caps?.[idx1]
      : data.cards?.[idx1]?.trackers?.[idx2];
  if (!item) return;

  document.getElementById("bd-modal-title").textContent = `${item.card} — ${item.name}`;
  document.getElementById("bd-modal-policy").textContent =
    `${item.window_label} (${item.window_start} → ${item.window_end}) · ${item.reward}`;

  const pdfLink = document.getElementById("bd-modal-pdf-link");
  if (pdfLink) pdfLink.classList.add("hidden");

  const remText = item.remaining > 0 ? `${fmtINR(item.remaining)} remaining` : "Target reached ✓";
  const prevTip =
    item.kind === "cap" && item.tx_count === 0 && item.prev_spent > 0
      ? `<div style="margin-top:6px;">💡 Last billed cycle (${escapeHtml(item.prev_label)}) had <strong>${fmtINR(item.prev_spent)}</strong> eligible spend — switch to <strong>Last Billed Cycle</strong> to inspect those transactions.</div>`
      : "";

  document.getElementById("bd-modal-summary").innerHTML =
    `<strong>Eligible Spend:</strong> ${fmtINR(item.spent)} / ${fmtINR(item.target)} (${item.pct}%) &nbsp;|&nbsp; ` +
    `<strong>${escapeHtml(remText)}</strong> &nbsp;|&nbsp; ` +
    `<strong>Transactions:</strong> ${item.tx_count} &nbsp;|&nbsp; ` +
    `<span class="badge badge-${item.color}">${escapeHtml(item.status)}</span>${prevTip}`;

  const thead = document.getElementById("bd-modal-head");
  if (thead) {
    thead.innerHTML =
      `<th>Date</th><th>Merchant</th><th>Category</th><th class="num">Amount</th><th>Counted</th>`;
  }

  const list = item.transactions || [];
  const tbody = document.getElementById("bd-modal-body");
  if (!list.length) {
    const hint =
      item.kind === "cap"
        ? "No eligible transactions recorded in this cycle window yet. Try switching to 'Last Billed Cycle' for recent statement data."
        : "No eligible transactions recorded in this window yet.";
    tbody.innerHTML = `<tr><td colspan="5" class="muted">${hint}</td></tr>`;
  } else {
    tbody.innerHTML = list
      .map((t) => {
        const isRefund = Number(t.amount) < 0;
        const amtText = isRefund ? `-${fmtINR(Math.abs(t.amount))}` : fmtINR(t.amount);
        const amtStyle = isRefund ? "color:var(--success,#059669);font-weight:600;" : "font-weight:600;";
        const badgeHtml = isRefund
          ? `<span class="badge badge-blue">Refund Credit</span>`
          : `<span class="badge badge-green">Eligible</span>`;
        return `
        <tr>
          <td>${escapeHtml(t.date)}</td>
          <td><strong>${escapeHtml(t.merchant)}</strong></td>
          <td><span class="badge badge-slate">${escapeHtml(t.category)}</span></td>
          <td class="num" style="${amtStyle}">${amtText}</td>
          <td>${badgeHtml}</td>
        </tr>`;
      })
      .join("");
  }
  document.getElementById("breakdown-modal").classList.remove("hidden");
}

async function updateMilestoneSetting(cardKey, patch) {
  const res = await fetch("/api/milestones/settings", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ card_key: cardKey, ...patch }),
  });
  if (!res.ok) {
    showToast("Could not save card milestone setting.", "error");
    return;
  }
  showToast("Saved card anniversary / fee setting locally!", "success");
  await loadMilestones(state.msCapOffset);
}

async function loadCreditScore() {
  const res = await fetch("/api/credit-score");
  const data = await res.json();

  // 4-Bureau Score Cards
  document.getElementById("bureau-cards-grid").innerHTML = (data.bureau_cards || [])
    .map((b) => {
      const scoreText = b.score ? b.score : "—";
      const sub = b.report_date
        ? `As of ${b.report_date} · <span class="badge badge-${b.color}">${escapeHtml(b.band)}</span>`
        : `<span class="badge badge-slate">Upload PDF or Log Score</span>`;
      return `
      <div class="kpi-card">
        <div class="kpi-label">${escapeHtml(b.bureau)}</div>
        <div class="kpi-value">${scoreText}</div>
        <div class="kpi-sub">${sub}</div>
      </div>`;
    })
    .join("");

  // Health & Application Readiness Banner
  const hBanner = document.getElementById("credit-health-banner");
  const h = data.health || {};
  if (data.has_data) {
    hBanner.classList.remove("hidden");
    document.getElementById("credit-health-title").innerHTML =
      `Application Readiness: <span class="badge badge-${h.apply_color}">${escapeHtml(h.apply_label)}</span>`;
    const parts = [
      h.apply_advice,
      h.total_limit > 0
        ? `Utilization: ${h.utilization_pct}% of ${fmtINR(h.total_limit)} active limit`
        : h.utilization_pct
        ? `Utilization: ${h.utilization_pct}%`
        : null,
      (h.secured_accounts || h.unsecured_accounts)
        ? `Mix: ${h.secured_accounts} Secured / ${h.unsecured_accounts} Unsecured`
        : null,
      h.oldest_active_date
        ? `Oldest Active: ${h.oldest_active_date} (Never close!)`
        : h.oldest_account_date
        ? `Oldest Account: ${h.oldest_account_date}`
        : null,
      `Late Payments: ${h.late_payments || 0}`,
    ].filter(Boolean);
    document.getElementById("credit-health-details").textContent = parts.join(" · ");
  } else {
    hBanner.classList.add("hidden");
  }

  // Auto-open import drawer only when no reports exist yet
  const drawer = document.getElementById("bureau-import-drawer");
  if (drawer) drawer.open = !data.has_data;

  // 5-Factor Credit Score Pillars
  const pBody = document.getElementById("bureau-pillars-body");
  if (pBody) {
    pBody.innerHTML = (data.pillars || [])
      .map(
        (p) => `
      <tr>
        <td><strong>${escapeHtml(p.name)}</strong></td>
        <td><span class="badge badge-slate">${escapeHtml(p.weight)}</span></td>
        <td><strong>${escapeHtml(p.value)}</strong></td>
        <td><span class="badge badge-${p.color}">${escapeHtml(p.status)}</span></td>
        <td class="muted">${escapeHtml(p.tip)}</td>
      </tr>`
      )
      .join("");
  }

  // Trend Chart + Hard Enquiries Velocity Chart
  renderCreditTrendChart(data.trend || []);
  renderEnquiriesVelChart(data.enquiries_by_month || []);

  // Reports table
  const repBody = document.getElementById("bureau-reports-body");
  if (!data.reports || !data.reports.length) {
    repBody.innerHTML = `<tr><td colspan="7" class="muted">No credit bureau reports imported yet. Expand the import drawer below to upload PDFs or fetch from Gmail.</td></tr>`;
  } else {
    repBody.innerHTML = data.reports
      .map(
        (r) => {
          const lateBadge =
            (r.late_payments || 0) > 0
              ? `<span class="badge badge-red">${r.late_payments} Late</span>`
              : `<span class="badge badge-green">0</span>`;
          const pdfCell = r.stored_pdf
            ? `<a href="/api/bureau-pdfs/${encodeURIComponent(r.stored_pdf)}" target="_blank" rel="noopener" class="btn btn-outline btn-sm">📄 PDF</a>`
            : `<span class="badge badge-slate">${escapeHtml(r.source)}</span>`;
          return `
      <tr>
        <td><strong>${escapeHtml(r.bureau)}</strong></td>
        <td>${escapeHtml(r.report_date)}</td>
        <td class="num"><strong>${r.score}</strong></td>
        <td class="num">${r.active_accounts || "—"}</td>
        <td class="num">${r.enquiries_6m ?? 0}</td>
        <td class="num">${lateBadge}</td>
        <td>${pdfCell}</td>
      </tr>`;
        }
      )
      .join("");
  }

  // Enquiries table
  const enqBody = document.getElementById("bureau-enquiries-body");
  if (!data.enquiries || !data.enquiries.length) {
    enqBody.innerHTML = `<tr><td colspan="4" class="muted">No individual hard enquiries parsed yet. Upload a full bureau PDF to track exact bank enquiry dates.</td></tr>`;
  } else {
    enqBody.innerHTML = data.enquiries
      .map(
        (e) => `
      <tr>
        <td>${escapeHtml(e.enquiry_date)}</td>
        <td><strong>${escapeHtml(e.institution)}</strong></td>
        <td>${escapeHtml(e.purpose)}</td>
        <td><span class="badge badge-blue">${escapeHtml(e.bureau)}</span></td>
      </tr>`
      )
      .join("");
  }
}

function renderCreditTrendChart(trend) {
  destroyChart("creditTrend");
  const ctx = document.getElementById("chart-credit-trend");
  if (!ctx) return;

  const dates = [...new Set(trend.map((t) => t.report_date))].sort();
  const bureaus = ["CIBIL", "Experian", "CRIF High Mark", "Equifax"];
  const colors = { CIBIL: "#2563eb", Experian: "#7c3aed", "CRIF High Mark": "#059669", Equifax: "#f59e0b" };

  const datasets = bureaus
    .map((b) => {
      const byDate = {};
      trend.filter((t) => t.bureau === b).forEach((t) => (byDate[t.report_date] = t.score));
      const vals = dates.map((d) => byDate[d] ?? null);
      if (vals.every((v) => v === null)) return null;
      return {
        label: b,
        data: vals,
        borderColor: colors[b],
        backgroundColor: colors[b],
        borderWidth: 2.5,
        pointRadius: 4,
        spanGaps: true,
        tension: 0.25,
      };
    })
    .filter(Boolean);

  state.charts.creditTrend = new Chart(ctx, {
    type: "line",
    data: { labels: dates.length ? dates : ["No reports yet"], datasets },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      plugins: { legend: { position: "top" } },
      scales: {
        y: { min: 600, max: 900, grid: { color: chartTheme().grid } },
        x: { grid: { display: false } },
      },
    },
  });
}

function renderEnquiriesVelChart(list) {
  destroyChart("enquiriesVel");
  const ctx = document.getElementById("chart-enquiries-vel");
  if (!ctx) return;
  state.charts.enquiriesVel = new Chart(ctx, {
    type: "bar",
    data: {
      labels: list.length ? list.map((d) => d.month) : ["No enquiries"],
      datasets: [
        {
          label: "Hard Enquiries",
          data: list.length ? list.map((d) => d.count) : [0],
          backgroundColor: list.map((d) => (d.count >= 2 ? "#f59e0b" : "#3b82f6")),
          borderRadius: 6,
        },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      plugins: { legend: { display: false } },
      scales: {
        y: { beginAtZero: true, ticks: { stepSize: 1 }, grid: { color: chartTheme().grid } },
        x: { grid: { display: false } },
      },
    },
  });
}

function initBureauForms() {
  const dropzone = document.getElementById("bureau-dropzone");
  const input = document.getElementById("bureau-pdf-files");
  const label = document.getElementById("bureau-selected-files");
  let bureauFiles = [];

  if (dropzone && input) {
    const setFiles = (fl) => {
      bureauFiles = Array.from(fl).filter((f) => f.name.toLowerCase().endsWith(".pdf"));
      label.textContent = bureauFiles.length
        ? `${bureauFiles.length} PDF(s): ${bureauFiles.map((f) => f.name).join(", ")}`
        : "";
    };
    dropzone.addEventListener("click", () => input.click());
    input.addEventListener("change", () => setFiles(input.files));
    dropzone.addEventListener("dragover", (e) => {
      e.preventDefault();
      dropzone.classList.add("dragover");
    });
    dropzone.addEventListener("dragleave", () => dropzone.classList.remove("dragover"));
    dropzone.addEventListener("drop", (e) => {
      e.preventDefault();
      dropzone.classList.remove("dragover");
      setFiles(e.dataTransfer.files);
    });
  }

  document.getElementById("bureau-upload-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!bureauFiles.length) {
      showToast("Please select a CIBIL / Experian / CRIF / Equifax PDF first.", "error");
      return;
    }
    const btn = document.getElementById("btn-bureau-upload");
    btn.disabled = true;
    btn.textContent = "Decrypting & Parsing...";
    const fd = new FormData();
    bureauFiles.forEach((f) => fd.append("files", f));
    fd.append("first_name", document.getElementById("b-name").value);
    fd.append("dob", document.getElementById("b-dob").value);
    fd.append("pan", document.getElementById("b-pan").value);
    fd.append("custom_password", document.getElementById("b-pwd").value);

    try {
      const res = await fetch("/api/credit-score/upload", { method: "POST", body: fd });
      const data = await res.json();
      const box = document.getElementById("bureau-upload-results");
      box.classList.remove("hidden");
      box.innerHTML =
        `<strong>Parsed ${data.parsed_count} bureau report(s):</strong><ul style="margin-top:6px;padding-left:18px;">` +
        data.files
          .map((f) =>
            f.status === "parsed"
              ? `<li>✅ <strong>${escapeHtml(f.file)}</strong> — ${escapeHtml(f.bureau)} Score: <strong>${f.score}</strong> (${escapeHtml(f.report_date)})</li>`
              : `<li>❌ <strong>${escapeHtml(f.file)}</strong> — ${escapeHtml(f.error)}</li>`
          )
          .join("") +
        `</ul>`;
      showToast(`Imported ${data.parsed_count} credit bureau report(s)!`, "success");
      await loadCreditScore();
    } catch (err) {
      showToast("Bureau upload failed: " + err.message, "error");
    } finally {
      btn.disabled = false;
      btn.textContent = "Parse & Save Bureau PDFs";
    }
  });

  document.getElementById("btn-bureau-gmail")?.addEventListener("click", async () => {
    const btn = document.getElementById("btn-bureau-gmail");
    btn.disabled = true;
    btn.textContent = "Scanning Gmail...";
    try {
      const res = await fetch("/api/credit-score/sync-gmail", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          first_name: document.getElementById("b-name").value,
          dob: document.getElementById("b-dob").value,
          pan: document.getElementById("b-pan").value,
        }),
      });
      if (!res.ok) {
        const err = await res.json();
        showToast(err.detail || "Unable to fetch bureau reports from Gmail.", "error");
        return;
      }
      const data = await res.json();
      showToast(`Scanned ${data.emails_found} bureau emails: ${data.reports_parsed} reports parsed (${data.pdfs_locked} locked).`, "success");
      await loadCreditScore();
    } catch (err) {
      showToast("Gmail bureau scan failed: " + err.message, "error");
    } finally {
      btn.disabled = false;
      btn.textContent = "📧 Fetch Bureau Reports from Gmail";
    }
  });

  document.getElementById("bureau-manual-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const payload = {
      bureau: document.getElementById("bm-bureau").value,
      score: Number(document.getElementById("bm-score").value),
      report_date: document.getElementById("bm-date").value,
      enquiries_6m: Number(document.getElementById("bm-enq").value || 0),
      utilization_pct: Number(document.getElementById("bm-util").value || 0),
      late_payments: Number(document.getElementById("bm-late").value || 0),
    };
    const res = await fetch("/api/credit-score/manual", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    if (!res.ok) {
      const err = await res.json();
      showToast(err.detail || "Could not save score.", "error");
      return;
    }
    showToast(`Saved ${payload.bureau} score (${payload.score})!`, "success");
    document.getElementById("bm-score").value = "";
    await loadCreditScore();
  });
}

async function loadRecommendations(mode = "auto", forceRefresh = false) {
  const aiBtn = document.getElementById("btn-rec-ai");
  const fastBtn = document.getElementById("btn-rec-fast");
  const badge = document.getElementById("rec-mode-badge");
  const cfgBtn = document.getElementById("btn-rec-config-ai");

  const payload = {
    monthly_salary: Number(document.getElementById("rec-salary")?.value || 150000),
    itr_lakhs: Number(document.getElementById("rec-itr")?.value || 25),
    preference: document.getElementById("rec-pref")?.value || "hybrid",
    months: 12,
    mode,
    goals: document.getElementById("rec-goals")?.value.trim() || "",
    use_web_search: Boolean(document.getElementById("rec-web-search")?.checked),
    force_refresh: forceRefresh,
  };

  if (mode === "llm") {
    if (aiBtn) { aiBtn.disabled = true; aiBtn.textContent = "✨ Running Live AI Analysis..."; }
    if (fastBtn) fastBtn.disabled = true;
    if (badge) { badge.className = "badge badge-amber"; badge.textContent = "⏳ Querying LLM on your anonymized spend..."; }
  }

  let res, data;
  try {
    res = await fetch("/api/recommendations", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    data = await res.json();
  } catch (err) {
    showToast("Recommendation request failed: " + err.message, "error");
    return;
  } finally {
    if (aiBtn) { aiBtn.disabled = false; aiBtn.textContent = "✨ Run Dynamic AI Analysis"; }
    if (fastBtn) fastBtn.disabled = false;
  }

  if (!res.ok) {
    const detail = data?.detail || "Dynamic AI analysis failed.";
    showToast(detail, "error");
    if (badge) { badge.className = "badge badge-amber"; badge.textContent = "⚠️ AI key needed — configure in AI Advisor"; }
    if (cfgBtn) cfgBtn.classList.remove("hidden");
    return;
  }

  const grid = document.getElementById("rec-cards-grid");
  if (data.error) {
    grid.innerHTML = `<div class="card"><p class="muted">${escapeHtml(data.error)}</p></div>`;
    return;
  }

  // Update mode badge & AI button state
  if (badge) {
    if (data.mode === "llm") {
      badge.className = "badge badge-green";
      const webTag = data.used_web_search ? " + Live Web" : "";
      const cacheTag = data.from_cache ? " (cached)" : "";
      badge.textContent = `✨ Dynamic AI · ${data.model}${webTag}${cacheTag}`;
      if (aiBtn) aiBtn.textContent = "↻ Re-run Dynamic AI";
    } else {
      badge.className = "badge badge-blue";
      badge.textContent = data.ai_available
        ? `⚡ Formula Baseline · Ready for ${data.ai_model || "AI"}`
        : "⚡ Formula Baseline (Add AI key for dynamic LLM)";
    }
  }
  if (cfgBtn) {
    cfgBtn.classList.remove("hidden");
  }

  // Render Executive Strategy Summary
  const sumCard = document.getElementById("rec-summary-card");
  const sumTitle = document.getElementById("rec-summary-title");
  const sumText = document.getElementById("rec-summary-text");
  if (sumCard && sumText && data.executive_summary) {
    sumCard.classList.remove("hidden");
    if (sumTitle) {
      sumTitle.textContent =
        data.mode === "llm"
          ? `✨ AI Strategy Summary (${data.provider} · ${data.model})`
          : "⚡ Baseline Strategy Summary";
    }
    sumText.textContent = data.executive_summary;
  } else if (sumCard) {
    sumCard.classList.add("hidden");
  }

  renderRecRoiChart(data.recommendations);

  grid.innerHTML = data.recommendations
    .map((r) => {
      const eligBadge =
        r.eligibility === "Eligible Today"
          ? "badge-green"
          : String(r.eligibility || "").includes("Spend")
          ? "badge-amber"
          : "badge-slate";
      const actionMap = {
        Keep: "badge-green",
        Add: "badge-blue",
        Upgrade: "badge-amber",
        Close: "badge-red",
      };
      const actBadge = r.action
        ? `<span class="badge ${actionMap[r.action] || "badge-slate"}">${escapeHtml(r.action.toUpperCase())}</span>`
        : "";
      return `
      <div class="rec-card">
        <div class="rec-card-top">
          <div>
            <div class="rec-card-title">${escapeHtml(r.card)}</div>
            <div class="rec-card-role">${escapeHtml(r.role)}</div>
          </div>
          <div class="rec-roi">+${fmtINR(r.est_annual_value)}/yr</div>
        </div>
        <div class="rec-meta">
          ${actBadge}
          <span class="badge ${eligBadge}">${escapeHtml(r.eligibility)}</span>
          <span class="badge badge-blue">${escapeHtml(r.annual_fee)}</span>
        </div>
        <div class="rec-why">${escapeHtml(r.why)}</div>
        <div class="rec-redeem"><strong>Best Redemption:</strong> ${escapeHtml(r.best_redemption)}</div>
      </div>`;
    })
    .join("");

  // Render Dynamic Portfolio Actions (owned cards Keep / Upgrade / Close)
  const portCard = document.getElementById("rec-portfolio-card");
  const portBody = document.getElementById("rec-portfolio-body");
  if (portCard && portBody) {
    const acts = data.portfolio_actions || [];
    if (acts.length) {
      portCard.classList.remove("hidden");
      const pillClass = { Keep: "badge-green", Upgrade: "badge-amber", Close: "badge-red", Watch: "badge-slate" };
      portBody.innerHTML = acts
        .map(
          (a) => `
        <tr>
          <td><strong>${escapeHtml(a.card)}</strong></td>
          <td><span class="badge ${pillClass[a.action] || "badge-slate"}">${escapeHtml(a.action)}</span></td>
          <td>${escapeHtml(a.reason)}</td>
        </tr>`
        )
        .join("");
    } else {
      portCard.classList.add("hidden");
    }
  }

  document.getElementById("routing-body").innerHTML = (data.routing_playbook || [])
    .map(
      (row) => `
      <tr>
        <td><strong>${escapeHtml(row.category)}</strong></td>
        <td>${escapeHtml(row.card)}</td>
        <td><span class="badge badge-green">${escapeHtml(row.rate)}</span></td>
      </tr>`
    )
    .join("");

  if (mode === "llm") {
    showToast(`Dynamic AI recommendations updated using ${data.model}!`, "success");
  }
}

function renderRecRoiChart(recs) {
  destroyChart("recRoi");
  const ctx = document.getElementById("chart-rec-roi");
  if (!ctx || !recs || !recs.length) return;
  const sorted = [...recs].sort((a, b) => b.est_annual_value - a.est_annual_value);
  state.charts.recRoi = new Chart(ctx, {
    type: "bar",
    data: {
      labels: sorted.map((r) => r.card),
      datasets: [
        {
          label: "Est. Net Annual Value (₹)",
          data: sorted.map((r) => r.est_annual_value),
          backgroundColor: sorted.map((r) =>
            r.eligibility === "Eligible Today"
              ? "#059669"
              : r.eligibility.includes("Spend")
              ? "#d97706"
              : "#64748b"
          ),
          borderRadius: 6,
        },
      ],
    },
    options: {
      indexAxis: "y",
      responsive: true,
      maintainAspectRatio: false,
      plugins: {
        legend: { display: false },
        tooltip: {
          callbacks: {
            label: (c) => `${fmtINR(c.raw)}/yr (${sorted[c.dataIndex].eligibility})`,
          },
        },
      },
      scales: {
        x: { ticks: { callback: (v) => fmtCompactINR(v) }, grid: { color: chartTheme().grid } },
        y: { grid: { display: false } },
      },
    },
  });
}

async function loadStatementCoverage() {
  const tbody = document.getElementById("stmt-cov-body");
  const summaryEl = document.getElementById("stmt-cov-summary");
  if (!tbody) return;
  tbody.innerHTML = `<tr><td colspan="5" class="muted">Checking archived statements for missing months...</td></tr>`;
  const res = await fetch("/api/statement-coverage");
  const data = await res.json();

  if (summaryEl) {
    summaryEl.textContent =
      data.total_missing_months === 0
        ? `All ${data.total_cards} cards have 100% continuous monthly statement coverage!`
        : `${data.cards_with_gaps} of ${data.total_cards} cards have ${data.total_missing_months} missing month(s) (could be zero-spend months where banks skip generating a statement, or missed PDFs you can upload above).`;
  }

  if (!data.cards || !data.cards.length) {
    tbody.innerHTML = `<tr><td colspan="5" class="muted">No archived statements found in card_statement/ yet.</td></tr>`;
    return;
  }

  tbody.innerHTML = data.cards
    .map((c) => {
      const missingPills = c.missing_months
        .map(
          (m) =>
            `<button type="button" class="badge badge-amber" style="margin:2px;border:none;cursor:pointer;" ` +
            `title="Click to mark ${escapeHtml(m)} as verified ₹0 spend" ` +
            `onclick="verifyMissingMonths('${escapeHtml(c.folder)}', ['${escapeHtml(m)}'], false)">${escapeHtml(m)} ✓</button>`
        )
        .join(" ");
      const verifiedPills = (c.verified_zero_months || [])
        .map(
          (m) =>
            `<span class="badge badge-slate" style="margin:2px;">✓ ${escapeHtml(m)} (₹0)</span>`
        )
        .join(" ");
      const missingHtml = c.complete
        ? `<span class="badge badge-green">✅ Complete</span> ${verifiedPills}`
        : `${missingPills} ${verifiedPills}`;
      const monthsJson = escapeHtml(JSON.stringify(c.missing_months));
      const actionHtml = c.complete
        ? `<span class="muted">Verified</span>`
        : `<div style="display:flex;gap:6px;flex-wrap:wrap;">` +
          `<button type="button" class="btn btn-outline btn-sm" onclick="verifyMissingMonths('${escapeHtml(c.folder)}', ${monthsJson}, false, '${escapeHtml(c.card)}', true)">✓ Mark All ₹0</button>` +
          `<button type="button" class="btn btn-outline btn-sm" onclick="prepareManualUpload('${escapeHtml(c.bank_hint)}')">⬆ Upload PDF</button>` +
          `</div>`;
      return `
      <tr>
        <td><strong>${escapeHtml(c.card)}</strong></td>
        <td>${fmtMonth(c.first_month)} → ${fmtMonth(c.last_month)}</td>
        <td class="num">${c.present_count} / ${c.expected_count}</td>
        <td>${missingHtml}</td>
        <td>${actionHtml}</td>
      </tr>`;
    })
    .join("");
}

async function verifyMissingMonths(folder, months, undo = false, cardLabel = "", askConfirm = false) {
  if (askConfirm) {
    const ok = window.confirm(
      `Confirm marking all ${months.length} missing month(s) (${months.join(", ")}) for ${cardLabel || folder} as verified ₹0 spend?\n\nOnce confirmed, this cannot be undone.`
    );
    if (!ok) return;
  }
  const res = await fetch("/api/statement-coverage/verify", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ folder, months, undo }),
  });
  if (!res.ok) {
    showToast("Could not update verification status.", "error");
    return;
  }
  showToast(
    undo ? `Restored ${months.join(", ")} to missing list.` : `Marked ${months.join(", ")} as verified ₹0 spend!`,
    "success"
  );
  await loadStatementCoverage();
}

function prepareManualUpload(bankHint) {
  const sel = document.getElementById("up-bank");
  if (sel && [...sel.options].some((o) => o.value === bankHint)) {
    sel.value = bankHint;
  }
  document.getElementById("dropzone")?.scrollIntoView({ behavior: "smooth", block: "center" });
  showToast(`Ready to upload missing ${bankHint.toUpperCase()} PDF statement — drop or browse files above!`, "info");
}

async function loadGmailStatus() {
  const box = document.getElementById("gmail-status-box");
  const btn = document.getElementById("btn-gmail-connect");
  const res = await fetch("/api/gmail/status");
  const data = await res.json();

  const accountsHtml = data.synced_accounts.length
    ? data.synced_accounts.map((a) => `<span class="badge badge-green" style="margin:2px;">✓ ${escapeHtml(a)}</span>`).join(" ")
    : data.saved_tokens && data.saved_tokens.length
    ? data.saved_tokens.map((t) => `<span class="badge badge-blue" style="margin:2px;">✓ ${escapeHtml(t.replace(/^token_|\.json$/g, ""))}</span>`).join(" ")
    : `<span class="muted">No accounts synced yet</span>`;

  const connectedBadge = data.oauth_configured
    ? `<span class="badge badge-green">OAuth Configured (Ready)</span>`
    : data.plugin_connected
    ? `<span class="badge badge-green">Connected via Local Gmail Plugin (Ready)</span>`
    : `<span class="badge badge-amber">Needs secrets/credentials.json</span>`;

  box.innerHTML = `
    <div style="margin-bottom:8px;">
      <strong>Gmail Integration:</strong> ${connectedBadge}
    </div>
    <div><strong>Connected Accounts:</strong><div style="margin-top:6px;">${accountsHtml}</div></div>
  `;

  const prof = data.pdf_profile || {};
  const profBadge = document.getElementById("gmail-profile-badge");
  const fnEl = document.getElementById("gmail-pdf-name");
  const dobEl = document.getElementById("gmail-pdf-dob");
  const l4El = document.getElementById("gmail-pdf-last4");
  if (fnEl && !fnEl.value && prof.first_name) fnEl.value = prof.first_name;
  if (l4El && !l4El.value && prof.card_last4_list?.length) l4El.value = prof.card_last4_list.join(", ");
  if (dobEl && prof.has_dob) dobEl.placeholder = "Saved locally — leave blank to keep";
  if (profBadge) {
    if (prof.configured) {
      profBadge.className = "badge badge-green";
      profBadge.textContent = "✓ Saved";
    } else {
      profBadge.className = "badge badge-amber";
      profBadge.textContent = "Fill Name + DOB";
    }
  }

  const lockedAlert = document.getElementById("gmail-locked-alert");
  const lockedTitle = document.getElementById("gmail-locked-title");
  const lockedMsg = document.getElementById("gmail-locked-msg");
  const lockedCount = Number(data.last_pdfs_locked || 0);
  if (lockedAlert) {
    if (lockedCount > 0) {
      lockedAlert.classList.remove("hidden");
      if (lockedTitle) lockedTitle.textContent = `🔒 ${lockedCount} statement PDF(s) couldn't be unlocked`;
      const ex = (data.locked_examples || []).length
        ? ` Examples: ${escapeHtml(data.locked_examples.join(", "))}.`
        : "";
      if (lockedMsg) {
        lockedMsg.innerHTML =
          `Enter your <strong>First Name</strong>, <strong>DOB (DDMMYYYY)</strong>, and optional card last-4 digits below, then click <strong>Unlock &amp; Full Re-Scan</strong>.${ex}`;
      }
    } else if (!prof.configured && data.saved_tokens?.length) {
      lockedAlert.classList.remove("hidden");
      if (lockedTitle) lockedTitle.textContent = "🔑 Tip: Enter your First Name & DOB to auto-unlock bank PDFs";
      if (lockedMsg) {
        lockedMsg.innerHTML =
          `Indian credit card statement PDFs (HDFC, ICICI, Axis, SBI, IDFC) are password-protected. Filling your hints below lets Gmail Auto-Sync decrypt and import them automatically.`;
      }
    } else {
      lockedAlert.classList.add("hidden");
    }
  }

  if (!data.oauth_configured) {
    btn.onclick = (e) => {
      e.preventDefault();
      const det = document.getElementById("oauth-setup-details");
      if (det) det.open = true;
      showToast("Paste your Google Client ID & Secret (or upload credentials.json) below to enable OAuth sign-in.", "info");
    };
  } else {
    btn.classList.add("btn-primary");
    btn.classList.remove("btn-outline");
    btn.onclick = null;
  }
}

function initUploadForm() {
  const dropzone = document.getElementById("dropzone");
  const input = document.getElementById("pdf-files");
  const fileLabel = document.getElementById("selected-files");

  const updateFiles = (fileList) => {
    state.selectedFiles = Array.from(fileList).filter((f) => f.name.toLowerCase().endsWith(".pdf"));
    fileLabel.textContent = state.selectedFiles.length
      ? `${state.selectedFiles.length} PDF(s) selected: ${state.selectedFiles.map((f) => f.name).join(", ")}`
      : "";
  };

  dropzone.addEventListener("click", () => input.click());
  input.addEventListener("change", () => updateFiles(input.files));

  dropzone.addEventListener("dragover", (e) => {
    e.preventDefault();
    dropzone.classList.add("dragover");
  });
  dropzone.addEventListener("dragleave", () => dropzone.classList.remove("dragover"));
  dropzone.addEventListener("drop", (e) => {
    e.preventDefault();
    dropzone.classList.remove("dragover");
    updateFiles(e.dataTransfer.files);
  });

  document.getElementById("upload-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!state.selectedFiles.length) {
      showToast("Please select at least one PDF statement first.", "error");
      return;
    }

    const btn = document.getElementById("btn-upload-submit");
    btn.disabled = true;
    btn.textContent = "Decrypting & Parsing...";

    const fd = new FormData();
    state.selectedFiles.forEach((f) => fd.append("files", f));
    fd.append("bank_hint", document.getElementById("up-bank").value);
    fd.append("custom_password", document.getElementById("up-pwd").value);
    fd.append("first_name", document.getElementById("up-name").value);
    fd.append("dob", document.getElementById("up-dob").value);
    fd.append("card_last4", document.getElementById("up-last4").value);

    try {
      const res = await fetch("/api/upload-pdfs", { method: "POST", body: fd });
      const data = await res.json();
      const box = document.getElementById("upload-results");
      box.classList.remove("hidden");
      box.innerHTML =
        `<strong>Imported ${data.total_inserted} new transactions:</strong><ul style="margin-top:6px;padding-left:18px;">` +
        data.files
          .map((f) => {
            if (f.status === "locked") {
              return `<li>❌ <strong>${escapeHtml(f.file)}</strong> — ${escapeHtml(f.error)}</li>`;
            }
            return `<li>✅ <strong>${escapeHtml(f.file)}</strong> (${escapeHtml(f.bank)}) — ${f.found} found, ${f.inserted} new</li>`;
          })
          .join("") +
        `</ul>`;

      showToast(`Done! Imported ${data.total_inserted} new transactions.`, "success");
      await loadOverview();
    } catch (err) {
      showToast("Upload failed: " + err.message, "error");
    } finally {
      btn.disabled = false;
      btn.textContent = "Decrypt, Parse & Import PDFs";
    }
  });
}

// Bootstrap
document.addEventListener("DOMContentLoaded", () => {
  // Dismissible beginner Quick Guide
  const guideEl = document.getElementById("quick-guide");
  if (guideEl && localStorage.getItem("cardlens_guide_dismissed") === "1") {
    guideEl.classList.add("hidden");
  }
  document.getElementById("btn-dismiss-guide")?.addEventListener("click", () => {
    guideEl?.classList.add("hidden");
    localStorage.setItem("cardlens_guide_dismissed", "1");
  });

  // Navigation
  document.querySelectorAll(".nav-item").forEach((btn) => {
    btn.addEventListener("click", () => switchView(btn.dataset.view));
  });
  document.getElementById("btn-quick-import").addEventListener("click", () => switchView("connect"));

  // Window picker
  document.querySelectorAll("#window-picker .pill").forEach((p) => {
    p.addEventListener("click", async () => {
      document.querySelectorAll("#window-picker .pill").forEach((x) => x.classList.remove("active"));
      p.classList.add("active");
      state.months = Number(p.dataset.months);
      await loadOverview();
    });
  });

  // Filters & forms
  document.getElementById("tx-apply").addEventListener("click", loadTransactions);
  document.getElementById("tx-search").addEventListener("keydown", (e) => {
    if (e.key === "Enter") loadTransactions();
  });
  document.getElementById("btn-refresh-points").addEventListener("click", () => loadPoints(true));
  document.getElementById("audit-status-filter")?.addEventListener("change", renderAuditTable);
  document.getElementById("audit-card-filter")?.addEventListener("change", renderAuditTable);
  document.getElementById("btn-refresh-audit")?.addEventListener("click", () => loadAudit(true));
  document.querySelectorAll("#ms-cap-toggle .pill").forEach((p) => {
    p.addEventListener("click", () => loadMilestones(Number(p.dataset.capOffset || 0), { userInitiated: true }));
  });
  document.querySelectorAll("#ms-view-filters .pill").forEach((p) => {
    p.addEventListener("click", () => setMilestonesFilter(p.dataset.msFilter || "all"));
  });
  document.getElementById("btn-close-modal")?.addEventListener("click", () => {
    document.getElementById("dispute-modal")?.classList.add("hidden");
  });
  document.getElementById("dispute-modal")?.addEventListener("click", (e) => {
    if (e.target.id === "dispute-modal") e.target.classList.add("hidden");
  });
  document.getElementById("btn-close-bd-modal")?.addEventListener("click", () => {
    document.getElementById("breakdown-modal")?.classList.add("hidden");
  });
  document.getElementById("breakdown-modal")?.addEventListener("click", (e) => {
    if (e.target.id === "breakdown-modal") e.target.classList.add("hidden");
  });
  document.getElementById("btn-copy-dispute")?.addEventListener("click", async () => {
    const subj = document.getElementById("modal-subject").value;
    const body = document.getElementById("modal-body").value;
    await navigator.clipboard.writeText(`Subject: ${subj}\n\n${body}`);
    showToast("Dispute email copied to clipboard!", "success");
  });
  document.getElementById("rec-form").addEventListener("submit", (e) => {
    e.preventDefault();
    loadRecommendations("baseline", false);
  });

  document.getElementById("btn-rec-ai")?.addEventListener("click", () => {
    loadRecommendations("llm", true);
  });

  document.getElementById("btn-rec-config-ai")?.addEventListener("click", () => {
    openAiDrawer({ openSettings: true });
  });

  document.getElementById("btn-rec-discuss-ai")?.addEventListener("click", () => {
    openAiDrawer({
      prefill: "Based on my current Best Cards recommendations and actual spend, which single change gives me the biggest net savings this year?",
    });
  });

  initUploadForm();
  initBureauForms();

  // Check OAuth callback query param
  const urlParams = new URLSearchParams(window.location.search);
  if (urlParams.get("connected")) {
    showToast(`Gmail connected: ${urlParams.get("connected")} — fetching statements in the background...`, "success");
    window.history.replaceState({}, "", window.location.pathname || "/");
  } else if (urlParams.get("gmail_error")) {
    showToast(`Gmail connection error: ${urlParams.get("gmail_error")}`, "error");
    window.history.replaceState({}, "", window.location.pathname || "/");
  }

  // Wire up Gmail Connect button with selected journey_start month
  const connectBtn = document.getElementById("btn-gmail-connect");
  const journeyInput = document.getElementById("journey-start");
  if (connectBtn && journeyInput) {
    const updateConnectHref = () => {
      const val = journeyInput.value ? `?journey_start=${encodeURIComponent(journeyInput.value)}` : "";
      connectBtn.href = `/api/gmail/connect${val}`;
    };
    journeyInput.addEventListener("change", updateConnectHref);
    updateConnectHref();
  }

  // Wire up manual incremental sync & full re-scan buttons
  const triggerIncrementalSync = async (forceRescan = false) => {
    try {
      const firstName = (
        document.getElementById("gmail-pdf-name")?.value ||
        document.getElementById("up-name")?.value ||
        ""
      ).trim();
      const dob = (
        document.getElementById("gmail-pdf-dob")?.value ||
        document.getElementById("up-dob")?.value ||
        ""
      ).trim();
      const cardLast4 = (
        document.getElementById("gmail-pdf-last4")?.value ||
        document.getElementById("up-last4")?.value ||
        ""
      ).trim();
      const res = await fetch("/api/gmail/sync", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          journey_start: document.getElementById("journey-start")?.value || "",
          first_name: firstName,
          dob,
          card_last4: cardLast4,
          force_rescan: !!forceRescan,
        }),
      });
      if (!res.ok) {
        const err = await res.json();
        showToast(err.detail || "Connect Gmail first in 'Connect & Import' to sync statements.", "error");
        return;
      }
      document.getElementById("sync-issue-banner")?.classList.add("hidden");
      showToast(
        forceRescan
          ? "Saved PDF unlock hints & started full Gmail re-scan..."
          : "Checking Gmail for new credit card statements...",
        "info"
      );
      startSyncPolling();
      if (state.currentView === "connect") loadGmailStatus();
    } catch (err) {
      showToast("Sync request failed: " + err.message, "error");
    }
  };

  document.getElementById("btn-gmail-sync")?.addEventListener("click", () => triggerIncrementalSync(false));
  document.getElementById("btn-gmail-rescan")?.addEventListener("click", () => triggerIncrementalSync(true));
  document.getElementById("btn-check-new")?.addEventListener("click", () => triggerIncrementalSync(false));

  document.getElementById("btn-sync-issue-fix")?.addEventListener("click", () => {
    switchView("connect");
    setTimeout(() => {
      document.getElementById("gmail-pdf-profile-box")?.scrollIntoView({ behavior: "smooth", block: "center" });
      const fn = document.getElementById("gmail-pdf-name");
      const dob = document.getElementById("gmail-pdf-dob");
      if (fn && !fn.value) fn.focus();
      else dob?.focus();
    }, 150);
  });
  document.getElementById("btn-dismiss-sync-issue")?.addEventListener("click", () => {
    document.getElementById("sync-issue-banner")?.classList.add("hidden");
  });

  // In-browser OAuth credentials setup (no manual file dropping needed!)
  document.getElementById("btn-save-oauth")?.addEventListener("click", async () => {
    const cid = document.getElementById("oauth-cid")?.value.trim();
    const csec = document.getElementById("oauth-csec")?.value.trim();
    if (!cid || !csec) {
      showToast("Enter both Google Client ID and Client Secret.", "error");
      return;
    }
    const res = await fetch("/api/gmail/setup-oauth", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ client_id: cid, client_secret: csec }),
    });
    if (!res.ok) {
      const err = await res.json();
      showToast(err.detail || "Failed to save OAuth config.", "error");
      return;
    }
    showToast("Saved OAuth credentials! Click 'Connect Another Gmail (OAuth)' to sign in.", "success");
    await loadGmailStatus();
  });

  document.getElementById("oauth-json-file")?.addEventListener("change", async (e) => {
    const f = e.target.files?.[0];
    if (!f) return;
    const fd = new FormData();
    fd.append("file", f);
    const res = await fetch("/api/gmail/upload-credentials", { method: "POST", body: fd });
    if (!res.ok) {
      const err = await res.json();
      showToast(err.detail || "Invalid credentials.json file.", "error");
      return;
    }
    showToast("Uploaded credentials.json! 1-click Gmail OAuth is now ready.", "success");
    await loadGmailStatus();
  });

  applyTheme(state.theme, false);
  document.getElementById("btn-theme-toggle")?.addEventListener("click", () => {
    applyTheme(isDarkTheme() ? "light" : "dark", true);
  });

  document.addEventListener("keydown", (e) => {
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
      e.preventDefault();
      const drawer = document.getElementById("ai-drawer");
      if (drawer?.classList.contains("open")) closeAiDrawer();
      else openAiDrawer();
    }
  });

  initAiAdvisor();
  initDemoMode();

  const initialView = viewFromLocation();
  if (window.history?.replaceState) {
    window.history.replaceState({ view: initialView }, "", VIEW_TO_PATH[initialView] || "/");
  }
  window.addEventListener("popstate", (e) => {
    const nextView = e.state?.view || viewFromLocation();
    switchView(nextView, { pushHistory: false });
  });

  switchView(initialView, { pushHistory: false });
  loadOverview();
  pollSyncStatusOnce();
});

async function pollSyncStatusOnce() {
  try {
    const res = await fetch("/api/sync/status");
    const st = await res.json();
    renderSyncBanner(st);
    if (st.running && !state.syncPollTimer) {
      startSyncPolling();
    }
  } catch (_) {}
}

function startSyncPolling() {
  if (state.syncPollTimer) return;
  state.syncPollTimer = setInterval(async () => {
    try {
      const res = await fetch("/api/sync/status");
      const st = await res.json();
      renderSyncBanner(st);

      // Live-refresh dashboard as new transactions stream in
      if (st.txns_inserted > state.lastSyncedTxns) {
        state.lastSyncedTxns = st.txns_inserted;
        await loadOverview();
      }

      if (!st.running) {
        clearInterval(state.syncPollTimer);
        state.syncPollTimer = null;
        await loadOverview();
        if (state.currentView === "connect") {
          loadGmailStatus();
          loadStatementCoverage();
        }
        if (st.stage === "done") {
          showToast(st.message, st.pdfs_locked > 0 ? "error" : "success");
        } else if (st.stage === "error") {
          showToast(st.message, "error");
        }
      }
    } catch (_) {}
  }, 2000);
}

function renderSyncBanner(st) {
  const banner = document.getElementById("sync-banner");
  const issueBanner = document.getElementById("sync-issue-banner");
  if (!banner) return;
  if (!st || !st.running) {
    banner.classList.add("hidden");
    if (issueBanner) {
      const locked = Number(st?.pdfs_locked || 0);
      if (st && st.stage === "error") {
        issueBanner.classList.remove("hidden");
        issueBanner.classList.add("is-error");
        document.getElementById("sync-issue-icon").textContent = "⚠️";
        document.getElementById("sync-issue-title").textContent = "Gmail Sync Failed";
        document.getElementById("sync-issue-detail").textContent =
          st.message || st.error || "Please reconnect Gmail or verify settings on Connect & Import.";
        document.getElementById("btn-sync-issue-fix").textContent = "Open Connect & Import →";
      } else if (st && locked > 0) {
        issueBanner.classList.remove("hidden");
        issueBanner.classList.remove("is-error");
        document.getElementById("sync-issue-icon").textContent = "🔒";
        document.getElementById("sync-issue-title").textContent =
          `${locked} credit card PDF statement${locked === 1 ? "" : "s"} couldn't be unlocked`;
        const examples = (st.locked_examples || []).length
          ? ` (${st.locked_examples.slice(0, 3).join(", ")})`
          : "";
        document.getElementById("sync-issue-detail").textContent =
          `Fill in your First Name & DOB (DDMMYYYY) on Connect & Import and click Unlock & Full Re-Scan${examples}.`;
        document.getElementById("btn-sync-issue-fix").textContent = "Enter PDF Password Hints →";
      } else {
        issueBanner.classList.add("hidden");
      }
    }
    return;
  }
  if (issueBanner) issueBanner.classList.add("hidden");
  banner.classList.remove("hidden");
  document.getElementById("sync-title").textContent =
    `Still fetching statements from ${st.account || "Gmail"}...`;
  document.getElementById("sync-detail").textContent =
    st.message || "Scanning inbox and parsing statement PDFs...";

  const total = Math.max(st.emails_total || 0, 1);
  const pct = st.emails_total > 0 ? Math.min(100, Math.round((st.emails_scanned / total) * 100)) : 15;
  document.getElementById("sync-progress-fill").style.width = `${pct}%`;
  document.getElementById("sync-stats").textContent =
    st.emails_total > 0
      ? `${st.emails_scanned} / ${st.emails_total} emails · ${st.txns_inserted} new txns${st.pdfs_locked ? ` · ${st.pdfs_locked} locked` : ""}`
      : "Searching Gmail...";
}

/* ============================================================================
 * Built-in AI Credit Card Advisor (Gemini / Ollama / OpenAI-Compatible)
 * ============================================================================ */

function renderSafeMarkdown(md) {
  const raw = String(md || "");
  const lines = raw.replace(/\r\n/g, "\n").split("\n");
  const out = [];
  let inUl = false;
  let inOl = false;
  let tableBuf = [];

  const fmtInline = (s) =>
    escapeHtml(s)
      .replace(/`([^`]+)`/g, "<code>$1</code>")
      .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
      .replace(/\*([^*]+)\*/g, "<em>$1</em>");

  const closeLists = () => {
    if (inUl) { out.push("</ul>"); inUl = false; }
    if (inOl) { out.push("</ol>"); inOl = false; }
  };

  const flushTable = () => {
    if (tableBuf.length < 2) {
      tableBuf.forEach((l) => out.push(`<p>${fmtInline(l)}</p>`));
      tableBuf = [];
      return;
    }
    const splitRow = (r) => r.replace(/^\||\|$/g, "").split("|").map((c) => c.trim());
    const headers = splitRow(tableBuf[0]);
    const bodyRows = tableBuf.slice(2).map(splitRow);
    let html = "<table><thead><tr>" + headers.map((h) => `<th>${fmtInline(h)}</th>`).join("") + "</tr></thead><tbody>";
    bodyRows.forEach((r) => {
      html += "<tr>" + r.map((c) => `<td>${fmtInline(c)}</td>`).join("") + "</tr>";
    });
    html += "</tbody></table>";
    out.push(html);
    tableBuf = [];
  };

  for (const line of lines) {
    const trimmed = line.trim();
    if (trimmed.startsWith("|") && trimmed.endsWith("|")) {
      closeLists();
      tableBuf.push(trimmed);
      continue;
    }
    if (tableBuf.length) flushTable();

    if (!trimmed) {
      closeLists();
      continue;
    }
    if (trimmed.startsWith("### ")) {
      closeLists();
      out.push(`<h4>${fmtInline(trimmed.slice(4))}</h4>`);
    } else if (trimmed.startsWith("## ") || trimmed.startsWith("# ")) {
      closeLists();
      out.push(`<h3>${fmtInline(trimmed.replace(/^#+\s+/, ""))}</h3>`);
    } else if (/^[-*•]\s+/.test(trimmed)) {
      if (inOl) { out.push("</ol>"); inOl = false; }
      if (!inUl) { out.push("<ul>"); inUl = true; }
      out.push(`<li>${fmtInline(trimmed.replace(/^[-*•]\s+/, ""))}</li>`);
    } else if (/^\d+\.\s+/.test(trimmed)) {
      if (inUl) { out.push("</ul>"); inUl = false; }
      if (!inOl) { out.push("<ol>"); inOl = true; }
      out.push(`<li>${fmtInline(trimmed.replace(/^\d+\.\s+/, ""))}</li>`);
    } else {
      closeLists();
      out.push(`<p>${fmtInline(trimmed)}</p>`);
    }
  }
  if (tableBuf.length) flushTable();
  closeLists();
  return out.join("");
}

const TAB_STARTER_PROMPTS = {
  overview: [
    ["💸 Where am I leaking rewards?", "Where am I leaking the most credit card rewards based on my spending, and how much extra can I save per year?"],
    ["📈 Why did spend spike?", "Analyze my monthly spend trend — which months spiked, why, and what is my true steady-state monthly baseline?"],
    ["💳 Best card per category", "Give me a concise daily swipe cheat sheet: which card from my stack should I use for dining, groceries, online shopping, utilities, travel, and UPI?"],
    ["🎯 Keep, close, or upgrade?", "Based on my actual spend and fee waiver math, which cards should I keep, close, or upgrade next?"],
  ],
  insights: [
    ["🔥 Audit heatmap leaks", "Audit my Card × Category heatmap and tell me where I swiped the wrong card and how much reward I left on the table."],
    ["📱 Optimize UPI QR", "Analyze my offline UPI QR spend — which RuPay credit card combo maximizes cashback with zero annual fee drag?"],
    ["💳 Best card per category", "Give me a concise daily swipe cheat sheet across dining, groceries, online shopping, utilities, travel, and UPI."],
  ],
  points: [
    ["💎 Best point redemptions", "How should I redeem my unredeemed reward points for maximum INR value (Accor/airlines vs statement credit)?"],
    ["🛡️ Audit points & waivers", "Summarize my unredeemed reward points, reward audit status, and any upcoming annual fee risks."],
    ["🎯 Keep, close, or upgrade?", "Which cards should I redeem points from and close before their next renewal fee?"],
  ],
  audit: [
    ["🛡️ Summarize audit status", "Summarize my reward audit results, any shortfalls, and how to prevent missed rewards going forward."],
    ["💸 Where am I leaking rewards?", "Where am I leaking the most credit card rewards based on my spending?"],
  ],
  milestones: [
    ["🏆 Which milestones to chase?", "Looking at my current card spend and renewal timelines, which milestones or annual fee waivers are worth chasing and which should I skip or close?"],
    ["⚡ Monthly cap routing", "How should I split my dining, grocery, utility, and online spend each month so I never spill over my 10% and 5% monthly caps?"],
  ],
  credit: [
    ["📈 Am I safe to apply?", "Based on my credit scores and hard enquiries, am I safe to apply for a new card or upgrade right now?"],
    ["🧹 Impact of closing cards", "If I close redundant low-spend cards, how will it affect my credit utilization and average card age?"],
  ],
  recommender: [
    ["🎯 Refine my card stack", "Critique my recommended card stack — what changes if I want a simpler 4–5 card setup with minimal annual fees?"],
    ["✈️ Normal vs travel year", "How does my optimal card stack change in a normal low-travel year versus a heavy international travel year?"],
    ["🧹 Which cards to close?", "Look at the cards in my statements and tell me clearly which ones to keep, close, or upgrade first."],
  ],
};

function renderContextStarterChips(viewName) {
  const wrap = document.getElementById("ai-starter-chips");
  if (!wrap) return;
  const list = TAB_STARTER_PROMPTS[viewName] || TAB_STARTER_PROMPTS.overview;
  wrap.innerHTML = list
    .map(([label, prompt]) => `<button type="button" class="ai-chip" data-prompt="${escapeHtml(prompt)}">${escapeHtml(label)}</button>`)
    .join("");
  wrap.querySelectorAll(".ai-chip").forEach((chip) => {
    chip.addEventListener("click", () => sendAiQuestion(chip.dataset.prompt || ""));
  });
}

function openAiDrawer({ openSettings = false, prefill = "" } = {}) {
  const drawer = document.getElementById("ai-drawer");
  const backdrop = document.getElementById("ai-drawer-backdrop");
  if (!drawer) return;
  drawer.classList.add("open");
  drawer.setAttribute("aria-hidden", "false");
  backdrop?.classList.remove("hidden");
  renderContextStarterChips(state.currentView || "overview");
  loadAiStatus().then(() => {
    if (openSettings) {
      document.getElementById("ai-settings-panel")?.classList.remove("hidden");
    }
  });
  if (prefill) {
    const inp = document.getElementById("ai-chat-input");
    if (inp) {
      inp.value = prefill;
      inp.focus();
    }
  }
}

function closeAiDrawer() {
  const drawer = document.getElementById("ai-drawer");
  const backdrop = document.getElementById("ai-drawer-backdrop");
  if (!drawer) return;
  drawer.classList.remove("open");
  drawer.setAttribute("aria-hidden", "true");
  backdrop?.classList.add("hidden");
}

function renderAiModelDropdown(provider, models, currentModel, sourceNote = "") {
  const sel = document.getElementById("ai-model-select");
  const customInput = document.getElementById("ai-model-custom");
  const srcNote = document.getElementById("ai-models-source");
  const baseInput = document.getElementById("ai-base-url");
  const keyField = document.getElementById("ai-key-field");
  const baseField = document.getElementById("ai-baseurl-field");
  const helpLink = document.getElementById("ai-key-help-link");
  if (!sel) return;

  const opts = models && models.length ? models : ((state.aiStatus?.model_options && state.aiStatus.model_options[provider]) || []);
  sel.innerHTML =
    opts.map((o) => `<option value="${escapeHtml(o.id)}">${escapeHtml(o.label)}</option>`).join("") +
    `<option value="__custom__">Custom model ID...</option>`;

  const knownIds = new Set(opts.map((o) => o.id));
  if (currentModel && knownIds.has(currentModel)) {
    sel.value = currentModel;
    if (customInput) { customInput.classList.add("hidden"); customInput.value = ""; }
  } else if (currentModel) {
    sel.value = "__custom__";
    if (customInput) { customInput.classList.remove("hidden"); customInput.value = currentModel; }
  } else if (opts.length) {
    sel.value = opts[0].id;
    if (customInput) { customInput.classList.add("hidden"); customInput.value = ""; }
  }

  if (srcNote) srcNote.textContent = sourceNote || "";
  if (keyField) keyField.style.display = provider === "ollama" ? "none" : "";
  if (baseField) baseField.style.display = provider === "gemini" ? "none" : "";
  if (helpLink) helpLink.style.display = provider === "gemini" ? "" : "none";
  if (baseInput) {
    if (provider === "ollama" && !baseInput.value) baseInput.value = "http://localhost:11434/v1";
    if (provider === "openai" && (!baseInput.value || baseInput.value.includes("11434"))) {
      baseInput.value = "https://api.openai.com/v1";
    }
  }
}

async function fetchLiveAiModels(provider, currentModel = "", forceRefresh = false) {
  const srcNote = document.getElementById("ai-models-source");
  const refreshBtn = document.getElementById("btn-ai-refresh-models");
  const draftKey = document.getElementById("ai-api-key")?.value.trim() || "";
  const draftBase = document.getElementById("ai-base-url")?.value.trim() || "";

  // Render presets immediately while fetching live models in background
  renderAiModelDropdown(provider, null, currentModel, "Fetching live models...");
  if (refreshBtn) refreshBtn.disabled = true;

  try {
    const res = await fetch("/api/ai/models", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        provider,
        api_key: draftKey,
        base_url: draftBase,
        force_refresh: forceRefresh,
      }),
    });
    const data = await res.json();
    if (res.ok && data.models) {
      const prefix = data.source === "live" ? "🟢 " : "ℹ️ ";
      renderAiModelDropdown(provider, data.models, currentModel, prefix + (data.note || ""));
    } else if (srcNote) {
      srcNote.textContent = "Showing presets.";
    }
  } catch (_) {
    if (srcNote) srcNote.textContent = "Offline — showing starter presets.";
  } finally {
    if (refreshBtn) refreshBtn.disabled = false;
  }
}

async function loadAiStatus() {
  try {
    const res = await fetch(`/api/ai/status?months=${state.months}`);
    const st = await res.json();
    state.aiStatus = st;

    const badge = document.getElementById("ai-provider-badge");
    const ctxBadge = document.getElementById("ai-context-badge");
    const dot = document.getElementById("topbar-ai-dot");
    const provSel = document.getElementById("ai-provider");
    const baseInput = document.getElementById("ai-base-url");
    const settingsPanel = document.getElementById("ai-settings-panel");

    if (dot) dot.classList.toggle("ready", Boolean(st.has_key));

    if (badge) {
      if (st.has_key) {
        badge.className = "badge badge-green";
        const mode = st.provider === "ollama" ? "Offline" : st.provider.toUpperCase();
        badge.textContent = `✓ ${mode} · ${st.model}`;
      } else {
        badge.className = "badge badge-amber";
        badge.textContent = `⚠️ Set ${st.provider.toUpperCase()} Key`;
      }
    }

    if (ctxBadge && st.context_stats) {
      const cs = st.context_stats;
      ctxBadge.textContent = cs.has_data
        ? `${cs.transactions} txns · ${cs.cards} cards (${cs.months}M, PII-stripped)`
        : "No statements loaded yet";
    }

    if (provSel) provSel.value = st.provider;
    if (baseInput) baseInput.value = st.base_url || "";
    fetchLiveAiModels(st.provider, st.model, false);

    if (settingsPanel && !st.has_key) {
      settingsPanel.classList.remove("hidden");
    }
  } catch (err) {
    console.error("Failed loading AI status", err);
  }
}

function appendAiMessage(role, content, meta = "") {
  const log = document.getElementById("ai-chat-log");
  if (!log) return;
  const wrap = document.createElement("div");
  wrap.className = `ai-msg ai-msg-${role}`;
  const avatar = role === "user" ? "You" : "✨";
  const bodyHtml = role === "user" ? `<p>${escapeHtml(content).replace(/\n/g, "<br>")}</p>` : renderSafeMarkdown(content);
  const metaHtml = meta ? `<div class="ai-msg-meta">${escapeHtml(meta)}</div>` : "";
  wrap.innerHTML = `<div class="ai-msg-avatar">${avatar}</div><div class="ai-msg-bubble">${bodyHtml}${metaHtml}</div>`;
  log.appendChild(wrap);
  log.scrollTop = log.scrollHeight;
  return wrap;
}

async function sendAiQuestion(questionText) {
  const text = String(questionText || "").trim();
  if (!text || state.aiBusy) return;

  state.aiBusy = true;
  const sendBtn = document.getElementById("btn-ai-send");
  const inputEl = document.getElementById("ai-chat-input");
  if (inputEl) inputEl.value = "";
  if (sendBtn) { sendBtn.disabled = true; sendBtn.textContent = "Thinking..."; }

  state.aiMessages.push({ role: "user", content: text });
  appendAiMessage("user", text);
  const pendingEl = appendAiMessage("assistant", "Analyzing your anonymized spend snapshot...");

  try {
    const res = await fetch("/api/ai/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        messages: state.aiMessages,
        months: state.months,
      }),
    });
    const data = await res.json();
    if (!res.ok) {
      pendingEl?.remove();
      state.aiMessages.pop();
      const detail = data.detail || "AI request failed.";
      appendAiMessage("assistant", `**Could not reach AI provider:** ${detail}\n\nTip: Configure a free Gemini API key or local Ollama in **⚙️ AI Settings**, or click **📋 Copy Prompt (No Key)** to paste into ChatGPT/Gemini web.`);
      if (detail.toLowerCase().includes("key")) {
        document.getElementById("ai-settings-panel")?.classList.remove("hidden");
      }
      return;
    }
    pendingEl?.remove();
    state.aiMessages.push({ role: "assistant", content: data.reply });
    const tok = data.total_tokens ? ` · ${data.total_tokens} tokens` : "";
    appendAiMessage("assistant", data.reply, `${data.provider} · ${data.model}${tok}`);
  } catch (err) {
    pendingEl?.remove();
    state.aiMessages.pop();
    appendAiMessage("assistant", `**Network error:** ${err.message}`);
  } finally {
    state.aiBusy = false;
    if (sendBtn) { sendBtn.disabled = false; sendBtn.textContent = "Send →"; }
  }
}

function initAiAdvisor() {
  document.getElementById("btn-open-ai-drawer")?.addEventListener("click", () => openAiDrawer());
  document.getElementById("btn-close-ai-drawer")?.addEventListener("click", closeAiDrawer);
  document.getElementById("ai-drawer-backdrop")?.addEventListener("click", closeAiDrawer);
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      closeAiDrawer();
      document.getElementById("breakdown-modal")?.classList.add("hidden");
      document.getElementById("dispute-modal")?.classList.add("hidden");
    }
  });

  document.getElementById("btn-ai-toggle-settings")?.addEventListener("click", () => {
    document.getElementById("ai-settings-panel")?.classList.toggle("hidden");
  });

  document.getElementById("ai-provider")?.addEventListener("change", (e) => {
    fetchLiveAiModels(e.target.value, "", true);
  });

  document.getElementById("btn-ai-refresh-models")?.addEventListener("click", () => {
    const prov = document.getElementById("ai-provider")?.value || "gemini";
    const curSel = document.getElementById("ai-model-select")?.value || "";
    fetchLiveAiModels(prov, curSel === "__custom__" ? "" : curSel, true);
  });

  document.getElementById("ai-model-select")?.addEventListener("change", (e) => {
    const customInput = document.getElementById("ai-model-custom");
    if (!customInput) return;
    if (e.target.value === "__custom__") {
      customInput.classList.remove("hidden");
      customInput.focus();
    } else {
      customInput.classList.add("hidden");
    }
  });

  document.getElementById("ai-config-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const provider = document.getElementById("ai-provider")?.value || "gemini";
    const selVal = document.getElementById("ai-model-select")?.value || "";
    const model =
      selVal === "__custom__"
        ? document.getElementById("ai-model-custom")?.value.trim() || ""
        : selVal;
    const apiKeyVal = document.getElementById("ai-api-key")?.value.trim();
    const baseUrl = document.getElementById("ai-base-url")?.value.trim() || "";

    const body = { provider, model, base_url: baseUrl };
    if (apiKeyVal) body.api_key = apiKeyVal;

    const res = await fetch("/api/ai/config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (!res.ok) {
      const err = await res.json();
      showToast(err.detail || "Failed to save AI config.", "error");
      return;
    }
    const keyInput = document.getElementById("ai-api-key");
    if (keyInput) keyInput.value = "";
    showToast(`Saved AI config (${provider} · ${model}) locally!`, "success");
    await loadAiStatus();
    if (state.aiStatus?.has_key) {
      document.getElementById("ai-settings-panel")?.classList.add("hidden");
    }
    if (state.currentView === "recommender") {
      loadRecommendations("auto", false);
    }
  });

  document.getElementById("btn-ai-copy-prompt")?.addEventListener("click", async () => {
    try {
      const res = await fetch(`/api/ai/context-prompt?months=${state.months}`);
      const data = await res.json();
      await navigator.clipboard.writeText(data.prompt || "");
      showToast("Copied anonymized spend prompt! Paste into Gemini, ChatGPT, or Claude.", "success");
    } catch (err) {
      showToast("Failed to copy prompt: " + err.message, "error");
    }
  });

  document.getElementById("btn-ai-clear")?.addEventListener("click", () => {
    state.aiMessages = [];
    const log = document.getElementById("ai-chat-log");
    if (log) {
      log.innerHTML = `<div class="ai-msg ai-msg-assistant"><div class="ai-msg-avatar">✨</div><div class="ai-msg-bubble"><p><strong>Chat cleared.</strong> Ask a fresh question about your credit cards or click a quick prompt above.</p></div></div>`;
    }
  });

  renderContextStarterChips("overview");
  loadAiStatus();

  const inputEl = document.getElementById("ai-chat-input");
  inputEl?.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      sendAiQuestion(inputEl.value);
    }
  });

  document.getElementById("ai-chat-form")?.addEventListener("submit", (e) => {
    e.preventDefault();
    sendAiQuestion(inputEl?.value || "");
  });
}

/* ============================================================================
 * Demo Mode Controls (First-Time Standalone Exploration)
 * ============================================================================ */

async function refreshDemoBanner() {
  try {
    const res = await fetch("/api/demo/status");
    const st = await res.json();
    const banner = document.getElementById("demo-banner");
    if (banner) banner.classList.toggle("hidden", !st.has_demo);
  } catch (_) {}
}

function initDemoMode() {
  document.getElementById("btn-load-demo")?.addEventListener("click", async () => {
    const btn = document.getElementById("btn-load-demo");
    if (btn) { btn.disabled = true; btn.textContent = "Loading Demo Data..."; }
    try {
      const res = await fetch("/api/demo/load?months=12", { method: "POST" });
      const data = await res.json();
      if (!res.ok) {
        showToast(data.detail || "Could not load demo data.", "error");
        return;
      }
      showToast(`Loaded ${data.inserted} synthetic demo transactions across 12 months!`, "success");
      await loadOverview();
      await refreshDemoBanner();
    } catch (err) {
      showToast("Demo load failed: " + err.message, "error");
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = "🚀 Try Instant Demo Data"; }
    }
  });

  document.getElementById("btn-clear-demo")?.addEventListener("click", async () => {
    try {
      const res = await fetch("/api/demo/clear", { method: "POST" });
      const data = await res.json();
      showToast(`Cleared ${data.deleted || 0} demo transactions.`, "info");
      await loadOverview();
      await refreshDemoBanner();
    } catch (err) {
      showToast("Failed clearing demo data: " + err.message, "error");
    }
  });

  refreshDemoBanner();
}
