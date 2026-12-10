"use strict";

const ACTIONS = {
  wait: "Attendre (aucun contact)",
  recommend_product: "Recommander un produit",
  recommend_guarantee: "Proposer une garantie",
  contract_renewal: "Renouveler le contrat",
  payment_reminder: "Relancer le paiement",
};
const REASONS = {
  high_propensity: "Forte appétence",
  low_propensity: "Faible appétence",
  renewal_window: "Échéance proche",
  unpaid_invoice: "Facture impayée",
  contact_fatigue: "Trop de contacts récents",
  recent_contact: "Contact récent",
  rules_baseline: "Règles métier",
};
const OUTCOMES = {
  recommended: "Produit proposé",
  clarification_required: "Besoins à préciser",
  insufficient_evidence: "Documentation produit insuffisante",
  model_output_invalid: "Sélection des sources non vérifiable",
};
const STATUS = {
  pending: ["En attente", "warn"],
  validated: ["Approuvé", "ok"],
  rejected: ["Rejeté", "bad"],
};
const GATES = {
  invalid_actions: "Actions interdites",
  relative_uplift: "Gain relatif sur le champion",
  seeds_won: "Graines gagnées",
  contacts_per_episode: "Contacts par épisode",
  robustness: "Robustesse (pire scénario)",
};
const ROUTES = {
  recommend_pm: "Recommandation · entreprise",
  recommend_pp: "Recommandation · particulier",
  facture_pm: "Facture · entreprise",
  facture_pp: "Facture · particulier",
  renouvellement_pm: "Renouvellement · entreprise",
  renouvellement_pp: "Renouvellement · particulier",
};

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmtDate = (iso) => (iso ? new Date(iso).toLocaleString("fr-FR", { dateStyle: "short", timeStyle: "short" }) : "—");
const num = (v, d = 3) => (typeof v === "number" ? v.toFixed(d).replace(".", ",") : "—");
const reason = (code) => (code.startsWith("model:") ? `Modèle ${code.slice(6)}` : REASONS[code] || code);
const pill = (text, kind) => `<span class="pill ${kind}">${esc(text)}</span>`;

async function api(path, options = {}) {
  const res = await fetch(path, { headers: { "Content-Type": "application/json" }, ...options });
  const body = await res.json().catch(() => ({}));
  if (!res.ok) throw Object.assign(new Error(body.detail || res.statusText), { status: res.status });
  return body;
}

function toast(message) {
  const el = $("#toast");
  el.textContent = message;
  el.classList.add("show");
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => el.classList.remove("show"), 3200);
}

// ---------------------------------------------------------------- navigation
const loaders = {};
function show(page) {
  $$(".page").forEach((p) => p.classList.toggle("active", p.id === `page-${page}`));
  $$("nav a").forEach((a) => a.classList.toggle("active", a.dataset.page === page));
  (loaders[page] || (() => {}))();
}
window.addEventListener("hashchange", () => show(location.hash.slice(1) || "overview"));

const reviewerInput = $("#reviewer");
try { reviewerInput.value = localStorage.getItem("nextbh-reviewer") || ""; } catch (e) { /* storage unavailable */ }
reviewerInput.addEventListener("input", () => {
  try { localStorage.setItem("nextbh-reviewer", reviewerInput.value); } catch (e) { /* ignore */ }
});

// ---------------------------------------------------------------- overview
loaders.overview = async () => {
  try {
    const s = await api("/api/status");
    $("#draft-stats").innerHTML = [
      ["pending", "brouillons en attente"], ["validated", "approuvés"], ["rejected", "rejetés"],
    ].map(([k, label]) => `<div class="stat"><div class="value">${s.drafts[k]}</div><div class="label">${label}</div></div>`).join("");
    $("#nav-pending").textContent = s.drafts.pending || "";
    $("#services").innerHTML = s.services.map((svc) => `
      <div class="card service">
        <div>${pill(svc.ok ? "En ligne" : "Hors ligne", svc.ok ? "ok" : "bad")}</div>
        <h3 style="margin-top:8px">${esc(svc.name)}</h3>
        <div class="detail">${esc(svc.detail)}</div>
      </div>`).join("");
    const rag = s.rag, rl = s.rl;
    $("#production").innerHTML = `
      <div class="card"><h3>Index documentaire (RAG)</h3>${rag ? `
        <dl class="kv"><dt>Version</dt><dd class="mono">${esc(rag.version)}</dd>
        <dt>Modèle d’embedding</dt><dd>${esc(rag.embedding_model)}</dd>
        <dt>Extraits</dt><dd>${esc(rag.chunks)}</dd>
        <dt>Rappel à 5</dt><dd>${num(rag.metrics.recall_at_k, 2)}</dd>
        <dt>MRR</dt><dd>${num(rag.metrics.mrr, 2)}</dd></dl>` : `<p class="empty">Aucun index promu.</p>`}</div>
      <div class="card"><h3>Politique de décision (RL)</h3>${rl ? `
        <dl class="kv"><dt>Version</dt><dd class="mono">${esc(rl.version)}</dd>
        <dt>Algorithme</dt><dd>${esc(rl.algorithm)}</dd>
        <dt>Comparée à</dt><dd>${esc(rl.champion)}</dd>
        <dt>Gain simulé (nominal)</dt><dd>${num(rl.returns["1.0"])}</dd></dl>` : `<p class="empty">Aucune politique promue : règles métier.</p>`}</div>`;
    $("#tools").innerHTML = Object.entries(s.tools)
      .map(([name, url]) => `<a href="${esc(url)}" target="_blank" rel="noopener">${esc(name)}</a>`).join("");
  } catch (e) {
    toast(`Vue d’ensemble indisponible : ${e.message}`);
  }
};

// ---------------------------------------------------------------- review
let drafts = [];
let selected = null;
const filters = { status: "pending", source: "all" };

function bindSegmented(id, key, onChange) {
  $$(`#${id} button`).forEach((b) => b.addEventListener("click", () => {
    $$(`#${id} button`).forEach((x) => x.classList.toggle("on", x === b));
    filters[key] = b.dataset.value;
    onChange();
  }));
}
bindSegmented("filter-status", "status", renderList);
bindSegmented("filter-source", "source", renderList);

loaders.review = async () => {
  try {
    drafts = await api("/api/messages");
    $("#nav-pending").textContent = drafts.filter((d) => d.status === "pending").length || "";
    renderList();
  } catch (e) {
    toast(`Brouillons indisponibles : ${e.message}`);
  }
};

function draftTitle(d) {
  if (d.staging_case_id) return `${d.staging_case_id} · ${OUTCOMES[d.recommendation_outcome] || ""}`;
  return d.subject || "Brouillon sans objet";
}

function renderList() {
  const items = drafts.filter((d) =>
    (filters.status === "all" || d.status === filters.status) &&
    (filters.source === "all" || d.source === filters.source));
  const list = $("#draft-list");
  if (!items.length) {
    list.innerHTML = `<li class="empty">Aucun brouillon dans ce filtre.</li>`;
    $("#draft-detail").innerHTML = `<p class="empty">Sélectionnez un brouillon.</p>`;
    return;
  }
  list.innerHTML = items.map((d) => {
    const [label, kind] = STATUS[d.status] || [d.status, "info"];
    return `<li data-key="${esc(d.db)}/${esc(d.id)}" class="${selected === `${d.db}/${d.id}` ? "selected" : ""}">
      <div class="title">${esc(draftTitle(d))}</div>
      <div class="meta">${pill(label, kind)} <span>${d.source === "agent" ? "Agent" : "Vague 3"}</span>
        ${d.client?.name || d.recommendation_product ? `<span>· ${esc(d.client?.name || d.recommendation_product)}</span>` : ""}</div></li>`;
  }).join("");
  $$("#draft-list li[data-key]").forEach((li) => li.addEventListener("click", () => {
    selected = li.dataset.key;
    $$("#draft-list li").forEach((x) => x.classList.toggle("selected", x === li));
    renderDetail(drafts.find((d) => `${d.db}/${d.id}` === selected));
  }));
  const current = items.find((d) => `${d.db}/${d.id}` === selected) || items[0];
  selected = `${current.db}/${current.id}`;
  $(`#draft-list li[data-key="${CSS.escape(selected)}"]`)?.classList.add("selected");
  renderDetail(current);
}

function sourcesHtml(d) {
  if (d.recommendation_sources?.length) {
    return d.recommendation_sources.map((s) => `<div class="source">« ${esc(s.excerpt)} »
      <div class="ref">${esc(s.document)} · ${esc(s.locator)} · <span class="mono">[${esc(s.id)}]</span> · révision ${esc(s.revision)}</div></div>`).join("");
  }
  const src = d.decision?.sources || [];
  if (!src.length) return `<p class="empty">Aucune source citée.</p>`;
  return src.map((s) => `<div class="source"><span class="mono">${esc(s.source)}</span>
    <div class="ref">version ${esc(s.document_version)}${s.page != null ? ` · page ${esc(s.page)}` : ""}</div></div>`).join("");
}

function decisionHtml(dec) {
  if (!dec) return "";
  const proposed = dec.policy_action && dec.policy_action !== dec.action
    ? `<dt>Proposée par la politique</dt><dd>${esc(ACTIONS[dec.policy_action] || dec.policy_action)} (non appliquée)</dd>` : "";
  const compliance = dec.compliance
    ? (dec.compliance.passed ? pill("Conforme", "ok") : `${pill("À vérifier", "warn")} ${esc(dec.compliance.issues.join(", "))}`) : "—";
  return `<div class="section-title">Décision next-best-action</div>
    <dl class="kv">
      <dt>Action appliquée</dt><dd><strong>${esc(ACTIONS[dec.action] || dec.action)}</strong> · mode ${esc(dec.mode)}</dd>
      ${proposed}
      <dt>Modèle</dt><dd class="mono">${esc(dec.model_version)}</dd>
      <dt>Justification</dt><dd><div class="chips">${(dec.reason_codes || []).map((c) => `<span class="chip">${esc(reason(c))}</span>`).join("") || "—"}</div></dd>
      <dt>Actions autorisées</dt><dd><div class="chips">${(dec.allowed_actions || []).map((a) => `<span class="chip ${a === dec.action ? "strong" : ""}">${esc(ACTIONS[a] || a)}</span>`).join("")}</div></dd>
      ${dec.fallback_reason && dec.mode === "active" && dec.fallback ? `<dt>Repli</dt><dd>${esc(dec.fallback_reason)}</dd>` : ""}
      <dt>Conformité</dt><dd>${compliance}</dd>
      <dt>Identifiants</dt><dd class="mono">${esc(dec.decision_id)}</dd>
    </dl>`;
}

function renderDetail(d) {
  if (!d) return;
  const [label, kind] = STATUS[d.status] || [d.status, "info"];
  const head = d.source === "vague3"
    ? `<dl class="kv"><dt>Résultat</dt><dd>${esc(OUTCOMES[d.recommendation_outcome] || d.recommendation_outcome)}</dd>
        ${d.recommendation_product ? `<dt>Produit</dt><dd>${esc(d.recommendation_product)}</dd>` : ""}
        <dt>Révision du catalogue</dt><dd class="mono">${esc(d.catalog_revision)}</dd>
        <dt>Modèle</dt><dd>${esc(d.recommendation_model?.name || "")}</dd></dl>`
    : `<dl class="kv"><dt>Client</dt><dd>${esc(d.client?.name || "—")} ${d.client?.email ? `· ${esc(d.client.email)}` : ""}</dd>
        <dt>Créé le</dt><dd>${fmtDate(d.created_at)}</dd></dl>`;
  const reviewed = d.status !== "pending"
    ? `<p>${pill(label, kind)} par <strong>${esc(d.reviewed_by)}</strong> le ${fmtDate(d.reviewed_at)}</p>` : "";
  $("#draft-detail").innerHTML = `
    <div>${pill(label, kind)} <span class="muted">${d.source === "agent" ? "Brouillon de l’agent" : "Cas de la vague 3"}</span></div>
    <h2 style="margin-top:10px">${esc(draftTitle(d))}</h2>
    ${head}
    <div class="section-title">Message</div>
    <div class="draft-body">${esc(d.body)}</div>
    <div class="section-title">Sources</div>${sourcesHtml(d)}
    ${decisionHtml(d.decision)}
    ${d.argumentation ? `<details><summary>Justification complète</summary><pre>${esc(d.argumentation)}</pre></details>` : ""}
    <div class="decision-actions">${d.status === "pending" ? `
      <button class="approve" data-decide="validated">Approuver</button>
      <button class="reject" data-decide="rejected">Rejeter</button>
      <span class="muted">Relecteur : ${esc(reviewerInput.value || "à renseigner à gauche")}</span>` : reviewed}</div>`;
  $$("[data-decide]").forEach((b) => b.addEventListener("click", () => decide(d, b.dataset.decide)));
}

async function decide(d, decision) {
  const reviewer = reviewerInput.value.trim();
  if (!reviewer) { reviewerInput.focus(); toast("Indiquez votre nom de relecteur."); return; }
  $$("[data-decide]").forEach((b) => (b.disabled = true));
  try {
    const updated = await api(`/api/messages/${encodeURIComponent(d.db)}/${encodeURIComponent(d.id)}/decision`,
      { method: "POST", body: JSON.stringify({ decision, reviewer }) });
    Object.assign(d, updated);
    toast(decision === "validated" ? "Brouillon approuvé." : "Brouillon rejeté.");
    renderList();
    renderDetail(d);
  } catch (e) {
    toast(e.status === 409 ? "Ce brouillon a déjà reçu une décision." : `Échec : ${e.message}`);
    loaders.review();
  }
}

// ---------------------------------------------------------------- RL policy
const PRESETS = {
  "Renouvellement proche": { good_buyer_score: 75, recommended_score: 60, days_to_expiry: 20, contacts_30d: 0, nb_products: 2, age: 45, has_active_contract: true, unpaid_invoice: false, is_company: false },
  "Facture impayée": { good_buyer_score: 70, recommended_score: 65, days_to_expiry: 200, contacts_30d: 0, nb_products: 1, age: 38, has_active_contract: true, unpaid_invoice: true, is_company: true },
  "Client très sollicité": { good_buyer_score: 85, recommended_score: 80, days_to_expiry: 150, contacts_30d: 4, nb_products: 3, age: 50, has_active_contract: true, unpaid_invoice: false, is_company: false },
  "Faible appétence": { good_buyer_score: 30, recommended_score: 40, days_to_expiry: 200, contacts_30d: 0, nb_products: 1, age: 29, has_active_contract: true, unpaid_invoice: false, is_company: false },
  "Prospect sans contrat": { good_buyer_score: 82, recommended_score: 70, days_to_expiry: "", contacts_30d: 0, nb_products: 0, age: 34, has_active_contract: false, unpaid_invoice: false, is_company: false },
};
const form = $("#policy-form");
$("#presets").innerHTML = Object.keys(PRESETS).map((n) => `<button data-preset="${esc(n)}">${esc(n)}</button>`).join("");
$$("[data-preset]").forEach((b) => b.addEventListener("click", () => {
  const p = PRESETS[b.dataset.preset];
  Object.entries(p).forEach(([k, v]) => {
    const input = form.elements[k];
    if (input.type === "checkbox") input.checked = v; else input.value = v;
  });
  form.requestSubmit();
}));

form.addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const f = form.elements;
  const val = (k) => (f[k].value === "" ? null : Number(f[k].value));
  const features = {
    good_buyer_score: val("good_buyer_score"), recommended_score: val("recommended_score"),
    days_to_expiry: f.has_active_contract.checked ? val("days_to_expiry") : null,
    contacts_30d: val("contacts_30d") ?? 0, nb_products: val("nb_products") ?? 0, age: val("age"),
    has_active_contract: f.has_active_contract.checked ? 1 : 0, unpaid_invoice: f.unpaid_invoice.checked ? 1 : 0,
    is_company: f.is_company.checked ? 1 : 0, days_since_last_contact: 365,
  };
  const out = $("#policy-result");
  out.innerHTML = `<p class="empty">Décision en cours…</p>`;
  try {
    const r = await api("/api/policy/act", { method: "POST", body: JSON.stringify({ client_id: "console", features }) });
    out.innerHTML = `
      <div class="muted">Action choisie</div>
      <div class="action-big">${esc(ACTIONS[r.action] || r.action)}</div>
      <div>${r.fallback ? pill(`Repli sur les règles : ${r.fallback_reason}`, "warn") : pill(`Modèle ${r.model_version}`, "info")}</div>
      <div class="section-title">Justification</div>
      <div class="chips">${r.reason_codes.map((c) => `<span class="chip">${esc(reason(c))}</span>`).join("")}</div>
      <div class="section-title">Actions autorisées par le masque métier</div>
      <div class="chips">${r.allowed_actions.map((a) => `<span class="chip ${a === r.action ? "strong" : ""}">${esc(ACTIONS[a] || a)}</span>`).join("")}</div>
      <dl class="kv" style="margin-top:14px"><dt>Temps de décision</dt><dd>${num(r.inference_ms, 1)} ms</dd>
      <dt>Identifiant</dt><dd class="mono">${esc(r.decision_id)}</dd></dl>`;
  } catch (e) {
    out.innerHTML = `<p>${pill("Erreur", "bad")} ${esc(e.message)}</p>`;
  }
});
loaders.policy = () => { if (!$("#policy-result .action-big")) form.requestSubmit(); };

// ---------------------------------------------------------------- jobs
const pollers = {};
async function refreshJob(name) {
  const card = $(`.job[data-job="${name}"]`);
  const j = await api(`/api/jobs/${name}`);
  const state = card.querySelector(".job-state");
  const button = card.querySelector("button");
  if (j.state === "running") {
    state.innerHTML = `${pill("En cours", "info")} <span class="muted">depuis ${fmtDate(j.started_at)}</span>`;
    button.disabled = true;
  } else if (j.state === "finished") {
    state.innerHTML = j.exit_code === 0
      ? `${pill("Terminé", "ok")} <a href="#review">Voir les brouillons</a>`
      : pill(`Échec (code ${j.exit_code})`, "bad");
    button.disabled = false;
  } else {
    state.innerHTML = "";
    button.disabled = false;
  }
  const log = card.querySelector(".log");
  const atBottom = log.scrollTop + log.clientHeight >= log.scrollHeight - 20;
  log.textContent = j.log || "";
  if (atBottom) log.scrollTop = log.scrollHeight;
  clearTimeout(pollers[name]);
  if (j.state === "running") pollers[name] = setTimeout(() => refreshJob(name), 2500);
}
$$("[data-start]").forEach((b) => b.addEventListener("click", async () => {
  try {
    await api(`/api/jobs/${b.dataset.start}`, { method: "POST" });
    refreshJob(b.dataset.start);
  } catch (e) { toast(e.message); }
}));
loaders.agent = () => ["agent", "wave3"].forEach((n) => refreshJob(n).catch(() => {}));

// ---------------------------------------------------------------- opportunities
$("#routes").innerHTML = Object.entries(ROUTES).map(([k, v]) => `<button data-route="${k}">${esc(v)}</button>`).join("");
$$("[data-route]").forEach((b) => b.addEventListener("click", async () => {
  $$("[data-route]").forEach((x) => x.classList.toggle("on", x === b));
  const out = $("#opportunity");
  out.innerHTML = `<p class="empty">Chargement…</p>`;
  try {
    const r = await api(`/api/opportunities/${b.dataset.route}`);
    const profile = Object.entries(r.profile || {}).filter(([, v]) => v !== null && v !== "");
    out.innerHTML = `<dl class="kv"><dt>Client</dt><dd class="mono">${esc(r.user_id)}</dd>
      <dt>Type</dt><dd>${r.user_type === "personne_morale" ? "Entreprise" : "Particulier"}</dd>
      <dt>Stratégie</dt><dd>${esc(r.endpoint_strategy)}</dd>
      <dt>Action recommandée</dt><dd><strong>${esc(r.recommended_action)}</strong></dd></dl>
      <div class="section-title">Profil</div>
      <table>${profile.map(([k, v]) => `<tr><th>${esc(k)}</th><td>${esc(v)}</td></tr>`).join("")}</table>`;
  } catch (e) {
    out.innerHTML = `<p>${pill("Erreur", "bad")} ${esc(e.message)}</p>`;
  }
}));
loaders.opportunities = () => { if (!$("#routes .on")) $("#routes button").click(); };

// ---------------------------------------------------------------- pipelines
function historyHtml(history) {
  if (!history.length) return `<p class="empty">Aucune promotion.</p>`;
  return `<table><tr><th>Action</th><th>Version</th><th>Par</th><th>Date</th></tr>${history.map((h) =>
    `<tr><td>${esc(h.action)}</td><td class="mono">${esc(h.version)}</td><td>${esc(h.by)}</td><td>${fmtDate(h.at)}</td></tr>`).join("")}</table>`;
}
loaders.pipelines = async () => {
  try {
    const p = await api("/api/pipelines");
    const rag = p.rag.latest, rl = p.rl.latest, report = p.rl.report;
    const gates = report ? Object.entries(report.gates).map(([k, g]) =>
      `<div class="gate"><span>${esc(GATES[k] || k)}</span><span>${pill(g.passed ? "Réussi" : "Échec", g.passed ? "ok" : "bad")}</span></div>`).join("") : "";
    const bench = report ? Object.entries(report.benchmark).map(([k, b]) =>
      `<tr><td>${esc(k)}</td><td>${num(b.mean)}</td><td>${num(b.std)}</td></tr>`).join("") : "";
    $("#pipelines").innerHTML = `
      <div class="card"><h3>Pipeline Données &amp; RAG</h3>${rag ? `
        <dl class="kv"><dt>Version servie</dt><dd class="mono">${esc(rag.version)}</dd>
        <dt>Collection</dt><dd class="mono">${esc(rag.collection_name)}</dd>
        <dt>Extraits</dt><dd>${esc(rag.chunk_count)}</dd>
        <dt>Rappel à 5</dt><dd>${num(rag.test_report.recall_at_k, 2)}</dd>
        <dt>MRR</dt><dd>${num(rag.test_report.mrr, 2)}</dd>
        <dt>Présence des sources</dt><dd>${num(rag.test_report.source_presence, 2)}</dd></dl>` : `<p class="empty">Aucun index promu.</p>`}
        <div class="section-title">Historique</div>${historyHtml(p.rag.history)}</div>
      <div class="card"><h3>Pipeline d’apprentissage par renforcement</h3>${rl ? `
        <dl class="kv"><dt>Version servie</dt><dd class="mono">${esc(rl.version)}</dd>
        <dt>Algorithme</dt><dd>${esc(rl.algorithm)}</dd>
        <dt>Champion comparé</dt><dd>${esc(report?.champion || "—")}</dd></dl>` : `<p class="empty">Aucune politique promue.</p>`}
        ${report ? `<div class="section-title">Benchmark (5 graines, gain simulé)</div>
        <table><tr><th>Algorithme</th><th>Moyenne</th><th>Écart-type</th></tr>${bench}</table>
        <div class="section-title">Seuils de validation</div>${gates}` : ""}
        <div class="section-title">Historique</div>${historyHtml(p.rl.history)}</div>`;
  } catch (e) {
    toast(`Pipelines indisponibles : ${e.message}`);
  }
};

// ---------------------------------------------------------------- events
loaders.events = async () => {
  try {
    const rows = await api("/api/events");
    $("#events").innerHTML = rows.length ? `<tr><th>Date</th><th>Type</th><th>Action</th><th>Verdict</th><th>Modèle</th><th>Envoi Kafka</th></tr>${rows.map((r) => `
      <tr><td>${fmtDate(r.timestamp)}</td><td>${r.event_type === "admin_verdict" ? "Verdict du relecteur" : r.event_type === "decision_made" ? "Décision de l’agent" : esc(r.event_type)}</td>
      <td>${esc(ACTIONS[r.action] || r.action || "—")}</td><td>${esc(r.admin_verdict || "—")}</td>
      <td class="mono">${esc(r.model_version || "—")}</td>
      <td>${r.status === "sent" ? pill("Envoyé", "ok") : pill(`En attente (${r.attempts} essai)`, "warn")}</td></tr>`).join("")}`
      : `<tr><td class="empty">Aucun événement.</td></tr>`;
  } catch (e) {
    toast(`Événements indisponibles : ${e.message}`);
  }
};
$("#relay").addEventListener("click", async () => {
  try {
    const r = await api("/api/events/relay", { method: "POST" });
    $("#relay-result").textContent = `${r.verdicts} verdict(s) publié(s), ${r.resent} événement(s) renvoyé(s)${r.kafka ? "" : " · Kafka indisponible, conservés dans la file d’attente"}.`;
    loaders.events();
  } catch (e) { toast(e.message); }
});

show(location.hash.slice(1) || "overview");
