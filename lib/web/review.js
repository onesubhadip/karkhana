/* Karkhana plan review: the markdown renderer the board shares, and the full-width page that answers
   "what am I approving?". Read-only like the board: it builds commands to copy, it never sends anything.

   Loaded before app.js, which takes Markdown, Copy, Findings, Questions, STAGE and PlanReview from
   window.factoryReview. It also runs on its own: when window.FACTORY_REVIEW holds a review (the JSON of
   /api/review) at load time, it renders that review into #app, with no board and no network. */
(function () {
"use strict";
const { html, render, useState, useEffect } = window.htmPreact;

const STAGE = {
  discovery: "Reading the codebase", awaiting_input: "Questions for you", spec: "Writing the spec",
  plan_review: "Plan in review", awaiting_plan_approval: "Plan ready for approval", plan_stuck: "Plan keeps failing review",
  ticket: "Creating the ticket", build: "Building", refresh: "Merging the latest base", verify: "Running checks",
  review: "In review", fix_stuck: "Fixes keep failing", disputed: "Builder disputes the findings",
  stalled: "An agent keeps stopping", pr: "Opening the pull request", awaiting_merge: "Pull request open",
  blocked: "Blocked", done: "Merged", cancelled: "Cancelled",
};
const PLAN_GATES = new Set(["awaiting_plan_approval", "plan_stuck"]);
const httpUrl = (u) => (u && /^https?:\/\//.test(u) ? u : null);
const CLOSE = html`<svg viewBox="0 0 16 16"><path d="M4 4l8 8M12 4l-8 8"/></svg>`;

function clock(ts) {
  if (!ts) return "";
  const d = new Date(ts), today = new Date().toDateString() === d.toDateString();
  const t = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  return today ? t : `${d.toLocaleDateString([], { day: "numeric", month: "short" })} ${t}`;
}

/* The page's colour scheme: an explicit data-theme wins, otherwise the system's. */
const isDark = () => {
  const t = document.documentElement.dataset.theme;
  return t === "dark" || (t !== "light" && matchMedia("(prefers-color-scheme: dark)").matches);
};
function useDark() {
  const [dark, setDark] = useState(isDark);
  useEffect(() => {
    const update = () => setDark(isDark());
    const media = matchMedia("(prefers-color-scheme: dark)");
    const watch = new MutationObserver(update);
    watch.observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });
    media.addEventListener("change", update);
    return () => { watch.disconnect(); media.removeEventListener("change", update); };
  }, []);
  return dark;
}

/* ---------------------------------------------------------------- shared pieces */

function Copy({ text, label = "Copy", disabled }) {
  const [done, setDone] = useState(false);
  const copy = (e) => {
    e.stopPropagation();
    const ok = () => { setDone(true); setTimeout(() => setDone(false), 1600); };
    if (navigator.clipboard) navigator.clipboard.writeText(text).then(ok, () => {});
  };
  return html`<div class=${`command ${done ? "done" : ""} ${disabled ? "off" : ""}`} onClick=${(e) => e.stopPropagation()}>
    <code title=${text}>${text}</code><button type="button" disabled=${disabled} onClick=${copy}>${done ? "Copied" : label}</button></div>`;
}

const Findings = ({ list }) => html`<ul class="findings">${list.map((f) => html`<li>
  <div><span class=${`sev ${f.severity}`}>${f.severity}</span><strong>${f.title}</strong>${f.reviewer && html` <span class="hint">(${f.reviewer})</span>`}</div>
  ${f.file && html`<code>${f.file}${f.line ? `:${f.line}` : ""}</code>`}
  ${(f.detail || f.description) && html`<p>${f.detail || f.description}</p>`}
  ${f.fix && html`<p class="fix">Fix: ${f.fix}</p>`}</li>`)}</ul>`;

function Questions({ list }) {
  return html`<ol>${list.map((q) => {
    const item = typeof q === "string" ? { question: q, options: [] } : q;
    return html`<li class="q">${item.question}
      ${item.why && html`<div class="hint">${item.why}</div>`}
      ${item.options && item.options.length > 0 && html`<div class="opts">${item.options.map((o) => html`<span class=${item.recommended && item.recommended.startsWith(o) ? "rec" : ""}>${o}</span>`)}</div>`}
    </li>`;
  })}</ol>`;
}

/* ---------------------------------------------------------------- markdown */

const inline = (text) => text.split(/(`[^`]+`|\*\*[^*]+\*\*)/g).map((p) =>
  p.startsWith("`") && p.endsWith("`") && p.length > 2 ? html`<code>${p.slice(1, -1)}</code>`
  : p.startsWith("**") && p.endsWith("**") && p.length > 4 ? html`<strong>${p.slice(2, -2)}</strong>` : p);

/* Renders to elements, never to markup strings: artifact text is untrusted. With `diagrams`, fenced
   mermaid blocks are drawn (the plan review page only); everywhere else they stay code. */
function Markdown({ text, diagrams }) {
  const out = [], lines = (text || "").split("\n");
  for (let i = 0; i < lines.length; i++) {
    const l = lines[i];
    if (l.startsWith("```")) {
      const lang = l.slice(3).trim().split(/\s+/)[0].toLowerCase(), body = [];
      for (i++; i < lines.length && !lines[i].startsWith("```"); i++) body.push(lines[i]);
      const source = body.join("\n");
      out.push(diagrams && lang === "mermaid" && source.trim() ? html`<${Diagram} source=${source} />` : html`<pre>${source}</pre>`);
    } else if (l.startsWith("|")) {
      const body = [l];
      while (i + 1 < lines.length && lines[i + 1].startsWith("|")) body.push(lines[++i]);
      out.push(html`<pre>${body.join("\n")}</pre>`);
    } else if (/^#{1,6} /.test(l)) {
      out.push(html`<h5>${inline(l.replace(/^#+ /, ""))}</h5>`);
    } else if (/^\s*([-*]|\d+\.) /.test(l)) {
      const items = [l];
      while (i + 1 < lines.length && /^\s*([-*]|\d+\.) /.test(lines[i + 1])) items.push(lines[++i]);
      const tag = /^\s*\d/.test(l) ? "ol" : "ul";
      out.push(html`<${tag}>${items.map((x) => html`<li>${inline(x.replace(/^\s*([-*]|\d+\.) /, ""))}</li>`)}<//>`);
    } else if (l.trim()) out.push(html`<p>${inline(l)}</p>`);
  }
  return html`<div class="prose">${out}</div>`;
}

/* ---------------------------------------------------------------- diagrams */

/* Mermaid is about 3.5 MB, so it loads on the first diagram, once. A self-contained review file
   (window.FACTORY_REVIEW) or a recorded demo never fetches anything: it uses window.mermaid if it was
   inlined, and shows the source otherwise. */
const OFFLINE = Boolean(window.FACTORY_REVIEW || window.FACTORY_REPLAY);
let loading = null;
function loadMermaid() {
  if (window.mermaid) return Promise.resolve(window.mermaid);
  if (OFFLINE) return Promise.reject(new Error("diagrams are not included in this file"));
  if (!loading) {
    loading = new Promise((ok, fail) => {
      const s = document.createElement("script");
      s.src = "/vendor/mermaid.min.js";
      s.async = true;
      s.onload = () => (window.mermaid ? ok(window.mermaid) : fail(new Error("the diagram renderer did not start")));
      s.onerror = () => { loading = null; s.remove(); fail(new Error("the diagram renderer could not be loaded")); };
      document.head.appendChild(s);
    });
  }
  return loading;
}

/* mermaid.render is not safe to run concurrently, so diagrams are drawn one at a time. */
let queue = Promise.resolve(), drawn = 0;
function draw(source, dark) {
  const id = `karkhana-diagram-${++drawn}`;
  const job = queue.then(loadMermaid).then((mermaid) => {
    mermaid.initialize({
      startOnLoad: false, securityLevel: "strict", theme: dark ? "dark" : "default",
      suppressErrorRendering: true, fontFamily: '"Plex", system-ui, sans-serif',
    });
    return mermaid.render(id, source);
  }).then((out) => out.svg, (e) => {
    ["d" + id, id].forEach((n) => { const el = document.getElementById(n); if (el) el.remove(); });
    throw e;
  });
  queue = job.catch(() => {});
  return job;
}

function Diagram({ source }) {
  const dark = useDark();
  const [state, setState] = useState({ svg: null, error: null });
  useEffect(() => {
    let live = true;
    draw(source, dark).then((svg) => live && setState({ svg, error: null }),
      (e) => live && setState({ svg: null, error: String((e && e.message) || e).split("\n")[0].slice(0, 140) }));
    return () => { live = false; };
  }, [source, dark]);
  if (state.svg) {
    /* Mermaid's own output with securityLevel "strict": labels are escaped and the SVG is sanitised
       (DOMPurify), and the page's CSP blocks inline script either way. */
    return html`<figure class="diagram" role="img" aria-label="Diagram" dangerouslySetInnerHTML=${{ __html: state.svg }}></figure>`;
  }
  return html`<figure class=${`diagram source ${state.error ? "failed" : "drawing"}`}>
    <pre>${source}</pre>
    <figcaption class="hint">${state.error ? `Could not draw this diagram (${state.error.replace(/\.$/, "")}), so it is shown as source.` : "Drawing the diagram"}</figcaption>
  </figure>`;
}

/* ---------------------------------------------------------------- plan review page */

function Diff({ previous, version }) {
  const lines = previous.diff || [];
  const added = lines.filter((d) => d.op === "add").length, removed = lines.filter((d) => d.op === "del").length;
  const sign = { add: "+", del: "−", context: " ", hunk: "" };
  return html`<details class="panel review-diff" open>
    <summary><h3>What changed since v${previous.version}</h3>
      <span class="size"><span class="add">+${added}</span> <span class="del">−${removed}</span></span>
      ${version && html`<span class="hint">now v${version}</span>`}</summary>
    ${lines.length === 0 ? html`<p class="empty">The text is the same.</p>`
      : html`<div class="diff" role="table" aria-label=${`Changes from version ${previous.version}`}>${lines.map((d) => html`<div class=${d.op} role="row">
          <span class="sign" aria-hidden="true">${sign[d.op] || ""}</span><span role="cell">${d.op === "add" ? html`<span class="sr">Added: </span>` : d.op === "del" ? html`<span class="sr">Removed: </span>` : ""}${d.text}</span></div>`)}</div>`}
  </details>`;
}

const VERDICT = { approve: ["Passed", "passed"], changes_requested: ["Changes requested", "failed"] };

function Reviewer({ review }) {
  const [label, tone] = VERDICT[review.verdict] || [review.verdict || "Reviewed", ""];
  const findings = review.findings || [];
  return html`<section class="panel">
    <header class="panel-head"><h3>Plan reviewer</h3><span class=${`verdict-badge ${tone}`}>${label}</span></header>
    <p class="hint">${[review.rounds > 1 ? `Round ${review.rounds}` : null, review.ts ? clock(review.ts) : null].filter(Boolean).join(", ")}</p>
    ${review.current === false && html`<p class="stale">This review is of an earlier version of the spec.</p>`}
    ${review.summary && html`<p>${review.summary}</p>`}
    ${findings.length > 0 ? html`<${Findings} list=${findings} />` : html`<p class="empty">No findings.</p>`}
  </section>`;
}

function Discovery({ discovery }) {
  const qs = discovery.questions || [];
  if (!qs.length && !discovery.answers && !discovery.text) return null;
  return html`<section class="panel">
    <header class="panel-head"><h3>Questions and answers</h3></header>
    ${qs.length > 0 ? html`<${Questions} list=${qs} />` : html`<p class="empty">Discovery asked no questions.</p>`}
    ${discovery.answers && html`<h4>Your answers</h4><${Markdown} text=${discovery.answers} />`}
    ${discovery.text && html`<details class="fold"><summary>Discovery notes</summary><${Markdown} text=${discovery.text} /></details>`}
  </section>`;
}

function RequestChanges({ command }) {
  const [text, setText] = useState("");
  const line = text.replace(/\s+/g, " ").trim();
  return html`<section class="panel request">
    <header class="panel-head"><h3>Request changes</h3></header>
    <label class="hint" for="review-feedback">Say what should change. The board only builds the command; nothing is sent from here.</label>
    <textarea id="review-feedback" rows="5" value=${text} placeholder="For example: keep the limits in the existing config instead of a new file."
      onInput=${(e) => setText(e.target.value)}></textarea>
    <${Copy} text=${`${command}${line || "…"}`} label="Copy command" disabled=${!line} />
    <p class="hint">Paste it in a Claude session in this repository. The planner revises the spec, and it comes back here for review.</p>
  </section>`;
}

function PlanReview({ data, onClose, epicTitle }) {
  const d = data;
  const quick = d.lane === "quick", spec = d.spec || {};
  const ticket = d.ticket && d.ticket.key ? d.ticket : null;
  const feedback = d.feedback || [];
  const acceptance = d.acceptance || [], touches = d.touches || [];
  const body = spec.text || (quick ? d.intake : null);
  return html`<article class="plan-review" aria-label=${`Plan review: ${d.title}`}>
    <header class="review-head">
      <div class="row1">
        <span class="where"><span class=${`state ${d.needs_human ? "you" : "working"}`}>${d.needs_human ? "Needs you" : "In progress"}</span><span>${STAGE[d.stage] || d.stage}</span></span>
        ${onClose && html`<button type="button" class="btn small" onClick=${onClose} title="Back to the board (Esc)">${CLOSE}Back to the board</button>`}
      </div>
      <h1>${d.title}</h1>
      <p class="chips">
        <span class=${`chip route ${quick ? "quick" : "full"}`}>${quick ? "Quick lane" : "Full lane"}</span>
        ${ticket && (httpUrl(ticket.url) ? html`<a class="chip ticket" href=${ticket.url} target="_blank" rel="noopener noreferrer">${ticket.key}</a>` : html`<span class="chip ticket">${ticket.key}</span>`)}
        ${d.epic && html`<span class="chip" title=${`Epic ${d.epic}${d.item ? `, item ${d.item}` : ""}`}>${epicTitle || d.epic}${d.item ? ` · ${d.item}` : ""}</span>`}
        ${d.follow_up && html`<span class="chip parent">Follow-up of ${d.follow_up}</span>`}
        <span class="chip" title=${spec.hash ? `Spec hash ${spec.hash}` : ""}><code>${d.run}</code></span>
      </p>
      ${d.goal && html`<div class="goal"><h2>Goal</h2><${Markdown} text=${d.goal} /></div>`}
      ${d.approval_command && html`<section class="callout you decide">
        <h4>${d.stage === "plan_stuck" ? "Decide on the plan" : "Approve the plan"}</h4>
        <${Copy} text=${d.approval_command} label="Copy command" />
        <p class="hint">Type it in this run's Claude session. The command only works for the version on this page; to change course, use Request changes.</p>
      </section>`}
    </header>

    <div class="review-brief">
      <section class="panel">
        <header class="panel-head"><h3>Acceptance criteria</h3><span class="hint">${acceptance.length}</span></header>
        ${acceptance.length ? html`<ul class="criteria">${acceptance.map((a) => html`<li><span class="tick"></span><div>${inline(a)}</div></li>`)}</ul>`
          : html`<p class="empty">None written yet.</p>`}
      </section>
      <section class="panel">
        <header class="panel-head"><h3>Files expected to be touched</h3><span class="hint">${touches.length}</span></header>
        ${touches.length ? html`<ul class="touches">${touches.map((p) => html`<li><code>${p}</code></li>`)}</ul>`
          : html`<p class="empty">${quick ? "The quick lane has no plan; the reviewers check the diff." : "The plan names no files yet."}</p>`}
      </section>
    </div>

    <div class="review-cols">
      <section class="panel review-spec">
        <header class="panel-head"><h3>${spec.text ? `Spec${spec.version ? ` v${spec.version}` : ""}` : "Request"}</h3>
          ${spec.hash && html`<span class="hint" title="Spec hash">${spec.hash}</span>`}</header>
        ${spec.path && html`<${Copy} text=${spec.path} label="Copy path" />`}
        ${body ? html`<${Markdown} text=${body} diagrams=${true} />`
          : html`<p class="empty">No spec yet. It appears when the planner writes it.</p>`}
      </section>
      <div class="review-side">
        ${d.plan_review ? html`<${Reviewer} review=${d.plan_review} />`
          : !quick && html`<section class="panel"><header class="panel-head"><h3>Plan reviewer</h3></header><p class="empty">Not reviewed yet.</p></section>`}
        ${d.previous && html`<${Diff} previous=${d.previous} version=${spec.version} />`}
        ${d.discovery && html`<${Discovery} discovery=${d.discovery} />`}
        ${feedback.length > 0 && html`<section class="panel">
          <header class="panel-head"><h3>Your feedback</h3></header>
          <ol class="feedback">${feedback.map((f) => html`<li class=${f.open ? "open" : ""}>
            <span class="hint">${f.open ? "Open" : "Addressed"}${f.ts ? `, ${clock(f.ts)}` : ""}</span><p>${inline(f.text || "")}</p></li>`)}</ol>
        </section>`}
        ${d.feedback_command && html`<${RequestChanges} command=${d.feedback_command} />`}
      </div>
    </div>
  </article>`;
}

/* ---------------------------------------------------------------- a review from a board snapshot */

/* The body of one "## <name>" section of a markdown document, or null. */
function section(text, name) {
  const lines = (text || "").split("\n"), out = [];
  let inside = false;
  for (const l of lines) {
    if (/^#{1,2} /.test(l)) { if (inside) break; inside = l.replace(/^#+ /, "").trim().toLowerCase() === name.toLowerCase(); continue; }
    if (inside) out.push(l);
  }
  const body = out.join("\n").trim();
  return body || null;
}

/* What the board can show without /api/review (the recorded demo): built from the run's snapshot and
   the artifacts the recording carries. */
function fromRun(r, artifacts) {
  const art = (n) => (artifacts || {})[`${r.id}/${n}`] || null;
  const spec = art("spec.md"), intake = art("intake.md") || "";
  const pr = r.plan_review;
  return {
    run: r.id, title: r.title, lane: r.lane === "quick" ? "quick" : "full", stage: r.stage,
    needs_human: Boolean(r.next && r.next.needs_human), ticket: r.ticket && r.ticket.key ? r.ticket : null,
    epic: r.epic || null, item: r.item || null, follow_up: r.follow_up || null,
    goal: section(spec, "Goal") || (r.lane === "quick" ? section(intake, "Description") : null),
    touches: [], acceptance: r.acceptance || (r.criteria || []).map((c) => c.text),
    spec: { text: spec, hash: null, version: null, path: r.spec_path || null }, intake, previous: null,
    plan_review: pr ? { verdict: pr.verdict, summary: pr.summary, findings: pr.findings || [], ts: pr.ts, current: true, rounds: (r.rework || {}).plan || 1 } : null,
    discovery: { text: art("discovery.md"), questions: [], answers: art("answers.md") },
    feedback: [], approval_command: (r.next && r.next.approval_command) || null, gate: PLAN_GATES.has(r.stage) ? r.stage : null,
    feedback_command: `/factory:feedback ${r.id} plan `, has_diagrams: /```mermaid/.test(spec || ""),
  };
}

window.factoryReview = { Markdown, Copy, Findings, Questions, PlanReview, STAGE, PLAN_GATES, fromRun, loadMermaid, useDark };

/* ---------------------------------------------------------------- standalone file */

if (window.FACTORY_REVIEW) {
  const d = window.FACTORY_REVIEW;
  document.title = `Plan review: ${d.title}`;
  document.body.classList.add("standalone");
  render(html`<main class="review-area"><${PlanReview} data=${d} /></main>`, document.getElementById("app"));
}
})();
