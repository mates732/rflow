(() => {
  "use strict";

  const entriesRoot = document.getElementById("entries");
  const message = document.getElementById("message");
  const statusFilter = document.getElementById("status-filter");
  const preparationFilter = document.getElementById("preparation-filter");
  const categoryFilter = document.getElementById("category-filter");
  const count = document.getElementById("count");
  const unlockScreen = document.getElementById("unlock-screen");
  const unlockForm = document.getElementById("unlock-form");
  let entries = [];
  let token = new URLSearchParams(location.hash.slice(1)).get("token")
    || sessionStorage.getItem("knowledge_review_token") || "";
  history.replaceState(null, "", location.pathname + location.search);

  function node(tag, className, text) {
    const element = document.createElement(tag);
    if (className) element.className = className;
    if (text !== undefined) element.textContent = text;
    return element;
  }

  async function api(path, options = {}) {
    const headers = new Headers(options.headers || {});
    headers.set("Authorization", `Bearer ${token}`);
    if (options.body) headers.set("Content-Type", "application/json");
    const response = await fetch(path, { ...options, headers, credentials: "omit" });
    const payload = await response.json();
    if (!response.ok) {
      const error = new Error(payload.message || `Požadavek selhal (${response.status}).`);
      error.status = response.status;
      throw error;
    }
    return payload;
  }

  function formatStatus(status) {
    return ({
      pending: "Čeká",
      approved: "Schváleno",
      rejected: "Zamítnuto",
      needs_revision: "Vyžaduje revizi",
    })[status] || status;
  }

  function addMeta(grid, label, value) {
    const wrapper = document.createElement("div");
    wrapper.append(node("dt", "", label), node("dd", "", value || "—"));
    grid.append(wrapper);
  }

  function addContent(parent, heading, content) {
    const block = node("section", "content-block");
    block.append(node("h3", "", heading), node("pre", "content", content || "—"));
    parent.append(block);
  }

  function renderHistory(parent, history) {
    const details = document.createElement("details");
    details.append(node("summary", "", `Auditní historie (${history.length})`));
    if (!history.length) {
      details.append(node("p", "muted", "Zatím bez rozhodnutí nebo změn."));
    }
    for (const event of history) {
      const item = node("article", "history-event");
      item.append(
        node("p", "", `${event.decision} · ${event.reviewed_by} · ${event.reviewed_at}`),
        node("p", "", event.note || "Bez poznámky."),
        node("p", "muted", `Verze obsahu SHA-256: ${event.content_sha256}`),
        node("p", "muted", `Zdroj: ${event.source_path || "—"} · ${event.source_ref || "—"}`),
      );
      addContent(item, "Snapshot obsahu při rozhodnutí", event.content);
      details.append(item);
    }
    parent.append(details);
  }

  async function submitReview(entry, decision, form, button) {
    const reviewer = form.elements.reviewed_by.value.trim();
    const note = form.elements.note.value.trim();
    const verified = form.elements.verified.checked;
    button.disabled = true;
    message.textContent = "";
    try {
      await api(`/api/review/${encodeURIComponent(entry.id)}`, {
        method: "POST",
        body: JSON.stringify({ decision, reviewed_by: reviewer, verified, note }),
      });
      message.textContent = "Rozhodnutí bylo uloženo do izolované auditní historie.";
      await loadEntries();
    } catch (error) {
      message.textContent = error.message;
    } finally {
      button.disabled = false;
    }
  }

  function renderReviewForm(entry, parent) {
    if (entry.approved) {
      parent.append(node("p", "muted", "Tato znalost je schválená a uzamčená v izolovaném review prostředí."));
      return;
    }
    const form = node("form", "review-form");
    form.append(node("h3", "", "Individuální rozhodnutí"));
    const fields = node("div", "review-fields");
    const reviewerLabel = node("label", "", "Jméno recenzenta (povinné; není předvyplněno)");
    const reviewer = node("input");
    reviewer.name = "reviewed_by";
    reviewer.autocomplete = "name";
    reviewer.required = true;
    reviewer.maxLength = 200;
    reviewerLabel.append(reviewer);
    const noteLabel = node("label", "", "Poznámka k rozhodnutí");
    const note = node("textarea");
    note.name = "note";
    note.maxLength = 2000;
    noteLabel.append(note);
    fields.append(reviewerLabel, noteLabel);
    form.append(fields);
    const approvalLabel = node("label", "approval-check");
    const verified = node("input");
    verified.type = "checkbox";
    verified.name = "verified";
    const approvalText = node("span", "", "Výslovně potvrzuji, že jsem zkontroloval(a) přesné znění i aktuální zdroj a schvaluji tuto konkrétní verzi pro použití.");
    approvalLabel.append(verified, approvalText);
    form.append(approvalLabel);
    const actions = node("div", "actions");
    const decisions = [
      ["approve", "Schválit", "approve"],
      ["reject", "Zamítnout", ""],
      ["needs_revision", "Vrátit k úpravě", ""],
      ["keep_pending", "Ponechat čekající", ""],
    ];
    for (const [decision, label, className] of decisions) {
      const button = node("button", className, label);
      button.type = "button";
      button.addEventListener("click", () => submitReview(entry, decision, form, button));
      actions.append(button);
    }
    form.append(actions);
    parent.append(form);
  }

  function renderEntry(entry) {
    const article = node("article", "entry");
    const header = node("header", "entry-head");
    header.append(node("h2", "", entry.title));
    const badges = node("div", "badges");
    badges.append(
      node("span", `badge ${entry.review_status}`, formatStatus(entry.review_status)),
      node("span", `badge ${entry.review_details.preparation_status === "needs_revision" ? "warning" : ""}`,
        entry.approved ? "Schválená znalost"
          : entry.review_details.preparation_status === "needs_revision" ? "Návrh potřebuje opravu" : "Připraveno k posouzení"),
      node("span", "badge", entry.verification_status),
    );
    if (!entry.source_current) badges.append(node("span", "badge warning", "Zdroj zastaralý — nelze schválit"));
    header.append(badges);
    const body = node("div", "entry-body");
    const meta = node("dl", "meta-grid");
    addMeta(meta, "ID znalosti", entry.review_details.candidate_id);
    addMeta(meta, "Kategorie", entry.category);
    addMeta(meta, "Source path", entry.source_path);
    addMeta(meta, "Kapitola / nadpis", entry.source_section);
    addMeta(meta, "Přesný zdrojový odkaz", entry.source_ref);
    addMeta(meta, "SHA-256 zdroje", entry.source_sha256);
    addMeta(meta, "SHA-256 aktuálního obsahu", entry.content_sha256);
    addMeta(meta, "SHA-256 původního obsahu", entry.review_details.original_content_sha256);
    addMeta(meta, "Zdroj aktuální", entry.source_current ? "Ano" : "Ne");
    addMeta(meta, "Zákaznické použití z tohoto dashboardu", "Zakázáno");
    body.append(meta);
    addContent(body, "Původní extrahovaný obsah", entry.review_details.original_content);
    addContent(body, "Doporučené znění", entry.review_details.recommended_content);
    if (entry.review_details.merged_candidate_ids.length) {
      const merged = node("section", "content-block");
      merged.append(node("h3", "", "Původní kandidáti sloučení"));
      const list = document.createElement("ul");
      for (const candidateId of entry.review_details.merged_candidate_ids) {
        list.append(node("li", "", candidateId));
      }
      merged.append(list);
      if (entry.review_details.merge_note) {
        merged.append(node("p", "muted", entry.review_details.merge_note));
      }
      body.append(merged);
    }
    if (entry.review_details.owner_confirmation_text) {
      const owner = node("section", "content-block");
      owner.append(
        node("h3", "", `Potvrzení vlastníka · ${entry.review_details.owner_confirmation_date}`),
        node("pre", "content", entry.review_details.owner_confirmation_text),
      );
      body.append(owner);
    }
    if (entry.review_details.source_ref_note) {
      body.append(node("p", "muted", `Provenience návrhu: ${entry.review_details.provenance_note || entry.review_details.source_ref_note}`));
    } else if (entry.review_details.provenance_note) {
      body.append(node("p", "muted", `Provenience návrhu: ${entry.review_details.provenance_note}`));
    }
    if (entry.review_details.unresolved_questions.length) {
      const questions = node("section", "content-block");
      questions.append(node("h3", "", "Nevyřešené otázky a omezení"));
      const list = document.createElement("ul");
      for (const question of entry.review_details.unresolved_questions) {
        list.append(node("li", "", question));
      }
      questions.append(list);
      body.append(questions);
    } else {
      body.append(node("p", "muted", "Nevyřešené otázky: žádné uvedené."));
    }
    renderHistory(body, entry.review_history);
    renderReviewForm(entry, body);
    article.append(header, body);
    return article;
  }

  function render() {
    const status = statusFilter.value;
    const preparation = preparationFilter.value;
    const category = categoryFilter.value;
    const shown = entries.filter((entry) =>
      (!status || entry.review_status === status)
      && (!preparation || entry.review_details.preparation_status === preparation)
      && (!category || entry.category === category)
    );
    entriesRoot.replaceChildren();
    if (!shown.length) entriesRoot.append(node("p", "empty", "Žádné znalosti neodpovídají filtrům."));
    else for (const entry of shown) entriesRoot.append(renderEntry(entry));
    count.textContent = `Zobrazeno ${shown.length} z ${entries.length}`;
  }

  async function loadEntries() {
    if (!token) {
      unlockScreen.hidden = false;
      entriesRoot.replaceChildren();
      return;
    }
    try {
      const data = await api("/api/review-data");
      if (data.label !== "TEST / ISOLATED" || data.email_enabled || data.ai_enabled || data.automation_enabled) {
        throw new Error("Sandbox neprošel bezpečnostní kontrolou; data nebyla načtena.");
      }
      entries = data.entries;
      message.textContent = data.knowledge_base_complete
        ? `Znalostní báze je schválená v izolovaném prostředí (${entries.length} znalostí).`
        : "";
      const categories = [...new Set(entries.map((entry) => entry.category))].sort();
      const selected = categoryFilter.value;
      categoryFilter.replaceChildren(new Option("Všechny", ""));
      for (const category of categories) categoryFilter.add(new Option(category, category));
      categoryFilter.value = selected;
      render();
    } catch (error) {
      entriesRoot.replaceChildren(node("p", "empty", "Izolovaná databáze není dostupná."));
      message.textContent = error.message;
      if (error.status === 401) {
        token = "";
        sessionStorage.removeItem("knowledge_review_token");
        unlockScreen.hidden = false;
      }
    }
  }

  unlockForm.addEventListener("submit", (event) => {
    event.preventDefault();
    token = document.getElementById("unlock-token").value.trim();
    sessionStorage.setItem("knowledge_review_token", token);
    unlockScreen.hidden = true;
    loadEntries();
  });

  for (const filter of [statusFilter, preparationFilter, categoryFilter]) {
    filter.addEventListener("change", render);
  }
  if (token) sessionStorage.setItem("knowledge_review_token", token);
  unlockScreen.hidden = Boolean(token);
  loadEntries();
})();
