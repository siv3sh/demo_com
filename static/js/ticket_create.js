document.addEventListener("DOMContentLoaded", function () {
  var customer = document.getElementById("customer");
  var companyId = document.getElementById("company_id");
  var customerId = document.getElementById("customer_id");
  var form = document.querySelector("form");

  if (!customer || !companyId || !customerId || !form) return;

  function syncHiddenFields() {
    var v = customer.value || "";
    if (v) {
      var parts = v.split("||");
      companyId.value = parts[0] || "";
      customerId.value = parts[1] || "";
    } else {
      companyId.value = "";
      customerId.value = "";
    }
  }

  customer.addEventListener("change", syncHiddenFields);
  form.addEventListener("submit", syncHiddenFields);
});

function toggleOtherIssue(val) {
  const group = document.getElementById("other-issue-group");
  const input = document.getElementById("issue_other");
  if (val === "Other") {
    group.style.display = "block";
    input.required = true;
    input.focus();
  } else {
    group.style.display = "none";
    input.required = false;
  }
}

let similarityTimeout = null;

function validateNewIssue(val) {
  if (!val.trim()) {
    document.getElementById("issue-warning").style.display = "none";
    return;
  }
  
  clearTimeout(similarityTimeout);
  similarityTimeout = setTimeout(() => {
    const warning = document.getElementById("issue-warning");
    fetch(`/tickets/validate-issue?name=${encodeURIComponent(val)}`)
      .then(r => r.json())
      .then(data => {
        if (data.is_similar) {
          warning.textContent = `Warning: existing similar issue: "${data.similar_to}".`;
          warning.style.display = "block";
          if (!confirm(`The issue type "${data.similar_to}" already exists. Do you really want to create a new one ("${val}")?`)) {
            document.getElementById("issue_other").value = "";
            warning.style.display = "none";
          }
        } else {
          warning.style.display = "none";
        }
      });
  }, 500); // 500ms debounce
}

