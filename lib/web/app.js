/* Karkhana board. Preact + htm, no build step. Read-only: it never approves anything. */
(function () {
"use strict";
const { html, render, useState, useEffect, useRef, useLayoutEffect, useMemo } = window.htmPreact;
if (!window.factoryReview) throw new Error("karkhana: load review.js before app.js");
const { Markdown, Copy, Findings, Questions, PlanReview, STAGE, PLAN_GATES, fromRun } = window.factoryReview;

const prefs = {
  get(k, d) { try { const v = localStorage.getItem("karkhana." + k); return v === null ? d : v; } catch { return d; } },
  set(k, v) { try { localStorage.setItem("karkhana." + k, v); } catch { /* preview sandboxes */ } },
};

/* ---------------------------------------------------------------- vocabulary */

const COLUMNS = [
  { id: "backlog", name: "Backlog", node: "queue" },
  { id: "discover", name: "Discover", node: "agent" },
  { id: "plan", name: "Plan", node: "agent" },
  { id: "approval", name: "Your approval", node: "you" },
  { id: "build", name: "Build", node: "agent" },
  { id: "review", name: "Checks and review", node: "agent" },
  { id: "pr", name: "Pull request", node: "you" },
  { id: "done", name: "Done", node: "ship" },
];
const COLUMN_NAME = Object.fromEntries(COLUMNS.map((c) => [c.id, c.name]));
const HUMAN = new Set(["approval", "pr"]);
const STATE = {
  you: "Needs you", stuck: "Stuck", working: "Working", idle: "Idle", queued: "Not started",
  done: "Merged", cancelled: "Cancelled", ready: "Ready to start", waiting: "Waiting", held: "Held",
  pending: "Not started",
};
const GATE = {
  passed: "Passed", running: "Running", waiting: "Waiting for you", failed: "Failed",
  pending: "Not yet", skipped: "Not needed", overridden: "Overridden by you", inherited: "Inherited",
};
/* STAGE (what a run is doing, by stage) is shared with the plan review page: see review.js. */
const ASK = {
  awaiting_input: "Answer the questions", awaiting_plan_approval: "Approve the plan",
  plan_stuck: "Decide on the plan", fix_stuck: "Decide whether to keep fixing", disputed: "Settle the dispute",
  stalled: "Let the agent try again", blocked: "Unblock this run", awaiting_merge: "Review and merge",
};
const DOC_NAME = {
  "intake.md": "Request", "discovery.md": "Discovery", "questions.json": "Questions", "answers.md": "Your answers",
  "spec.md": "Spec", "plan.json": "Plan data", "build-report.md": "Build report", "pr-summary.md": "PR summary",
  "pr-body.md": "PR description", "verify-log": "Check log", "ticket.json": "Ticket",
  "approvals.json": "Approvals", "plan-reviews.json": "Plan reviews", "feedback.json": "Your feedback",
};
const INTERNAL = /^(ticket-(body|epic|comment)\.md|build\.json|pr\.json)$/;
const DOC_ORDER = ["intake.md", "discovery.md", "answers.md", "spec.md", "plan.json", "build-report.md", "verify-log", "pr-body.md"];

const needsPerson = (c) => c.state === "you" || c.state === "stuck";
const rank = (c) => (needsPerson(c) ? 0 : c.state === "working" ? 1 : 2);
const agentName = (a) => a.replace(/-/g, " ").replace(/^jvm/, "JVM");
const atPlanGate = (c) => Boolean(c && c.kind === "run" && PLAN_GATES.has(c.data.stage));

/* The model an agent role runs on: the actual model id once its transcript shows one, else the model its
   agent file declares. "Builder · claude-opus-5-5 · high". */
function modelOf(r, role) {
  const m = (r.models || {})[role];
  if (!m) return null;
  const name = m.actual || m.declared || null;
  return { name, effort: m.effort || null, note: m.actual && m.declared && !m.actual.includes(m.declared) ? `declared ${m.declared}` : null };
}
function roleTag(r, role) {
  const m = modelOf(r, role);
  return [cap(agentName(role)), m && m.name, m && m.effort].filter(Boolean).join(" · ");
}

function ago(ts, now) {
  if (!ts) return "";
  const s = Math.max(0, Math.round((now - Date.parse(ts)) / 1000));
  if (s < 60) return s < 10 ? "now" : `${s}s`;
  return span(s * 1000);
}
function span(ms) {
  const m = Math.round(ms / 60000);
  if (m < 1) return "<1m";
  if (m < 60) return `${m}m`;
  const h = Math.floor(m / 60);
  if (h < 24) return m % 60 ? `${h}h ${m % 60}m` : `${h}h`;
  const d = Math.floor(h / 24);
  return h % 24 ? `${d}d ${h % 24}h` : `${d}d`;
}
function clock(ts) {
  if (!ts) return "";
  const d = new Date(ts), today = new Date().toDateString() === d.toDateString();
  const t = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  return today ? t : `${d.toLocaleDateString([], { day: "numeric", month: "short" })} ${t}`;
}
const cap = (t) => (t ? t[0].toUpperCase() + t.slice(1) : t);
const httpUrl = (u) => (u && /^https?:\/\//.test(u) ? u : null);

/* ---------------------------------------------------------------- data */

function useFeed(paused) {
  const [feed, setFeed] = useState({ snap: null, at: 0, link: "connecting", restart: true });
  const replay = window.FACTORY_REPLAY, frame = useRef(0);
  useEffect(() => {
    if (!replay) {
      const es = new EventSource("/api/stream");
      es.onmessage = (e) => setFeed({ snap: JSON.parse(e.data), at: Date.now(), link: "live" });
      es.onopen = () => setFeed((f) => ({ ...f, link: "live" }));
      es.onerror = () => setFeed((f) => ({ ...f, link: "lost" }));
      return () => es.close();
    }
    if (paused) return undefined;
    let timer;
    const step = () => {
      const i = frame.current, f = replay.frames[i];
      setFeed({ snap: f.snap, at: Date.now(), link: "replay", restart: i === 0 });
      frame.current = (i + 1) % replay.frames.length;
      timer = setTimeout(step, f.hold);
    };
    step();
    return () => clearTimeout(timer);
  }, [paused]);
  return feed;
}

function model(snap) {
  const cards = [], epics = [], errors = [], autopilot = [];
  snap.repos.forEach((repo, ri) => {
    errors.push(...repo.errors.map((e) => `${repo.name}: ${e}`));
    if (repo.autopilot) autopilot.push({ ...repo.autopilot, repo: repo.name });
    const owner = {}, path = repo.path || repo.name;
    repo.epics.forEach((e) => {
      const key = `${ri}:${e.id}`;
      epics.push({ ...e, key, repo: repo.name, path, ri });
      if (e.approval_command) {
        cards.push({ key, kind: "epic", column: "approval", state: "you", title: e.title, repo: repo.name, ri, epic: key, data: e, since: "" });
      }
      e.items.forEach((i) => {
        const slot = `${key}:${i.key}`;
        if (i.run) owner[i.run] = slot;
        else cards.push({ key: slot, kind: "item", column: "backlog", state: e.approved ? i.state : "waiting", title: i.title, repo: repo.name, ri, epic: key, data: i, approved: e.approved, since: "" });
      });
    });
    const runs = Object.fromEntries(repo.runs.map((r) => [r.id, { key: owner[r.id] || `${ri}:${r.id}`, title: r.title }]));
    repo.runs.forEach((r) => cards.push({
      key: runs[r.id].key, kind: "run", column: r.column, state: r.state, title: r.title,
      repo: repo.name, ri, epic: r.epic ? `${ri}:${r.epic}` : null, data: r, since: r.since, created: r.created,
      ticket: r.ticket && r.ticket.key ? r.ticket : null,
      /* Predicted textual conflicts with other active runs, with the other run's card when it is on the board. */
      conflicts: (r.conflicts || []).map((x) => ({ ...x, files: x.files || [], key: (runs[x.with] || {}).key || null, title: (runs[x.with] || {}).title || x.with })),
    }));
  });
  return { cards, epics, errors, autopilot };
}

/* A card by key; a deep link may name a run as <ri>:<run id> even when its card is keyed by epic item. */
function findCard(cards, key) {
  const hit = cards.find((c) => c.key === key);
  if (hit || !key) return hit || null;
  const [ri, ...rest] = key.split(":"), id = rest.join(":");
  const runs = cards.filter((c) => c.kind === "run" && c.data.id === id);
  return runs.find((c) => String(c.ri) === ri) || runs[0] || null;
}

/* Per epic: what the switcher and the lane summaries show. Counted from the cards, so it matches the floor. */
function epicFacts(e, cards, now) {
  const mine = cards.filter((c) => c.epic === e.key);
  const last = mine.filter((c) => c.kind === "run").reduce((m, c) => Math.max(m, Date.parse(c.data.last_activity || c.since || "") || 0), 0);
  return {
    need: mine.filter(needsPerson).length,
    active: typeof e.active === "number" ? e.active : e.items.filter((i) => i.state === "active" || i.state === "pr_open").length,
    last: last || 0, idle: last ? ago(new Date(last).toISOString(), now) : "",
  };
}

function stats(cards, now) {
  const runs = cards.filter((c) => c.kind === "run").map((c) => c.data);
  const reviewed = runs.filter((r) => Object.keys(r.reviews || {}).length || r.rework.fix || r.merged_at);
  const leads = runs.filter((r) => r.merged_at).map((r) => Date.parse(r.merged_at) - Date.parse(r.created)).sort((a, b) => a - b);
  const mid = leads.length ? (leads[Math.floor((leads.length - 1) / 2)] + leads[Math.ceil((leads.length - 1) / 2)]) / 2 : null;
  return {
    need: cards.filter(needsPerson).length,
    working: cards.filter((c) => c.state === "working").length,
    flight: runs.filter((r) => !["done", "cancelled"].includes(r.state)).length,
    week: runs.filter((r) => r.merged_at && now - Date.parse(r.merged_at) < 7 * 864e5).length,
    first: reviewed.length ? Math.round((100 * reviewed.filter((r) => r.rework.fix === 0).length) / reviewed.length) : null,
    lead: mid,
  };
}

function ordered(list, column) {
  if (column === "done") return [...list].sort((a, b) => (b.since || "").localeCompare(a.since || ""));
  return [...list].sort((a, b) => rank(a) - rank(b) || (a.created || "").localeCompare(b.created || "") || a.key.localeCompare(b.key));
}

/* ---------------------------------------------------------------- small pieces */

const PATHS = {
  passed: "M4 7.9l2.5 2.5L11.2 5.3", overridden: "M4 7.9l2.5 2.5L11.2 5.3", failed: "M5 5l5.2 5.2M10.2 5L5 10.2",
  waiting: "M7.6 4.2v4.3M7.6 11v.2", skipped: "M5 7.6h5.2", running: "", pending: "",
  inherited: "M4 7.9l2.5 2.5L11.2 5.3",
};
const Mark = ({ state, by }) => html`<span class=${`mark ${by} ${state}`} aria-hidden="true">
  <svg viewBox="0 0 15 15"><path d=${PATHS[state]} /></svg></span>`;

const Icon = {
  search: html`<svg viewBox="0 0 20 20"><circle cx="9" cy="9" r="5.5"/><path d="M13.2 13.2L17 17"/></svg>`,
  bell: html`<svg viewBox="0 0 20 20"><path d="M5 14V9a5 5 0 0110 0v5l1.5 1.5h-13zM8 17.5a2 2 0 004 0"/></svg>`,
  sun: html`<svg viewBox="0 0 20 20"><circle cx="10" cy="10" r="3.6"/><path d="M10 2.5v1.8M10 15.7v1.8M2.5 10h1.8M15.7 10h1.8M4.7 4.7l1.3 1.3M14 14l1.3 1.3M4.7 15.3L6 14M14 6l1.3-1.3"/></svg>`,
  moon: html`<svg viewBox="0 0 20 20"><path d="M15.5 12.5A6.5 6.5 0 017.5 4.5a6.5 6.5 0 108 8z"/></svg>`,
  auto: html`<svg viewBox="0 0 20 20"><circle cx="10" cy="10" r="6.5"/><path d="M10 3.5v13a6.5 6.5 0 000-13z" fill="currentColor"/></svg>`,
  close: html`<svg viewBox="0 0 16 16"><path d="M4 4l8 8M12 4l-8 8"/></svg>`,
  layers: html`<svg viewBox="0 0 20 20"><path d="M10 3l7 4-7 4-7-4zM3 11l7 4 7-4"/></svg>`,
  tick: html`<svg viewBox="0 0 12 12"><path d="M2.5 6.2l2.2 2.2 4.8-4.9"/></svg>`,
  cross: html`<svg viewBox="0 0 12 12"><path d="M3.5 3.5l5 5M8.5 3.5l-5 5"/></svg>`,
};
const Brand = () => html`<span class="brand"><svg viewBox="0 0 26 26" aria-hidden="true">
    <rect x="1" y="11.5" width="24" height="3" rx="1.5" fill="var(--line-strong)"/>
    <circle cx="7.5" cy="13" r="4.6" fill="var(--run)"/>
    <rect x="15.3" y="9.3" width="7.4" height="7.4" rx="1.3" transform="rotate(45 19 13)" fill="var(--you)"/>
  </svg>karkhana</span>`;

const GROUPS = [["plan_review", "plan_approval"], ["ticket", "verify", "code", "security", "jvm"], ["merge"]];
function Track({ gates }) {
  const by = Object.fromEntries(gates.map((g) => [g.key, g]));
  let clear = true, first = true;
  const out = [];
  GROUPS.forEach((keys, gi) => {
    const present = keys.filter((k) => by[k]);
    if (gi > 0 && present.length) out.push(html`<span class="sep" aria-hidden="true"></span>`);
    present.forEach((k, i) => {
      const g = by[k], lit = clear && !first && i > 0;
      first = false;
      clear = clear && ["passed", "skipped", "overridden", "inherited"].includes(g.state);
      const text = `${g.label}: ${GATE[g.state]}`;
      out.push(html`<span class=${`step ${lit ? "lit" : ""} ${i === 0 ? "lead" : ""}`} title=${text}><${Mark} state=${g.state} by=${g.by} /><span class="sr">${text}</span></span>`);
    });
  });
  return html`<div class="track">${out}</div>`;
}

const Size = ({ d }) => d && (d.added || d.removed)
  ? html`<span class="size" title=${`${d.files} files, ${d.commits} commits`}><span class="add">+${d.added}</span> <span class="del">−${d.removed}</span></span>` : null;

const TicketChip = ({ t }) => t && t.key
  ? (httpUrl(t.url) ? html`<a class="chip ticket" href=${t.url} target="_blank" rel="noopener noreferrer" onClick=${(e) => e.stopPropagation()}>${t.key}</a>`
    : html`<span class="chip ticket">${t.key}</span>`) : null;

/* A run's route: the quick lane, or the full lane (also when an old snapshot has no lane). */
const routeOf = (r) => (r && r.lane === "quick" ? "quick" : "full");
function RouteChip({ r }) {
  const quick = routeOf(r) === "quick";
  return html`<span class=${`chip route ${quick ? "quick" : "full"}`} title=${quick ? "Quick lane" : "Full lane"}>${quick ? "Quick" : "Full"}</span>`;
}

function ParentChip({ id, short, onOpen }) {
  if (!id) return null;
  const title = `Follow-up of ${id}`, text = short ? "Follow-up" : title;
  return onOpen
    ? html`<button type="button" class="chip parent" title=${title} onClick=${(e) => { e.stopPropagation(); onOpen(); }}>${text}</button>`
    : html`<span class="chip parent" title=${title}>${text}</span>`;
}

function segments(timeline, now) {
  return (timeline || []).map((s) => ({ ...s, ms: Math.max(0, (s.end ? Date.parse(s.end) : now) - Date.parse(s.start)) }));
}
function Ribbon({ timeline, now, big }) {
  const segs = segments(timeline, now);
  if (!segs.length) return null;
  return html`<div class=${`ribbon ${big ? "big" : ""}`} role="img" aria-label=${segs.map((s) => `${COLUMN_NAME[s.column]} ${span(s.ms)}`).join(", ")}>
    ${segs.map((s) => html`<i class=${!s.end && s.column !== "done" ? "now" : ""} style=${{ "--c": `var(--c-${s.column})`, flex: `${Math.max(s.ms, 1)} 1 0` }} title=${`${COLUMN_NAME[s.column]}: ${span(s.ms)}`}></i>`)}
  </div>`;
}
/* ---------------------------------------------------------------- spend: agent tokens and time */

function fmtTokens(n) {
  if (n === null || n === undefined) return "not recorded";
  const one = (x) => x.toFixed(1).replace(/\.0$/, "");
  if (n < 1000) return String(n);
  if (n < 99950) return `${one(n / 1e3)}k`;
  if (n < 999500) return `${Math.round(n / 1e3)}k`;
  if (n < 99950000) return `${one(n / 1e6)}M`;
  return `${Math.round(n / 1e6)}M`;
}
/* The headline figure. With prompt caching most input is cached, so cache read and write are shown apart. */
const tokensOf = (t) => (t === null || t === undefined ? null : (t.input || 0) + (t.output || 0));
const spentOf = (c) => { const t = tokensOf((c.data.spend || {}).tokens); return t === null ? -1 : t; };
/* Elapsed is computed here, not on the server, so the server's state only changes when files change. */
const spendElapsed = (sp, now) => (sp.started ? Math.max(0, (sp.ended ? Date.parse(sp.ended) : now) - Date.parse(sp.started)) : null);

function SpendChip({ spend, now, wide }) {
  const sp = spend || {};
  const t = sp.tokens || {}, total = tokensOf(sp.tokens), agents = (sp.agent_seconds || 0) * 1000;
  const elapsed = spendElapsed(sp, now);
  const tip = `Agent tokens (input + output) ${fmtTokens(total)}. Cache read ${fmtTokens(t.cache_read)}, cache write ${fmtTokens(t.cache_write)}. `
    + (agents ? `Agent time ${span(agents)} of ${elapsed === null ? "unknown" : span(elapsed)} elapsed.` : "No agent time.");
  if (wide) {
    return html`<div class="spend wide" title=${tip}>
      <div class=${total === null ? "none" : ""}>${total === null ? "not recorded" : `${fmtTokens(total)} tok`}</div>
      <div class="sub">${[agents ? `${span(agents)} agents` : null, elapsed === null ? null : `${span(elapsed)} elapsed`].filter(Boolean).join(", ")}</div></div>`;
  }
  if (total === null && !agents) return null;
  return html`<span class="spend" title=${tip}>${[total === null ? null : `${fmtTokens(total)} tok`, agents ? span(agents) : null].filter(Boolean).join(" · ")}</span>`;
}

function SpendStrip({ spend, timeline, now }) {
  const sp = spend || {};
  const elapsed = spendElapsed(sp, now);
  const people = segments(timeline, now).filter((s) => s.column !== "done" && HUMAN.has(s.column)).reduce((n, s) => n + s.ms, 0);
  return html`<p class="split">
    ${elapsed !== null && html`<span>Elapsed <b>${span(elapsed)}</b></span>`}
    <span><i style=${{ "--c": "var(--c-build)" }}></i>Agent time <b>${span((sp.agent_seconds || 0) * 1000)}</b></span>
    <span><i style=${{ "--c": "var(--c-approval)" }}></i>Waiting on people <b>${span(people)}</b></span>
    <span title="Input plus output tokens of the factory's agents">Agent tokens <b>${fmtTokens(tokensOf(sp.tokens))}</b></span>
  </p>`;
}

function SpendTable({ spend, run }) {
  const sp = spend || {};
  const roles = sp.roles || [], total = sp.tokens || null, byModel = sp.by_model || [];
  const modelName = (r) => r.model || ((run && modelOf(run, r.role)) || {}).name || "–";
  const cache = (t, k) => fmtTokens(t ? t[k] : null);
  const time = (known, seconds) => (known ? span(seconds * 1000) : "not recorded");
  const runs = roles.reduce((n, r) => n + (r.runs || 0), 0);
  return html`
    ${roles.length === 0 && html`<p class="empty">No agent has started yet.</p>`}
    <table class="spend-table">
      <thead><tr><th>Stage</th><th>Agent</th><th>Model</th><th class="n">Runs</th><th class="n">Time</th><th class="n">Tokens (in+out)</th><th class="n">Cache read</th><th class="n">Cache write</th></tr></thead>
      <tbody>${roles.map((r) => html`<tr key=${r.role}>
        <td>${COLUMN_NAME[r.stage] || "Other"}</td><td>${cap(agentName(r.role))}</td><td class="model">${modelName(r)}</td><td class="n">${r.runs || 0}</td>
        <td class="n">${time(r.runs, r.seconds || 0)}</td><td class="n">${fmtTokens(tokensOf(r.tokens))}</td>
        <td class="n">${cache(r.tokens, "cache_read")}</td><td class="n">${cache(r.tokens, "cache_write")}</td></tr>`)}</tbody>
      <tfoot><tr><th colspan="3">Total</th><td class="n">${runs}</td><td class="n">${time(runs, sp.agent_seconds || 0)}</td>
        <td class="n">${fmtTokens(tokensOf(total))}</td><td class="n">${cache(total, "cache_read")}</td><td class="n">${cache(total, "cache_write")}</td></tr></tfoot>
    </table>
    <p class="hint spend-note">Agent tokens only; the orchestrator session is not counted. Input excludes cached input, shown separately.
      Total time counts agents that worked at the same time once.</p>
    ${total && total.partial && html`<p class="hint spend-note">A transcript was cut short while it was read, so these figures are low.</p>`}
    ${byModel.length > 0 && html`<h4 class="spend-sub">By model</h4>
      <table class="spend-table">
        <thead><tr><th>Model</th><th class="n">Tokens (in+out)</th><th class="n">Input</th><th class="n">Output</th><th class="n">Cache read</th><th class="n">Cache write</th></tr></thead>
        <tbody>${byModel.map((m) => html`<tr key=${m.model || "unknown"}>
          <td class="model">${m.model || "Not recorded"}</td><td class="n">${fmtTokens(tokensOf(m))}</td><td class="n">${fmtTokens(m.input)}</td>
          <td class="n">${fmtTokens(m.output)}</td><td class="n">${fmtTokens(m.cache_read)}</td><td class="n">${fmtTokens(m.cache_write)}</td></tr>`)}</tbody>
      </table>`}`;
}

/* ---------------------------------------------------------------- the line */

function Line({ cards, columns, open, loose }) {
  const moving = cards.some((c) => c.state === "working");
  return html`<div class=${`line grid ${moving ? "moving" : ""} ${loose ? "loose" : ""}`}>
    <div class="belt" aria-hidden="true"></div>
    ${columns.map((col) => {
      const list = ordered(cards.filter((c) => c.column === col.id), col.id);
      const need = list.some((c) => c.state === "you"), stuck = list.some((c) => c.state === "stuck");
      const cls = ["station", col.id, list.length ? "has" : "empty", need ? "need" : stuck ? "stuck" : "",
        list.some((c) => c.state === "working") ? "busy" : ""].join(" ");
      const shown = list.slice(0, 9);
      return html`<div class=${cls}>
        <div class="tokens">
          ${shown.map((c) => html`<button type="button" class=${`token ${c.state}`} data-key=${`t:${c.key}`} data-col=${col.id}
              title=${tokenTip(c)} aria-label=${`${c.title}, ${STATE[c.state] || c.state}`}
              onClick=${() => open({ type: "card", key: c.key })}></button>`)}
          ${list.length > shown.length && html`<span class="over">+${list.length - shown.length}</span>`}
        </div>
        <span class=${`node ${col.node}`} aria-hidden="true"></span>
        <div class="label"><h2>${col.name}</h2><span class="count">${list.length}</span></div>
      </div>`;
    })}
  </div>`;
}

/* ---------------------------------------------------------------- cards and floor */

/* The station token's tooltip: the run, its state, and who is working on it on which model. */
function tokenTip(c) {
  const base = `${c.title} (${STATE[c.state] || c.state})`;
  if (c.kind !== "run" || c.state !== "working") return base;
  const who = (c.data.active_agents || []).map((a) => {
    const m = modelOf(c.data, a);
    return roleTag(c.data, a) + (m && m.note ? ` (${m.note})` : "");
  });
  return who.length ? `${base}\n${who.join("\n")}` : base;
}

const verifyQueued = (r) => Boolean(r.verifying && r.verifying.queued);
function liveLine(r, now) {
  if (verifyQueued(r)) return "Queued for verify";
  if (r.verifying) return `Running ${r.verifying.cmd}`;
  if (r.state !== "working") return null;
  const active = r.active_agents || [];
  if (active.length > 1) return `${active.map((a) => roleTag(r, a)).join(", ")} working`;
  if (r.doing && now - Date.parse(r.doing.ts) < 120000) return `${roleTag(r, r.doing.who)}: ${r.doing.text}`;
  if (active.length) return `${roleTag(r, active[0])} working`;
  return "Working";
}

/* "Conflicts with <run>": predicted by git merge-tree against the other active runs. Read-only. */
function ConflictChip({ list, open }) {
  if (!list || !list.length) return null;
  const first = list[0], more = list.length - 1;
  const tip = list.map((x) => `Conflicts with ${x.title} in ${x.files.join(", ") || "some files"}`).join("\n");
  const text = `Conflicts with ${first.title}${more ? ` +${more}` : ""}`;
  return open && first.key
    ? html`<button type="button" class="chip conflict" title=${tip} onClick=${(e) => { e.stopPropagation(); open({ type: "card", key: first.key }); }}>${text}</button>`
    : html`<span class="chip conflict" title=${tip}>${text}</span>`;
}

function OpenPlan({ c, review, small = true }) {
  return html`<button type="button" class=${`btn ${small ? "small" : ""} plan-btn`} title="Open the plan review page"
    onClick=${(e) => { e.stopPropagation(); review(c.key); }}>Open plan</button>`;
}

function Card({ c, now, open, review, multi, epicTitle }) {
  const r = c.data;
  const go = () => open({ type: "card", key: c.key });
  const key = (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); go(); } };
  const tags = [multi ? c.repo : null, epicTitle].filter(Boolean);
  const quickItem = c.kind === "item" && r.lane === "quick";
  const conflicts = c.kind === "run" && c.column !== "done" ? c.conflicts || [] : [];
  const head = html`<div class="top"><span class=${`state ${c.state}`}>${STATE[c.state] || c.state}</span>${c.ticket && html`<${TicketChip} t=${c.ticket} />`}</div>`;
  let inner;
  if (c.kind === "epic") {
    inner = html`<p class="why">Epic plan with ${r.items.length} items</p><p class="ask">Approve the epic plan</p>
      <div class="copy"><${Copy} text=${r.approval_command} /></div>`;
  } else if (c.kind === "item") {
    const by = (r.blocked_by || []).join(", ");
    const why = !c.approved ? "Waits for the epic plan to be approved"
      : r.state === "waiting" ? `Starts after ${by} merges`
      : r.state === "held" ? ((r.held_on || []).length ? `Waits for ${by}: both change ${r.held_on.join(", ")}` : `Shares files with ${by}`)
      : "Can start now";
    inner = html`<p class="why">${why}</p>`;
  } else if (c.column === "done") {
    inner = html`<div class="foot"><${Size} d=${r.diffstat} /><${SpendChip} spend=${r.spend} now=${now} /><span class="age">${r.merged_at ? clock(r.merged_at) : STAGE[r.stage]}</span></div>`;
  } else {
    const live = liveLine(r, now), rework = r.rework.plan + r.rework.fix;
    inner = html`
      <${Track} gates=${r.gates} />
      ${needsPerson(c) && html`<p class="ask">${ASK[r.stage] || "Waiting for you"}</p>`}
      ${needsPerson(c) && r.next.approval_command && html`<div class="copy"><${Copy} text=${r.next.approval_command} /></div>`}
      ${review && atPlanGate(c) && html`<div class="card-actions"><${OpenPlan} c=${c} review=${review} /></div>`}
      ${live && html`<p class=${`live ${verifyQueued(r) ? "queued" : ""}`} title=${live}><span>${live}</span></p>`}
      ${r.state === "idle" && html`<p class="idle-note">No activity for ${ago(r.last_activity, now)}</p>`}
      ${r.state === "queued" && html`<p class="idle-note">Waiting for a session to start</p>`}
      <div class="foot"><${Size} d=${r.diffstat} /><${SpendChip} spend=${r.spend} now=${now} />${rework > 0 && html`<span class="rework">Sent back ${rework === 1 ? "once" : `${rework}×`}</span>`}
        ${c.since && html`<span class="age" title="Time in this step">${ago(c.since, now)}</span>`}</div>`;
  }
  return html`<article class=${`card ${c.state} ${c.kind}`} data-key=${c.key} data-col=${c.column} tabindex="0" role="button"
      aria-label=${`${c.title}. ${STATE[c.state] || c.state}`} onClick=${go} onKeyDown=${key}>
    ${c.column !== "done" || c.kind !== "run" ? head : null}
    <h4>${c.title}</h4>
    ${(c.kind === "run" || quickItem || tags.length > 0) && html`<p class="chips">${c.kind === "run" && html`<${RouteChip} r=${r} /><${ParentChip} id=${r.follow_up} short=${true} />`}${quickItem && html`<${RouteChip} r=${r} />`}${tags.map((t) => html`<span class="chip">${t}</span>`)}</p>`}
    ${conflicts.length > 0 && html`<p class="chips"><${ConflictChip} list=${conflicts} open=${open} /></p>`}
    ${inner}
  </article>`;
}

function useFlip(ref, signature) {
  const seen = useRef(new Map());
  useLayoutEffect(() => {
    const root = ref.current;
    if (!root) return;
    const still = matchMedia("(prefers-reduced-motion: reduce)").matches, next = new Map();
    root.querySelectorAll("[data-key]").forEach((el) => {
      let x = 0, y = 0;
      for (let n = el; n && n !== root; n = n.offsetParent) { x += n.offsetLeft; y += n.offsetTop; }
      const pos = { x, y, col: el.dataset.col }, old = seen.current.get(el.dataset.key);
      next.set(el.dataset.key, pos);
      if (!old || still || (old.x === x && old.y === y)) return;
      const moved = old.col !== pos.col;
      el.animate([{ transform: `translate(${old.x - x}px, ${old.y - y}px)` }, { transform: "none" }],
        { duration: moved ? 900 : 280, easing: "cubic-bezier(.3,.7,.2,1)" });
      if (moved && el.classList.contains("card")) { el.classList.add("arrived"); setTimeout(() => el.classList.remove("arrived"), 2300); }
    });
    seen.current = next;
  }, [signature]);
}

/* Collapsed lanes and pinned epics: sets of ids kept in prefs per repository path. */
function usePrefSets(prefix) {
  const [, bump] = useState(0);
  const cache = useRef({});
  const get = (path) => {
    if (!cache.current[path]) {
      let list = [];
      try { list = JSON.parse(prefs.get(prefix + path, "[]")); } catch { /* an old or hand-edited value */ }
      cache.current[path] = new Set(Array.isArray(list) ? list : []);
    }
    return cache.current[path];
  };
  return {
    has: (path, id) => get(path).has(id),
    set(changes) {   // [[path, id, on], ...]
      const touched = new Set();
      changes.forEach(([path, id, on]) => { if (on) get(path).add(id); else get(path).delete(id); touched.add(path); });
      touched.forEach((path) => prefs.set(prefix + path, JSON.stringify([...get(path)])));
      bump((n) => n + 1);
    },
  };
}

const Caret = html`<svg viewBox="0 0 12 12" aria-hidden="true"><path d="M4.5 2.5L8 6l-3.5 3.5"/></svg>`;
const Strip = ({ items }) => html`<span class="segments" aria-hidden="true">${items.map((i) => html`<span class=${`seg ${i.needs_human ? "you" : i.state}`} title=${`${i.title}: ${i.state.replace("_", " ")}`}></span>`)}</span>`;
const NeedBadge = ({ n }) => (n > 0 ? html`<span class="need-badge" title=${`${n} ${n === 1 ? "card needs" : "cards need"} you`}>${n} ${n === 1 ? "needs" : "need"} you</span>` : null);

/* One line per lane: progress, active items, autopilot, who needs you, and (folded) a strip per item. */
function LaneSummary({ lane, folded, cards, now }) {
  const e = lane.epic, need = lane.cards.filter(needsPerson).length;
  const active = e ? epicFacts(e, cards, now).active : lane.cards.filter((c) => c.kind === "run" && !["done", "cancelled"].includes(c.state)).length;
  return html`<span class="lane-sum">
    ${e ? (e.approved ? html`<span><b>${e.merged}</b>/${e.total} merged</span>` : html`<span>Plan waiting</span>`)
      : html`<span>${lane.cards.length} ${lane.cards.length === 1 ? "run" : "runs"}</span>`}
    ${active > 0 && html`<span>${active} active</span>`}
    ${e && e.autopilot && html`<span class="auto" title="Autopilot starts and resumes this epic's items">Autopilot</span>`}
    ${folded && e && e.items.length > 0 && html`<${Strip} items=${e.items} />`}
    <${NeedBadge} n=${need} />
  </span>`;
}

function Floor({ cards, all, epics, group, now, open, review, multi, columns, lanesPref, focused, clearFocus }) {
  const ref = useRef(null);
  const [allDone, setAllDone] = useState(false);
  const title = Object.fromEntries(epics.map((e) => [e.key, e.title]));
  const lanes = group === "epic"
    ? [...epics.map((e) => ({ id: e.key, name: e.title, epic: e, path: e.path, pid: e.id, cards: cards.filter((c) => c.epic === e.key) })),
       { id: "other", name: "Not part of an epic", path: "*", pid: "other", cards: cards.filter((c) => !c.epic || !title[c.epic]) }].filter((l) => l.cards.length)
    : [{ id: "all", name: null, cards }];
  const folded = (l) => group === "epic" && lanesPref.has(l.path, l.pid);
  const fold = (list, on) => lanesPref.set(list.map((l) => [l.path, l.pid, typeof on === "function" ? on(l) : on]));
  const toggle = (lane, e) => { const on = !folded(lane); fold(e.altKey ? lanes : [lane], on); };
  const anyFolded = lanes.some(folded);
  useFlip(ref, cards.map((c) => `${c.key}=${c.column}${c.state}`).join("|") + group + columns.length + lanes.map((l) => (folded(l) ? l.id : "")).join(","));
  return html`<main class="stage-area" tabindex="-1">
    <div class="floor" ref=${ref} style=${{ "--columns": template(columns) }}>
      <${Line} cards=${cards} columns=${columns} open=${open} />
      ${(focused || (group === "epic" && lanes.length > 1)) && html`<div class="lane-tools">
        ${focused && html`<span>Showing <b>${focused.title}</b> only</span><button type="button" class="link" onClick=${clearFocus}>Show all epics</button>`}
        ${group === "epic" && lanes.length > 1 && html`
          <button type="button" class="link" disabled=${!anyFolded} onClick=${() => fold(lanes, false)}>Expand all</button>
          <button type="button" class="link" disabled=${lanes.every(folded)} onClick=${() => fold(lanes, true)}>Collapse all</button>
          <span class="hint">Alt+click a caret to fold or unfold every lane</span>`}
      </div>`}
      ${lanes.map((lane) => {
        const shut = folded(lane);
        return html`<section class="lane" key=${lane.id} data-folded=${shut ? "true" : "false"}>
        ${lane.name && html`<header class="lane-head">
          ${group === "epic" && html`<button type="button" class="caret" aria-expanded=${!shut} aria-controls=${`lane-${lane.id}`}
            aria-label=${`${shut ? "Expand" : "Collapse"} ${lane.name}`} title=${`${shut ? "Expand" : "Collapse"} (Alt+click: every lane)`}
            onClick=${(e) => toggle(lane, e)}>${Caret}</button>`}
          <h3>${lane.name}</h3>
          <${LaneSummary} lane=${lane} folded=${shut} cards=${all} now=${now} />
          ${lane.epic && html`<span class="lane-actions">
            ${lanes.length > 1 && html`<button type="button" class="link" title="Collapse every other lane" onClick=${() => fold(lanes, (l) => l !== lane)}>Focus this epic</button>`}
            <button type="button" class="link" onClick=${() => open({ type: "epic", key: lane.id })}>Details</button>
          </span>`}
        </header>`}
        ${!shut && html`<div class="grid" id=${`lane-${lane.id}`}>${columns.map((col) => {
          const list = ordered(lane.cards.filter((c) => c.column === col.id), col.id);
          const shown = col.id === "done" && !allDone ? list.slice(0, 8) : list;
          return html`<div class=${`cell ${col.id}`} key=${col.id}>
            ${shown.map((c) => html`<${Card} key=${c.key} c=${c} now=${now} open=${open} review=${review} multi=${multi} epicTitle=${group === "epic" || focused ? null : title[c.epic]} />`)}
            ${col.id === "approval" && list.length === 0 && lane.id === "all" && html`<p class="none">No plans waiting</p>`}
            ${list.length > shown.length && html`<button type="button" class="more" onClick=${() => setAllDone(true)}>Show ${list.length - shown.length} more</button>`}
          </div>`;
        })}</div>`}
      </section>`;
      })}
    </div>
  </main>`;
}
const template = (columns) => columns.map((c) => (c.id === "backlog" || c.id === "done" ? "minmax(168px, .8fr)" : "minmax(208px, 1fr)")).join(" ");

/* ---------------------------------------------------------------- runs view */

const SORTS = {
  attention: ["Needs attention", (a, b) => rank(a) - rank(b) || (b.created || "").localeCompare(a.created || "")],
  newest: ["Newest", (a, b) => (b.created || "").localeCompare(a.created || "")],
  stuck: ["Longest in step", (a, b) => (a.since || "").localeCompare(b.since || "")],
  size: ["Largest change", (a, b) => sizeOf(b) - sizeOf(a)],
  spent: ["Most tokens", (a, b) => spentOf(b) - spentOf(a)],
};
const sizeOf = (c) => (c.data.diffstat ? c.data.diffstat.added + c.data.diffstat.removed : 0);

function Runs({ cards, now, open, columns, multi }) {
  const [sort, setSort] = useState(prefs.get("sort", "attention"));
  useEffect(() => prefs.set("sort", sort), [sort]);
  const rows = cards.filter((c) => c.kind === "run").sort((SORTS[sort] || SORTS.attention)[1]);
  const head = (id, label) => html`<button type="button" aria-sort=${sort === id ? "descending" : null} onClick=${() => setSort(id)}>${label}</button>`;
  return html`<main class="stage-area" tabindex="-1">
    <div class="floor" style=${{ "--columns": template(columns) }}>
      <${Line} cards=${cards} columns=${columns} open=${open} loose=${true} />
      <div class="runs"><table>
        <thead><tr>
          <th>${head("attention", "Run")}</th><th>Where</th><th>Time in each stage</th><th>Gates</th>
          <th>${head("size", "Size")}</th><th>${head("spent", "Spent")}</th><th>${head("stuck", "In step")}</th><th>${head("newest", "Started")}</th>
        </tr></thead>
        <tbody>${rows.map((c) => {
          const r = c.data;
          return html`<tr key=${c.key} class=${`row ${c.state}`} tabindex="0" onClick=${() => open({ type: "card", key: c.key })}
              onKeyDown=${(e) => e.key === "Enter" && open({ type: "card", key: c.key })}>
            <td><div class="title">${c.title}</div><div class="sub"><span>${r.id}</span><${RouteChip} r=${r} /><${ParentChip} id=${r.follow_up} short=${true} />${c.ticket && html`<${TicketChip} t=${c.ticket} />`}${multi && html`<span>${c.repo}</span>`}</div></td>
            <td><span class=${`state ${c.state}`}>${STATE[c.state]}</span><div class="sub">${STAGE[r.stage] || r.stage}</div></td>
            <td><${Ribbon} timeline=${r.timeline} now=${now} /></td>
            <td>${r.column !== "done" && html`<${Track} gates=${r.gates} />`}</td>
            <td><${Size} d=${r.diffstat} /></td>
            <td><${SpendChip} spend=${r.spend} now=${now} wide=${true} /></td>
            <td class="when">${c.column === "done" ? "" : ago(c.since, now)}</td>
            <td class="when" title=${clock(c.created)}>${ago(c.created, now)} ago</td>
          </tr>`;
        })}</tbody>
      </table>
      ${rows.length === 0 && html`<p class="calm-state">No runs yet.</p>`}</div>
    </div>
  </main>`;
}

/* ---------------------------------------------------------------- inbox */

function Decision({ c, now, open, review }) {
  const r = c.data, n = c.kind === "run" ? r.next : null;
  const what = c.kind === "epic" ? "Approve the epic plan" : ASK[r.stage] || "Waiting for you";
  const command = c.kind === "epic" ? r.approval_command : n.approval_command;
  const pr = c.kind === "run" && r.pr ? httpUrl(r.pr.url) : null;
  return html`<article class=${`decision ${c.state}`}>
    <header>
      <span class="glyph" aria-hidden="true"><span></span></span>
      <div style=${{ flex: 1, minWidth: 0 }}>
        <p class="what">${what}</p>
        <h3>${c.title}</h3>
        <p class="chips">${c.ticket && html`<${TicketChip} t=${c.ticket} />`}${pr && html`<a class="chip pr" href=${pr} target="_blank" rel="noopener noreferrer">Pull request</a>`}
          ${c.since && html`<span class="chip">Waiting ${ago(c.since, now)}</span>`}</p>
      </div>
      <span class="actions">
        ${review && atPlanGate(c) && html`<${OpenPlan} c=${c} review=${review} />`}
        <button type="button" class="btn small" onClick=${() => open({ type: c.kind === "epic" ? "epic" : "card", key: c.key })}>Details</button>
      </span>
    </header>
    <div class="body">
      ${c.kind === "epic" ? html`<p>${r.items.length} items, ${r.items.filter((i) => !i.depends_on.length).length} can start in parallel.</p>`
        : html`<p>${cap(n.why)}.</p>`}
      ${n && n.questions && html`<${Questions} list=${n.questions} />`}
      ${n && n.acceptance_criteria && html`<div><h4>Acceptance criteria</h4><ul>${n.acceptance_criteria.map((a) => html`<li>${a}</li>`)}</ul></div>`}
      ${n && n.findings && n.findings.length > 0 && html`<${Findings} list=${n.findings.slice(0, 4)} />`}
    </div>
    <footer>
      ${command ? html`<div class="grow"><${Copy} text=${command} label="Copy command" /></div>
          <span class="hint">Type it in this run's Claude session.</span>`
        : html`<span class="hint grow">Answer in this run's Claude session; the factory records your words verbatim.</span>`}
    </footer>
  </article>`;
}

function Inbox({ cards, columns, now, open, review }) {
  const list = ordered(cards.filter(needsPerson), "inbox");
  return html`<main class="stage-area" tabindex="-1">
    <div class="line-wrap" style=${{ "--columns": template(columns) }}>
      <${Line} cards=${cards} columns=${columns} open=${open} loose=${true} />
    </div>
    <div class="inbox">
      ${list.length === 0 ? html`<div class="calm-state">
          <svg viewBox="0 0 64 64" aria-hidden="true"><rect x="4" y="30" width="56" height="5" rx="2.5" fill="var(--line)"/>
            <circle cx="20" cy="32.5" r="8" fill="var(--pass)"/><rect x="37" y="25.5" width="14" height="14" rx="2" transform="rotate(45 44 32.5)" fill="var(--line-strong)"/></svg>
          <h2>Nothing needs you</h2><p>The factories are running on their own. Decisions show up here the moment they need you.</p></div>`
        : html`<h2>${list.length} ${list.length === 1 ? "decision waits" : "decisions wait"} for you</h2>
          <p>Oldest first within each kind. Every command only works for the version you are looking at.</p>
          ${list.map((c) => html`<${Decision} key=${c.key} c=${c} now=${now} open=${open} review=${review} />`)}`}
    </div>
  </main>`;
}

/* ---------------------------------------------------------------- drawer */

const Feed = ({ items, now, open }) => items.length === 0
  ? html`<p class="empty">Nothing has happened yet.</p>`
  : html`<ol class="feed">${[...items].reverse().map((e) => html`<li class=${e.tone}>
      <time title=${clock(e.ts)}>${ago(e.ts, now)}</time>
      <span>${e.card && html`<button type="button" class="who" onClick=${() => open({ type: "card", key: e.card })}>${e.title}</button>`}${e.text}</span>
    </li>`)}</ol>`;

function Documents({ card, doc, setDoc }) {
  const r = card.data;
  const names = [...r.artifacts.filter((n) => /\.(md|json)$/.test(n) && !INTERNAL.test(n)), ...(r.verify ? ["verify-log"] : [])]
    .sort((a, b) => ((DOC_ORDER.indexOf(a) + 1 || 99) - (DOC_ORDER.indexOf(b) + 1 || 99)) || a.localeCompare(b));
  const first = ["spec.md", "discovery.md", "intake.md"].find((n) => names.includes(n)) || names[0];
  const [name, setName] = useState(doc && names.includes(doc) ? doc : first);
  const [text, setText] = useState("Loading");
  const chosen = names.includes(name) ? name : first;
  useEffect(() => { if (chosen && setDoc) setDoc(chosen); }, [chosen]);
  useEffect(() => {
    if (!chosen) return undefined;
    let live = true;
    const replay = window.FACTORY_REPLAY;
    if (replay) setText(replay.artifacts[`${r.id}/${chosen}`] || "Not included in this preview.");
    else fetch(`/api/artifact?repo=${card.ri}&run=${encodeURIComponent(r.id)}&name=${encodeURIComponent(chosen)}`)
      .then((x) => x.text()).then((t) => live && setText(t))
      .catch(() => live && setText("Could not load this document. Check that the dashboard is still running."));
    return () => { live = false; };
  }, [chosen, r.id, r.last_activity]);
  if (!chosen) return html`<p class="empty">No documents yet. The first one appears when discovery finishes.</p>`;
  const label = (n) => DOC_NAME[n] || n.replace(/^spec\.v(\d+)\.md$/, "Spec, version $1");
  return html`<div class="docs">
    <nav aria-label="Documents">${names.map((n) => html`<button type="button" aria-current=${n === chosen} onClick=${() => setName(n)}>${label(n)}</button>`)}</nav>
    ${chosen.endsWith(".md") ? html`<${Markdown} text=${text} />` : html`<pre>${text}</pre>`}
  </div>`;
}

function Callout({ r }) {
  const n = r.next;
  return html`<section class=${`callout ${r.state}`}>
    <h4>${ASK[r.stage] || "Waiting for you"}</h4>
    <p>${cap(n.why)}.</p>
    ${n.questions && html`<${Questions} list=${n.questions} /><p class="hint">Answer in this run's Claude session.</p>`}
    ${n.findings && n.findings.length > 0 && html`<${Findings} list=${n.findings} />`}
    ${n.approval_command && html`<${Copy} text=${n.approval_command} label="Copy command" />
      <p class="hint">Type it in this run's Claude session. To change course instead, reply there with what you want.</p>`}
  </section>`;
}

/* After a sibling merged: what the refresh step did with the latest base. */
function refreshText(f) {
  const files = f.files || [];
  if (f.state === "conflict") return `Conflicts with the base in ${files.join(", ") || "some files"}. The builder resolves them, then checks and review run again.`;
  if (f.state === "carried") return "Merged the latest base. The change itself is the same, so the reviews carried over and only the checks run again.";
  return "Merged the latest base cleanly. Checks and review run again on the new commit.";
}

function Agents({ r }) {
  const roles = Object.keys(r.models || {});
  if (!roles.length) return null;
  const active = r.active_agents || [];
  return html`<h4>Agents</h4><ul class="models">${roles.map((role) => {
    const m = modelOf(r, role), on = active.includes(role);
    return html`<li class=${on ? "on" : ""}>
      <span class="who">${cap(agentName(role))}</span>
      <span class="model" title=${m.note || ""}>${m.name || "model not known yet"}${m.effort && html`<span class="effort"> · ${m.effort}</span>`}</span>
      ${m.note && html`<span class="hint">${m.note}</span>`}${on && html`<span class="now">Working</span>`}</li>`;
  })}</ul>`;
}

const CRIT_ICON = { met: Icon.tick, unmet: Icon.cross, untested: Icon.cross };
function RunDrawer({ card, cards, now, open, doc, setDoc }) {
  const r = card.data;
  const [tab, setTabState] = useState(doc ? "documents" : "progress");
  const setTab = (id) => { setTabState(id); if (id !== "documents") setDoc(null); };
  const queued = verifyQueued(r), conflicts = card.conflicts || [];
  const reviews = Object.entries(r.reviews || {});
  const planFindings = r.plan_review ? r.plan_review.findings : [];
  const reviewerReasons = r.triage ? [...(r.triage.security_reasons || []), ...r.triage.jvm_reasons] : [];
  const count = reviews.reduce((n, [, v]) => n + v.findings.length, 0) + planFindings.length;
  const tabs = [["progress", "Progress"], ["activity", "Activity"], ["findings", "Findings", count], ["spend", "Spend"], ["documents", "Documents"], ["details", "Details"]];
  return html`
    ${r.next.needs_human && html`<${Callout} r=${r} />`}
    <div><${Ribbon} timeline=${r.timeline} now=${now} big=${true} /><${SpendStrip} spend=${r.spend} timeline=${r.timeline} now=${now} /></div>
    <div class="tabs" role="tablist">${tabs.map(([id, name, n]) => html`<button type="button" role="tab" aria-selected=${tab === id} onClick=${() => setTab(id)}>${name}${n ? html`<b>${n}</b>` : ""}</button>`)}</div>
    ${tab === "progress" && html`
      <ol class="gates">${r.gates.map((g) => {
        const wait = g.key === "verify" && queued;
        const note = wait ? `Queued for a verify slot${r.verifying.since ? ` for ${ago(r.verifying.since, now)}` : ""}; other runs are using ${r.verifying.slots ? `all ${r.verifying.slots}` : "every"} slot${r.verifying.slots === 1 ? "" : "s"}.` : g.note;
        return html`<li class=${g.state}>
        <${Mark} state=${g.state} by=${g.by} />
        <div><strong>${g.label}</strong><span class="verdict">${wait ? "Queued" : GATE[g.state]}${g.at ? `, ${clock(g.at)}` : ""}</span>${note && html`<p>${note}</p>`}</div>
      </li>`;
      })}</ol>
      ${r.refresh && html`<p class=${`refresh ${r.refresh.state}`}><strong>Latest base</strong> ${refreshText(r.refresh)}${r.refresh.ts ? html` <span class="hint">${clock(r.refresh.ts)}</span>` : ""}</p>`}
      ${conflicts.length > 0 && html`<h4>Predicted conflicts</h4><ul class="conflicts">${conflicts.map((x) => html`<li>
        <span>Conflicts with ${x.key ? html`<button type="button" class="who" onClick=${() => open({ type: "card", key: x.key })}>${x.title}</button>` : html`<code>${x.with}</code>`} if both merge</span>
        ${x.files.length > 0 && html`<div>${x.files.map((f) => html`<code>${f}</code> `)}</div>`}</li>`)}</ul>
        <p class="hint">Predicted with git merge-tree. Nothing is blocked; whichever merges second is refreshed onto the base.</p>`}
      <${Agents} r=${r} />
      ${r.criteria.length > 0 && html`<h4>Acceptance criteria</h4><ul class="criteria">${r.criteria.map((c) => html`<li class=${c.status || ""}>
        <span class="tick">${CRIT_ICON[c.status] || ""}</span>
        <div>${c.text}${c.evidence && html`<small>${c.status === "met" ? "Proved by" : "Reviewer"}: ${c.evidence}</small>`}${!c.status && html`<small>Not reviewed yet</small>`}</div></li>`)}</ul>`}`}
    ${tab === "activity" && html`<${Feed} items=${r.feed} now=${now} />`}
    ${tab === "findings" && (count === 0 ? html`<p class="empty">No findings on the current plan or commit.</p>` : html`
      ${planFindings.length > 0 && html`<h4>Latest plan review</h4><p class="hint">${r.plan_review.summary}</p><${Findings} list=${planFindings} />`}
      ${reviews.filter(([, v]) => v.findings.length).map(([who, v]) => html`<h4>${who === "jvm" ? "JVM" : who[0].toUpperCase() + who.slice(1)} review</h4><p class="hint">${v.summary}</p><${Findings} list=${v.findings} />`)}`)}
    ${tab === "spend" && html`<${SpendTable} spend=${r.spend} run=${r} />`}
    ${tab === "documents" && html`<${Documents} card=${card} doc=${doc} setDoc=${setDoc} />`}
    ${tab === "details" && html`<dl>
      <dt>Run</dt><dd><code>${r.id}</code></dd>
      <dt>Lane</dt><dd>${routeOf(r) === "quick" ? "Quick" : "Full"}</dd>
      ${r.follow_up && html`<dt>Follow-up of</dt><dd><code>${r.follow_up}</code></dd>`}
      <dt>Branch</dt><dd><code>${r.branch}</code></dd>
      <dt>Worktree</dt><dd><code>${r.worktree}</code></dd>
      ${r.diffstat && html`<dt>Change</dt><dd>${r.diffstat.files} files, +${r.diffstat.added} −${r.diffstat.removed}, ${r.diffstat.commits} commits</dd>`}
      ${r.triage && html`<dt>Reviewers</dt><dd>${r.triage.required.join(", ")}${reviewerReasons.length ? `: ${reviewerReasons.join("; ")}` : ""}</dd>`}
      ${r.triage && r.triage.outside_plan.length > 0 && html`<dt>Outside plan</dt><dd>${r.triage.outside_plan.map((f) => html`<code>${f}</code> `)}</dd>`}
      ${r.head && html`<dt>Head</dt><dd><code title=${r.head}>${r.head.slice(0, 12)}</code></dd>`}
      ${r.refresh && html`<dt>Latest base</dt><dd>${r.refresh.state === "conflict" ? "Conflicts" : r.refresh.state === "carried" ? "Merged, reviews carried over" : "Merged"}${r.refresh.upstream ? html`, <code>${r.refresh.upstream.slice(0, 12)}</code>` : ""}${r.refresh.ts ? `, ${clock(r.refresh.ts)}` : ""}</dd>`}
      ${r.spec_path && html`<dt>Spec</dt><dd><code>${r.spec_path}</code></dd>`}
      ${r.autopilot && html`<dt>Autopilot</dt><dd>On for this epic: it resumes this run when it stops</dd>`}
      <dt>Started</dt><dd>${clock(r.created)}</dd>
      ${r.ticket && r.ticket.error && html`<dt>Ticket</dt><dd>${r.ticket.error}</dd>`}
    </dl>`}`;
}

function EpicDrawer({ epic, open, focus }) {
  const auto = typeof epic.autopilot === "boolean";
  return html`
    ${epic.approval_command && html`<section class="callout you"><h4>Approve the epic plan</h4><p>Nothing is dispatched until you approve it.</p>
      <${Copy} text=${epic.approval_command} label="Copy command" /><p class="hint">Type it in a Claude session in this repository.</p></section>`}
    ${auto && html`<section class=${`autopilot-box ${epic.autopilot ? "on" : ""}`}>
      <h4><span class="dot" aria-hidden="true"></span>Autopilot ${epic.autopilot ? "on" : "off"}</h4>
      <p>${epic.autopilot
        ? `It starts ready items, up to ${epic.max_active || "the configured number"} at a time, and resumes runs that stopped. It never approves, merges or answers questions.`
        : "Items start when you dispatch them with /factory:epic. With autopilot on, the factory starts and resumes them by itself; it never approves or merges."}</p>
      <${Copy} text=${`factory epic autopilot ${epic.id} ${epic.autopilot ? "off" : "on"}`} label="Copy command" />
      <p class="hint">Run it in a terminal in this repository.</p>
    </section>`}
    ${focus && html`<p><button type="button" class="btn small" onClick=${() => { focus(epic.key); open(null); }}>Show only this epic on the floor</button></p>`}
    <h4>Items</h4>
    <ol class="items">${epic.items.map((i) => html`<li>
      <button type="button" onClick=${() => open({ type: "card", key: `${epic.key}:${i.key}` })}>${i.title}</button>
      <span class="verdict">${i.state.replace("_", " ")}${i.lane === "quick" ? ", quick lane" : ""}${i.depends_on.length ? `, after ${i.depends_on.join(", ")}` : ""}${i.state === "held" && (i.held_on || []).length ? `, both change ${i.held_on.join(", ")}` : ""}</span></li>`)}</ol>
    ${epic.contracts && html`<h4>Shared contracts</h4><${Markdown} text=${epic.contracts} />`}`;
}

function ItemDrawer({ card }) {
  const i = card.data;
  return html`<p>${i.description}</p>
    <h4>Acceptance criteria</h4><ul class="criteria">${i.acceptance_criteria.map((a) => html`<li><span class="tick"></span><div>${a}</div></li>`)}</ul>
    <h4>Expected to touch</h4><p>${i.touches.map((a) => html`<code>${a}</code> `)}</p>`;
}

function Drawer({ view, cards, epics, now, open, review, doc, setDoc, focus }) {
  const ref = useRef(null);
  const card = view && view.type === "card" ? findCard(cards, view.key) : null;
  const epic = view && view.type === "epic" ? epics.find((e) => e.key === view.key)
    : card && card.kind === "epic" ? epics.find((e) => e.key === card.key) : null;
  useEffect(() => {
    if (!view) return undefined;
    const before = document.activeElement;
    ref.current && ref.current.focus();
    return () => { before && before.isConnected && before.focus(); };
  }, [view && `${view.type}:${view.key}`]);
  if (!view || !(card || epic || view.type === "activity")) return null;
  const all = cards.filter((c) => c.kind === "run")
    .flatMap((c) => c.data.feed.map((e) => ({ ...e, card: c.key, title: c.title })))
    .sort((a, b) => a.ts.localeCompare(b.ts)).slice(-100);
  const heading = view.type === "activity" ? "Activity across all factories" : (card || epic).title;
  const r = card && card.kind === "run" ? card.data : null;
  const pr = r && r.pr ? httpUrl(r.pr.url) : null;
  const parent = r && r.follow_up ? cards.find((c) => c.kind === "run" && c.ri === card.ri && c.data.id === r.follow_up) : null;
  const sub = view.type === "activity" ? "Latest first"
    : epic ? (epic.approved ? `Epic, ${epic.merged} of ${epic.total} merged` : "Epic, waiting for approval")
    : card.kind === "item" ? "Epic item, not started" : null;
  return html`<div class="shade" onClick=${() => open(null)}></div>
    <aside class="drawer" role="dialog" aria-modal="true" aria-label=${heading} tabindex="-1" ref=${ref}>
      <header>
        <div class="row1">
          ${r ? html`<span class="where"><span class=${`state ${r.state}`}>${STATE[r.state]}</span><span>${STAGE[r.stage] || r.stage}</span></span>` : html`<span>${sub}</span>`}
          <span class="row1-actions">
            ${r && review && (atPlanGate(card) || r.artifacts.includes("spec.md")) && html`<button type="button" class=${`btn small ${atPlanGate(card) ? "you" : ""}`} onClick=${() => review(card.key)}>Open plan</button>`}
            <button type="button" class="close" aria-label="Close" onClick=${() => open(null)}>${Icon.close}</button>
          </span>
        </div>
        <h2>${heading}</h2>
        ${r && html`<p class="chips"><${RouteChip} r=${r} /><${ParentChip} id=${r.follow_up} onOpen=${parent ? () => open({ type: "card", key: parent.key }) : null} />
          ${card.ticket && html`<${TicketChip} t=${card.ticket} />`}
          ${pr && html`<a class="chip pr" href=${pr} target="_blank" rel="noopener noreferrer">Pull request</a>`}
          <span class="chip">${r.branch}</span>${card.epic && html`<span class="chip">${(epics.find((e) => e.key === card.epic) || {}).title}</span>`}
          ${r.autopilot && html`<span class="chip auto" title="Autopilot resumes this run when it stops">Autopilot</span>`}
          <${ConflictChip} list=${card.column === "done" ? [] : card.conflicts} open=${open} /></p>`}
        ${epic && epic.ticket && html`<p class="chips"><${TicketChip} t=${epic.ticket} /></p>`}
      </header>
      <div class="scroll">
        ${view.type === "activity" ? html`<${Feed} items=${all} now=${now} open=${open} />`
          : epic ? html`<${EpicDrawer} epic=${epic} open=${open} focus=${focus} />`
          : card.kind === "run" ? html`<${RunDrawer} key=${card.key} card=${card} cards=${cards} now=${now} open=${open} doc=${doc} setDoc=${setDoc} />`
          : html`<${ItemDrawer} card=${card} />`}
      </div>
    </aside>`;
}

/* ---------------------------------------------------------------- palette */

function Palette({ cards, epics, actions, open, close }) {
  const [q, setQ] = useState("");
  const [sel, setSel] = useState(0);
  const input = useRef(null);
  useEffect(() => { input.current && input.current.focus(); }, []);
  const entries = useMemo(() => [
    ...ordered(cards, "palette").map((c) => ({
      id: c.key, label: c.title, kind: c.kind === "run" ? c.state : c.kind === "epic" ? "you" : "pending",
      hint: [c.ticket && c.ticket.key, c.kind === "run" ? STAGE[c.data.stage] : c.kind === "epic" ? "Epic plan" : "Epic item"].filter(Boolean).join("  "),
      text: `${c.title} ${c.data.id || ""} ${c.ticket ? c.ticket.key : ""} ${c.repo}`,
      run: () => open({ type: "card", key: c.key }),
    })),
    ...epics.filter((e) => !cards.some((c) => c.key === e.key)).map((e) => ({
      id: e.key, label: e.title, kind: "action", hint: "Epic", text: `${e.title} ${e.id}`, run: () => open({ type: "epic", key: e.key }),
    })),
    ...actions.map((a) => ({ ...a, kind: "action", text: a.label })),
  ], [cards, epics, actions]);
  const words = q.toLowerCase().split(/\s+/).filter(Boolean);
  const hits = entries.filter((e) => words.every((w) => e.text.toLowerCase().includes(w))).slice(0, 40);
  const at = Math.min(sel, Math.max(0, hits.length - 1));
  const go = (e) => { close(); e.run(); };
  const key = (e) => {
    if (e.key === "ArrowDown") { e.preventDefault(); setSel(Math.min(at + 1, hits.length - 1)); }
    else if (e.key === "ArrowUp") { e.preventDefault(); setSel(Math.max(at - 1, 0)); }
    else if (e.key === "Enter" && hits[at]) { e.preventDefault(); go(hits[at]); }
    else if (e.key === "Escape") { e.preventDefault(); close(); }
  };
  return html`<div class="shade light" onClick=${close}></div>
    <div class="palette" role="dialog" aria-label="Find a run or an action">
      <input ref=${input} value=${q} placeholder="Find a run, ticket or action" aria-label="Search"
        onInput=${(e) => { setQ(e.target.value); setSel(0); }} onKeyDown=${key} />
      ${hits.length === 0 ? html`<p class="nothing">No match. Try a ticket key or part of a title.</p>`
        : html`<ul role="listbox">${hits.map((e, i) => html`<li role="option" aria-selected=${i === at} onMouseEnter=${() => setSel(i)} onClick=${() => go(e)}>
            <i class=${`kind ${e.kind}`}></i><span>${e.label}</span><small>${e.hint}</small></li>`)}</ul>`}
    </div>`;
}

const Help = ({ close }) => html`<div class="help" role="dialog" aria-label="Keyboard shortcuts">
  <h4>Keyboard</h4>
  <dl><dt><kbd>/</kbd> or <kbd>⌘K</kbd></dt><dd>Find a run, ticket or action</dd>
    <dt><kbd>1</kbd> <kbd>2</kbd> <kbd>3</kbd></dt><dd>Floor, Runs, Inbox</dd>
    <dt><kbd>n</kbd></dt><dd>Open the next thing that needs you</dd>
    <dt><kbd>a</kbd></dt><dd>Activity across all factories</dd>
    <dt><kbd>Esc</kbd></dt><dd>Close, or leave the plan review</dd></dl>
  <p class="hint" style=${{ marginTop: "10px" }}><button type="button" class="more" onClick=${close}>Hide</button></p>
</div>`;

/* ---------------------------------------------------------------- epics: focus switcher */

const Pin = html`<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M5.8 2.5h4.4l-.7 4.1 2.5 2.4H4l2.5-2.4zM8 9v4.5"/></svg>`;
const Chevron = html`<svg viewBox="0 0 12 12" aria-hidden="true"><path d="M3 4.5l3 3 3-3"/></svg>`;
const PanelIcon = html`<svg viewBox="0 0 16 16" aria-hidden="true"><rect x="2.5" y="3" width="11" height="10" rx="1.5"/><path d="M9.5 3v10"/></svg>`;
const agoText = (ts, now) => { const a = ago(ts, now); return a === "now" ? "just now" : `${a} ago`; };

/* One control instead of a chip per epic: shows the current focus, and its popover lists every epic,
   pinned first, then by who needs you, then by latest activity. Choosing one filters the floor. */
function EpicSwitcher({ epics, cards, now, focus, setFocus, openEpic, pins, multi }) {
  const [shown, setShown] = useState(false);
  const [q, setQ] = useState("");
  const root = useRef(null), trigger = useRef(null), input = useRef(null);
  const current = epics.find((e) => e.key === focus);
  const close = (refocus) => { setShown(false); setQ(""); if (refocus && trigger.current) trigger.current.focus(); };
  useEffect(() => {
    if (!shown) return undefined;
    if (input.current) input.current.focus();
    const away = (e) => { if (root.current && !root.current.contains(e.target)) close(false); };
    document.addEventListener("pointerdown", away);
    return () => document.removeEventListener("pointerdown", away);
  }, [shown]);
  const rows = epics.map((e) => ({ e, ...epicFacts(e, cards, now), pinned: pins.has(e.path, e.id) }))
    .sort((a, b) => (b.pinned - a.pinned) || (b.need - a.need) || (b.last - a.last) || a.e.title.localeCompare(b.e.title));
  const words = q.toLowerCase().split(/\s+/).filter(Boolean);
  const hits = rows.filter(({ e }) => words.every((w) => `${e.title} ${e.id} ${e.repo}`.toLowerCase().includes(w)));
  const elsewhere = rows.filter((x) => x.e.key !== focus).reduce((n, x) => n + x.need, 0);
  const pick = (key) => { setFocus(key); close(true); };
  const keys = (e) => {
    if (e.key === "Escape" && shown) { e.preventDefault(); e.stopPropagation(); close(true); return; }
    if (!shown || (e.key !== "ArrowDown" && e.key !== "ArrowUp")) return;
    e.preventDefault();
    const items = [...root.current.querySelectorAll(".pick")], at = items.indexOf(document.activeElement);
    const next = e.key === "ArrowDown" ? Math.min(at + 1, items.length - 1) : at - 1;
    if (next < 0) input.current.focus(); else items[next].focus();
  };
  return html`<div class="switcher" ref=${root} onKeyDown=${keys}>
    <button type="button" class="switch" ref=${trigger} aria-haspopup="dialog" aria-expanded=${shown}
        title="Focus the floor on one epic" onClick=${() => (shown ? close(false) : setShown(true))}>
      <span class="lbl">Epics</span><span class="cur">${current ? current.title : "All epics"}</span>
      ${elsewhere > 0 && html`<b title=${`${elsewhere} waiting for you in ${current ? "other epics" : "epics"}`}>${elsewhere}</b>`}${Chevron}
    </button>
    ${shown && html`<div class="popover" role="dialog" aria-label="Focus the floor on an epic">
      <div class="search">${Icon.search}<input ref=${input} value=${q} placeholder="Find an epic" aria-label="Find an epic"
        onInput=${(e) => setQ(e.target.value)} onKeyDown=${(e) => { if (e.key === "Enter" && hits[0]) { e.preventDefault(); pick(hits[0].e.key); } }} /></div>
      <ul>
        ${!words.length && html`<li class=${`erow ${focus ? "" : "current"}`}>
          <button type="button" class="pick" aria-current=${!focus} onClick=${() => pick(null)}>
            <span class="name">All epics</span><span class="meta">${epics.length} ${epics.length === 1 ? "epic" : "epics"} and everything else on the floor</span>
          </button></li>`}
        ${hits.map((x) => {
          const e = x.e, pct = e.total ? Math.round((100 * e.merged) / e.total) : 0;
          return html`<li class=${`erow ${e.key === focus ? "current" : ""} ${x.pinned ? "pinned" : ""}`} key=${e.key}>
            <button type="button" class="pick" aria-current=${e.key === focus} onClick=${() => pick(e.key)}>
              <span class="name">${e.title}</span>
              <span class="meter" role="img" aria-label=${`${e.merged} of ${e.total} merged`}><i style=${{ width: `${pct}%` }}></i></span>
              <span class="meta">${[e.approved ? `${e.merged}/${e.total} merged` : "Plan waiting", x.active ? `${x.active} active` : null,
                x.idle ? agoText(new Date(x.last).toISOString(), now) : null, multi ? e.repo : null].filter(Boolean).join(" · ")}
                ${e.autopilot && html`<span class="auto">Autopilot</span>`}</span>
              <${NeedBadge} n=${x.need} />
            </button>
            <button type="button" class="pin" aria-pressed=${x.pinned} aria-label=${`${x.pinned ? "Unpin" : "Pin"} ${e.title}`}
              title=${x.pinned ? "Unpin" : "Pin to the top"} onClick=${() => pins.set([[e.path, e.id, !x.pinned]])}>${Pin}</button>
            <button type="button" class="pin" aria-label=${`Details of ${e.title}`} title="Details" onClick=${() => { close(false); openEpic(e.key); }}>${PanelIcon}</button>
          </li>`;
        })}
        ${hits.length === 0 && html`<li class="nothing">No epic matches.</li>`}
      </ul>
    </div>`}
  </div>`;
}

/* ---------------------------------------------------------------- autopilot */

/* "Autopilot on · 20s ago": the factory autopilot process of each repository, from autopilot.json. */
function AutopilotStatus({ list, now }) {
  if (!list.length) return null;
  const alive = list.filter((a) => a.alive), many = list.length > 1;
  const errors = list.flatMap((a) => (a.errors || []).map((e) => (many ? `${a.repo}: ${e}` : e)));
  const latest = alive.map((a) => a.last_tick).filter(Boolean).sort().pop();
  const text = alive.length ? `Autopilot on${many && alive.length < list.length ? ` (${alive.length} of ${list.length})` : ""}${latest ? ` · ${agoText(latest, now)}` : ""}`
    : "Autopilot stopped";
  const lines = list.map((a) => [`${many ? `${a.repo}: ` : "Autopilot "}${a.alive ? "on" : "stopped"}`,
    a.last_tick ? `last tick ${agoText(a.last_tick, now)}` : null, a.epic ? `epic ${a.epic}` : "every epic with autopilot on",
    a.interval ? `every ${a.interval}s` : null].filter(Boolean).join(", ") + (a.last_action ? `\nLast: ${a.last_action}` : ""));
  const tip = [...lines, ...(errors.length ? ["", `${errors.length === 1 ? "Error" : "Errors"}:`, ...errors] : [])].join("\n");
  return html`<span class=${`autopilot ${alive.length ? "on" : "off"} ${errors.length ? "warn" : ""}`} title=${tip} tabindex="0" aria-label=${tip}>
    <i aria-hidden="true"></i>${text}${errors.length > 0 && html`<b>${errors.length} ${errors.length === 1 ? "error" : "errors"}</b>`}</span>`;
}

/* ---------------------------------------------------------------- plan review page */

/* The full-width plan review for one run, from /api/review (or, in the recorded demo, from the snapshot). */
function PlanPage({ card, epics, close }) {
  const r = card.data, replay = window.FACTORY_REPLAY, ref = useRef(null);
  const [got, setGot] = useState({ run: null, data: null, error: null });
  const [attempt, setAttempt] = useState(0);
  useEffect(() => { if (ref.current) ref.current.focus(); }, [r.id]);
  useEffect(() => {
    if (replay) { setGot({ run: r.id, data: fromRun(r, replay.artifacts), error: null }); return undefined; }
    let live = true;
    fetch(`/api/review?repo=${card.ri}&run=${encodeURIComponent(r.id)}`)
      .then((x) => (x.ok ? x.json() : x.text().then((t) => { throw new Error(t.trim() || `HTTP ${x.status}`); })))
      .then((data) => live && setGot({ run: r.id, data, error: null }),
        (e) => live && setGot((g) => ({ run: r.id, data: g.run === r.id ? g.data : null, error: (e && e.message) || "the dashboard did not answer" })));
    return () => { live = false; };
  }, [card.ri, r.id, r.stage, r.last_activity, r.head, attempt]);
  const data = got.run === r.id ? got.data : null, error = got.run === r.id ? got.error : null;
  const epic = card.epic ? epics.find((e) => e.key === card.epic) : null;
  return html`<main class="stage-area review-area" tabindex="-1" ref=${ref}>
    ${data ? html`${error && html`<p class="review-warn" role="alert">Showing the last copy; it could not be refreshed: ${error}</p>`}
        <${PlanReview} data=${data} onClose=${close} epicTitle=${epic && epic.title} />`
      : error ? html`<div class="blank"><h2>Could not load the plan</h2><p>${error}</p>
          <p><button type="button" class="btn" onClick=${() => setAttempt((n) => n + 1)}>Try again</button> <button type="button" class="btn" onClick=${close}>Back to the board</button></p></div>`
      : html`<p class="blank">Loading the plan</p>`}
  </main>`;
}

/* ---------------------------------------------------------------- app */

function useNotices(cards, restart, desktop, activate) {
  const last = useRef(null), act = useRef(activate);
  act.current = activate;
  const [notes, setNotes] = useState([]);
  useEffect(() => {
    if (!cards) return;
    const now = new Map(cards.map((c) => [c.key, c]));
    if (last.current && !restart) {
      const fresh = [];
      now.forEach((c, key) => {
        const old = last.current.get(key);
        if (needsPerson(c) && (!old || !needsPerson(old))) fresh.push({ key, kind: c.kind, plan: atPlanGate(c), tone: "you", title: c.title, text: c.state === "stuck" ? "is stuck" : "needs you" });
        else if (old && old.column !== c.column && c.column === "done" && c.state === "done") fresh.push({ key, tone: "good", title: c.title, text: "merged" });
        else if (old && old.column !== c.column) fresh.push({ key, tone: "info", title: c.title, text: `moved to ${COLUMN_NAME[c.column]}` });
      });
      if (fresh.length) {
        const stamped = fresh.map((n) => ({ ...n, id: `${n.key}${Date.now()}` }));
        setNotes((l) => [...l, ...stamped].slice(-3));
        setTimeout(() => setNotes((l) => l.filter((n) => !stamped.some((s) => s.id === n.id))), 5200);
        if (desktop && typeof Notification !== "undefined" && Notification.permission === "granted" && document.hidden) {
          stamped.filter((n) => n.tone === "you").forEach((n) => {
            const shown = new Notification(`${n.title} ${n.text}`, { tag: n.key, body: n.plan ? "Open the plan to review it." : "Open the board to see what it needs." });
            shown.onclick = () => { window.focus(); act.current(n); shown.close(); };
          });
        }
      }
    }
    if (restart) setNotes([]);
    last.current = now;
  }, [cards && cards.map((c) => `${c.key}${c.column}${c.state}`).join("|")]);
  return notes;
}

function favicon(waiting) {
  const fill = waiting ? "#f2b33d" : "#9eacff";
  const svg = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><rect x="2" y="14" width="28" height="4" rx="2" fill="#3e4a83"/>`
    + `<rect x="9" y="7" width="14" height="14" rx="2.5" transform="rotate(45 16 14)" fill="${fill}"/></svg>`;
  let link = document.querySelector("link[rel=icon]");
  if (!link) { link = document.createElement("link"); link.rel = "icon"; document.head.appendChild(link); }
  link.href = `data:image/svg+xml,${encodeURIComponent(svg)}`;
}

const LINK = { live: "Live", lost: "Reconnecting", connecting: "Connecting", replay: "Demo replay" };
const THEMES = ["auto", "light", "dark"];

function App() {
  const [paused, setPaused] = useState(false);
  const feed = useFeed(paused);
  const [theme, setTheme] = useState(document.documentElement.dataset.theme || prefs.get("theme", "auto"));
  const [group, setGroup] = useState(prefs.get("group", "none"));
  /* deep links: #view=inbox&open=card:0:run-id&doc=spec.md, #open=card:0:run-id&mode=review, #epic=0:epic-id */
  const route = useMemo(() => Object.fromEntries(new URLSearchParams(location.hash.slice(1))), []);
  const linked = route.open ? { type: route.open.split(":")[0], key: route.open.split(":").slice(1).join(":") } : null;
  const reviewing = route.mode === "review" && linked && linked.type === "card";
  const [mode, setMode] = useState(["floor", "runs", "inbox"].includes(route.view) ? route.view : prefs.get("view", "floor"));
  const [desktop, setDesktop] = useState(prefs.get("desktop", "off") === "on");
  const [view, setView] = useState(reviewing ? null : linked);
  const [doc, setDoc] = useState(!reviewing && route.doc ? route.doc : null);
  const [review, setReview] = useState(reviewing ? linked.key : null);
  const [focus, setFocus] = useState(route.epic || null);
  const pins = usePrefSets("pins."), lanesPref = usePrefSets("lanes.");
  /* Opening anything else leaves the plan review page; the drawer keeps its own document only. */
  const openView = (v) => { setView(v); setDoc(null); setReview(null); };
  const go = (m) => { setMode(m); setReview(null); };
  const [palette, setPalette] = useState(false);
  const [help, setHelp] = useState(false);
  const [, tick] = useState(0);
  useEffect(() => { const t = setInterval(() => tick((n) => n + 1), 5000); return () => clearInterval(t); }, []);
  useEffect(() => {
    if (theme === "auto") delete document.documentElement.dataset.theme;
    else document.documentElement.dataset.theme = theme;
    prefs.set("theme", theme);
  }, [theme]);
  useEffect(() => prefs.set("group", group), [group]);
  useEffect(() => prefs.set("view", mode), [mode]);
  useEffect(() => {   // keep the deep link in step with what is open
    const h = new URLSearchParams({ view: mode });
    if (focus) h.set("epic", focus);
    if (review) { h.set("open", `card:${review}`); h.set("mode", "review"); }
    else if (view && view.type !== "activity") { h.set("open", `${view.type}:${view.key}`); if (doc) h.set("doc", doc); }
    history.replaceState(null, "", `#${h}`);
  }, [mode, view && `${view.type}:${view.key}`, review, doc, focus]);
  useEffect(() => prefs.set("desktop", desktop ? "on" : "off"), [desktop]);
  useEffect(() => {   // a link opened in a tab that already shows the board (replaceState above fires no hashchange)
    const follow = () => {
      const r = Object.fromEntries(new URLSearchParams(location.hash.slice(1)));
      const v = r.open ? { type: r.open.split(":")[0], key: r.open.split(":").slice(1).join(":") } : null;
      if (["floor", "runs", "inbox"].includes(r.view)) setMode(r.view);
      setFocus(r.epic || null);
      if (r.mode === "review" && v && v.type === "card") { setView(null); setDoc(null); setReview(v.key); }
      else { setReview(null); setView(v); setDoc(v && r.doc ? r.doc : null); }
    };
    addEventListener("hashchange", follow);
    return () => removeEventListener("hashchange", follow);
  }, []);

  const data = feed.snap ? model(feed.snap) : null;
  const now = feed.link === "replay" ? Date.parse(feed.snap.ts) + (Date.now() - feed.at) : Date.now();
  const notes = useNotices(data && data.cards, feed.restart, desktop,
    (n) => (n.plan ? setReview(n.key) : openView({ type: n.kind === "epic" ? "epic" : "card", key: n.key })));
  const cards = data ? data.cards : [];
  const epics = data ? data.epics : [];
  /* A deep link may name a run by <ri>:<run id>; once the cards arrive, use the card's own key. */
  const viewCard = view && view.type === "card" ? findCard(cards, view.key) : null;
  const reviewCard = review ? findCard(cards, review) : null;
  useEffect(() => {
    if (viewCard && viewCard.key !== view.key) setView({ type: "card", key: viewCard.key });
    if (reviewCard && reviewCard.key !== review) setReview(reviewCard.key);
  }, [viewCard && viewCard.key, reviewCard && reviewCard.key]);
  const focused = focus ? epics.find((e) => e.key === focus) || null : null;
  const floorCards = focused ? cards.filter((c) => c.epic === focused.key) : cards;
  const s = stats(cards, now);
  const multi = feed.snap && feed.snap.repos.length > 1;
  const columns = COLUMNS.filter((c) => c.id !== "backlog" || cards.some((x) => x.column === "backlog"));
  useEffect(() => { document.title = s.need ? `(${s.need}) karkhana` : "karkhana"; favicon(s.need); }, [s.need]);

  const nextNeed = () => {
    const list = ordered(cards.filter(needsPerson), "inbox");
    if (!list.length) return;
    const i = view ? list.findIndex((c) => c.key === view.key) : -1;
    const c = list[(i + 1) % list.length];
    openView({ type: c.kind === "epic" ? "epic" : "card", key: c.key });
  };
  const toggleDesktop = () => {
    if (desktop) return setDesktop(false);
    if (typeof Notification === "undefined") return;
    Notification.requestPermission().then((p) => setDesktop(p === "granted"));
  };
  const focusOn = (key) => { setFocus(key); if (key) go("floor"); };
  const actions = [
    { id: "v-floor", label: "Show the floor", hint: "1", run: () => go("floor") },
    { id: "v-runs", label: "Show all runs as a list", hint: "2", run: () => go("runs") },
    { id: "v-inbox", label: "Show what needs me", hint: "3", run: () => go("inbox") },
    { id: "next", label: "Open the next thing that needs me", hint: "n", run: nextNeed },
    { id: "activity", label: "Show activity across all factories", hint: "a", run: () => openView({ type: "activity" }) },
    ...epics.map((e) => ({ id: `focus-${e.key}`, label: `Focus epic ${e.title}`, hint: "Floor", run: () => focusOn(e.key) })),
    ...(focus ? [{ id: "focus-all", label: "Show all epics", hint: "Floor", run: () => setFocus(null) }] : []),
    { id: "group", label: group === "epic" ? "Stop grouping by epic" : "Group the floor by epic", hint: "", run: () => setGroup(group === "epic" ? "none" : "epic") },
    { id: "theme", label: `Switch theme (now ${theme})`, hint: "", run: () => setTheme(THEMES[(THEMES.indexOf(theme) + 1) % 3]) },
    { id: "desktop", label: desktop ? "Turn off desktop notifications" : "Turn on desktop notifications", hint: "", run: toggleDesktop },
    { id: "help", label: help ? "Hide keyboard shortcuts" : "Show keyboard shortcuts", hint: "?", run: () => setHelp(!help) },
  ];

  useEffect(() => {
    const key = (e) => {
      const typing = /^(INPUT|TEXTAREA|SELECT)$/.test(e.target.tagName);
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") { e.preventDefault(); setPalette((p) => !p); return; }
      if (e.key === "Escape") {
        if (palette) setPalette(false);
        else if (typing && e.target.value) e.target.blur();   // keep a half-written request; a second Esc closes
        else if (review) setReview(null);
        else if (view) openView(null);
        return;
      }
      if (typing || palette || e.metaKey || e.ctrlKey || e.altKey) return;
      if (e.key === "/") { e.preventDefault(); setPalette(true); }
      else if (e.key === "1") go("floor");
      else if (e.key === "2") go("runs");
      else if (e.key === "3") go("inbox");
      else if (e.key === "n") nextNeed();
      else if (e.key === "a") openView({ type: "activity" });
      else if (e.key === "?") setHelp((h) => !h);
    };
    addEventListener("keydown", key);
    return () => removeEventListener("keydown", key);
  });

  const empty = data && cards.length === 0;
  let main;
  if (!data) main = html`<p class="blank">Reading the factories</p>`;
  else if (review) {
    main = reviewCard ? html`<${PlanPage} key=${reviewCard.key} card=${reviewCard} epics=${epics} close=${() => setReview(null)} />`
      : html`<div class="blank"><h2>This run is not on the board</h2><p>It may have been cleaned up, or it belongs to a repository this dashboard does not watch.</p>
          <p><button type="button" class="btn" onClick=${() => setReview(null)}>Back to the board</button></p></div>`;
  } else if (empty) main = html`<div class="blank"><h2>No factories yet</h2><p>Start one in Claude Code with <code>/factory:run "what you want built"</code>. It appears here on its own.</p></div>`;
  else if (mode === "runs") main = html`<${Runs} cards=${cards} now=${now} open=${openView} columns=${columns} multi=${multi} />`;
  else if (mode === "inbox") main = html`<${Inbox} cards=${cards} columns=${columns} now=${now} open=${openView} review=${setReview} />`;
  else {
    main = html`<${Floor} cards=${floorCards} all=${cards} epics=${focused ? [focused] : epics} group=${group} now=${now} open=${openView} review=${setReview}
      multi=${multi} columns=${columns} lanesPref=${lanesPref} focused=${focused} clearFocus=${() => setFocus(null)} />`;
  }
  return html`<div class="shell">
    <header class="bar">
      <${Brand} />
      <span class=${`conn ${feed.link}`} role="status"><i></i>${LINK[feed.link]}</span>
      ${data && html`<${AutopilotStatus} list=${data.autopilot} now=${now} />`}
      ${window.FACTORY_REPLAY && html`<button type="button" class="btn small" onClick=${() => setPaused(!paused)}>${paused ? "Resume demo" : "Pause demo"}</button>`}
      <button type="button" class="find" onClick=${() => setPalette(true)}>${Icon.search}<span>Find a run or ticket</span><kbd title="Press ? for all shortcuts">/</kbd></button>
      <div class="views" role="group" aria-label="View">
        ${[["floor", "Floor"], ["runs", "Runs"], ["inbox", "Inbox"]].map(([id, name]) => html`<button type="button" aria-pressed=${!review && mode === id} onClick=${() => go(id)}>
          ${name}${id === "inbox" && s.need > 0 && html`<b>${s.need}</b>`}</button>`)}
      </div>
      ${epics.length > 0 && mode === "floor" && !review && html`<button type="button" class="icon-btn" aria-pressed=${group === "epic"} title="Group by epic" aria-label="Group by epic" onClick=${() => setGroup(group === "epic" ? "none" : "epic")}>${Icon.layers}</button>`}
      <button type="button" class="icon-btn" aria-pressed=${desktop} title=${desktop ? "Desktop notifications on" : "Notify me on the desktop when something needs me"} aria-label="Desktop notifications" onClick=${toggleDesktop}>${Icon.bell}</button>
      <button type="button" class="icon-btn" title=${`Theme: ${theme}`} aria-label=${`Theme: ${theme}. Switch theme`} onClick=${() => setTheme(THEMES[(THEMES.indexOf(theme) + 1) % 3])}>${Icon[theme === "auto" ? "auto" : theme === "light" ? "sun" : "moon"]}</button>
    </header>
    ${data && !empty && !review && html`<section class="pulse" aria-label="Summary">
      <button type="button" class=${`stat ${s.need ? "you" : "calm"}`} onClick=${() => go("inbox")}><strong>${s.need}</strong><span>${s.need === 1 ? "needs you" : "need you"}</span></button>
      <div class="stat"><strong>${s.working}</strong><span>working now</span></div>
      <div class="stat"><strong>${s.flight}</strong><span>in flight</span></div>
      <div class="stat"><strong>${s.week}</strong><span>merged this week</span></div>
      <div class="stat extra" title="Runs whose first commit passed every check and review"><strong>${s.first === null ? "–" : `${s.first}%`}</strong><span>passed review first time</span></div>
      <div class="stat extra" title="Median time from request to merge"><strong>${s.lead === null ? "–" : span(s.lead)}</strong><span>median request to merge</span></div>
      ${epics.length > 0 && mode === "floor" && html`<${EpicSwitcher} epics=${epics} cards=${cards} now=${now} focus=${focused ? focus : null}
        setFocus=${setFocus} openEpic=${(key) => openView({ type: "epic", key })} pins=${pins} multi=${multi} />`}
    </section>`}
    ${data && data.errors.length > 0 && html`<div class="errors" role="alert">${data.errors.map((e) => html`<p>Could not read ${e}</p>`)}</div>`}
    ${main}
    <div class="notes" aria-live="polite">${notes.map((n) => html`<button type="button" key=${n.id} class=${`note ${n.tone}`} onClick=${() => (n.plan ? setReview(n.key) : openView({ type: n.kind === "epic" ? "epic" : "card", key: n.key }))}><strong>${n.title}</strong> ${n.text}</button>`)}</div>
    ${!review && html`<${Drawer} view=${view} cards=${cards} epics=${epics} now=${now} open=${openView} review=${setReview} doc=${doc} setDoc=${setDoc} focus=${focusOn} />`}
    ${palette && html`<${Palette} cards=${cards} epics=${epics} actions=${actions} open=${openView} close=${() => setPalette(false)} />`}
    ${help && !palette && !view && !review && html`<${Help} close=${() => setHelp(false)} />`}
  </div>`;
}

render(html`<${App} />`, document.getElementById("app"));
})();
