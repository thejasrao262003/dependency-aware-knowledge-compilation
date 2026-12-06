"use strict";
/* Hearing desk: a practitioner's view of a DAKC knowledge base of judgments. Vanilla JS, no build step. */

const API = "/legal/api";
const $main = document.getElementById("main");
const cache = new Map();

function api(path) {
  if (!cache.has(path)) {
    const p = fetch(API + path).then(async (r) => {
      if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || `${r.status} ${r.statusText}`);
      return r.json();
    });
    p.catch(() => cache.delete(path));
    cache.set(path, p);
  }
  return cache.get(path);
}

function el(tag, attrs, ...kids) {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k === "class") n.className = v;
    else if (k === "text") n.textContent = v;
    else if (k.startsWith("on")) n.addEventListener(k.slice(2), v);
    else if (k === "dataset") Object.assign(n.dataset, v);
    else n.setAttribute(k, v === true && !k.startsWith("aria-") ? "" : String(v));
  }
  for (const c of kids.flat(Infinity)) if (c != null && c !== false) n.append(c.nodeType ? c : String(c));
  return n;
}
function fill(node, ...kids) { node.replaceChildren(...kids.flat(Infinity).filter((k) => k != null && k !== false)); return node; }
const svgNS = "http://www.w3.org/2000/svg";
function sv(tag, attrs, ...kids) {
  const n = document.createElementNS(svgNS, tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null) continue;
    if (k.startsWith("on")) n.addEventListener(k.slice(2), v); else n.setAttribute(k, v);
  }
  for (const c of kids.flat()) if (c != null) n.append(c.nodeType ? c : document.createTextNode(String(c)));
  return n;
}
const plural = (n, one, many) => `${n.toLocaleString()} ${n === 1 ? one : (many || one + "s")}`;
const KIND = { holding: "Held", observation: "Observed", submission: "Submitted", view: "Cited view", statement: "Stated" };
const KIND_HELP = {
  holding: "The court's holding: what it decided or declared",
  observation: "A court's reasoning or remark, not its decision",
  submission: "What a party argued. Not law.",
  view: "A view the judgment reports (a scholar, a report, a committee)",
  statement: "A plain statement of fact or of what a text says",
};

function toast(msg) {
  const t = document.getElementById("toast");
  t.textContent = msg; t.classList.add("on");
  clearTimeout(toast._t); toast._t = setTimeout(() => t.classList.remove("on"), 1800);
}
async function copy(text, msg) {
  try { await navigator.clipboard.writeText(text); toast(msg || "Copied"); }
  catch { toast("Copy blocked by the browser: select the text instead"); }
}

/* ------------------------------------------------------------ matter + names */
let MATTER = null;
async function matter() { if (!MATTER) MATTER = await api("/matter"); return MATTER; }
function firstParty(name) { return name.split(/\s+(?:v\.?|vs\.?|versus)\s+/i)[0].replace(/^(The|Justice)\s+/, ""); }
function shortCase(name) {
  const p = firstParty(name).replace(/\(.*?\)/g, "").trim();
  const words = p.split(/\s+/).filter((w) => !/^(of|and|the|&|Anr\.?|Ors\.?|[A-Z]\.?([A-Z]\.?)*)$/.test(w));
  if (words.length <= 1) return words[0] || p;
  if (/^(Foundation|Society|Association|Trust|Authority|Council|Centre|Center|Party|Coalition|Ltd\.?|Bakery)$/i.test(words[words.length - 1])) return words[0];
  return words[words.length - 1];
}
function jLabel(j) { return `${firstParty(j.judgment ? j.judgment.name : j.name)} (${j.judgment ? j.judgment.year : j.year})`; }
function stampFor(status, label, mini) {
  if (status === "past") {
    const word = (label.match(/\b(overruled|reversed|set aside|doubted|declared past)\b/i) || ["Not good law"])[0];
    const year = (label.match(/\b(1[6-9]\d\d|20\d\d)\b/) || [""])[0];
    return el("span", { class: `stamp bad${mini ? " mini" : ""}`, title: label }, word, !mini && year ? el("small", {}, year) : null);
  }
  return el("span", { class: `stamp good${mini ? " mini" : ""}`, title: "Not declared past in this knowledge base" }, "Good law");
}

/* ------------------------------------------------------------ brief store */
const BRIEF_KEY = "dakc-legal-brief";
function loadBrief() {
  try { const b = JSON.parse(localStorage.getItem(BRIEF_KEY)); if (b && b.items) return b; } catch { /* fresh */ }
  return { title: "Note of submissions", sections: [
    { id: "s1", name: "Propositions and the authority for each" },
    { id: "s2", name: "Answers to the other side" },
    { id: "s3", name: "Not to be cited as law (history only)" }], items: [] };
}
let BRIEF = loadBrief();
function saveBrief() { localStorage.setItem(BRIEF_KEY, JSON.stringify(BRIEF)); updateBriefCount(); }
function updateBriefCount() { const b = document.getElementById("brief-count"); b.textContent = BRIEF.items.length; b.dataset.n = BRIEF.items.length; }
const pinned = (id) => BRIEF.items.some((i) => i.id === id);
function togglePin(card, btn) {
  if (pinned(card.id)) {
    BRIEF.items = BRIEF.items.filter((i) => i.id !== card.id);
    toast("Removed from the brief");
  } else {
    const section = card.status === "past" ? "s3" : card.kind === "submission" ? "s2" : "s1";
    const keep = ["id", "passage", "sentences", "quote", "text", "citation", "kind", "speaker", "opinion", "para", "status",
      "status_label", "doc", "doc_title", "cited_name", "judgment"];
    BRIEF.items.push({ id: card.id, card: Object.fromEntries(keep.map((k) => [k, card[k]])), note: "",
      section: BRIEF.sections.some((s) => s.id === section) ? section : BRIEF.sections[0].id });
    toast(`Pinned to the brief (${BRIEF.items.length})`);
  }
  saveBrief();
  if (btn) { btn.setAttribute("aria-pressed", pinned(card.id)); btn.textContent = pinned(card.id) ? "Pinned" : "Pin"; }
}

/* ------------------------------------------------------------ statement card */
function highlight(text, terms) {
  if (!terms || !terms.length) return [text];
  const stems = terms.filter((t) => t.length > 2).map((t) => t.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"));
  if (!stems.length) return [text];
  const rx = new RegExp(`\\b(${stems.join("|")})\\w*`, "gi");
  const out = []; let last = 0;
  for (const m of text.matchAll(rx)) { out.push(text.slice(last, m.index), el("mark", {}, m[0])); last = m.index + m[0].length; }
  out.push(text.slice(last));
  return out;
}
function groupOf(c) {
  if (!c.judgment) return "commentary";
  if (c.kind === "submission") return "submission";
  if (c.status === "past") return "history";
  if (c.cited_holding) return "authority";
  if (c.kind === "view") return "view";
  return "law";
}
function citeText(c) { return `"${(c.quote || c.text).trim()}" (${c.citation})`; }
function card(c, opts = {}) {
  const g = groupOf(c);
  const rs = c.readings && c.readings.length ? c.readings : [c.text];
  const reading = el("div", { class: "reading", hidden: true }, el("b", {}, rs.length > 1 ? `DAKC read ${rs.length} statements from this sentence:` : "DAKC's reading:"),
    rs.length > 1 ? el("ul", {}, rs.map((r) => el("li", {}, r))) : [" ", rs[0]]);
  const pinBtn = el("button", { class: "btn pin", "aria-pressed": pinned(c.id), onclick: (e) => togglePin(c, e.currentTarget) },
    pinned(c.id) ? "Pinned" : "Pin");
  const who = c.speaker && c.kind !== "statement" ? c.speaker : "";
  const opinion = c.judgment && c.opinion && !(who && who.toLowerCase().includes(c.opinion.split(/[ ,]/)[0].toLowerCase())) ? `per ${c.opinion}` : "";
  return el("article", { class: `card ${g === "law" ? "law" : g === "history" ? "history" : g === "authority" ? "authority" : g === "submission" ? "submission" : g === "view" ? "view" : ""}` },
    el("div", { class: "card-top" },
      el("span", { class: `kind ${c.kind}`, title: KIND_HELP[c.kind] + (c.read_by === "model" ? " (read by the model)" : " (inferred from wording)") }, KIND[c.kind] || c.kind),
      who ? el("span", {}, who) : null,
      opinion ? el("span", { class: "muted" }, opinion) : null,
      c.cited_name ? el("span", { class: "tag", title: "A holding of another court, as this judgment reports it" }, `in ${c.cited_name}`) : null,
      c.para ? el("span", { class: "para", title: "Paragraph, from the court's own numbering" }, `¶ ${c.para}`) : null),
    el("p", { class: "quote" }, highlight(c.quote || c.text, opts.terms)),
    c.status === "past" ? el("p", { class: "warn" }, `Not good law: ${c.status_label}`) : null,
    el("p", { class: "cite" }, c.citation),
    el("div", { class: "card-actions" },
      el("button", { class: "btn", onclick: () => copy(citeText(c), "Quotation and citation copied") }, "Copy citation"),
      pinBtn,
      el("button", { class: "btn quiet", onclick: () => openContext(c) }, "In context"),
      el("button", { class: "btn quiet", onclick: () => { reading.hidden = !reading.hidden; } }, "DAKC's reading"),
      opts.extra || null),
    reading);
}

async function openContext(c) {
  const dlg = document.getElementById("context");
  const body = document.getElementById("context-body");
  document.getElementById("context-eyebrow").textContent = c.doc_title || "";
  document.getElementById("context-title").textContent = "Loading…";
  body.replaceChildren();
  dlg.showModal();
  try {
    const p = await api(`/passage/${encodeURIComponent(c.passage)}`);
    const segs = p.heading.split(" > ");
    document.getElementById("context-title").textContent = segs[segs.length - 1] + (c.para ? ` · ¶ ${c.para}` : "");
    const hl = new Set(c.sentences || []);
    const para = el("p", {}, p.sentences.map((s, i) => [hl.has(i) ? el("span", { class: "hl" }, s) : s, " "]));
    body.replaceChildren(para,
      el("p", { class: "small muted" }, "The highlighted sentence is the one quoted. ",
        p.doc.url ? el("a", { href: p.doc.url, target: "_blank", rel: "noopener" }, "Open the source ↗") : null));
    const first = body.querySelector(".hl"); if (first) first.scrollIntoView({ block: "center" });
  } catch (e) { body.replaceChildren(el("p", { class: "error" }, e.message)); }
}

/* ------------------------------------------------------------ views */
function head(eyebrow, title, intro, right) {
  return el("header", { class: "view-head" },
    el("div", {}, el("p", { class: "eyebrow" }, eyebrow), el("h2", {}, title), intro ? el("p", {}, intro) : null), right || null);
}
function judgmentSeg(m, current, onpick) {
  return el("div", { class: "seg", role: "group", "aria-label": "Judgment" }, m.judgments.map((j) =>
    el("button", { "aria-pressed": j.id === current, onclick: () => onpick(j.id), title: j.judgment.name }, jLabel(j))));
}
const defaultJudgment = (m) => m.current || (m.judgments.length ? m.judgments[m.judgments.length - 1].id : null);
function noJudgments() {
  return el("div", { class: "empty" }, "No judgments found. A judgment is a document whose first heading reads ",
    el("i", {}, "A v. B (Court, date)"), ", with ", el("code", {}, "Bench:"), " and ", el("code", {}, "Author:"), " lines below it.");
}

function howRead(r) {
  if (!r || r.mode !== "llm" || !r.by_model) return "read from wording";
  return r.by_wording ? "read by the model, or from wording where it has not read them" : "read by the model";
}

function readingsNote(r) {
  const n = (x) => x.toLocaleString();
  const parts = r.mode === "llm"
    ? [`Kinds, speakers and treatments read by the model (${r.provider}${r.model ? ", " + r.model : ""}): ${n(r.by_model)} statements`,
       r.by_wording ? `; ${n(r.by_wording)} by wording` : "",
       r.running ? `. Reading ${n(r.progress[0])} of ${n(r.progress[1])}; reload to see more.` : "."]
    : [`Kinds, speakers and treatments inferred from wording (${n(r.by_wording)} statements). Configure an LLM provider for model readings.`];
  return el("p", { class: "small muted readings-note", title: r.note || "" }, parts, r.note ? ` ${r.note}` : "");
}

async function viewMatter() {
  const m = await matter();
  const cur = m.judgments.find((j) => j.id === m.current);
  const frag = [head("Matter file", "The case so far",
    "Each judgment in the record, its standing today, who decided it, and where it is discussed. Standing comes from the scope rules in dakc.toml.")];
  if (m.readings) frag.push(readingsNote(m.readings));
  if (!m.judgments.length) return [...frag, noJudgments()];
  if (cur) {
    const past = m.judgments.filter((j) => j.status === "past");
    frag.push(el("div", { class: "position" }, stampFor("current", ""),
      el("div", {}, el("p", {}, "Current law: ", el("strong", {}, cur.judgment.name), ` (${cur.judgment.court}, ${cur.judgment.date})`),
        past.length ? el("p", { class: "small" }, past.map((j, i) => [i ? "; " : "", el("i", {}, firstParty(j.judgment.name)), ` ${j.status_label}`]), ".") : null)));
  }
  const row = el("div", { class: "chain-row" });
  m.judgments.forEach((j, i) => {
    if (i) {
      const link = m.chain.find((c) => c.src === j.id && c.dst === m.judgments[i - 1].id);
      const bad = link && /overruled|reversed|doubted/.test(link.treatment);
      row.append(el("div", { class: `link-arrow ${link ? (bad ? "bad" : "good") : "none"}`, title: link ? (link.declared ? "Declared in dakc.toml" : link.read_by === "model" ? "Read by the model" : "Read from wording") : "" },
        sv("svg", { viewBox: "0 0 64 16", "aria-hidden": "true" }, sv("path", { d: "M62 8H6M12 2L4 8l8 6", fill: "none", stroke: "currentColor", "stroke-width": 2 })),
        link ? link.treatment : "later"));
    }
    const jd = j.judgment;
    row.append(el("section", { class: `jcard ${j.status}` },
      stampFor(j.status, j.status_label),
      el("h4", {}, jd.name),
      el("div", { class: "court" }, `${jd.court} · ${jd.date}`),
      el("dl", {},
        jd.bench.length ? [el("dt", {}, "Bench"), el("dd", {}, jd.bench.join(", "))] : null,
        j.opinions.length > 1 ? [el("dt", {}, "Opinions"), el("dd", {}, j.opinions.join("; "))]
          : jd.author ? [el("dt", {}, "Author"), el("dd", {}, jd.author)] : null,
        jd.numbers.length ? [el("dt", {}, "Case no."), el("dd", {}, jd.numbers[0])] : null),
      el("div", { class: "counts" },
        el("span", { class: "tag" }, plural(j.counts.holding, "holding")),
        el("span", { class: "tag" }, plural(j.counts.submission, "submission")),
        el("span", { class: "tag" }, plural(j.authorities, "authority", "authorities") + " cited")),
      j.discussed_in.length ? el("p", { class: "discussed" }, "Discussed in ", j.discussed_in.slice(0, 4).map((d, k) =>
        [k ? ", " : "", el("a", { href: `#/authority?doc=${encodeURIComponent(d.doc)}&q=${encodeURIComponent(firstParty(jd.name))}` }, d.site || d.title.slice(0, 40)), ` (${d.count})`])) : null,
      el("div", { class: "actions" },
        el("a", { class: "btn", href: `#/bench?doc=${encodeURIComponent(j.id)}` }, "Bench"),
        el("a", { class: "btn", href: `#/arguments?doc=${encodeURIComponent(j.id)}` }, "Submissions"),
        el("a", { class: "btn", href: `#/map?j=${encodeURIComponent(j.id)}` }, "Precedents"),
        j.url ? el("a", { class: "btn quiet", href: j.url, target: "_blank", rel: "noopener" }, "Source ↗") : null)));
  });
  frag.push(row);
  const groups = {};
  for (const d of m.documents) (groups[d.group || "documents"] ||= []).push(d);
  frag.push(el("div", { class: "grid-2" },
    el("section", {}, el("h3", {}, "The record"),
      Object.entries(groups).map(([g, ds]) => [el("p", { class: "eyebrow" }, `${g} · ${ds.length}`),
        el("ul", { class: "doclist" }, ds.map((d) => el("li", {},
          el("span", {}, d.url ? el("a", { href: d.url, target: "_blank", rel: "noopener" }, d.title) : d.title,
            d.status === "past" ? [" ", stampFor("past", d.status_label, true)] : null),
          el("span", { class: "site" }, plural(d.statements, "statement")),
          d.site ? el("span", { class: "site" }, d.site) : null)))])),
    el("section", {}, el("h3", {}, "Topic overviews"),
      el("p", { class: "small muted" }, "Written by the model from the statements below them. Check anything you rely on against the record."),
      m.topics.map((t) => el("div", { class: "topic" }, el("span", { class: "tag" }, t.topic || t.title),
        el("p", {}, t.body.length > 700 ? t.body.slice(0, 700).replace(/\s+\S*$/, "") + "…" : t.body))))));
  return frag;
}

/* ---------------- find authority */
const EXAMPLES = ["right to privacy", "constitutional morality", "manifest arbitrariness", "dignity", "presumption of constitutionality", "minuscule fraction"];
async function viewAuthority(params) {
  const m = await matter();
  const q = params.get("q") || "", doc = params.get("doc") || "", prov = params.get("provision") || "";
  const provs = await api("/provisions");
  const input = el("input", { type: "search", value: q, placeholder: "A proposition: \"sexual orientation is part of privacy\"", "aria-label": "Proposition" });
  const docSel = el("select", { "aria-label": "Document" }, el("option", { value: "" }, "All documents"),
    m.documents.filter((d) => d.judgment).map((d) => el("option", { value: d.id, selected: d.id === doc }, jLabel(d))),
    m.documents.filter((d) => !d.judgment).map((d) => el("option", { value: d.id, selected: d.id === doc }, d.title.slice(0, 60))));
  const provSel = el("select", { "aria-label": "Provision" }, el("option", { value: "" }, "Any provision"),
    provs.rows.map((r) => el("option", { value: r.key, selected: r.key === prov }, r.key)));
  const go = (e) => {
    if (e) e.preventDefault();
    const p = new URLSearchParams();
    if (input.value.trim()) p.set("q", input.value.trim());
    if (docSel.value) p.set("doc", docSel.value);
    if (provSel.value) p.set("provision", provSel.value);
    location.hash = `#/authority?${p}`;
  };
  docSel.onchange = go; provSel.onchange = go;
  const frag = [head("Find authority", "Authority for a proposition",
    "Type the proposition you need to support. Results are the court's own sentences, sorted by standing: good law first, then other courts' holdings cited in it, then what is no longer law, what parties argued, and commentary."),
  el("form", { class: "searchbar", onsubmit: go }, input, el("button", { class: "btn primary" }, "Search")),
  el("div", { class: "controls", style: "margin-bottom:12px" }, docSel, provSel),
  el("div", { class: "chips" }, EXAMPLES.map((x) => el("button", { class: "chip", onclick: () => { input.value = x; go(); } }, x)))];
  if (!q && !prov) return frag;
  const qs = new URLSearchParams({ q }); if (doc) qs.set("doc", doc); if (prov) qs.set("provision", prov);
  const r = await api(`/authority?${qs}`);
  if (!r.total) return [...frag, el("div", { class: "empty" }, "Nothing in the record matches. Try fewer or plainer words, or the provision alone.")];
  const G = {
    law: ["Good law", "The current judgments' own holdings and reasoning."],
    authorities: ["Other courts' holdings, as cited", "Cite the original judgment, not this report of it."],
    history: ["Not good law", "From judgments since reversed or overruled. Cite as history, or to show what changed."],
    submissions: ["Submissions", "What parties argued. Useful to anticipate the other side; not law."],
    commentary: ["Commentary", "Secondary sources."],
  };
  const col = (keys) => el("div", {}, keys.filter((k) => r.groups[k].length).map((k) => el("section", { class: "group" },
    el("h3", {}, G[k][0], el("span", { class: "n" }, r.groups[k].length)), el("p", { class: "group-note" }, G[k][1]),
    r.groups[k].slice(0, 25).map((c) => card(c, { terms: r.terms })))));
  return [...frag, el("div", { class: "groups" }, col(["law", "authorities"]), col(["history", "submissions", "commentary"]))];
}

/* ---------------- precedent map */
/* Two parts. The line of authority: the record's judgments in order, with how each treated the
   earlier ones. The citation table: one row per authority, one column per judgment, the
   treatment in the cell (the citator format lawyers know). A matrix stays readable at hundreds
   of links, where a node-link drawing does not. */
const TCOLOR = { overruled: "var(--tape)", reversed: "var(--tape)", doubted: "#C2571A", distinguished: "var(--violet)", "relied on": "var(--seal)", "referred to": "var(--grey-edge)" };
const TRANK = ["overruled", "reversed", "doubted", "distinguished", "relied on", "referred to"];
const tclass = (t) => "t-" + t.replace(/\s+/g, "-");

async function viewMap(params) {
  const [m, d] = await Promise.all([matter(), api("/precedents")]);
  if (!m.judgments.length) return [head("Precedent map", "How the judgments depend on one another"), noJudgments()];
  const st = viewMap.state ||= { q: "", juris: "", by: "", min: 2, treated: false, sort: "cited" };
  const byId = Object.fromEntries(d.nodes.map((n) => [n.id, n]));
  const js = d.judgments.filter((j) => j.case);
  const jIndex = Object.fromEntries(js.map((j, i) => [j.case, i]));
  const short = (j) => j.short || shortCase(j.name);

  // cites[authority][judgment case] = strongest treatment and how many statements.
  const cites = {};
  const pairs = {};
  for (const e of d.edges) {
    if (!(e.src in jIndex) || e.src === e.dst) continue;
    if (e.dst in jIndex) {
      if (e.treatment === "referred to") continue;
      const k = e.src + "|" + e.dst, p = pairs[k];
      if (!p || (e.declared && !p.declared) || (e.declared === p.declared && TRANK.indexOf(e.treatment) < TRANK.indexOf(p.treatment))) pairs[k] = e;
      continue;
    }
    const c = (cites[e.dst] ||= {});
    const prev = c[e.src];
    c[e.src] = { t: prev && TRANK.indexOf(prev.t) < TRANK.indexOf(e.treatment) ? prev.t : e.treatment, n: (prev ? prev.n : 0) + e.count };
  }
  const chain = Object.values(pairs);

  /* ---- drawer: every sentence citing a case */
  const drawer = el("aside", { class: "drawer", "aria-label": "Case", hidden: true });
  const closeDrawer = () => { drawer.hidden = true; table.querySelectorAll("tr.sel").forEach((r) => r.classList.remove("sel")); };
  const openCase = async (id, row) => {
    table.querySelectorAll("tr.sel").forEach((r) => r.classList.remove("sel"));
    if (row) row.classList.add("sel");
    drawer.hidden = false;
    const close = el("button", { class: "btn quiet drawer-close", onclick: closeDrawer }, "Close");
    fill(drawer, close, el("p", { class: "loading" }, "Loading…"));
    try {
      const c = await api(`/case/${encodeURIComponent(id)}`);
      const cs = c.case;
      fill(drawer, close,
        el("p", { class: "eyebrow" }, [cs.year || "undated", cs.jurisdiction + " (inferred)"].join(" · ")),
        el("h4", {}, cs.name),
        cs.adverse ? el("p", { class: "warn" }, `Treated adversely: ${cs.adverse}`) : null,
        c.treats.length ? el("p", { class: "small" }, "It ", c.treats.map((t, i) => [i ? "; " : "", el("span", { class: `treat ${tclass(t.treatment)}` }, t.treatment), " ", el("i", {}, t.name)]), ".") : null,
        cs.names.length > 1 ? el("p", { class: "small muted" }, "Also named: ", cs.names.slice(1, 6).join("; ")) : null,
        c.by_doc.map((g) => el("details", { open: g.doc.judgment ? true : null },
          el("summary", {}, g.doc.judgment ? jLabel(g.doc) : g.doc.title.slice(0, 60), el("span", { class: "n" }, g.statements.length)),
          g.statements.slice(0, 6).map((s) => card(s)),
          g.statements.length > 6 ? el("p", { class: "small" }, el("a", { href: `#/authority?doc=${encodeURIComponent(g.doc.id)}&q=${encodeURIComponent(shortCase(cs.name))}` }, `All ${g.statements.length} under Find authority`)) : null)));
    } catch (e) { fill(drawer, close, el("p", { class: "error" }, e.message)); }
  };

  /* ---- line of authority */
  const line = el("div", { class: "loa" });
  const loaBoxes = el("div", { class: "loa-row", style: `grid-template-columns: repeat(${js.length}, 1fr)` }, js.map((j) => {
    const doc = m.judgments.find((x) => x.id === j.id);
    const n = Object.values(cites).filter((c) => c[j.case]).length;
    return el("div", { class: `loa-box ${j.status}` },
      stampFor(j.status, doc ? doc.status_label : "", true),
      el("span", { class: "pj-name" }, j.name),
      el("span", { class: "pj-meta" }, `${doc ? doc.judgment.court : ""} · ${j.year}`),
      el("span", { class: "pj-meta" }, plural(n, "authority", "authorities") + " cited"));
  }));
  const arcs = sv("svg", { class: "loa-arcs", "aria-hidden": "true" });
  fill(line, arcs, loaBoxes);
  const drawArcs = () => {
    if (!line.isConnected) return;
    const box = line.getBoundingClientRect();
    arcs.setAttribute("width", box.width); arcs.setAttribute("height", box.height);
    const jr = [...loaBoxes.children].map((n) => { const r = n.getBoundingClientRect(); return { x: r.left - box.left, y: r.top - box.top, w: r.width }; });
    const parts = [];
    for (const e of chain) {
      const a = jr[jIndex[e.src]], b = jr[jIndex[e.dst]];
      const span = Math.abs(jIndex[e.src] - jIndex[e.dst]);
      const ax = a.x + a.w * (span > 1 ? 0.5 : 0.3), bx = b.x + b.w * (span > 1 ? 0.5 : 0.7), y = a.y;
      const lift = span > 1 ? 84 : 40;
      const bad = /overruled|reversed|doubted/.test(e.treatment);
      const color = bad ? "var(--tape)" : "var(--seal)";
      parts.push(sv("path", { d: `M${ax},${y} C${ax},${y - lift} ${bx},${y - lift} ${bx},${y}`, fill: "none", stroke: color, "stroke-width": bad ? 3 : 2,
        "stroke-dasharray": e.declared ? null : "5 4", "marker-end": `url(#arr-${bad ? "bad" : "good"})` }));
      parts.push(sv("text", { x: (ax + bx) / 2, y: y - lift * 0.75 - 6, "text-anchor": "middle", class: "chain-label", fill: color },
        sv("title", {}, e.declared ? "Declared in dakc.toml" : "Read from the wording of the judgment"),
        `${short(js[jIndex[e.src]])} ${e.treatment} ${short(js[jIndex[e.dst]])}${e.declared ? "" : " *"}`));
    }
    arcs.replaceChildren(sv("defs", {}, ["bad", "good"].map((k) => sv("marker", { id: `arr-${k}`, viewBox: "0 0 10 10", refX: 8, refY: 5, markerWidth: 7, markerHeight: 7, orient: "auto-start-reverse" },
      sv("path", { d: "M0,0 L10,5 L0,10 z", fill: k === "bad" ? "var(--tape)" : "var(--seal)" })))), ...parts);
  };

  /* ---- citation table */
  const table = el("table", { class: "ctable" });
  const count = el("p", { class: "small muted", style: "margin:0" });
  const render = () => {
    const q = st.q.trim().toLowerCase();
    const rows = Object.keys(cites).filter((id) => {
      const n = byId[id], c = cites[id];
      if (!n) return false;
      const treated = !!n.adverse || Object.values(c).some((x) => x.t !== "referred to");
      if (q) return n.name.toLowerCase().includes(q) || (n.names || []).some((x) => x.toLowerCase().includes(q));
      if (n.mentions < st.min && !treated) return false;
      if (st.treated && !treated) return false;
      if (st.juris === "India" && n.jurisdiction !== "India") return false;
      if (st.juris === "foreign" && n.jurisdiction === "India") return false;
      const k = Object.keys(c);
      if (st.by === "shared" && k.length < 2) return false;
      if (st.by === "all" && k.length < js.length) return false;
      if (st.by.startsWith("only:") && !(k.length === 1 && k[0] === st.by.slice(5))) return false;
      if (st.by.startsWith("any:") && !c[st.by.slice(4)]) return false;
      return true;
    });
    // Authorities a judgment relied on, distinguished or overruled come before ones merely cited.
    const weight = (id) => (byId[id].adverse ? 2 : 0) + (Object.values(cites[id]).some((x) => x.t !== "referred to") ? 1 : 0);
    const sorters = {
      cited: (a, b) => weight(b) - weight(a) || byId[b].mentions - byId[a].mentions,
      year: (a, b) => (byId[a].year ?? 9999) - (byId[b].year ?? 9999) || byId[b].mentions - byId[a].mentions,
      name: (a, b) => byId[a].name.localeCompare(byId[b].name),
    };
    const groups = {};
    for (const id of rows) (groups[byId[id].jurisdiction] ||= []).push(id);
    const order = d.jurisdictions.filter((j) => groups[j]);
    const sortBtn = (key, label) => el("button", { class: "th-sort", "aria-pressed": st.sort === key, onclick: () => { st.sort = key; render(); } }, label, st.sort === key ? " ↓" : "");
    fill(table,
      el("thead", {}, el("tr", {},
        el("th", { class: "c-name" }, sortBtn("name", "Authority")),
        el("th", { class: "c-year" }, sortBtn("year", "Year")),
        js.map((j) => el("th", { class: `c-j ${j.status}`, title: j.name },
          el("button", { class: "th-sort", "aria-pressed": st.by === "any:" + j.case, onclick: () => { st.by = st.by === "any:" + j.case ? "" : "any:" + j.case; byJ.value = st.by; render(); } },
            short(j), el("small", {}, j.year)))),
        el("th", { class: "c-n" }, sortBtn("cited", "Mentions")))),
      order.map((jur) => el("tbody", {},
        el("tr", { class: "c-group" }, el("th", { colspan: js.length + 3 }, jur, el("span", {}, groups[jur].length))),
        groups[jur].sort(sorters[st.sort]).map((id) => {
          const n = byId[id];
          const tr = el("tr", { tabindex: 0, class: n.adverse ? "adverse" : "",
            onclick: (e) => openCase(id, e.currentTarget), onkeydown: (e) => { if (e.key === "Enter") openCase(id, e.currentTarget); } },
            el("th", { scope: "row", class: "c-name" }, el("span", { class: "c-case" }, n.name),
              n.adverse ? el("span", { class: "c-adverse" }, n.adverse) : null),
            el("td", { class: "c-year" }, n.year || "–"),
            js.map((j) => {
              const x = cites[id][j.case];
              if (!x) return el("td", { class: "c-cell empty", "aria-label": "not cited" }, "");
              return el("td", { class: "c-cell", title: `${short(j)}: ${x.t} (${plural(x.n, "statement")})` },
                x.t === "referred to" ? el("span", { class: "c-ref" }, "cited") : el("span", { class: `treat ${tclass(x.t)}` }, x.t),
                el("span", { class: "c-count" }, `×${x.n}`));
            }),
            el("td", { class: "c-n" }, n.mentions));
          return tr;
        }))),
      rows.length ? null : el("tbody", {}, el("tr", {}, el("td", { colspan: js.length + 3, class: "muted", style: "padding:20px" }, "No authority matches these filters."))));
    count.textContent = `${plural(rows.length, "authority", "authorities")} shown of ${Object.keys(cites).length}`;
    requestAnimationFrame(() => { const h = table.tHead ? table.tHead.offsetHeight : 46; table.querySelectorAll(".c-group th").forEach((t) => { t.style.top = `${h}px`; }); });
  };

  const search = el("input", { type: "search", value: st.q, placeholder: "Find a case by name", "aria-label": "Find a case", oninput: (e) => { st.q = e.target.value; render(); } });
  const byJ = el("select", { "aria-label": "Cited by", onchange: (e) => { st.by = e.target.value; render(); } },
    [["", "Cited by any judgment"], ["shared", "Cited by two or more"], ["all", `Cited by all ${js.length}`],
      ...js.map((j) => ["only:" + j.case, `Cited only by ${short(j)}`]), ...js.map((j) => ["any:" + j.case, `Cited by ${short(j)}`])]
      .map(([v, t]) => el("option", { value: v, selected: v === st.by }, t)));
  const minSel = el("select", { "aria-label": "Minimum mentions", onchange: (e) => { st.min = +e.target.value; render(); } },
    [1, 2, 3, 5, 10].map((v) => el("option", { value: v, selected: v === st.min }, v === 1 ? "Any number of mentions" : `Mentioned ${v}+ times`)));
  const jurSel = el("select", { "aria-label": "Jurisdiction", onchange: (e) => { st.juris = e.target.value; render(); } },
    [["", "All jurisdictions"], ["India", "Indian authorities"], ["foreign", "Foreign authorities"]].map(([v, t]) => el("option", { value: v, selected: v === st.juris }, t)));
  const treated = el("label", {}, el("input", { type: "checkbox", checked: st.treated, onchange: (e) => { st.treated = e.target.checked; render(); } }), "Only relied on, distinguished or overruled");

  render();
  requestAnimationFrame(drawArcs);
  const onResize = () => { if (line.isConnected) drawArcs(); else window.removeEventListener("resize", onResize); };
  window.addEventListener("resize", onResize);
  if (params.get("case") && byId[params.get("case")]) requestAnimationFrame(() => openCase(params.get("case")));

  return [head("Precedent map", "How the judgments depend on one another",
    "Above, the line of authority: each judgment in the record and what it did to the earlier ones. Below, every authority they cite, with how each judgment treated it. Click a row to read the sentences."),
  el("h3", { style: "margin-top:4px" }, "Line of authority"),
  line,
  el("p", { class: "small muted" }, `Solid arrows are declared in dakc.toml; dashed ones (*) come from the judgments' text, ${howRead(m.readings)}.`),
  el("div", { class: "ctable-head" }, el("h3", {}, "Authorities cited"), count),
  el("div", { class: "controls", style: "margin-bottom:12px" }, search, byJ, minSel, jurSel, treated),
  el("div", { class: "ctable-wrap" }, table),
  el("div", { class: "legend" }, ["relied on", "distinguished", "overruled"].map((t) => el("span", {}, el("span", { class: `treat ${tclass(t)}` }, t))),
    el("span", {}, el("span", { class: "c-ref" }, "cited"), "mentioned without a treatment"),
    el("span", {}, "×n: statements in that judgment citing it"),
    el("span", { class: "muted" }, `Treatments are ${howRead(m.readings)}.`)),
  drawer];
}

/* ---------------- submissions and findings */
async function viewArguments(params) {
  const m = await matter();
  if (!m.judgments.length) return [head("Submissions & findings", "What was argued, what was held"), noJudgments()];
  const doc = params.get("doc") || defaultJudgment(m);
  const r = await api(`/arguments?doc=${encodeURIComponent(doc)}`);
  const look = {}; r.findings.forEach((f) => f.items.forEach((i) => { look[i.id] = i; }));
  const filter = el("input", { type: "search", placeholder: "Filter by words, e.g. \"marriage\" or \"Article 15\"", "aria-label": "Filter", style: "min-width:300px" });
  const subsCol = el("section", {}), findCol = el("section", {});
  const nsubs = r.speakers.reduce((a, s) => a + s.items.length, 0), nfind = r.findings.reduce((a, f) => a + f.items.length, 0);
  const render = () => {
    const f = filter.value.trim().toLowerCase();
    const ok = (c) => !f || (c.quote + " " + c.text + " " + (c.speaker || "")).toLowerCase().includes(f);
    fill(subsCol, el("h3", {}, "Submissions", el("span", { class: "muted small" }, plural(nsubs, "submission"))),
      r.speakers.map((s, i) => {
        const items = s.items.filter(ok);
        if (!items.length) return null;
        return el("details", { class: "speaker", open: i < 3 || !!f }, el("summary", {}, el("span", {}, s.speaker), el("span", { class: "n" }, items.length)),
          items.map((c) => {
            const ans = el("div", { class: "answers", hidden: true });
            const btn = c.answers.length ? el("button", { class: "btn quiet", "aria-expanded": "false", onclick: (e) => {
              if (!ans.childNodes.length) ans.append(...c.answers.map((id) => look[id] ? card(look[id]) : null).filter(Boolean));
              ans.hidden = !ans.hidden; e.currentTarget.setAttribute("aria-expanded", String(!ans.hidden));
            } }, `Related findings (${c.answers.length})`) : null;
            return el("div", {}, card(c, { extra: btn }), ans);
          }));
      }));
    fill(findCol, el("h3", {}, "Findings of the Court", el("span", { class: "muted small" }, plural(nfind, "finding"))),
      el("p", { class: "group-note" }, `Holdings, and the observations related to a submission (${plural(r.observations, "observation")} in all; search them under Find authority).`),
      r.findings.map((g, i) => {
        const items = g.items.filter(ok);
        if (!items.length) return null;
        return el("details", { class: "speaker", open: i === 0 || !!f }, el("summary", {}, el("span", {}, g.opinion), el("span", { class: "n" }, items.length)), items.map((c) => card(c)));
      }));
  };
  filter.oninput = render;
  render();
  return [head("Submissions & findings", "What was argued, what was held",
    "Each party's submissions next to the Court's findings. \"Related findings\" are the Court's sentences that share the most distinctive words with a submission: a starting point, not a statement of how the Court answered it."),
  el("div", { class: "controls", style: "margin-bottom:16px" }, judgmentSeg(m, doc, (id) => { location.hash = `#/arguments?doc=${encodeURIComponent(id)}`; }), filter),
  el("div", { class: "ledger" }, subsCol, findCol)];
}

/* ---------------- provisions */
async function viewProvisions(params) {
  const p = await api("/provisions");
  const key = params.get("key");
  const kinds = ["holding", "observation", "submission", "view", "statement"];
  const table = el("table", { class: "matrix" },
    el("thead", {}, el("tr", {}, el("th", {}, "Provision"), p.columns.map((c) => el("th", { class: c.status, title: c.status_label || "" },
      c.year ? `${firstParty(c.name)} (${c.year})` : c.name, c.status === "past" ? [el("br"), stampFor("past", c.status_label, true)] : null)))),
    el("tbody", {}, p.rows.map((r) => el("tr", { class: r.key === key ? "sel" : "", tabindex: 0,
      onclick: () => { location.hash = `#/provisions?key=${encodeURIComponent(r.key)}`; },
      onkeydown: (e) => { if (e.key === "Enter") location.hash = `#/provisions?key=${encodeURIComponent(r.key)}`; } },
      el("th", { class: "pkey", scope: "row" }, r.key),
      p.columns.map((c) => {
        const cell = r.cells[c.id] || {};
        const n = kinds.reduce((a, k) => a + (cell[k] || 0), 0);
        if (!n) return el("td", { class: "muted" }, "–");
        return el("td", {}, el("span", { class: "cellnum" }, n, cell.holding ? el("small", {}, ` · ${cell.holding} held`) : null),
          el("div", { class: "bar", title: kinds.map((k) => `${KIND[k]} ${cell[k] || 0}`).join(", ") },
            kinds.map((k) => cell[k] ? el("i", { class: k, style: `width:${(100 * cell[k]) / n}%` }) : null)));
      })))));
  const out = [head("Provisions", "How each provision was treated, judgment by judgment",
    "Statements naming each Article or Section, per judgment. Green is what was held. Select a row to read the position over time."),
  el("div", { style: "overflow-x:auto" }, table)];
  if (key) {
    const d = await api(`/provision?key=${encodeURIComponent(key)}`);
    out.push(el("h3", { id: "prov-detail" }, `${key}: the position over time`),
      el("div", { class: "columns" }, d.columns.filter((c) => c.items.length).map((c) => el("section", {},
        el("div", { class: "col-head" }, el("div", {}, el("h4", {}, c.doc.judgment ? c.doc.judgment.name : c.doc.title),
          el("p", { class: "small muted", style: "margin:2px 0 0" }, `${c.counts.holding} held · ${c.counts.observation} observed · ${c.counts.submission} submitted`)),
          c.doc.judgment ? stampFor(c.doc.status, c.doc.status_label, true) : null),
        c.items.slice(0, 12).map((s) => card(s)),
        c.items.length > 12 || c.more ? el("p", { class: "small" }, el("a", { href: `#/authority?provision=${encodeURIComponent(key)}&doc=${encodeURIComponent(c.doc.id)}` }, "All of them under Find authority")) : null))));
  }
  return out;
}

/* ---------------- bench */
async function viewBench(params) {
  const m = await matter();
  if (!m.judgments.length) return [head("Bench & opinions", "Who held what"), noJudgments()];
  const doc = params.get("doc") || defaultJudgment(m);
  const r = await api(`/bench?doc=${encodeURIComponent(doc)}`);
  const j = r.doc.judgment;
  return [head("Bench & opinions", `${j.name}`, `${j.court}, ${j.date}. Bench: ${j.bench.join(", ") || "not recorded"}. Each opinion's holdings, the authorities it relies on, and the provisions it addresses.`, stampFor(r.doc.status, r.doc.status_label)),
    el("div", { class: "controls", style: "margin-bottom:16px" }, judgmentSeg(m, doc, (id) => { location.hash = `#/bench?doc=${encodeURIComponent(id)}`; })),
    el("div", { class: "opinions" }, r.opinions.map((o) => {
      const holdings = el("div", {});
      const det = el("details", { ontoggle: () => { if (det.open && !holdings.childNodes.length) holdings.append(...o.holdings.map((c) => card(c))); } },
        el("summary", {}, "Holdings", el("span", { class: "n" }, o.holdings.length)), holdings);
      return el("section", { class: "opinion" },
        el("p", { class: "eyebrow" }, r.opinions.length > 1 ? "Opinion of" : "Judgment"),
        el("h4", {}, o.opinion),
        el("p", { class: "stats" }, [plural(o.counts.holding, "holding"), plural(o.observations, "observation"),
          o.paragraphs ? `${plural(o.paragraphs, "numbered paragraph")} quoted` : null, plural(o.authorities.length, "authority", "authorities") + " cited"].filter(Boolean).join(" · ")),
        o.authorities.length ? [el("p", { class: "eyebrow" }, "Authorities"), el("ul", { class: "authlist" }, o.authorities.slice(0, 12).map((a) => el("li", {},
          el("a", { href: `#/map?case=${encodeURIComponent(a.case)}&j=${encodeURIComponent(doc)}` }, a.name),
          a.year ? el("span", { class: "muted small" }, a.year) : null,
          Object.keys(a.treatments).filter((t) => t !== "referred to").map((t) => el("span", { class: `treat ${tclass(t)}` }, t)),
          a.adverse ? el("span", { class: "tag", style: "color:var(--tape)", title: a.adverse }, "adverse") : null)))] : null,
        o.provisions.length ? el("p", { class: "small" }, el("span", { class: "eyebrow" }, "Provisions "), o.provisions.map(([k, n], i) => [i ? " · " : "", el("a", { href: `#/provisions?key=${encodeURIComponent(k)}` }, k), el("span", { class: "muted" }, ` ${n}`)])) : null,
        det);
    }))];
}

/* ---------------- weak points */
async function viewRisks() {
  const r = await api("/risks");
  const out = [head("Weak points", "Before you cite it",
    "Authorities that have been overruled or doubted, holdings that are no longer law, and contradictions between the documents.")];
  out.push(el("h3", {}, "Authorities treated adversely"));
  if (!r.adverse.length) out.push(el("p", { class: "muted" }, "None found in the record."));
  r.adverse.forEach((a) => out.push(el("div", { class: "risk" },
    el("h4", {}, a.name, a.year ? el("span", { class: "muted small" }, ` (${a.year})`) : null),
    el("p", { class: "warn" }, a.label),
    a.still_cited.length ? el("p", { class: "small" }, "Still cited in current judgments: ", a.still_cited.map((s, i) => [i ? "; " : "", el("i", {}, s.title.replace(/\s*\(.*$/, "")), ` (${plural(s.n, "mention")})`]),
      ". Check each is cited as history or with disapproval.") : null,
    a.evidence.slice(0, 2).map((c) => card(c)),
    el("p", { class: "small" }, el("a", { href: `#/map?case=${encodeURIComponent(a.case)}` }, "Every sentence citing it")))));
  out.push(el("h3", {}, "Holdings that are no longer law"));
  r.past_holdings.forEach((p) => {
    const box = el("div", {});
    const det = el("details", { ontoggle: () => { if (det.open && !box.childNodes.length) box.append(...p.items.map((c) => card(c))); } },
      el("summary", {}, p.doc.judgment.name, " ", stampFor("past", p.doc.status_label, true), el("span", { class: "n" }, p.items.length)), box);
    out.push(det);
  });
  out.push(el("h3", {}, "Contradictions between documents"));
  if (!r.conflicts.length) out.push(el("p", { class: "muted" }, `No open contradictions. ${r.scoped ? plural(r.scoped, "difference") + " between documents are explained by scope (one is past or concerns another time)." : ""}`));
  r.conflicts.forEach((c) => out.push(el("div", { class: "risk" }, el("h4", {}, c.property), el("p", { class: "small muted" }, c.reason),
    c.values.map((v) => el("div", {}, el("p", { class: "small" }, el("b", {}, v.value)), v.occurrences.map((o) => el("p", { class: "quote", style: "font-size:15px" }, o.sentence, el("span", { class: "cite" }, ` (${o.path}${o.heading ? ", " + o.heading.split(" > ").pop() : ""})`))))))));
  return out;
}

/* ---------------- since last hearing */
async function viewChanges(params) {
  const since = params.get("since");
  const r = await api(`/changes${since ? `?since=${since}` : ""}`);
  const claims = r.kinds.claim || {}, pages = r.kinds.page || {};
  const b = r.builds.find((x) => x.id === r.since);
  return [head("Since last hearing", "What changed in the record",
    "Pick the build you prepared from last time. Everything added, removed or re-read since then is listed here."),
  el("div", { class: "grid-2" },
    el("section", {},
      el("p", { class: "eyebrow" }, `Since build ${r.since}${b ? " · " + new Date(b.started_at).toLocaleString() : ""} → build ${r.head}`),
      el("div", { class: "stat-line" },
        el("div", {}, el("b", {}, r.documents.added.length), "documents added"),
        el("div", {}, el("b", {}, r.documents.changed.length), "documents changed"),
        el("div", {}, el("b", {}, r.documents.removed.length), "documents removed"),
        el("div", {}, el("b", {}, (claims.created || 0).toLocaleString()), "statements added"),
        el("div", {}, el("b", {}, (claims.deleted || 0).toLocaleString()), "statements gone"),
        el("div", {}, el("b", {}, r.moved_to_history.toLocaleString()), "statements now history")),
      r.judgments_added.length ? [el("h3", {}, "New judgments"), r.judgments_added.map((j) => el("p", {}, stampFor(j.status, j.status_label, true), " ", el("b", {}, j.judgment.name), ` (${j.judgment.court}, ${j.judgment.date})`))] : null,
      ["added", "changed", "removed"].map((k) => r.documents[k].length ? [el("h3", {}, `Documents ${k}`), el("ul", { class: "doclist" }, r.documents[k].map((p) => el("li", {}, el("span", {}, p))))] : null),
      el("p", { class: "small muted" }, `${(pages.updated || 0).toLocaleString()} entity pages were rewritten and ${(pages.created || 0).toLocaleString()} written.`)),
    el("section", {}, el("h3", { style: "margin-top:0" }, "Builds"), el("ul", { class: "builds" }, r.builds.map((x) => el("li", {},
      x.status === "committed" && x.id !== r.head ? el("a", { href: `#/changes?since=${x.id}`, "aria-current": x.id === r.since ? "true" : null }, `Since build ${x.id}`) : el("b", {}, `Build ${x.id}`),
      el("span", { class: "muted" }, new Date(x.started_at).toLocaleString()), el("span", { class: "tag" }, x.status))))))];
}

/* ---------------- hearing brief */
function briefMarkdown() {
  const lines = [`# ${BRIEF.title}`, ""]; let n = 0;
  for (const s of BRIEF.sections) {
    const items = BRIEF.items.filter((i) => i.section === s.id);
    if (!items.length) continue;
    lines.push(`## ${s.name}`, "");
    for (const i of items) {
      n += 1;
      lines.push(`${n}. "${(i.card.quote || i.card.text).trim()}"`, `   ${i.card.citation}${i.card.status === "past" ? ` [NOT GOOD LAW: ${i.card.status_label}]` : ""}`);
      if (i.note.trim()) lines.push(`   Note: ${i.note.trim()}`);
      lines.push("");
    }
  }
  const coa = compilation();
  if (coa.length) {
    lines.push("## Compilation of authorities", "", "| # | Authority | Standing | Passages |", "|---|---|---|---|");
    coa.forEach((a, k) => lines.push(`| ${k + 1} | ${a.name} | ${a.standing} | ${a.n} |`));
  }
  return lines.join("\n");
}
function compilation() {
  const m = new Map();
  for (const i of BRIEF.items) {
    const c = i.card;
    const name = c.cited_name && c.cited_name !== "another court" ? `${c.cited_name} (as cited in ${c.citation.split(" (")[0]})` : c.citation.replace(/, (per|para) .*$/, "");
    const e = m.get(name) || { name, standing: c.status === "past" ? `Not good law: ${c.status_label}` : (c.judgment ? "Good law" : "Secondary source"), n: 0 };
    e.n += 1; m.set(name, e);
  }
  return [...m.values()];
}
function viewBrief() {
  const title = el("input", { class: "brief-title", value: BRIEF.title, "aria-label": "Brief title", oninput: (e) => { BRIEF.title = e.target.value; saveBrief(); } });
  const out = [el("header", { class: "brief-head" }, el("div", {}, el("p", { class: "eyebrow" }, "Hearing brief"), title),
    el("div", { class: "controls" },
      el("button", { class: "btn", onclick: () => copy(briefMarkdown(), "Brief copied as text") }, "Copy as text"),
      el("button", { class: "btn", onclick: () => { const a = el("a", { href: URL.createObjectURL(new Blob([briefMarkdown()], { type: "text/markdown" })), download: "brief.md" }); a.click(); } }, "Download .md"),
      el("button", { class: "btn primary", onclick: () => window.print() }, "Print"),
      el("button", { class: "btn quiet", onclick: () => { if (confirm("Remove every item from the brief?")) { BRIEF.items = []; saveBrief(); route(); } } }, "Clear")))];
  if (!BRIEF.items.length) {
    out.push(el("div", { class: "empty", style: "margin-top:20px" }, "Nothing pinned yet. Use ", el("b", {}, "Pin"), " on any quotation, in Find authority, the precedent map or the bench view. Pins are kept in this browser only."));
    return out;
  }
  let n = 0;
  for (const s of BRIEF.sections) {
    const items = BRIEF.items.filter((i) => i.section === s.id);
    out.push(el("section", { class: "brief-section" },
      el("header", {}, el("input", { value: s.name, "aria-label": "Section heading", oninput: (e) => { s.name = e.target.value; saveBrief(); } }), el("span", { class: "muted small" }, items.length)),
      items.length ? items.map((i) => {
        n += 1;
        const c = i.card;
        const move = (d) => { const all = BRIEF.items; const k = all.indexOf(i); const sib = all.map((x, idx) => [x, idx]).filter(([x]) => x.section === i.section); const pos = sib.findIndex(([x]) => x === i); const t = sib[pos + d]; if (!t) return; [all[k], all[t[1]]] = [all[t[1]], all[k]]; saveBrief(); route(); };
        return el("div", { class: "bitem" }, el("span", { class: "no" }, `${n}.`), el("div", {},
          el("p", { class: "quote", style: "margin-top:0" }, c.quote || c.text),
          c.status === "past" ? el("p", { class: "warn" }, `Not good law: ${c.status_label}`) : null,
          el("p", { class: "cite" }, c.citation),
          el("textarea", { placeholder: "Your note: why this matters, the page in the paper book, the point it answers", "aria-label": "Note", oninput: (e) => { i.note = e.target.value; saveBrief(); } }, i.note),
          el("div", { class: "tools" },
            el("select", { "aria-label": "Section", onchange: (e) => { i.section = e.target.value; saveBrief(); route(); } }, BRIEF.sections.map((x) => el("option", { value: x.id, selected: x.id === i.section }, x.name.slice(0, 40)))),
            el("button", { class: "btn quiet", onclick: () => move(-1), "aria-label": "Move up" }, "↑"),
            el("button", { class: "btn quiet", onclick: () => move(1), "aria-label": "Move down" }, "↓"),
            el("button", { class: "btn quiet", onclick: () => copy(citeText(c), "Quotation and citation copied") }, "Copy"),
            el("button", { class: "btn quiet", onclick: () => openContext(c) }, "In context"),
            el("button", { class: "btn quiet", onclick: () => { BRIEF.items = BRIEF.items.filter((x) => x !== i); saveBrief(); route(); } }, "Remove"))));
      }) : el("p", { class: "small muted", style: "padding:10px 0" }, "Empty. Move an item here with its section menu.")));
  }
  out.push(el("p", { class: "no-print" }, el("button", { class: "btn", onclick: () => { BRIEF.sections.push({ id: "s" + Date.now(), name: "New section" }); saveBrief(); route(); } }, "Add a section")));
  const coa = compilation();
  out.push(el("section", { class: "brief-section" }, el("header", {}, el("h3", { style: "margin:0" }, "Compilation of authorities")),
    el("table", { class: "coa" }, el("thead", {}, el("tr", {}, el("th", {}, "#"), el("th", {}, "Authority"), el("th", {}, "Standing"), el("th", {}, "Passages"))),
      el("tbody", {}, coa.map((a, k) => el("tr", {}, el("td", {}, k + 1), el("td", {}, a.name), el("td", { style: a.standing.startsWith("Not") ? "color:var(--tape)" : "" }, a.standing), el("td", {}, a.n)))))));
  return out;
}

/* ------------------------------------------------------------ router */
const VIEWS = { "": viewMatter, map: viewMap, authority: viewAuthority, arguments: viewArguments, provisions: viewProvisions, bench: viewBench, risks: viewRisks, changes: viewChanges, brief: viewBrief };
const NAV = { "": "matter" };
let token = 0;
async function route() {
  const raw = location.hash.replace(/^#\/?/, "");
  const [path, qs] = raw.split("?");
  const name = VIEWS[path] ? path : "";
  const params = new URLSearchParams(qs || "");
  document.querySelectorAll(".tabs a").forEach((a) => a.toggleAttribute("aria-current", false));
  const tab = document.querySelector(`.tabs a[data-route="${NAV[name] || name}"]`);
  if (tab) tab.setAttribute("aria-current", "page");
  const mine = ++token;
  const scrollKey = path;
  if (route.last !== scrollKey) $main.replaceChildren(el("p", { class: "loading" }, "Opening the file…"));
  try {
    const nodes = await VIEWS[name](params);
    if (mine !== token) return;
    $main.replaceChildren(...[nodes].flat(Infinity).filter(Boolean));
    if (route.last !== scrollKey) { window.scrollTo(0, 0); $main.focus({ preventScroll: true }); }
    if (name === "provisions" && params.get("key")) document.getElementById("prov-detail")?.scrollIntoView({ block: "start" });
    route.last = scrollKey;
  } catch (e) {
    if (mine === token) $main.replaceChildren(el("p", { class: "error" }, `Could not load this view: ${e.message}`));
  }
}

async function init() {
  updateBriefCount();
  window.addEventListener("hashchange", route);
  document.getElementById("rail-search").addEventListener("submit", (e) => {
    e.preventDefault();
    const q = document.getElementById("rail-q").value.trim();
    if (q) location.hash = `#/authority?q=${encodeURIComponent(q)}`;
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "/" && !/INPUT|TEXTAREA|SELECT/.test(document.activeElement.tagName) && !document.activeElement.isContentEditable) {
      e.preventDefault(); document.getElementById("rail-q").focus();
    }
  });
  route();
  const titleEl = document.getElementById("matter-title");
  try {
    const m = await matter();
    const top = m.top_provisions[0] ? m.top_provisions[0][0].replace(" · ", " ") : "This matter";
    titleEl.textContent = localStorage.getItem("dakc-legal-title") || top;
    document.getElementById("matter-meta").textContent = `${plural(m.totals.judgments, "judgment")} · ${plural(m.totals.documents, "document")} · ${plural(m.totals.statements, "statement")} · build ${m.totals.build}`;
  } catch (e) { titleEl.textContent = "Hearing desk"; }
  titleEl.addEventListener("input", () => localStorage.setItem("dakc-legal-title", titleEl.textContent.trim()));
  titleEl.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); titleEl.blur(); } });
}
init();
