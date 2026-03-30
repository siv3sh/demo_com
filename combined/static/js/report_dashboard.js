document.addEventListener("DOMContentLoaded", function () {

  /* ── Read inline JSON data ── */
  if (typeof trendData === "string") trendData = JSON.parse(trendData);
  if (typeof issueData === "string")  issueData  = JSON.parse(issueData);
  if (typeof customerData === "string") customerData = JSON.parse(customerData);

  /* ── Chart instances ── */
  let trendChart    = null;
  let issueChart    = null;
  let customerChart = null;

  /* ══════════════════════════════════
     TREND CHART
  ══════════════════════════════════ */
  function renderTrendChart(data) {
    const labels = data.map(t => {
      const d = new Date(t.date);
      return d.getDate() + " " + d.toLocaleString("en", { month: "short" });
    });
    const values = data.map(t => t.tickets ?? t.count ?? 0);

    if (trendChart) trendChart.destroy();

    trendChart = new Chart(document.getElementById("ticketTrend"), {
      type: "line",
      data: {
        labels,
        datasets: [{
          label: "Tickets",
          data: values,
          borderColor: "#0d9488",
          backgroundColor: "rgba(13,148,136,0.2)",
          fill: true,
          tension: 0.3
        }]
      },
      options: { responsive: true, maintainAspectRatio: false }
    });
  }

  if (Array.isArray(trendData) && trendData.length) {
    renderTrendChart(trendData);
  }

  const trendFilter = document.getElementById("trendFilter");
  if (trendFilter) {
    trendFilter.addEventListener("change", function () {
      fetch(`/reports/trend?days=${this.value}`)
        .then(r => r.json())
        .then(data => renderTrendChart(data))
        .catch(err => console.error("Trend fetch error:", err));
    });
  }

  /* ══════════════════════════════════
     ISSUE DISTRIBUTION PIE CHART
  ══════════════════════════════════ */
  function renderIssueChart(data) {
    const labels = data.map(i => {
      let name = i.issue ?? i._id ?? "Unknown";
      return name.length > 18 ? name.substring(0, 18) + "..." : name;
    });
    const values = data.map(i => i.count);

    if (issueChart) issueChart.destroy();

    issueChart = new Chart(document.getElementById("issueChart"), {
      type: "pie",
      data: {
        labels,
        datasets: [{
          data: values,
          backgroundColor: ["#3b82f6","#10b981","#f59e0b","#ef4444","#8b5cf6","#14b8a6"]
        }]
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        plugins: {
          legend: {
            position: "right",
            labels: { boxWidth: 12, padding: 8, font: { size: 13 } }
          }
        }
      }
    });
  }

  if (Array.isArray(issueData) && issueData.length) {
    renderIssueChart(issueData);
  }

  const issueFilter = document.getElementById("issueFilter");
  if (issueFilter) {
    issueFilter.addEventListener("change", function () {
      fetch(`/reports/issue-distribution?days=${this.value}`)
        .then(r => r.json())
        .then(data => renderIssueChart(data))
        .catch(err => console.error("Issue fetch error:", err));
    });
  }

  /* ══════════════════════════════════
     TICKETS BY CUSTOMER BAR CHART
  ══════════════════════════════════ */
  function renderCustomerChart(data) {
    const labels = data.map(c => c.company ?? c._id ?? "Unknown");
    const values = data.map(c => c.tickets ?? c.count ?? 0);

    if (customerChart) customerChart.destroy();

    customerChart = new Chart(document.getElementById("customerChart"), {
      type: "bar",
      data: {
        labels,
        datasets: [{
          label: "Tickets",
          data: values,
          backgroundColor: "#3b82f6"
        }]
      },
      options: { responsive: true, maintainAspectRatio: false }
    });
  }

  if (Array.isArray(customerData) && customerData.length) {
    renderCustomerChart(customerData);
  }

  const customerFilter = document.getElementById("customerFilter");
  if (customerFilter) {
    customerFilter.addEventListener("change", function () {
      const days = this.value;
      const url = days === "0"
        ? "/reports/customer-data"
        : `/reports/customer-data?days=${days}`;
      fetch(url)
        .then(r => r.json())
        .then(data => renderCustomerChart(data))
        .catch(err => console.error("Customer fetch error:", err));
    });
  }

  /* ══════════════════════════════════
     SLA COLORS
  ══════════════════════════════════ */
  function updateSLAColors() {
    const sla24el = document.querySelector("#sla24 p");
    const sla48el = document.querySelector("#sla48 p");
    const slaUnel = document.querySelector("#slaUnassigned p");
    if (!sla24el || !sla48el || !slaUnel) return;

    const sla24      = parseInt(sla24el.innerText) || 0;
    const sla48      = parseInt(sla48el.innerText) || 0;
    const unassigned = parseInt(slaUnel.innerText) || 0;

    document.getElementById("sla24")
      .classList.add(sla24 === 0 ? "sla-good" : "sla-warning");
    document.getElementById("sla48")
      .classList.add(sla48 === 0 ? "sla-good" : "sla-danger");
    document.getElementById("slaUnassigned")
      .classList.add(unassigned === 0 ? "sla-good" : "sla-warning");
  }

  updateSLAColors();
});