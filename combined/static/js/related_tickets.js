function toggleRelatedPanel() {
  const dropdown = document.getElementById("relatedDropdown");
  const isVisible = dropdown.style.display === "block";
  dropdown.style.display = isVisible ? "none" : "block";

  if (!isVisible) {
    const handler = (e) => {
      if (!dropdown.contains(e.target) && !e.target.closest('button')) {
        dropdown.style.display = "none";
        document.removeEventListener('click', handler);
      }
    };
    setTimeout(() => document.addEventListener('click', handler), 10);
  }
}

function closeRelatedModal() {
  document.getElementById("recommendationModal").style.display = "none";
}

function fetchRelated(scope) {
  const tId = document.getElementById("panelTicketId") ? document.getElementById("panelTicketId").textContent : null;
  const currentId = tId && tId !== "—" ? tId : document.querySelector("h1").innerText.trim();
  
  const dropdown = document.getElementById("relatedDropdown");
  const modal = document.getElementById("recommendationModal");
  const list = document.getElementById("relatedList");

  dropdown.style.display = "none";
  list.innerHTML = '<div style="text-align:center; padding:2rem; color:var(--text-muted);">Searching for similar tickets...</div>';
  modal.style.display = "flex";

  fetch(`/api/tickets/similar/${currentId}?scope=${scope}`)
    .then(r => r.json())
    .then(data => {
      if (!data.tickets || data.tickets.length === 0) {
        list.innerHTML = `
          <div style="text-align:center; padding:3rem 1rem;">
            <div style="font-size:2rem; margin-bottom:1rem;">🔍</div>
            <div style="font-weight:600; color:var(--text); margin-bottom:0.5rem;">No similar tickets found</div>
            <div style="font-size:0.875rem; color:var(--text-muted);">We couldn't find any other tickets with similar content in this scope.</div>
          </div>`;
        return;
      }

      list.innerHTML = data.tickets.map(t => `
        <a href="/tickets/${t.ticket_id}" target="_blank" 
           style="display:flex; justify-content:space-between; align-items:center; 
                  padding:1rem; background:white; border:1px solid var(--border); 
                  border-radius:10px; text-decoration:none; color:inherit; transition:all 0.2s; box-shadow:var(--shadow-sm);">
          <div style="min-width:0; flex:1;">
            <div style="display:flex; align-items:center; gap:0.5rem; margin-bottom:0.25rem;">
              <span style="font-size:0.875rem; font-weight:700; color:var(--accent);">${t.ticket_id}</span>
              <span class="badge badge-${t.status.toLowerCase()}" style="font-size:0.7rem;">${t.status}</span>
            </div>
            <div style="font-size:0.9375rem; font-weight:500; color:var(--text); white-space:nowrap; overflow:hidden; text-overflow:ellipsis;">${t.subject}</div>
          </div>
          <div style="text-align:right; margin-left:1rem;">
             <div style="font-size:0.75rem; font-weight:600; color:var(--accent);">${Math.round(t.score * 100)}% match</div>
             <div style="font-size:0.7rem; color:var(--text-muted);">Click to open</div>
          </div>
        </a>
      `).join("");
      
      list.querySelectorAll('a').forEach(link => {
        link.addEventListener('mouseenter', () => {
          link.style.borderColor = 'var(--accent)';
          link.style.transform = 'translateY(-2px)';
          link.style.boxShadow = 'var(--shadow-md)';
        });
        link.addEventListener('mouseleave', () => {
          link.style.borderColor = 'var(--border)';
          link.style.transform = 'translateY(0)';
          link.style.boxShadow = 'var(--shadow-sm)';
        });
      });
    })
    .catch(err => {
      list.innerHTML = `<div style="padding:2rem; color:#dc2626; text-align:center;">Error: ${err.message}</div>`;
    });
}
