function toggleRelatedPanel() {
  const dropdown = document.getElementById("relatedDropdown");
  const isOpen = dropdown.classList.contains("is-open");
  dropdown.classList.toggle("is-open", !isOpen);

  if (!isOpen) {
    const handler = (e) => {
      if (!dropdown.contains(e.target) && !e.target.closest("button")) {
        dropdown.classList.remove("is-open");
        document.removeEventListener("click", handler);
      }
    };
    setTimeout(() => document.addEventListener("click", handler), 10);
  }
}

function closeRelatedModal() {
  const modal = document.getElementById("recommendationModal");
  modal.classList.remove("is-open");
  modal.setAttribute("aria-hidden", "true");
}

function fetchRelated(scope) {
  const tId = document.getElementById("panelTicketId")
    ? document.getElementById("panelTicketId").textContent
    : null;
  const currentId =
    tId && tId !== "—" ? tId : document.querySelector("h1").innerText.trim();

  const dropdown = document.getElementById("relatedDropdown");
  const modal = document.getElementById("recommendationModal");
  const list = document.getElementById("relatedList");

  dropdown.classList.remove("is-open");
  list.innerHTML =
    '<div class="related-list-loading">Searching for similar tickets...</div>';
  modal.classList.add("is-open");
  modal.setAttribute("aria-hidden", "false");

  fetch(`/api/tickets/similar/${currentId}?scope=${scope}`)
    .then((r) => r.json())
    .then((data) => {
      if (!data.tickets || data.tickets.length === 0) {
        list.innerHTML = `
          <div class="related-list-empty">
            <div class="related-list-empty__icon" aria-hidden="true">Search</div>
            <div class="related-list-empty__title">No similar tickets found</div>
            <div class="related-list-empty__hint">We couldn't find any other tickets with similar content in this scope.</div>
          </div>`;
        return;
      }

      list.innerHTML = data.tickets
        .map(
          (t) => `
        <a href="/tickets/${t.ticket_id}" target="_blank" class="related-ticket-card">
          <div class="related-ticket-card__main">
            <div class="related-ticket-card__top">
              <span class="related-ticket-card__id">${t.ticket_id}</span>
              <span class="badge badge-${t.status.toLowerCase()}">${t.status}</span>
            </div>
            <div class="related-ticket-card__subject">${t.subject}</div>
          </div>
          <div class="related-ticket-card__aside">
             <div class="related-ticket-card__score">${Math.round(t.score * 100)}% match</div>
             <div class="related-ticket-card__hint">Click to open</div>
          </div>
        </a>`
        )
        .join("");
    })
    .catch((err) => {
      list.innerHTML = `<div class="related-list-error">Error: ${err.message}</div>`;
    });
}
