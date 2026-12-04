const DOW_FULL = ["воскресенье", "понедельник", "вторник", "среда", "четверг", "пятница", "суббота"];
const STATUS_CLASS = {
  "Подтверждено": "status-Подтверждено",
  "Бронь": "status-Бронь",
  "В работе": "status-В-работе",
};
const DAY_W = 100; // keep in sync with --day-w in styles.css

let JOBS = [];
let CREW = [];
// Global-search hits (work found by number/title regardless of the date window
// and status filter) - kept apart from JOBS, which is replaced on every
// window load. Same job shape as JOBS entries.
let SEARCH_JOBS = [];
// Training info of the градусник model (from /data), shown in the help modal.
let HEAT_MODEL = null;

function heatModelNote() {
  const m = HEAT_MODEL;
  if (!m || !m.trained) return "Сведения о модели пока не загружены.";
  const fmtD = (iso) => (iso ? iso.slice(8, 10) + "." + iso.slice(5, 7) + "." + iso.slice(0, 4) : "—");
  let text = `Модель обучена ${fmtD(m.trained)} на ${m.nRows || "?"} примерах из истории HireTrack`;
  if (typeof m.holdoutAuc === "number") {
    text += `; качество на последнем годе (AUC) ${m.holdoutAuc.toFixed(2)} (0,50 — случайно, 1,00 — идеально; простой «статус Бронь/Запрос» даёт около 0,72)`;
  }
  text += ". Пересчитывается автоматически раз в квартал (1 января, апреля, июля, октября): новые веса вступают в силу, только если проходят проверку качества, иначе остаётся прежняя модель.";
  const r = m.lastRun;
  if (r) {
    const when = r.runAt ? r.runAt.slice(8, 10) + "." + r.runAt.slice(5, 7) + "." + r.runAt.slice(0, 4) : "";
    if (r.error) text += ` Последний пересчёт (${when}) завершился ошибкой — модель не менялась, нужна проверка разработчиком.`;
    else if (r.accepted) text += ` Последний пересчёт (${when}): новая модель принята.`;
    else text += ` Последний пересчёт (${when}): новая модель отклонена проверкой (${(r.reasons || []).join("; ")}), работает прежняя.`;
  }
  return text;
}

// A job is looked up in the window list first, then in the search hits, so
// every handler (expand, assign, notes...) works for a job found by search
// even when it is not in the currently loaded window.
function findJob(jobId) {
  return JOBS.find((j) => j.id === jobId) || SEARCH_JOBS.find((j) => j.id === jobId);
}
function allJobs() {
  const ids = new Set(JOBS.map((j) => j.id));
  return JOBS.concat(SEARCH_JOBS.filter((j) => !ids.has(j.id)));
}
let start = new Date();
let end = new Date();
let DAY_COUNT = 14;

function daysBetween(a, b) {
  return Math.round((new Date(b) - new Date(a)) / 86400000);
}
// Local calendar date, NOT toISOString().slice(0,10) - toISOString() converts
// to UTC first, which silently shifts every date one day back for anyone
// east of UTC (e.g. Moscow, UTC+3: local midnight is still "yesterday" in
// UTC). That bug showed up as every "Day N" label and the "Сегодня"
// highlight being off by one day, even though the underlying DB data (which
// day actually has coverage) was always correct.
function fmt(d) {
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, "0");
  const day = String(d.getDate()).padStart(2, "0");
  return `${y}-${m}-${day}`;
}
function addDays(d, n) {
  const r = new Date(d);
  r.setDate(r.getDate() + n);
  return r;
}
function todayStr() {
  return fmt(new Date());
}

// Top-bar window controls: pick the first visible day column and how many
// days to show (3/7/14/30 presets or a custom count) — days scroll, the
// left Job/Название/Salesperson columns stay put (position:sticky in CSS).
function setWindow(startStr, length) {
  start = new Date(startStr + "T00:00:00");
  DAY_COUNT = Math.max(1, length);
  end = addDays(start, DAY_COUNT - 1);
  document.documentElement.style.setProperty("--day-count", DAY_COUNT);
}

function dayIndex(dateStr) {
  return daysBetween(start, new Date(dateStr + "T00:00:00"));
}
function colFor(dateStr) {
  return dayIndex(dateStr) + 1; // column 1 of the day-track = first day
}

// "Day N" is a real HireTrack field (CrewActivities.Description literally
// says "Day 1"/"Day 2"/etc) - anchored to the PHASE's own start date, not
// the job's "Due Out". They usually match, but not always (confirmed live:
// job.start can be one day after the phase's actual activity range starts),
// and using job.start there produced "Day 0" instead of "Day 1".
function jobDayNumber(phase, dateStr) {
  return daysBetween(new Date(phase.start + "T00:00:00"), new Date(dateStr + "T00:00:00")) + 1;
}

const state = {
  expandedJobs: new Set(),
  expandedPhases: new Set(), // key: `${jobId}::${phaseIdx}`
  statusFilter: 1, // defcon.SortOrder to match
  statusAndAbove: true, // false = exact match, true = >= statusFilter
  searchQuery: "", // text currently being typed, not yet pinned
  searchTerms: [], // pinned search terms (Enter in the search box) - see commitSearchTerm()
  exportPending: new Set(), // job ids with an equipment Excel export in flight (survives re-renders)
  groupBy: "none",
  sortBy: "date", // "date" (как пришло из HireTrack) | "heat" (горячие сверху)
  // Global search state (see runGlobalSearch): the terms the current
  // SEARCH_JOBS were fetched for, so render() knows whether the results match
  // what is typed now or are still loading.
  searchResultKey: "",
  searchLoading: false,
  searchError: "",
  searchNotCrewing: [],
  searchTruncated: false,
  assignErrors: new Map(), // key: `${jobId}::${phaseIdx}::${posIdx}` -> message
  // Non-blocking "this person is already booked elsewhere" heads-up from
  // the write bridge (mirrors HireTrack NX's own schedule-conflict check) -
  // key: `${jobId}::${phaseIdx}::${posIdx}` -> array of conflict objects.
  assignWarnings: new Map(),
  assignPending: new Set(), // key: `${jobId}::${phaseIdx}::${posIdx}`
  // Text typed but not yet confirmed, per position. Without this, confirming
  // one row triggers a full re-render (to show its own pending/success
  // state) that wipes whatever you'd started typing into any OTHER
  // not-yet-confirmed row - this is what made "fill in several positions,
  // only one sticks" happen.
  pendingInput: new Map(),
  // Optional affinity/skills mode - off by default (see AFFINITY_MODE_KEY
  // below), a separate layer on top of the normal picker rather than a
  // change to default behavior, since real affinity/skills data doesn't
  // exist in HireTrack yet at the time this was built.
  affinityMode: false,
};

const AFFINITY_MODE_KEY = "crewBookingsAffinityMode";
try {
  state.affinityMode = localStorage.getItem(AFFINITY_MODE_KEY) === "1";
} catch (e) {
  // localStorage can throw in some contexts (private browsing, blocked
  // storage) - affinity mode just stays off, not worth failing over.
}

// Group-by field accessors, keyed to match the <select id="group-by"> values.
const GROUP_FIELDS = {
  id: (j) => j.id,
  name: (j) => j.name,
  jobType: (j) => j.jobType || "—",
  venue: (j) => j.venue || "—",
  client: (j) => j.client || "—",
  start: (j) => j.start,
};

function renderHeader() {
  const cells = [
    `<div class="cell toggle"></div>`,
    `<div class="cell col-job">Job</div>`,
    `<div class="cell col-name">Название</div>`,
    `<div class="cell col-crew">Salesperson</div>`,
  ];
  const today = todayStr();
  for (let i = 0; i < DAY_COUNT; i++) {
    const d = addDays(start, i);
    const iso = fmt(d);
    const isWeekend = d.getDay() === 0 || d.getDay() === 6;
    const isToday = iso === today;
    const dateStr = `${String(d.getDate()).padStart(2, "0")}.${String(d.getMonth() + 1).padStart(2, "0")}.${d.getFullYear()}`;
    cells.push(
      `<div class="cell day${isWeekend ? " weekend" : ""}${isToday ? " today" : ""}">
         <span class="date">${dateStr}</span>
         <span class="dow">${DOW_FULL[d.getDay()]}</span>
       </div>`
    );
  }
  return `<div class="row header">${cells.join("")}</div>`;
}

function barStyle(s, e) {
  const left = (s - 1) * DAY_W;
  const width = Math.max(1, e - s) * DAY_W;
  return `left:${left}px; width:${width}px;`;
}

// Does this job's own activity span intersect the currently visible date
// window at all? Moving/resizing the window only ever changed which day
// COLUMNS render - a job whose whole span falls entirely outside it still
// showed up as a row with a blank bar-track, which reads as "nothing here"
// or "already finished" rather than "just not in view right now". Jobs
// that partially overlap still render fine (bar + «/» truncation markers
// in renderJobRow) and stay visible here - only a zero-overlap job is
// filtered out.
//
// Since 2026-12-04 a job also counts as "in the window" when its OWN dates
// (job.start..job.end) overlap it, not only its crew span: HireTrack does not
// move crew days when a manager later edits the job's dates, so the two can be
// far apart (job Р7675МСК: job 13-14.12, crew 13-15.11) and the job used to be
// invisible in every window.
function spanOverlapsWindow(spanStart, spanEnd) {
  const s = colFor(spanStart);
  const e = colFor(spanEnd) + 1;
  return Math.max(s, 1) < Math.min(e, DAY_COUNT + 1);
}
function jobOverlapsWindow(job) {
  return (
    spanOverlapsWindow(job.activityStart || job.start, job.activityEnd || job.end) ||
    spanOverlapsWindow(job.start, job.end)
  );
}

// Total shift count for this job on a given calendar day, summed across ALL
// phases/positions - lets the collapsed job row's purple bar show shift
// density per day without expanding into Phase -> Position rows to see it
// (previously only visible per-phase in the Day N(count) footer row).
function jobDayShiftCount(job, dateStr) {
  let total = 0;
  for (const phase of job.phases) {
    if (dateStr < phase.start || dateStr > phase.end) continue;
    const dayInPhase = daysBetween(new Date(phase.start + "T00:00:00"), new Date(dateStr + "T00:00:00"));
    for (const pos of phase.positions) {
      total += (pos.qtyPerDay || [])[dayInPhase] || 0;
    }
  }
  return total;
}

// Градусник: 0 (холодно) .. 10 (горячо) - насколько вероятно, что работа в
// статусе Запрос/Бронь состоится (см. crew_heat.py). Значок рядом со статусом,
// причины и процент модели - во всплывающей подсказке. У работ с другими
// статусами (Подтверждено/В работе) градусника нет.
function heatLevel(score) {
  if (score >= 7) return "hot";
  if (score >= 4) return "warm";
  return "cold";
}
function escapeAttr(s) {
  return String(s).replace(/&/g, "&amp;").replace(/"/g, "&quot;").replace(/</g, "&lt;");
}
function heatBadgeHtml(job) {
  const h = job.heat;
  if (!h) return "";
  const lines = [`Градусник ${h.score} из 10 (около ${h.pct}% что работа состоится)`];
  for (const r of h.reasons || []) lines.push(`${r.sign > 0 ? "+" : "−"} ${r.text}`);
  return `<span class="heat-badge heat-${heatLevel(h.score)}" title="${escapeAttr(lines.join("\n"))}">${h.score}</span>`;
}

// dd.mm.yy from an ISO date string
function fmtShortDate(iso) {
  const [y, m, d] = iso.split("-");
  return `${d}.${m}.${y.slice(2)}`;
}

// ⚠ next to the status when the job's crew days sit >= 3 days outside the
// job's own dates (HireTrack keeps crew days where they were when the job's
// dates are edited afterwards - the classic case is a manager fixing the job
// date but not the crew area). Tooltip says which side and by how much.
function crewOutsideBadgeHtml(job) {
  const c = job.crewOutside;
  if (!c) return "";
  const parts = [];
  if (c.before >= 3) parts.push(`персонал начинается на ${c.before} дн. раньше начала работы`);
  if (c.after >= 3) parts.push(`персонал заканчивается на ${c.after} дн. позже конца работы`);
  const text =
    `Персонал вне дат работы.\nРабота: ${fmtShortDate(job.start)} – ${fmtShortDate(job.end)}\n` +
    `Персонал: ${fmtShortDate(job.activityStart)} – ${fmtShortDate(job.activityEnd)}\n` +
    `${parts.join("; ")}.\nВозможно, даты работы изменили позже, а дни персонала остались прежними — стоит проверить.`;
  return `<span class="crew-outside" title="${escapeAttr(text)}">&#9888;</span>`;
}

function outOfWindowNoteHtml(job) {
  const crew = job.noCrew
    ? "персонал не создан"
    : `персонал ${fmtShortDate(job.activityStart)} – ${fmtShortDate(job.activityEnd)}`;
  return `<span class="out-note">Вне выбранного периода: работа ${fmtShortDate(job.start)} – ${fmtShortDate(job.end)}, ${crew}
    <button type="button" class="goto-btn" data-action="goto-job" data-job="${job.id}" title="Переключить период на даты этой работы">Перейти к датам</button></span>`;
}

function renderJobRow(job) {
  const expanded = state.expandedJobs.has(job.id);
  const outOfWindow = !jobOverlapsWindow(job);
  // The bar spans actual crew-activity dates (min/max across all phases),
  // not Due Out/Due Back - a job can run for months while crew is only
  // actually needed on a handful of days within it.
  const barStart = job.activityStart || job.start;
  const barEnd = job.activityEnd || job.end;
  const jobStart = new Date(barStart + "T00:00:00");
  const jobEnd = new Date(barEnd + "T00:00:00");
  const statusClass = STATUS_CLASS[job.status] || "";

  const s = colFor(barStart); // may be < 1 if it started before the window
  const e = colFor(barEnd) + 1; // may be > DAY_COUNT+1 if it ends after the window
  const sClamped = Math.max(s, 1);
  const eClamped = Math.min(e, DAY_COUNT + 1);
  const overlapsWindow = sClamped < eClamped;
  const truncStart = s < 1; // job runs off the left edge of the visible window
  const truncEnd = e > DAY_COUNT + 1; // job runs off the right edge

  const showStart = !truncStart && jobStart >= start && jobStart <= end;
  const showEnd = !truncEnd && jobEnd >= start && jobEnd <= end;

  // Start/End labels are children of .bar so "just outside the bar" is relative
  // to the bar itself, not the whole day-track — otherwise their position drifts
  // once the bar gets clamped/truncated by the window filter.
  const barHtml = overlapsWindow
    ? `<div class="bar${truncStart ? " trunc-start" : ""}${truncEnd ? " trunc-end" : ""}" style="${barStyle(sClamped, eClamped)}" title="${job.name}: ${barStart} → ${barEnd}">
        ${truncStart ? `<span class="trunc-marker left">&laquo;</span>` : ""}
        ${truncEnd ? `<span class="trunc-marker right">&raquo;</span>` : ""}
        ${showStart ? `<span class="bar-label start">Crew Starts</span>` : ""}
        ${showEnd ? `<span class="bar-label end">Crew Ends</span>` : ""}
      </div>`
    : "";

  // Per-day shift-count overlay on the bar itself, so density is visible
  // without expanding Job → Phase → Position. Positioned relative to the
  // day-track's own columns (independent of the bar's clamping/truncation),
  // one number per day that actually has shifts that day.
  const dayCountCells = [];
  for (let i = 0; i < DAY_COUNT; i++) {
    const iso = fmt(addDays(start, i));
    const count = jobDayShiftCount(job, iso);
    dayCountCells.push(
      count > 0 ? `<span class="bar-day-count" style="left:${i * DAY_W}px; width:${DAY_W}px;">${count}</span>` : ""
    );
  }

  // Light "job's own dates" bar, drawn only when it differs from the crew bar
  // (crew outside the job dates, or no crew at all) so you can see where the
  // job itself sits relative to the crew.
  let jobDatesBarHtml = "";
  if ((job.crewOutside || job.noCrew) && spanOverlapsWindow(job.start, job.end)) {
    const js = Math.max(colFor(job.start), 1);
    const je = Math.min(colFor(job.end) + 1, DAY_COUNT + 1);
    jobDatesBarHtml = `<div class="bar job-dates-bar" style="${barStyle(js, je)}" title="Даты работы: ${job.start} → ${job.end}"></div>`;
  }

  return `<div class="row job${expanded ? " expanded" : ""}${outOfWindow ? " out-of-window" : ""}" data-job="${job.id}">
    <div class="cell toggle">
      <button class="toggle-btn" data-action="toggle-job" data-job="${job.id}">${expanded ? "−" : "+"}</button>
    </div>
    <div class="cell col-job">
      <span class="job-code">${job.id}</span> <span class="job-status ${statusClass}">[${job.status}]</span>
      ${heatBadgeHtml(job)}${crewOutsideBadgeHtml(job)}
    </div>
    <div class="cell col-name">
      <span class="job-name">${job.name}${outOfWindow ? outOfWindowNoteHtml(job) : ""}</span>
      <button type="button" class="export-btn" data-action="export-equipment" data-job="${job.id}"
        title="Выгрузить список оборудования по работе в Excel"${state.exportPending.has(job.id) ? " disabled" : ""}>${
          state.exportPending.has(job.id) ? "…" : "&#8681; XLS"
        }</button>
    </div>
    <div class="cell col-crew">${job.salesperson}</div>
    <div class="bar-track">
      ${jobDatesBarHtml}
      ${barHtml}
      ${dayCountCells.join("")}
    </div>
  </div>`;
}

function renderPhaseRow(job, phase, phaseIdx) {
  const key = `${job.id}::${phaseIdx}`;
  const expanded = state.expandedPhases.has(key);
  const total = phase.positions.reduce((sum, p) => sum + (p.qtyPerDay || []).reduce((a, b) => a + b, 0), 0);
  const dayNumCells = [];
  for (let i = 0; i < DAY_COUNT; i++) {
    const iso = fmt(addDays(start, i));
    const inPhase = iso >= phase.start && iso <= phase.end;
    dayNumCells.push(
      inPhase ? `<div class="cell day-num">Day ${jobDayNumber(phase, iso)}</div>` : `<div class="cell day-num empty"></div>`
    );
  }

  return `<div class="row phase" data-job="${job.id}" data-phase="${phaseIdx}">
    <div class="cell toggle">
      <button class="toggle-btn" data-action="toggle-phase" data-job="${job.id}" data-phase="${phaseIdx}">${expanded ? "−" : "+"}</button>
    </div>
    <div class="cell col-job"></div>
    <div class="cell col-name">${phase.name} <span class="count-badge">${total}</span></div>
    <div class="cell col-crew"></div>
    ${dayNumCells.join("")}
  </div>`;
}

function renderPositionHeaderRow(job, phaseIdx) {
  return `<div class="row position-header" data-job="${job.id}" data-phase="${phaseIdx}">
    <div class="cell toggle"></div>
    <div class="cell col-job">Role</div>
    <div class="cell col-name">Position</div>
    <div class="cell col-crew">Position Description</div>
  </div>`;
}

function renderPhaseFooterRow(job, phase, phaseIdx) {
  const cells = [];
  for (let i = 0; i < DAY_COUNT; i++) {
    const iso = fmt(addDays(start, i));
    const inPhase = iso >= phase.start && iso <= phase.end;
    if (!inPhase) {
      cells.push(`<div class="cell day-num empty"></div>`);
      continue;
    }
    const dayInPhase = daysBetween(new Date(phase.start + "T00:00:00"), new Date(iso + "T00:00:00"));
    const count = phase.positions.reduce((sum, p) => sum + ((p.qtyPerDay || [])[dayInPhase] || 0), 0);
    cells.push(`<div class="cell day-num">Day ${jobDayNumber(phase, iso)}(${count})</div>`);
  }
  return `<div class="row phase-footer" data-job="${job.id}" data-phase="${phaseIdx}">
    <div class="cell toggle"></div>
    <div class="cell col-job"></div>
    <div class="cell col-name">${phase.name}</div>
    <div class="cell col-crew"></div>
    ${cells.join("")}
  </div>`;
}

function qtyClass(q) {
  if (!q) return "q0";
  if (q === 1) return "q1";
  if (q === 2) return "q2";
  if (q === 3) return "q3";
  return "q4";
}

// Optional affinity/skills enrichment (see state.affinityMode) - cached per
// (crewTypeId, handlerId, crewBossId) combo since many positions in the same
// phase often share a role, and every position in a job shares the same
// job-level handler/crew-boss. Never fetched unless affinity mode is on.
const candidatesCache = new Map(); // key -> array of candidates (or null while pending)

function candidatesCacheKey(ctx) {
  return `${ctx.crewTypeId}::${ctx.handlerId}::${ctx.crewBossId}`;
}

function positionAffinityContext(job, position) {
  return { crewTypeId: position.crewTypeId, handlerId: job.handlerId, crewBossId: job.crewBossId };
}

async function fetchCandidates(ctx) {
  const params = new URLSearchParams();
  if (ctx.crewTypeId != null) params.set("crewTypeId", ctx.crewTypeId);
  if (ctx.handlerId != null) params.set("handlerId", ctx.handlerId);
  if (ctx.crewBossId != null) params.set("crewBossId", ctx.crewBossId);
  try {
    const resp = await fetch(`/api/crew-bookings/candidates?${params}`);
    if (!resp.ok) return [];
    const body = await resp.json();
    return body.candidates || [];
  } catch (e) {
    console.error("Не удалось загрузить affinity/скиллы кандидатов:", e);
    return [];
  }
}

// Proactively warms the cache for every already-assigned position in a job,
// so the position-row indicator (see renderPositionRow) can light up
// without requiring someone to open that position's dropdown first. Called
// after a job's detail loads and when affinity mode is switched on.
async function prefetchAffinityForJob(job) {
  if (!state.affinityMode) return;
  const toFetch = new Map(); // key -> ctx
  for (const phase of job.phases) {
    for (const pos of phase.positions) {
      if (!pos.assignee) continue;
      const ctx = positionAffinityContext(job, pos);
      const key = candidatesCacheKey(ctx);
      if (!candidatesCache.has(key) && !toFetch.has(key)) toFetch.set(key, ctx);
    }
  }
  if (!toFetch.size) return;
  await Promise.all(
    Array.from(toFetch.entries()).map(([key, ctx]) => fetchCandidates(ctx).then((data) => candidatesCache.set(key, data)))
  );
  render();
}

function getCachedCandidate(ctx, name) {
  if (!name) return null;
  const list = candidatesCache.get(candidatesCacheKey(ctx));
  if (!list) return null;
  return list.find((c) => c.name === name) || null;
}

// Combined rating + affinity score used to sort the enriched dropdown -
// higher is better, a negative affinity counts against the person even if
// their role rating is otherwise good.
function candidateScore(c) {
  let score = c.rating || 0;
  if (c.handlerAffinity) score += c.handlerAffinity.isNegative ? -c.handlerAffinity.score : c.handlerAffinity.score;
  if (c.crewBossAffinity) score += c.crewBossAffinity.isNegative ? -c.crewBossAffinity.score : c.crewBossAffinity.score;
  return score;
}

function affinityDotHtml(affinity, label) {
  if (!affinity) return `<span class="affinity-dot neutral" title="${label}: нет оценки"></span>`;
  const cls = affinity.isNegative ? "negative" : affinity.score > 0 ? "positive" : "neutral";
  const value = affinity.isNegative ? `-${affinity.score}` : `${affinity.score}`;
  return `<span class="affinity-dot ${cls}" title="${label}: ${value}"></span>`;
}

// Known short forms for common attributes/certifications - a generic
// slice(0,3) truncation produced unreadable badges ("Охр", "Пож", "Эле").
// Falls back to word-initials for anything not in the map (e.g. a future
// multi-word attribute), and first-2-letters for an unmapped single word.
const ATTRIBUTE_ABBREVIATIONS = {
  "Охрана труда": "ОТ",
  "Пожарная безопасность": "ПБ",
  "Электробезопасность": "ЭБ",
};

function attributeAbbreviation(description) {
  const text = (description || "").trim();
  if (ATTRIBUTE_ABBREVIATIONS[text]) return ATTRIBUTE_ABBREVIATIONS[text];
  const words = text.split(/\s+/).filter(Boolean);
  if (words.length > 1) {
    return words.map((w) => w[0]).join("").toUpperCase().slice(0, 3);
  }
  return text.slice(0, 2).toUpperCase();
}

function renderCandidateRow(c) {
  const badges = c.attributes
    .slice(0, 4)
    .map(
      (a) =>
        `<span class="attr-badge${a.expired ? " expired" : ""}" title="${a.description}${a.expiryDate ? " — до " + a.expiryDate : ""}${a.expired ? " (просрочен)" : ""}">${attributeAbbreviation(a.description)}</span>`
    )
    .join("");
  return `<div class="assignee-dropdown-item candidate-item" data-name="${c.name}">
    <span class="cand-name">${c.name}</span>
    ${c.rating ? `<span class="cand-rating" title="Рейтинг под роль">★${c.rating}</span>` : ""}
    ${affinityDotHtml(c.handlerAffinity, "Хендлер")}
    ${affinityDotHtml(c.crewBossAffinity, "Крю-босс")}
    ${badges}
  </div>`;
}

// TShiftStatus per individual CrewShifts row - independent of the position's
// own overall status. A shift added after the position was already
// Pencilled/Booked starts at 0 ("Not Allocated" in HT) until explicitly
// synced (see the sync-shifts action below).
function shiftStateClass(shiftStatus) {
  if (shiftStatus === 3) return "booked";
  if (shiftStatus === 2) return "pencilled";
  return "";
}

// Non-blocking heads-up (mirrors HireTrack NX's own schedule-conflict
// check, see hiretrack_crew_write.py's find_person_conflicts) that this
// person already has an active Pencilled/Booked commitment elsewhere on
// one of the same dates. The write already succeeded - this is purely
// informational, same as HireTrack's own UI.
function formatConflicts(assignee, conflicts) {
  const shown = conflicts.slice(0, 3).map((c) => `${c.date}: ${c.jobRef} (${c.role})`);
  const extra = conflicts.length > 3 ? ` и ещё ${conflicts.length - 3}` : "";
  return `⚠ ${assignee || "Человек"} уже занят(а): ${shown.join("; ")}${extra}`;
}

// Position-row half of the affinity/skills mode (see state.affinityMode) -
// the dropdown (renderCandidateRow) shows full detail while picking; this
// is a lighter always-visible flag on an already-assigned position, only
// when there's something actually worth noticing (negative affinity or an
// expired attribute), quiet otherwise so a good match doesn't add noise.
// Relies on prefetchAffinityForJob having already warmed the cache - shows
// nothing until that resolves, then a follow-up render() picks it up.
function formatAffinityIssues(job, position) {
  if (!position.assignee) return null;
  const candidate = getCachedCandidate(positionAffinityContext(job, position), position.assignee);
  if (!candidate) return null;
  const issues = [];
  if (candidate.handlerAffinity && candidate.handlerAffinity.isNegative) issues.push("конфликт с хендлером");
  if (candidate.crewBossAffinity && candidate.crewBossAffinity.isNegative) issues.push("конфликт с крю-боссом");
  const expired = candidate.attributes.filter((a) => a.expired).map((a) => a.description);
  if (expired.length) issues.push("просрочен(ы): " + expired.join(", "));
  if (!issues.length) return null;
  return `⚠ ${position.assignee}: ${issues.join("; ")}`;
}

function renderPositionRow(job, phase, position, phaseIdx, posIdx) {
  const s = colFor(phase.start);
  const isBooked = position.status === "Booked";
  const isPencilled = position.status === "Pencilled";
  const stateClass = isBooked ? "booked" : isPencilled ? "pencilled" : "unprocessed";
  const dayCells = [];
  let needsAllocationCount = 0;
  for (let i = 0; i < DAY_COUNT; i++) {
    const dayInPhase = i - (s - 1);
    const q = dayInPhase >= 0 && dayInPhase < (position.qtyPerDay || []).length ? position.qtyPerDay[dayInPhase] : null;
    if (q === null) {
      dayCells.push(`<div class="day-qty"></div>`);
      continue;
    }
    const shiftId = position.shiftIds ? position.shiftIds[dayInPhase] : null;
    const shiftNote = position.shiftNotes ? position.shiftNotes[dayInPhase] : "";
    const hasShiftNote = !!(shiftNote && shiftNote.trim());
    const noteAttrs =
      shiftId != null
        ? `data-action="edit-shift-note" data-job="${job.id}" data-phase="${phaseIdx}" data-pos="${posIdx}" data-day-index="${dayInPhase}" title="${hasShiftNote ? "Есть заметка по смене — клик для просмотра/редактирования" : "Добавить заметку по смене"}"`
        : "";
    const noteClass = hasShiftNote ? " has-note" : "";
    const shiftStatus = position.shiftStatuses ? position.shiftStatuses[dayInPhase] : null;
    // A shift that's still Status=0 while the POSITION already has an active
    // Pencilled/Booked assignment is a straggler that needs the sync-shifts
    // action - flag it distinctly instead of quietly painting it green/amber
    // (the bug: this used to just follow the position's overall status).
    const needsAllocation = q && shiftStatus === 0 && (isBooked || isPencilled);
    if (needsAllocation) needsAllocationCount += 1;
    if (isBooked || isPencilled) {
      const cellClass = needsAllocation ? "needs-allocation" : q ? shiftStateClass(shiftStatus) : "";
      const title = needsAllocation ? ' title="Смена не аллоцирована (Not Allocated) — нажмите ⟳, чтобы назначить"' : "";
      dayCells.push(`<div class="day-qty ${cellClass}${noteClass}"${title} ${noteAttrs}></div>`);
    } else {
      dayCells.push(`<div class="day-qty ${qtyClass(q)}${noteClass}" ${noteAttrs}>${q}</div>`);
    }
  }
  const key = `${job.id}::${phaseIdx}::${posIdx}`;
  const pending = state.assignPending.has(key);
  const error = state.assignErrors.get(key);
  const conflicts = state.assignWarnings.get(key);
  const warning = conflicts && conflicts.length ? formatConflicts(position.assignee, conflicts) : null;
  const affinityWarning = state.affinityMode ? formatAffinityIssues(job, position) : null;
  const placeholder = isBooked ? "Забукано" : isPencilled ? "В резерве" : "Unprocessed — назначить...";
  const hasRoleNote = !!(position.roleNotes && position.roleNotes.trim());
  return `<div class="row position ${stateClass}">
    <div class="cell toggle"></div>
    <div class="cell col-job role-name">
      <span class="role-text">${position.role}</span>
      <button
        type="button"
        class="note-btn${hasRoleNote ? " has-note" : ""}"
        data-action="edit-role-note"
        data-job="${job.id}" data-phase="${phaseIdx}" data-pos="${posIdx}"
        title="${hasRoleNote ? "Есть заметка по роли" : "Добавить заметку по роли"}"
      >&#9998;</button>
    </div>
    <div class="cell col-name assignee-cell">
      <div class="assignee-field">
        <input
          class="assignee-input"
          type="text"
          autocomplete="off"
          placeholder="${placeholder}"
          value="${state.pendingInput.has(key) ? state.pendingInput.get(key) : (position.assignee || "")}"
          data-job="${job.id}" data-phase="${phaseIdx}" data-pos="${posIdx}"
          ${pending ? "disabled" : ""}
        />
        <button
          type="button"
          class="assignee-pencil"
          data-action="confirm-pencilled"
          data-job="${job.id}" data-phase="${phaseIdx}" data-pos="${posIdx}"
          title="Поставить под резерв (Pencilled)"
          ${pending ? "disabled" : ""}
        >${pending ? "…" : "P"}</button>
        <button
          type="button"
          class="assignee-book"
          data-action="confirm-booked"
          data-job="${job.id}" data-phase="${phaseIdx}" data-pos="${posIdx}"
          title="Забукать (Booked)"
          ${pending ? "disabled" : ""}
        >${pending ? "…" : "B"}</button>
        ${
          position.assignee
            ? `<button
                type="button"
                class="assignee-remove"
                data-action="remove-assignee"
                data-job="${job.id}" data-phase="${phaseIdx}" data-pos="${posIdx}"
                title="Снять человека"
                ${pending ? "disabled" : ""}
              >&#10005;</button>`
            : ""
        }
        ${
          needsAllocationCount > 0
            ? `<button
                type="button"
                class="assignee-sync"
                data-action="sync-shifts"
                data-job="${job.id}" data-phase="${phaseIdx}" data-pos="${posIdx}"
                title="Аллоцировать ${position.assignee || "человека"} на новые смены (${needsAllocationCount})"
                ${pending ? "disabled" : ""}
              >${pending ? "…" : "&#10227;"}</button>`
            : ""
        }
      </div>
      ${error ? `<div class="assignee-error">${error}</div>` : ""}
      ${warning ? `<div class="assignee-warning">${warning}</div>` : ""}
      ${affinityWarning ? `<div class="assignee-warning">${affinityWarning}</div>` : ""}
    </div>
    <div class="cell col-crew position-description">${position.description || ""}</div>
    <div class="day-cells">${dayCells.join("")}</div>
  </div>`;
}

function renderGroupHeaderRow(label) {
  return `<div class="row group-header">
    <div class="cell toggle"></div>
    <div class="cell col-job group-label">${label}</div>
    <div class="bar-track"></div>
  </div>`;
}

function render() {
  // Re-rendering rebuilds the whole #gantt innerHTML, which would otherwise
  // steal focus/cursor position (and orphan an open dropdown) away from
  // whatever row the user is still typing into - restore it afterward.
  const focused = document.activeElement;
  const wasDropdownOpen = typeof activeAssigneeInput !== "undefined" && activeAssigneeInput !== null;
  let focusedKey = null;
  let focusedSelStart = null;
  if (focused && focused.classList && focused.classList.contains("assignee-input")) {
    focusedKey = `${focused.dataset.job}::${focused.dataset.phase}::${focused.dataset.pos}`;
    focusedSelStart = focused.selectionStart;
  }

  const rows = [renderHeader()];

  // Searching by number/title is GLOBAL (2026-12-04): once there is a search
  // term of 2+ characters and the server has answered for exactly these terms,
  // the list is the search hits from ALL periods and statuses - the date window
  // and the status filter do not apply to them (a job is always found).
  // Filtering by date window is the other mode: no search text, window/status
  // filters as usual. While the global answer is pending (or failed) the old
  // local filter inside the loaded window is used as a fallback.
  const globalTerms = activeGlobalTerms();
  const useGlobal =
    globalTerms.length > 0 && state.searchResultKey === globalTerms.join("\n") && !state.searchError;
  let visibleJobs;
  if (useGlobal) {
    const seen = new Set();
    visibleJobs = [];
    for (const s of SEARCH_JOBS) {
      const j = findJob(s.id);
      if (j && !seen.has(j.id)) {
        seen.add(j.id);
        visibleJobs.push(j);
      }
    }
  } else {
    visibleJobs = JOBS.filter((j) =>
      state.statusAndAbove ? (j.statusRank ?? 0) >= state.statusFilter : (j.statusRank ?? 0) === state.statusFilter
    );
    visibleJobs = visibleJobs.filter(jobOverlapsWindow);
    // Pinned terms (Enter in the search box, see commitSearchTerm) plus
    // whatever's still being typed - a job matches if ANY term matches its
    // id or name, so pinning several project numbers shows all of them at
    // once instead of narrowing down to their intersection.
    const searchTerms = state.searchTerms.map((t) => t.toLowerCase());
    const liveQuery = state.searchQuery.trim().toLowerCase();
    if (liveQuery) searchTerms.push(liveQuery);
    if (searchTerms.length) {
      visibleJobs = visibleJobs.filter((j) => {
        const idL = j.id.toLowerCase();
        const nameL = j.name.toLowerCase();
        return searchTerms.some((t) => idL.includes(t) || nameL.includes(t));
      });
    }
  }
  updateSearchNote(globalTerms, useGlobal);
  const groupKey = GROUP_FIELDS[state.groupBy];
  if (groupKey) {
    visibleJobs = [...visibleJobs].sort((a, b) => String(groupKey(a)).localeCompare(String(groupKey(b)), "ru"));
  } else if (state.sortBy === "heat") {
    // Уже подтверждённые работы (градусника нет) считаются «10+» и идут
    // первыми, дальше Запрос/Бронь от горячих к холодным; при равенстве
    // порядок по дате не меняется (сортировка стабильная, список уже по дате).
    const key = (j) => (j.heat ? j.heat.score : 11);
    visibleJobs = [...visibleJobs].sort((a, b) => key(b) - key(a));
  }

  let lastGroup = undefined;
  for (const job of visibleJobs) {
    if (groupKey) {
      const key = groupKey(job);
      if (key !== lastGroup) {
        rows.push(renderGroupHeaderRow(key));
        lastGroup = key;
      }
    }
    rows.push(renderJobRow(job));
    if (state.expandedJobs.has(job.id)) {
      job.phases.forEach((phase, idx) => {
        rows.push(renderPhaseRow(job, phase, idx));
        if (state.expandedPhases.has(`${job.id}::${idx}`)) {
          rows.push(renderPositionHeaderRow(job, idx));
          phase.positions.forEach((pos, posIdx) => rows.push(renderPositionRow(job, phase, pos, idx, posIdx)));
          rows.push(renderPhaseFooterRow(job, phase, idx));
        }
      });
    }
  }
  document.getElementById("gantt").innerHTML = rows.join("");

  if (focusedKey) {
    const [fj, fp, fpos] = focusedKey.split("::");
    const restored = document.querySelector(
      `.assignee-input[data-job="${fj}"][data-phase="${fp}"][data-pos="${fpos}"]`
    );
    if (restored) {
      restored.focus();
      if (focusedSelStart != null) restored.setSelectionRange(focusedSelStart, focusedSelStart);
      if (wasDropdownOpen) openAssigneeDropdown(restored);
    }
  }
}

// Position/shift detail for a job is fetched on demand rather than bundled
// into the initial list load - see hiretrack_crew_read.py's
// read_crew_list() docstring for why (the bulk query across every
// candidate job's positions/shifts falls off a performance cliff past a
// couple hundred ids; scoped to one job at a time it's ~1s even for the
// largest job in production). `job.phases` starts empty from the list
// endpoint and gets filled in here once a job's row is actually expanded.
const jobDetailTimers = new Map(); // jobId -> intervalId
const JOB_DETAIL_REFRESH_MS = 25000;

async function loadJobDetail(jobId) {
  const job = findJob(jobId);
  if (!job) return;
  try {
    const resp = await fetch(`/api/crew-bookings/job-detail?jobRef=${encodeURIComponent(jobId)}`);
    if (!resp.ok) {
      const text = await resp.text().catch(() => "");
      throw new Error(text || `HTTP ${resp.status}`);
    }
    const data = await resp.json();
    job.phases = data.phases;
    render();
    void prefetchAffinityForJob(job); // fire-and-forget, own render() when it resolves
  } catch (e) {
    console.error("Не удалось загрузить детали работы " + jobId + ":", e);
  }
}

// Expanding a job fetches its detail immediately, then keeps it fresh with
// a periodic re-fetch for as long as it stays expanded - this is what lets
// the page do without a page-wide manual refresh button (see
// forceRefreshNow) while someone actually has a job open and working in it.
async function expandJob(jobId) {
  state.expandedJobs.add(jobId);
  render();
  await loadJobDetail(jobId);
  const job = findJob(jobId);
  if (job) job.phases.forEach((_, idx) => state.expandedPhases.add(`${jobId}::${idx}`));
  render();
  if (!jobDetailTimers.has(jobId)) {
    jobDetailTimers.set(jobId, setInterval(() => loadJobDetail(jobId), JOB_DETAIL_REFRESH_MS));
  }
}

function collapseJob(jobId) {
  state.expandedJobs.delete(jobId);
  if (jobDetailTimers.has(jobId)) {
    clearInterval(jobDetailTimers.get(jobId));
    jobDetailTimers.delete(jobId);
  }
  for (const key of Array.from(state.expandedPhases)) {
    if (key.startsWith(`${jobId}::`)) state.expandedPhases.delete(key);
  }
}

// Equipment list for one job as an Excel file. Fetched as a blob (not a
// plain link) so a failure shows a message instead of a broken download,
// and the in-flight state lives in state.exportPending because the grid
// re-renders itself (list refresh, background prefetch) while this runs.
async function exportJobEquipment(btn) {
  const jobId = btn.dataset.job;
  if (state.exportPending.has(jobId)) return;
  state.exportPending.add(jobId);
  render();
  try {
    const resp = await fetch(`/api/crew-bookings/job-equipment.xlsx?jobRef=${encodeURIComponent(jobId)}`);
    if (!resp.ok) {
      const text = await resp.text().catch(() => "");
      throw new Error(text || `HTTP ${resp.status}`);
    }
    // The server names the file ("Список оборудования - <работа> - <название>
    // - <дата время>.xlsx") in the RFC 5987 filename* part of Content-Disposition.
    const disposition = resp.headers.get("Content-Disposition") || "";
    const encodedName = /filename\*=UTF-8''([^;]+)/i.exec(disposition);
    let fileName = `Список оборудования - ${jobId}.xlsx`;
    if (encodedName) {
      try {
        fileName = decodeURIComponent(encodedName[1]);
      } catch (e) {
        // malformed header - keep the fallback name
      }
    }
    const url = URL.createObjectURL(await resp.blob());
    const link = document.createElement("a");
    link.href = url;
    link.download = fileName;
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 10000);
  } catch (e) {
    console.error(e);
    alert("Не удалось выгрузить список оборудования: " + e.message);
  } finally {
    state.exportPending.delete(jobId);
    render();
  }
}

document.getElementById("gantt").addEventListener("click", (ev) => {
  const btn = ev.target.closest("[data-action]");
  if (!btn) return;
  if (btn.dataset.action === "toggle-job") {
    const id = btn.dataset.job;
    if (state.expandedJobs.has(id)) {
      collapseJob(id);
      render();
    } else {
      expandJob(id);
    }
  } else if (btn.dataset.action === "goto-job") {
    // Jump the window to where this job actually is: its crew days if it has
    // any (that is where the people are), else the job's own dates. The
    // search stays active, so the list keeps showing the same hits.
    const job = findJob(btn.dataset.job);
    if (job) applyWindow(job.noCrew ? job.start : job.activityStart, DAY_COUNT);
  } else if (btn.dataset.action === "export-equipment") {
    exportJobEquipment(btn);
  } else if (btn.dataset.action === "toggle-phase") {
    const key = `${btn.dataset.job}::${btn.dataset.phase}`;
    if (state.expandedPhases.has(key)) state.expandedPhases.delete(key);
    else state.expandedPhases.add(key);
    render();
  } else if (btn.dataset.action === "confirm-pencilled" || btn.dataset.action === "confirm-booked") {
    const input = btn.parentElement.querySelector(".assignee-input");
    const offerStatus = btn.dataset.action === "confirm-booked" ? "booked" : "pencilled";
    confirmAssignee(btn.dataset.job, btn.dataset.phase, btn.dataset.pos, input.value, offerStatus);
  } else if (btn.dataset.action === "remove-assignee") {
    removeAssignee(btn.dataset.job, btn.dataset.phase, btn.dataset.pos);
  } else if (btn.dataset.action === "sync-shifts") {
    syncShifts(btn.dataset.job, btn.dataset.phase, btn.dataset.pos);
  } else if (btn.dataset.action === "edit-role-note") {
    openRoleNoteEditor(btn);
  } else if (btn.dataset.action === "edit-shift-note") {
    openShiftNoteEditor(btn);
  }
});

// Highlights the freshness indicator briefly - used when a write is
// rejected as stale, to point at the fix (click it to refresh now) rather
// than just naming the problem.
function flashRefreshButton() {
  const btn = document.getElementById("data-freshness");
  btn.classList.add("flash");
  setTimeout(() => btn.classList.remove("flash"), 2500);
}

// A 409 means the write bridge's optimistic-concurrency check rejected the
// request - the position changed in HireTrack (or another tab) since this
// page last loaded it. Surfaced distinctly from a generic failure so the
// fix (click the freshness indicator to refresh now) is obvious instead of
// looking like a random error.
async function throwForResponse(resp) {
  const body = await resp.json().catch(() => ({}));
  if (resp.status === 409 || body.conflict) {
    flashRefreshButton();
    throw new Error(body.error || "Данные на странице устарели. Нажмите на индикатор обновления.");
  }
  throw new Error(body.error || `HTTP ${resp.status}`);
}

// Picking a name only fills the field — nothing is considered assigned until
// one of the confirm buttons (or Enter, which books) is clicked. Confirming
// POSTs to /api/crew-bookings/assign and only applies the change in the UI
// once HireTrack actually confirms the write - a purely-optimistic update
// here is what caused assignments to silently "stick" in the browser but
// never reach HireTrack.
async function confirmAssignee(jobId, phaseIdx, posIdx, value, offerStatus) {
  const job = findJob(jobId);
  const phase = job.phases[Number(phaseIdx)];
  const position = phase.positions[Number(posIdx)];
  const key = `${jobId}::${phaseIdx}::${posIdx}`;
  const personName = value.trim();

  if (!personName) {
    state.assignErrors.set(key, "Выберите человека перед подтверждением.");
    render();
    return;
  }

  state.assignPending.add(key);
  state.assignErrors.delete(key);
  state.assignWarnings.delete(key);
  render();

  try {
    const resp = await fetch("/api/crew-bookings/assign", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        positionId: position.positionId,
        personName,
        offerStatus,
        expectedStatus: position.status,
        expectedAssignee: position.assignee,
      }),
    });
    if (!resp.ok) await throwForResponse(resp);
    const body = await resp.json();
    position.assignee = body.assignee || personName;
    position.status = offerStatus === "booked" ? "Booked" : "Pencilled";
    state.pendingInput.delete(key);
    if (body.conflicts && body.conflicts.length) {
      state.assignWarnings.set(key, body.conflicts);
    }
  } catch (e) {
    state.assignErrors.set(key, "Не удалось назначить: " + e.message);
  } finally {
    state.assignPending.delete(key);
    render();
  }
}

async function removeAssignee(jobId, phaseIdx, posIdx) {
  const job = findJob(jobId);
  const phase = job.phases[Number(phaseIdx)];
  const position = phase.positions[Number(posIdx)];
  const key = `${jobId}::${phaseIdx}::${posIdx}`;

  state.assignPending.add(key);
  state.assignErrors.delete(key);
  state.assignWarnings.delete(key);
  render();

  try {
    const resp = await fetch("/api/crew-bookings/unassign", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        positionId: position.positionId,
        expectedStatus: position.status,
        expectedAssignee: position.assignee,
      }),
    });
    if (!resp.ok) await throwForResponse(resp);
    position.assignee = null;
    position.status = "Unprocessed";
    state.pendingInput.delete(key);
  } catch (e) {
    state.assignErrors.set(key, "Не удалось снять: " + e.message);
  } finally {
    state.assignPending.delete(key);
    render();
  }
}

// Allocates the already-assigned person onto shifts that got added to a
// position AFTER it was already Pencilled/Booked (those start at Status=0,
// "Not Allocated" in HT, until synced - see needsAllocation in
// renderPositionRow).
async function syncShifts(jobId, phaseIdx, posIdx) {
  const job = findJob(jobId);
  const phase = job.phases[Number(phaseIdx)];
  const position = phase.positions[Number(posIdx)];
  const key = `${jobId}::${phaseIdx}::${posIdx}`;

  state.assignPending.add(key);
  state.assignErrors.delete(key);
  state.assignWarnings.delete(key);
  render();

  try {
    const resp = await fetch("/api/crew-bookings/sync-shifts", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        positionId: position.positionId,
        expectedStatus: position.status,
        expectedAssignee: position.assignee,
      }),
    });
    if (!resp.ok) await throwForResponse(resp);
    const body = await resp.json();
    const syncedStatus = body.status === "booked" ? 3 : 2;
    if (position.shiftStatuses) {
      position.shiftStatuses = position.shiftStatuses.map((st, i) =>
        position.qtyPerDay[i] && st === 0 ? syncedStatus : st
      );
    }
    if (body.conflicts && body.conflicts.length) {
      state.assignWarnings.set(key, body.conflicts);
    }
  } catch (e) {
    state.assignErrors.set(key, "Не удалось аллоцировать смены: " + e.message);
  } finally {
    state.assignPending.delete(key);
    render();
  }
}

document.getElementById("gantt").addEventListener("keydown", (ev) => {
  const input = ev.target.closest(".assignee-input");
  if (!input || ev.key !== "Enter") return;
  ev.preventDefault();
  confirmAssignee(input.dataset.job, input.dataset.phase, input.dataset.pos, input.value, "booked");
});

// Custom searchable dropdown, replacing the native <datalist> (which doesn't
// reliably drop down its full list on click/focus across browsers, and only
// does prefix matching, not substring search). One shared panel, positioned
// via getBoundingClientRect and attached to <body> so it floats above the
// sticky/scrolling grid regardless of any ancestor's overflow:hidden.
const assigneeDropdown = document.createElement("div");
assigneeDropdown.className = "assignee-dropdown";
assigneeDropdown.style.display = "none";
document.body.appendChild(assigneeDropdown);
let activeAssigneeInput = null;

function closeAssigneeDropdown() {
  assigneeDropdown.style.display = "none";
  activeAssigneeInput = null;
}

function positionAssigneeDropdown(input) {
  const rect = input.getBoundingClientRect();
  assigneeDropdown.style.left = `${rect.left}px`;
  assigneeDropdown.style.top = `${rect.bottom}px`;
  assigneeDropdown.style.width = `${rect.width}px`;
}

// Enriched candidates for the dropdown currently open, if affinity mode is
// on - null while a fetch is in flight, so renderAssigneeDropdownContent
// can show a loading state instead of an empty list.
let activeCandidates = null;

function renderAssigneeDropdownContent(input) {
  const query = input.value.trim().toLowerCase();
  if (state.affinityMode) {
    if (!activeCandidates) {
      assigneeDropdown.innerHTML = `<div class="assignee-dropdown-empty">Загрузка affinity/скиллов…</div>`;
    } else {
      const matches = activeCandidates
        .filter((c) => c.name.toLowerCase().includes(query))
        .sort((a, b) => candidateScore(b) - candidateScore(a) || a.name.localeCompare(b.name, "ru"))
        .slice(0, 50);
      assigneeDropdown.innerHTML = matches.length
        ? matches.map(renderCandidateRow).join("")
        : `<div class="assignee-dropdown-empty">Никого не найдено</div>`;
    }
  } else {
    const matches = (query ? CREW.filter((name) => name.toLowerCase().includes(query)) : CREW).slice(0, 50);
    assigneeDropdown.innerHTML = matches.length
      ? matches.map((name) => `<div class="assignee-dropdown-item" data-name="${name}">${name}</div>`).join("")
      : `<div class="assignee-dropdown-empty">Никого не найдено</div>`;
  }
  positionAssigneeDropdown(input);
  assigneeDropdown.style.display = "block";
}

function openAssigneeDropdown(input) {
  activeAssigneeInput = input;
  if (!state.affinityMode) {
    activeCandidates = null;
    renderAssigneeDropdownContent(input);
    return;
  }
  const job = findJob(input.dataset.job);
  const phase = job.phases[Number(input.dataset.phase)];
  const position = phase.positions[Number(input.dataset.pos)];
  const ctx = positionAffinityContext(job, position);
  const key = candidatesCacheKey(ctx);
  if (candidatesCache.has(key)) {
    activeCandidates = candidatesCache.get(key);
    renderAssigneeDropdownContent(input);
  } else {
    activeCandidates = null;
    renderAssigneeDropdownContent(input);
    fetchCandidates(ctx).then((data) => {
      candidatesCache.set(key, data);
      if (activeAssigneeInput === input) {
        activeCandidates = data;
        renderAssigneeDropdownContent(input);
      }
    });
  }
}

document.getElementById("gantt").addEventListener("focusin", (ev) => {
  const input = ev.target.closest(".assignee-input");
  if (input) openAssigneeDropdown(input);
});
document.getElementById("gantt").addEventListener("input", (ev) => {
  const input = ev.target.closest(".assignee-input");
  if (!input) return;
  const key = `${input.dataset.job}::${input.dataset.phase}::${input.dataset.pos}`;
  state.pendingInput.set(key, input.value);
  openAssigneeDropdown(input);
});
// mousedown (not click) + preventDefault: stops the input from blurring
// before the selection registers, so focus/cursor never has to be restored.
assigneeDropdown.addEventListener("mousedown", (ev) => {
  const item = ev.target.closest(".assignee-dropdown-item");
  if (!item || !activeAssigneeInput) return;
  ev.preventDefault();
  const input = activeAssigneeInput;
  input.value = item.dataset.name;
  const key = `${input.dataset.job}::${input.dataset.phase}::${input.dataset.pos}`;
  state.pendingInput.set(key, input.value);
  closeAssigneeDropdown();
  input.focus();
});
document.addEventListener("mousedown", (ev) => {
  if (ev.target.closest(".assignee-dropdown") || ev.target.closest(".assignee-input")) return;
  closeAssigneeDropdown();
});
document.addEventListener("keydown", (ev) => {
  if (ev.key === "Escape" && activeAssigneeInput) closeAssigneeDropdown();
});
document.querySelector(".gantt-scroll").addEventListener("scroll", closeAssigneeDropdown);

// Shared floating editor for Role.Notes (Crew.Notes) and Shift.Notes
// (CrewShifts.Notes) - same float-above-everything pattern as the assignee
// dropdown, one popover reused for both note types via the onSave callback.
const notesPopover = document.createElement("div");
notesPopover.className = "notes-popover";
notesPopover.style.display = "none";
document.body.appendChild(notesPopover);
let notesPopoverSave = null;

function closeNotesPopover() {
  notesPopover.style.display = "none";
  notesPopoverSave = null;
}

function openNotesPopover(anchorEl, { title, initialText, onSave }) {
  const rect = anchorEl.getBoundingClientRect();
  notesPopover.innerHTML = `
    <div class="notes-popover-title">${title}</div>
    <textarea class="notes-popover-text" rows="4"></textarea>
    <div class="notes-popover-actions">
      <button type="button" class="notes-popover-save">Сохранить</button>
      <button type="button" class="notes-popover-cancel">Отмена</button>
      <span class="notes-popover-status"></span>
    </div>
  `;
  notesPopover.querySelector(".notes-popover-text").value = initialText || "";
  notesPopover.style.left = `${Math.max(4, rect.left)}px`;
  notesPopover.style.top = `${rect.bottom + 4}px`;
  notesPopover.style.display = "block";
  notesPopoverSave = onSave;
  notesPopover.querySelector(".notes-popover-text").focus();
}

notesPopover.addEventListener("mousedown", (ev) => ev.stopPropagation());
notesPopover.addEventListener("click", async (ev) => {
  if (ev.target.classList.contains("notes-popover-cancel")) {
    closeNotesPopover();
    return;
  }
  if (ev.target.classList.contains("notes-popover-save")) {
    if (!notesPopoverSave) return;
    const text = notesPopover.querySelector(".notes-popover-text").value;
    const statusEl = notesPopover.querySelector(".notes-popover-status");
    const save = notesPopoverSave;
    statusEl.textContent = "Сохранение…";
    try {
      await save(text);
      closeNotesPopover();
      render();
    } catch (e) {
      statusEl.textContent = "Ошибка: " + e.message;
    }
  }
});
document.addEventListener("mousedown", (ev) => {
  if (ev.target.closest(".notes-popover") || ev.target.closest("[data-action='edit-role-note']") || ev.target.closest("[data-action='edit-shift-note']")) {
    return;
  }
  closeNotesPopover();
});
document.addEventListener("keydown", (ev) => {
  if (ev.key === "Escape" && notesPopoverSave) closeNotesPopover();
});
document.querySelector(".gantt-scroll").addEventListener("scroll", closeNotesPopover);

function openRoleNoteEditor(btn) {
  const jobId = btn.dataset.job;
  const phaseIdx = Number(btn.dataset.phase);
  const posIdx = Number(btn.dataset.pos);
  const job = findJob(jobId);
  const phase = job.phases[phaseIdx];
  const position = phase.positions[posIdx];
  openNotesPopover(btn, {
    title: `Заметка по роли: ${position.role}`,
    initialText: position.roleNotes,
    onSave: async (text) => {
      const resp = await fetch("/api/crew-bookings/role-note", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ crewId: position.crewId, notes: text }),
      });
      const body = await resp.json();
      if (!resp.ok) throw new Error(body.error || `HTTP ${resp.status}`);
      // A crewId can be shared by several position slots under the same role
      // request (e.g. all 3 of a "3x Rigger") - keep them all in sync.
      phase.positions.forEach((p) => {
        if (p.crewId === position.crewId) p.roleNotes = text;
      });
    },
  });
}

function openShiftNoteEditor(cell) {
  const jobId = cell.dataset.job;
  const phaseIdx = Number(cell.dataset.phase);
  const posIdx = Number(cell.dataset.pos);
  const dayIdx = Number(cell.dataset.dayIndex);
  const job = findJob(jobId);
  const phase = job.phases[phaseIdx];
  const position = phase.positions[posIdx];
  const shiftId = position.shiftIds[dayIdx];
  openNotesPopover(cell, {
    title: `Заметка по смене: ${position.role}`,
    initialText: position.shiftNotes[dayIdx],
    onSave: async (text) => {
      const resp = await fetch("/api/crew-bookings/shift-note", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ shiftId, notes: text }),
      });
      const body = await resp.json();
      if (!resp.ok) throw new Error(body.error || `HTTP ${resp.status}`);
      position.shiftNotes[dayIdx] = text;
    },
  });
}

// When the data currently on screen was actually pulled from HireTrack -
// from the server's own fetchedAt (when the backend cache was populated),
// NOT "when did my browser get an HTTP response" (a request can be served
// straight from that ~30s cache). Lets someone judge "is this fresh enough
// to trust" - e.g. after being told "I just changed shifts in HT, go ahead
// and assign" - without needing to guess.
let lastFetchedAt = null;

const FRESHNESS_STALE_MS = 2 * 60 * 1000; // 2 min - amber
const FRESHNESS_VERY_STALE_MS = 10 * 60 * 1000; // 10 min - red

function updateFreshnessLabel() {
  const el = document.getElementById("data-freshness");
  if (!el) return;
  if (!lastFetchedAt) {
    el.textContent = "";
    el.className = "freshness";
    return;
  }
  const ageMs = Date.now() - lastFetchedAt.getTime();
  const ageMin = Math.floor(ageMs / 60000);
  const ageSec = Math.floor(ageMs / 1000);
  const label = ageSec < 60 ? "только что" : ageMin < 60 ? `${ageMin} мин назад` : lastFetchedAt.toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit" });
  el.textContent = `Данные из HireTrack: ${label}`;
  el.className = "freshness" + (ageMs >= FRESHNESS_VERY_STALE_MS ? " very-stale" : ageMs >= FRESHNESS_STALE_MS ? " stale" : "");
}
setInterval(updateFreshnessLabel, 15000);

// List-only fetch (job metadata, no phases) - see hiretrack_crew_read.py's
// read_crew_list(). Preserves already-loaded phase detail across refreshes
// instead of wiping it back to empty, so a job that's currently expanded
// doesn't flash back to "collapsed-looking" every time the list re-polls.
async function loadCrewData(options) {
  const forceRefresh = options && options.forceRefresh;
  const params = new URLSearchParams({ windowStart: fmt(start), windowEnd: fmt(end) });
  if (forceRefresh) params.set("refresh", "1");
  const resp = await fetch(`/api/crew-bookings/data?${params}`);
  if (!resp.ok) {
    const text = await resp.text().catch(() => "");
    throw new Error(text || `HTTP ${resp.status}`);
  }
  const data = await resp.json();
  const existingById = new Map(JOBS.map((j) => [j.id, j]));
  JOBS = data.jobs.map((j) => {
    const existing = existingById.get(j.id);
    return {
      ...j,
      crewBoss: j.crewBoss || "Unassigned",
      salesperson: j.salesperson || "—",
      phases: existing && existing.phases && existing.phases.length ? existing.phases : j.phases,
    };
  });
  CREW = data.crewRoster;
  lastFetchedAt = data.fetchedAt ? new Date(data.fetchedAt) : new Date();
  HEAT_MODEL = data.heatModel || null;
  updateFreshnessLabel();
  // The job list is now scoped to the current date window (see backend
  // change 2026-09-10) rather than always holding every not-yet-lapsed job
  // regardless of window - a job that fell out of range on this fetch is
  // gone from JOBS entirely, so any stale expanded/timer state pointing at
  // it needs cleaning up instead of quietly polling a job that can't render.
  const jobIds = new Set(allJobs().map((j) => j.id)); // search hits stay expanded too
  for (const jobId of Array.from(state.expandedJobs)) {
    if (!jobIds.has(jobId)) collapseJob(jobId);
  }
  void prefetchDayCounts(); // fire-and-forget, fills in collapsed-row bar counts
}

// Fills in the per-day shift-count overlay (see renderJobRow's
// dayCountCells / jobDayShiftCount) for jobs that are still collapsed and
// were never expanded, so it doesn't only show up once someone opens a job.
// Deliberately reuses the SAME per-job, Job_no-scoped /job-detail fetch an
// expanded row already uses (confirmed live, ~0.5-1.8s even for the largest
// job in production) instead of one bulk query across every visible job's
// positions/shifts - that bulk shape is exactly what caused the original
// ~85s slowdown (see hiretrack_crew_read.py's read_crew_list docstring),
// and the id-count cliff there was measured, not theoretical, so this
// avoids relying on "the window is probably small enough" to stay safe.
// Runs a few jobs at a time in the background and fills bars in as each one
// arrives - user explicitly confirmed non-instant is fine here.
const DAY_COUNT_PREFETCH_CONCURRENCY = 3;
let dayCountPrefetchRunning = false;

async function prefetchDayCounts() {
  if (dayCountPrefetchRunning) return;
  dayCountPrefetchRunning = true;
  try {
    const pending = allJobs().filter((j) => !j.phases.length && !j.noCrew && jobOverlapsWindow(j));
    let cursor = 0;
    async function worker() {
      while (cursor < pending.length) {
        const job = pending[cursor++];
        try {
          const resp = await fetch(`/api/crew-bookings/job-detail?jobRef=${encodeURIComponent(job.id)}`);
          if (!resp.ok) continue;
          const data = await resp.json();
          const current = findJob(job.id);
          // Only apply if still collapsed and nothing else (e.g. the user
          // expanding it in the meantime) already populated phases first.
          if (current && !current.phases.length && !state.expandedJobs.has(current.id)) {
            current.phases = data.phases;
            render();
          }
        } catch (e) {
          console.error("Не удалось предзагрузить смены для " + job.id + ":", e);
        }
      }
    }
    await Promise.all(Array.from({ length: DAY_COUNT_PREFETCH_CONCURRENCY }, worker));
  } finally {
    dayCountPrefetchRunning = false;
  }
}

// No page-wide manual refresh button - the job list and every expanded
// job's detail already refresh themselves on their own timers (see
// JOB_DETAIL_REFRESH_MS above and the list interval near boot() below).
// The freshness indicator doubles as an immediate "refresh right now"
// trigger instead, for the one case a timer can't cover: someone telling
// you "I just changed it in HT, go ahead" and wanting to trust the screen
// immediately rather than wait out the next tick.
async function forceRefreshNow() {
  const el = document.getElementById("data-freshness");
  el.disabled = true;
  const originalText = el.textContent;
  el.textContent = "Обновляю...";
  try {
    await loadCrewData({ forceRefresh: true });
    await Promise.all(Array.from(state.expandedJobs).map((id) => loadJobDetail(id)));
    render();
  } catch (e) {
    console.error(e);
    alert("Не удалось получить свежие данные из HireTrack: " + e.message);
  } finally {
    el.disabled = false;
    updateFreshnessLabel();
    if (el.textContent === "Обновляю...") el.textContent = originalText;
  }
}
document.getElementById("data-freshness").addEventListener("click", forceRefreshNow);

// Background refresh for the job list itself (statuses/dates/crew boss/
// roster) - independent of any expanded job's own detail timer.
setInterval(() => {
  loadCrewData().then(render).catch((e) => console.error("Фоновое обновление списка работ не удалось:", e));
}, 60000);

document.getElementById("expand-all").addEventListener("click", async () => {
  for (const job of JOBS) {
    if (!state.expandedJobs.has(job.id)) {
      await expandJob(job.id);
    }
  }
});
document.getElementById("collapse-all").addEventListener("click", () => {
  Array.from(state.expandedJobs).forEach((id) => collapseJob(id));
  render();
});

const windowStartInput = document.getElementById("window-start");
const windowStartDisplay = document.getElementById("window-start-display");
const windowCustomInput = document.getElementById("window-custom");
const presetButtons = Array.from(document.querySelectorAll(".preset-btn"));

// The native date input's own text is locale-dependent (could render
// mm/dd/yyyy on some systems) — this label next to it always shows
// day-month-year explicitly, regardless of OS locale.
function updateStartDisplay(iso) {
  const [y, m, d] = iso.split("-");
  windowStartDisplay.textContent = `${d}-${m}-${y}`;
}

function markActivePreset() {
  presetButtons.forEach((b) => b.classList.toggle("active", Number(b.dataset.days) === DAY_COUNT));
}

function syncWindowControls(startStr) {
  windowStartInput.value = startStr;
  updateStartDisplay(startStr);
  windowCustomInput.value = DAY_COUNT;
  markActivePreset();
}

// The job list itself is now scoped to the selected window (see
// hiretrack_crew_read.py, 2026-09-10) rather than a fixed "today +/- ~60
// days" set that the window merely displayed a slice of - so moving the
// window has to re-fetch, not just re-render from data already in hand.
// Errors are swallowed (logged only) here: this runs from UI navigation on
// an already-loaded page, so a failed re-fetch should leave the page
// usable with its previous data rather than surface as a hard failure -
// contrast with boot()'s own explicit error handling for the first load.
async function applyWindow(startStr, length) {
  setWindow(startStr, length);
  syncWindowControls(startStr);
  try {
    await loadCrewData();
  } catch (e) {
    console.error("Не удалось загрузить данные для выбранного периода:", e);
  }
  render();
}

windowStartInput.addEventListener("change", () => {
  applyWindow(windowStartInput.value || fmt(start), DAY_COUNT);
});
document.getElementById("window-today").addEventListener("click", () => {
  applyWindow(todayStr(), DAY_COUNT);
});
document.getElementById("window-back-week").addEventListener("click", () => {
  applyWindow(fmt(addDays(start, -7)), DAY_COUNT);
});
document.getElementById("window-back-day").addEventListener("click", () => {
  applyWindow(fmt(addDays(start, -1)), DAY_COUNT);
});
document.getElementById("window-fwd-day").addEventListener("click", () => {
  applyWindow(fmt(addDays(start, 1)), DAY_COUNT);
});
document.getElementById("window-fwd-week").addEventListener("click", () => {
  applyWindow(fmt(addDays(start, 7)), DAY_COUNT);
});
presetButtons.forEach((btn) => {
  btn.addEventListener("click", () => applyWindow(windowStartInput.value || fmt(start), Number(btn.dataset.days)));
});
document.getElementById("window-apply-custom").addEventListener("click", () => {
  applyWindow(windowStartInput.value || fmt(start), Number(windowCustomInput.value) || DAY_COUNT);
});

document.getElementById("status-filter").addEventListener("change", (ev) => {
  state.statusFilter = Number(ev.target.value);
  render();
});
document.getElementById("status-and-above").addEventListener("change", (ev) => {
  state.statusAndAbove = ev.target.checked;
  render();
});
const affinityModeCheckbox = document.getElementById("affinity-mode");
affinityModeCheckbox.checked = state.affinityMode;
affinityModeCheckbox.addEventListener("change", (ev) => {
  state.affinityMode = ev.target.checked;
  try {
    localStorage.setItem(AFFINITY_MODE_KEY, state.affinityMode ? "1" : "0");
  } catch (e) {
    // non-fatal, see the initial localStorage read above
  }
  if (state.affinityMode) {
    // Backfill row indicators for jobs that are already expanded, instead
    // of waiting for their next periodic detail refresh.
    for (const job of JOBS) {
      if (state.expandedJobs.has(job.id)) void prefetchAffinityForJob(job);
    }
  }
  render();
});
const jobSearchInput = document.getElementById("job-search");
const jobSearchChips = document.getElementById("job-search-chips");

function renderSearchChips() {
  jobSearchChips.innerHTML = state.searchTerms
    .map(
      (term, idx) =>
        `<span class="search-chip">${term}<button type="button" data-remove-term="${idx}" title="Убрать">&#10005;</button></span>`
    )
    .join("");
}

// Enter pins whatever's currently typed as a standalone filter term and
// clears the box for the next one, so pinning several project numbers is
// "type, Enter, type, Enter..." rather than editing one combined string -
// matches how a multi-select tag input usually works.
function commitSearchTerm(rawValue) {
  const value = rawValue.trim();
  if (!value) return;
  if (!state.searchTerms.some((t) => t.toLowerCase() === value.toLowerCase())) {
    state.searchTerms.push(value);
  }
  state.searchQuery = "";
  jobSearchInput.value = "";
  renderSearchChips();
  render();
  scheduleGlobalSearch(true);
}

function removeSearchTerm(idx) {
  state.searchTerms.splice(idx, 1);
  renderSearchChips();
  render();
  scheduleGlobalSearch(true);
}

// ---- Global search (by number / title, ignores the date window & status) ----
// Terms shorter than 2 characters are not sent to the server (they would match
// half of HireTrack) - they only filter inside the loaded window, as before.
function activeGlobalTerms() {
  const terms = [...state.searchTerms, state.searchQuery.trim()].filter((t) => t.length >= 2);
  const seen = new Set();
  return terms.filter((t) => {
    const k = t.toLowerCase();
    if (seen.has(k)) return false;
    seen.add(k);
    return true;
  });
}

let searchSeq = 0;
let searchTimer = null;

function clearGlobalSearch() {
  searchSeq++; // drop any answer still in flight
  SEARCH_JOBS = [];
  state.searchResultKey = "";
  state.searchLoading = false;
  state.searchError = "";
  state.searchNotCrewing = [];
  state.searchTruncated = false;
  // A job that was only on screen because of the search is gone now.
  for (const id of Array.from(state.expandedJobs)) {
    if (!findJob(id)) collapseJob(id);
  }
}

function scheduleGlobalSearch(immediate) {
  clearTimeout(searchTimer);
  if (!activeGlobalTerms().length) {
    clearGlobalSearch();
    render();
    return;
  }
  searchTimer = setTimeout(runGlobalSearch, immediate ? 0 : 350);
}

async function runGlobalSearch() {
  const terms = activeGlobalTerms();
  if (!terms.length) {
    clearGlobalSearch();
    render();
    return;
  }
  const key = terms.join("\n");
  const seq = ++searchSeq;
  state.searchLoading = true;
  state.searchError = "";
  render(); // shows "Ищу по всем периодам…" (and the local fallback) right away
  try {
    const params = new URLSearchParams();
    terms.forEach((t) => params.append("term", t));
    const resp = await fetch(`/api/crew-bookings/search?${params}`);
    if (!resp.ok) {
      const text = await resp.text().catch(() => "");
      throw new Error(text || `HTTP ${resp.status}`);
    }
    const data = await resp.json();
    if (seq !== searchSeq) return; // a newer search superseded this one
    const old = new Map(SEARCH_JOBS.map((j) => [j.id, j]));
    SEARCH_JOBS = data.jobs.map((j) => {
      const prev = old.get(j.id);
      return {
        ...j,
        crewBoss: j.crewBoss || "Unassigned",
        salesperson: j.salesperson || "—",
        phases: prev && prev.phases && prev.phases.length ? prev.phases : j.phases,
      };
    });
    state.searchResultKey = key;
    state.searchNotCrewing = data.notCrewing || [];
    state.searchTruncated = !!data.truncated;
  } catch (e) {
    if (seq !== searchSeq) return;
    console.error("Глобальный поиск не удался:", e);
    state.searchError = e.message || "ошибка";
  } finally {
    if (seq === searchSeq) state.searchLoading = false;
  }
  render();
  void prefetchDayCounts();
}

function updateSearchNote(globalTerms, useGlobal) {
  const el = document.getElementById("search-note");
  if (!el) return;
  if (!globalTerms.length) {
    el.hidden = true;
    return;
  }
  el.hidden = false;
  el.classList.toggle("error", !!state.searchError);
  let text;
  if (state.searchError) {
    text = `Поиск по всем периодам не удался (${state.searchError}) — показан поиск только внутри выбранного периода.`;
  } else if (!useGlobal) {
    text = "Ищу по всем периодам…";
  } else {
    text = `Поиск по номеру/названию: показаны работы из всех периодов и со всеми статусами — фильтры «период» и «статус» не действуют. Найдено: ${SEARCH_JOBS.length}.`;
    if (!SEARCH_JOBS.length) text = "Поиск по номеру/названию: ничего не найдено ни в одном периоде.";
    if (state.searchTruncated) text += " Показаны первые 60, уточните запрос.";
    if (state.searchNotCrewing.length)
      text += ` Есть в HireTrack, но без расширенного персонала (Crew Bookings их не показывает): ${state.searchNotCrewing.slice(0, 8).join(", ")}.`;
  }
  el.textContent = text;
}

jobSearchInput.addEventListener("input", (ev) => {
  state.searchQuery = ev.target.value;
  render();
  scheduleGlobalSearch(false);
});
jobSearchInput.addEventListener("keydown", (ev) => {
  if (ev.key === "Enter") {
    ev.preventDefault();
    commitSearchTerm(jobSearchInput.value);
  } else if (ev.key === "Backspace" && !jobSearchInput.value && state.searchTerms.length) {
    // Empty box + Backspace removes the last pinned chip - standard
    // tag-input convenience, avoids reaching for the chip's own × button.
    removeSearchTerm(state.searchTerms.length - 1);
  }
});
jobSearchChips.addEventListener("click", (ev) => {
  const btn = ev.target.closest("[data-remove-term]");
  if (!btn) return;
  removeSearchTerm(Number(btn.dataset.removeTerm));
});
document.getElementById("group-by").addEventListener("change", (ev) => {
  state.groupBy = ev.target.value;
  render();
});
const SORT_BY_KEY = "crewBookingsSortBy";
const sortBySelect = document.getElementById("sort-by");
try {
  const saved = localStorage.getItem(SORT_BY_KEY);
  if (saved === "heat" || saved === "date") state.sortBy = saved;
} catch (e) {
  // storage unavailable - stays on the default (by date)
}
sortBySelect.value = state.sortBy;
sortBySelect.addEventListener("change", (ev) => {
  state.sortBy = ev.target.value;
  try {
    localStorage.setItem(SORT_BY_KEY, state.sortBy);
  } catch (e) {
    // not worth failing over
  }
  render();
});

// In-app справка (Help) - a plain-language reference for the buttons/icons/
// warnings built up across this page over time, so people using it don't
// have to remember what "⟳" or the amber warning under a name means. Kept
// as one data array so a new feature just needs one new entry here, not a
// separate doc that drifts out of sync with the actual UI.
const HELP_SECTIONS = [
  {
    title: "Период и фильтры",
    items: [
      {
        term: "Начальная дата / «, ‹, ›, » / 3д-30д / Свой период",
        desc:
          "Задают видимый диапазон дат. Это не просто «что видно» — сами работы теперь подгружаются именно под этот диапазон: работа появится в списке, если в выбранный период попадают её даты ИЛИ любой день её персонала, сколько бы времени назад или вперёд это ни было. Переключение периода делает новый запрос к HireTrack (может занять секунду-две).",
      },
      {
        term: "Статус / «и выше»",
        desc:
          "Показывает работы с выбранным статусом (Запрос/Бронь/Подтверждено/В работе) или, если отмечено «и выше», с этим статусом и всеми более «продвинутыми».",
      },
      {
        term: "Поиск (по номеру или названию, от 2 символов)",
        desc:
          "Ищет работу по ВСЕМ периодам и ВСЕМ статусам: выбранный период и фильтр статуса на поиск не действуют, работа находится всегда (над списком появится синяя подсказка). Если найденная работа лежит вне выбранного периода, в её строке написано, где она и где её персонал, и есть кнопка «Перейти к датам» — она переключает период на даты персонала этой работы. Можно набирать латиницей (P7675MSK найдёт Р7675МСК). Enter закрепляет введённое как отдельную метку (можно закрепить несколько номеров — показываются работы, подходящие под любую); Backspace на пустом поле убирает последнюю метку, либо жмите ✕ на конкретной. Чтобы вернуться к просмотру по периоду, очистите поиск. Работы, которых нет в расширенном персонале HireTrack, только перечисляются в подсказке.",
      },
      { term: "Группировка", desc: "Пересортировывает и подписывает список работ по выбранному полю." },
      {
        term: "Сортировка",
        desc:
          "«По дате» — порядок как приходит из HireTrack. «Горячие сверху» — сначала уже подтверждённые работы, затем Запрос/Бронь от самого высокого градусника к самому низкому (при равенстве — по дате). Работает, когда группировка выключена; выбор запоминается в браузере.",
      },
    ],
  },
  {
    title: "Градусник (приоритет работ)",
    items: [
      {
        term: "Число в цветном значке рядом со статусом (0–10)",
        desc:
          "Ориентир для логистов: насколько вероятно, что работа в статусе Запрос или Бронь состоится. 0 — холодно (вряд ли будет), 10 — горячо (почти наверняка). Синий значок 0–3, жёлтый 4–6, красный 7–10. Нужен, чтобы понять, кому из многих работ отдавать людей в первую очередь, а какие можно пока придержать. Это оценка по истории HireTrack, а не обещание: ближе к дате она точнее, чем за месяц.",
      },
      {
        term: "Подсказка при наведении на значок",
        desc:
          "Показывает оценку в процентах и главные причины: «+» повышает, «−» понижает (например: клиент подтверждал 8 из 10 прошлых работ; последнее КП 40 дн. назад; пока только «Запрос»). Считается из статуса, срока до события, давности КП и последнего изменения статуса, типа работы и прошлых работ этого клиента. Менеджер, скидка и сумма в оценке не участвуют, назначенные в Crew Bookings люди — тоже.",
      },
      {
        term: "Как обновляется модель градусника",
        get desc() {
          return heatModelNote();
        },
      },
      {
        term: "Нет значка",
        desc:
          "У работ со статусом Подтверждено/В работе градусника нет — они уже состоялись. Нет значка и у Запроса/Брони, если оценку не удалось посчитать (список при этом работает как обычно).",
      },
    ],
  },
  {
    title: "Строка работы (Job)",
    items: [
      { term: "+ / −", desc: "Разворачивает/сворачивает работу до фаз и позиций. При разворачивании подгружается детальная информация по этой работе и дальше сама обновляется каждые ~25 сек, пока строка раскрыта." },
      { term: "Salesperson (колонка справа от названия)", desc: "Чей это проект: менеджер, указанный в поле SalesPerson работы в HireTrack (например «А. Сажин»). Раньше здесь был Crew Boss — колонка убрана, так как больше не нужна." },
      { term: "Строка с датами сверху", desc: "Закреплена: при прокрутке списка вниз даты всегда остаются на виду. Длинные названия работ переносятся на несколько строк целиком, без обрезания многоточием." },
      {
        term: "⚠ рядом со статусом (персонал вне дат работы)",
        desc:
          "Дни персонала на 3 и более дня выходят за даты самой работы (1–2 дня на монтаж/демонтаж — норма и не отмечаются). Чаще всего так бывает, когда даты работы изменили уже после создания персонала: HireTrack смены при этом не переносит. Наведите на значок — увидите даты работы и персонала. В такой строке светлый пунктирный бар показывает даты самой работы, фиолетовый — дни персонала. Даты в HireTrack страница сама не меняет — их правят вручную в самой работе и в фазе персонала.",
      },
      { term: "Цветной бар в строке работы", desc: "Показывает реальный диапазон дат по crew-активности (Crew_header/CrewActivities), а не Due Out/Due Back самой работы — эти поля в HireTrack не всегда совпадают с фактическим графиком." },
      {
        term: "⇩ XLS (в строке работы, справа от названия)",
        desc:
          "Выгружает в Excel список оборудования по этой работе: шапка (работа, клиент, площадка, даты, Crew Boss, статус), затем каждый список оборудования отдельным блоком — по разделам, с категорией, количеством и примечаниями, и итогом по списку. В наименовании перед названием стоит описание Nominal Code позиции (например, «Радиооборудование Shure PA821A»); если у позиции его нет, показывается одно название. Файл называется «Список оборудования - номер работы - название работы - дата и время формирования». Данные берутся из HireTrack на момент нажатия (~1–2 сек). Отменённые списки и строки не включаются; позиции, у которых в HireTrack физическое количество пустое, показываются с количеством из сметы.",
      },
      {
        term: "Цифры на баре (счётчик смен по дням)",
        desc:
          "Сколько смен назначено в этот день по этой работе — видно даже не разворачивая работу. Подгружается в фоне после появления списка (по несколько работ параллельно), поэтому может появиться не сразу, особенно у больших/долгих работ.",
      },
    ],
  },
  {
    title: "Позиция (роль) — поле назначения",
    items: [
      { term: "Поле ввода фамилии", desc: "Начните вводить — появится выпадающий список с поиском по действующему составу персонала." },
      { term: "P", desc: "Поставить назначенного человека под резерв (Pencilled)." },
      { term: "B", desc: "Забукать (Booked) — финальное подтверждение." },
      { term: "✕", desc: "Снять человека с позиции." },
      {
        term: "⟳ «Аллоцировать на новые смены»",
        desc:
          "Появляется, когда позиция уже занята (Pencilled/Booked), но к ней добавили новые смены/дни ПОСЛЕ назначения — такие новые смены в HireTrack стартуют со статусом «Не аллоцировано», даже если человек на роли уже стоит. Кнопка проставляет этим сменам статус позиции, чтобы они тоже считались занятыми этим человеком. То же действие есть и в самом HireTrack NX под тем же названием.",
      },
      {
        term: "Заштрихованная ячейка дня",
        desc: "Смена реально не аллоцирована, хотя позиция уже занята — именно её и закрывает кнопка ⟳ выше.",
      },
      { term: "✎ рядом с названием роли", desc: "Заметка по роли (Crew.Notes) — общая для всех однотипных позиций одного запроса (например, всех «3× Rigger»)." },
      { term: "Точка в углу ячейки дня", desc: "Есть заметка по конкретной смене/дню (CrewShifts.Notes) — клик по ячейке открывает её на просмотр/редактирование." },
    ],
  },
  {
    title: "Предупреждения под полем назначения",
    items: [
      {
        term: "Жёлтое предупреждение «уже занят(а) ...»",
        desc: "Этот человек в ту же дату уже назначен на другую работу (та же проверка, что делает сам HireTrack NX). Не блокирует назначение — просто предупреждает, решение остаётся за вами.",
      },
      {
        term: "Жёлтое предупреждение про хендлера/крю-босса/просрочку",
        desc: "Появляется только при включённом режиме «Affinity/скиллы» (см. ниже) — отрицательная совместимость с хендлером или крю-боссом этой работы, либо просроченный сертификат у уже назначенного человека.",
      },
      {
        term: "«Данные устарели» (красное, после попытки назначить/снять)",
        desc: "Кто-то поменял эту позицию в самом HireTrack NX (или в другой вкладке) уже после того, как страница её загрузила. Нажмите на индикатор свежести данных внизу тулбара, чтобы обновить, и попробуйте снова.",
      },
    ],
  },
  {
    title: "Affinity/скиллы (переключатель в тулбаре)",
    items: [
      {
        term: "Что включает",
        desc:
          "В выпадающем списке кандидатов появляется рейтинг под эту роль (★), точки совместимости с хендлером и крю-боссом работы (серая — нет оценки, зелёная — положительная, красная — отрицательная) и значки навыков/сертификатов (например ОТ/ПБ/ЭБ; просроченный — отмечен отдельно). Список сортируется по рейтингу/совместимости, а не по алфавиту.",
      },
      { term: "По умолчанию выключено", desc: "Реальные данные по affinity/сертификатам в HireTrack только начинают заполняться, поэтому режим — опциональный слой поверх обычной работы, а не замена ей." },
    ],
  },
  {
    title: "Данные из HireTrack",
    items: [
      {
        term: "Индикатор внизу тулбара",
        desc:
          "Показывает, сколько времени назад данные реально были получены из HireTrack (серый — недавно, жёлтый — 2-10 мин, красный — дольше). Список работ обновляется сам каждую минуту, раскрытые работы — каждые ~25 сек; клик по индикатору обновляет немедленно, не дожидаясь таймера.",
      },
    ],
  },
];

function renderHelpModal() {
  const sections = HELP_SECTIONS.map(
    (section) => `
      <section class="help-section">
        <h3>${section.title}</h3>
        <dl>
          ${section.items
            .map((item) => `<dt>${item.term}</dt><dd>${item.desc}</dd>`)
            .join("")}
        </dl>
      </section>`
  ).join("");
  return `
    <div class="help-backdrop">
      <div class="help-modal" role="dialog" aria-modal="true">
        <div class="help-modal-header">
          <h2>Справка по странице Crew Bookings</h2>
          <button type="button" class="help-close" title="Закрыть">&#10005;</button>
        </div>
        <div class="help-modal-body">${sections}</div>
      </div>
    </div>`;
}

const helpButton = document.getElementById("help-button");
let helpModalEl = null;

function closeHelpModal() {
  if (helpModalEl) {
    helpModalEl.remove();
    helpModalEl = null;
  }
}

function openHelpModal() {
  if (helpModalEl) return;
  const wrapper = document.createElement("div");
  wrapper.innerHTML = renderHelpModal();
  helpModalEl = wrapper.firstElementChild;
  document.body.appendChild(helpModalEl);
  helpModalEl.addEventListener("mousedown", (ev) => {
    if (ev.target === helpModalEl || ev.target.closest(".help-close")) closeHelpModal();
  });
}

helpButton.addEventListener("click", openHelpModal);
document.addEventListener("keydown", (ev) => {
  if (ev.key === "Escape" && helpModalEl) closeHelpModal();
});

async function boot() {
  const loadStatus = document.getElementById("load-status");
  setWindow(todayStr(), DAY_COUNT); // must run before loadCrewData() - it reads start/end
  syncWindowControls(todayStr());
  try {
    await loadCrewData();
    loadStatus.style.display = "none";
  } catch (e) {
    console.error(e);
    loadStatus.textContent = "Не удалось загрузить данные из HireTrack: " + e.message;
    loadStatus.classList.add("error");
  }
  render();
}

boot();
