import { spawn } from 'child_process';
import path from 'path';

// Deliberately a separate spawn helper from hiretrack-odbc-read.ts, pointing
// at its own bridge script (hiretrack_crew_read.py) and its own DSN env var
// (CREW_ODBC_DSN) - unrelated queries/tables from the stock-take read path.

interface BridgeResponse<T> {
  ok: boolean;
  result?: T;
  error?: string;
}

export interface CrewBookingsPosition {
  // Real CrewPositions.IDX - the stable key writes (assign/unassign/
  // sync-shifts) now address directly, instead of re-deriving "the Nth
  // position" by index at write time.
  positionId: number;
  role: string;
  // Raw CrewType id - only used to fetch affinity/skills candidate data
  // (see CrewCandidate below); role/position above are the display text.
  crewTypeId: number | null;
  position: string;
  description: string;
  status: 'Unprocessed' | 'Pencilled' | 'Booked';
  assignee: string | null;
  qtyPerDay: number[];
  crewId: number;
  roleNotes: string;
  shiftIds: (number | null)[];
  shiftNotes: string[];
  // TShiftStatus per day (0 Unprocessed/"Not Allocated", 2 Pencilled, 3
  // Booked); null where no CrewShifts row exists that day for this position.
  shiftStatuses: (number | null)[];
}

export interface CrewBookingsPhase {
  name: string;
  start: string;
  end: string;
  positions: CrewBookingsPosition[];
}

export interface CrewHeat {
  score: number; // integer 0..10
  pct: number; // model probability, 0..100 (shown only in the tooltip)
  reasons: Array<{ text: string; sign: 1 | -1 }>;
}

export interface CrewBookingsJob {
  id: string;
  status: string;
  statusRank: number;
  name: string;
  start: string;
  end: string;
  activityStart: string;
  activityEnd: string;
  crewBoss: string;
  // JOBS."SalesPerson" resolved through Users.UserName ("А. Сажин") - the
  // grid shows this instead of crewBoss (2026-12-04).
  salesperson: string;
  // Градусник: 0 (cold) .. 10 (hot) = how likely a Запрос/Бронь job is to
  // happen, with plain-language reasons. null for other statuses or if the
  // score could not be computed (see heatError in CrewBookingsData).
  heat: CrewHeat | null;
  // true when the job has no crew data at all (only returned by the global
  // search - the window list hides such jobs).
  noCrew: boolean;
  // Set when the crew days sit >= 3 days outside the job's own dates (HireTrack
  // does not move crew days when job dates are edited): how many days the crew
  // starts before the job / ends after it.
  crewOutside: { before: number; after: number } | null;
  client: string;
  jobType: string;
  venue: string;
  // Raw ids for the optional affinity feature - crewBossId is the same
  // person as crewBoss above (Name2.NameCounter), handlerId is
  // JOBS."Handler" (Users.UID, a HireTrack staff account - unrelated to
  // Name2/crew people).
  crewBossId: number | null;
  handlerId: number | null;
  phases: CrewBookingsPhase[];
}

export interface CrewBookingsData {
  jobs: CrewBookingsJob[];
  crewRoster: string[];
  // Set when the градусник could not be computed (jobs then have heat: null).
  heatError?: string;
  // Training info of the градусник model + result of the last quarterly retrain.
  heatModel?: {
    trained?: string | null;
    holdoutAuc?: number | null;
    nRows?: number | null;
    lastRun?: { runAt: string | null; accepted: boolean; reasons: string[]; error: string | null };
  };
  // When this snapshot was actually pulled from HireTrack (not when this
  // particular HTTP response was served - a request can be served straight
  // from the cache below) - lets the frontend show a real "data as of..."
  // freshness indicator instead of just "when did my browser last ask".
  fetchedAt: string;
}

export interface CrewJobDetail {
  jobRef: string;
  phases: CrewBookingsPhase[];
  fetchedAt: string;
}

export interface CrewAttributeInfo {
  description: string;
  expiryDate: string | null;
  expired: boolean;
}

export interface CrewAffinityScore {
  score: number;
  isNegative: boolean;
}

// Optional affinity/skills enrichment for the assignee picker (off by
// default in the UI, a separate toggle) - see the "Surface crew affinity..."
// plan. Mirrors a query pattern found via strings analysis of the HireTrack
// NX client binary itself.
export interface CrewCandidate {
  name: string;
  rating: number;
  attributes: CrewAttributeInfo[];
  handlerAffinity: CrewAffinityScore | null;
  crewBossAffinity: CrewAffinityScore | null;
}

export interface CrewCandidatesResult {
  candidates: CrewCandidate[];
  fetchedAt: string;
}

export interface CrewEquipmentLine {
  name: string;
  // NOMINAL.NominalDescription of the item's default nominal (e.g.
  // "Барабанное оборудование"); "" for free-text lines and items without one.
  nominalDescription: string;
  category: string;
  // 0 for free-text lines (HireTrack stores no meaningful quantity there).
  quantity: number;
  notes: string;
  isFreeText: boolean;
}

export interface CrewEquipmentSection {
  title: string;
  lines: CrewEquipmentLine[];
}

export interface CrewEquipmentList {
  title: string;
  reference: string;
  status: string;
  dateOut: string | null;
  dateBack: string | null;
  sections: CrewEquipmentSection[];
}

// Equipment lists for one job - backs the Excel export button on each job
// row (see crew-equipment-xlsx.ts).
export interface CrewJobEquipment {
  job: {
    reference: string;
    title: string;
    status: string;
    dueOut: string | null;
    dueBack: string | null;
    crewBoss: string;
    client: string;
    venue: string;
  };
  eqlists: CrewEquipmentList[];
}

function resolveBridgePath() {
  return path.resolve(process.cwd(), 'backend', 'python', 'hiretrack_crew_read.py');
}

function runCrewOdbcRead<T>(request: Record<string, unknown>): Promise<T> {
  const pythonExecutable = process.env.HIRETRACK_PYTHON || 'python';
  const timeoutMs = Number(process.env.CREW_ODBC_TIMEOUT_MS || 90000);
  const responseLimit = Number(process.env.CREW_ODBC_RESPONSE_LIMIT || 64_000_000);

  return new Promise<T>((resolve, reject) => {
    const child = spawn(pythonExecutable, [resolveBridgePath()], {
      env: process.env,
      windowsHide: true,
      stdio: ['pipe', 'pipe', 'pipe'],
    });
    let stdout = '';
    let stderr = '';
    let settled = false;

    const finish = (callback: () => void) => {
      if (settled) {
        return;
      }
      settled = true;
      clearTimeout(timer);
      callback();
    };

    const timer = setTimeout(() => {
      child.kill();
      finish(() => reject(new Error(`Crew ODBC read timed out after ${timeoutMs}ms.`)));
    }, timeoutMs);

    child.stdout.setEncoding('utf8');
    child.stderr.setEncoding('utf8');
    child.stdout.on('data', (chunk: string) => {
      stdout += chunk;
      if (stdout.length > responseLimit) {
        child.kill();
        finish(() => reject(new Error('Crew ODBC read response exceeded the configured size limit.')));
      }
    });
    child.stderr.on('data', (chunk: string) => {
      stderr = (stderr + chunk).slice(-16_000);
    });
    child.on('error', (error) => {
      finish(() => reject(new Error(`Unable to start crew ODBC read bridge: ${error.message}`)));
    });
    child.on('close', (code) => {
      finish(() => {
        let response: BridgeResponse<T>;
        try {
          response = JSON.parse(stdout) as BridgeResponse<T>;
        } catch {
          reject(new Error(`Invalid response from crew ODBC read bridge: ${stderr || stdout || `exit ${code}`}`));
          return;
        }
        if (code !== 0 || !response.ok) {
          reject(new Error(response.error || stderr || `Crew ODBC read bridge exited with code ${code}.`));
          return;
        }
        resolve(response.result as T);
      });
    });

    child.stdin.end(JSON.stringify(request));
  });
}

const configuredCacheMs = Number(process.env.CREW_ODBC_CACHE_MS || 30000);
const cacheMs = Number.isFinite(configuredCacheMs) ? Math.max(0, configuredCacheMs) : 30000;

// Keyed by "windowStart|windowEnd" rather than a single global cache - the
// job list is now scoped to whatever date window the caller asked for (see
// hiretrack_crew_read.py's _candidate_jobs docstring, 2026-09-10), so
// different windows are genuinely different result sets. Bounded to a
// handful of entries since in practice everyone's clustered around a small
// number of windows (mostly "today") - not meant to cache someone scrubbing
// through years of history.
const MAX_CACHE_ENTRIES = 20;
const dataCache = new Map<string, { expiresAt: number; data: CrewBookingsData }>();
const pendingReads = new Map<string, Promise<CrewBookingsData>>();

function cacheKey(windowStart: string, windowEnd: string) {
  return `${windowStart}|${windowEnd}`;
}

function refreshCrewData(windowStart: string, windowEnd: string): Promise<CrewBookingsData> {
  const key = cacheKey(windowStart, windowEnd);
  let pending = pendingReads.get(key);
  if (!pending) {
    pending = runCrewOdbcRead<Omit<CrewBookingsData, 'fetchedAt'>>({
      operation: 'crew-data',
      windowStart,
      windowEnd,
    })
      .then((raw) => {
        const data: CrewBookingsData = { ...raw, fetchedAt: new Date().toISOString() };
        dataCache.set(key, { expiresAt: Date.now() + cacheMs, data });
        if (dataCache.size > MAX_CACHE_ENTRIES) {
          const oldestKey = dataCache.keys().next().value;
          if (oldestKey !== undefined) dataCache.delete(oldestKey);
        }
        return data;
      })
      .finally(() => {
        pendingReads.delete(key);
      });
    pendingReads.set(key, pending);
  }
  return pending;
}

export async function getCrewBookingsData(options: {
  windowStart: string;
  windowEnd: string;
  forceRefresh?: boolean;
}): Promise<CrewBookingsData> {
  const { windowStart, windowEnd, forceRefresh } = options;
  const key = cacheKey(windowStart, windowEnd);
  const cached = dataCache.get(key);
  if (forceRefresh || !cached) {
    return refreshCrewData(windowStart, windowEnd);
  }
  if (cached.expiresAt <= Date.now()) {
    void refreshCrewData(windowStart, windowEnd).catch((error) => {
      console.error('Background crew-bookings refresh failed:', error);
    });
  }
  return cached.data;
}

// Position/shift detail for one job, fetched on demand (job row expanded,
// or a periodic refresh while it stays expanded) rather than folded into
// the list above - see hiretrack_crew_read.py's read_crew_list() docstring
// for why the two are split. Deliberately uncached: scoped to one job, this
// is fast enough (confirmed live: ~1s even for the largest job in
// production) that every call can just hit HireTrack directly and always
// be current.
export async function getCrewJobDetail(jobRef: string): Promise<CrewJobDetail> {
  const raw = await runCrewOdbcRead<Omit<CrewJobDetail, 'fetchedAt'>>({ operation: 'crew-job-detail', jobRef });
  return { ...raw, fetchedAt: new Date().toISOString() };
}

// Global job search by number/title, ignoring the date window and status
// filter (2026-12-04). Uncached: one JOBS scan (~0.1s) + the same cheap
// per-job lookups as the list, only for the (<=60) matches.
export interface CrewJobSearchResult {
  jobs: CrewBookingsJob[];
  // Matches that exist in HireTrack but are not in the enhanced crew module.
  notCrewing: string[];
  truncated: boolean;
  heatError?: string;
}

export async function searchCrewJobs(terms: string[]): Promise<CrewJobSearchResult> {
  return runCrewOdbcRead<CrewJobSearchResult>({ operation: 'crew-job-search', terms });
}

// Uncached, same reasoning as getCrewJobDetail - one job's lists, ~0.5-1.5s
// live, and an export should always reflect the list as it is right now.
export async function getCrewJobEquipment(jobRef: string): Promise<CrewJobEquipment> {
  return runCrewOdbcRead<CrewJobEquipment>({ operation: 'crew-job-equipment', jobRef });
}

// HireTrack companies used on at least one job as client / venue / payer,
// with per-role job counts - backs the client-links matching page. Cached a
// few minutes: three GROUP BYs on JOBS plus the Company table, and the
// underlying data changes slowly.
export interface LinkableCompany {
  id: number;
  name: string;
  town: string;
  phone: string;
  email: string;
  archived: boolean;
  jobs: { client: number; venue: number; payer: number };
}

let linkableCompaniesCache: { at: number; data: LinkableCompany[] } | null = null;

export async function getLinkableCompanies(forceRefresh = false): Promise<LinkableCompany[]> {
  const now = Date.now();
  if (!forceRefresh && linkableCompaniesCache && now - linkableCompaniesCache.at < 5 * 60_000) {
    return linkableCompaniesCache.data;
  }
  const data = await runCrewOdbcRead<LinkableCompany[]>({ operation: 'linkable-companies' });
  linkableCompaniesCache = { at: now, data };
  return data;
}

// Deliberately uncached, same reasoning as getCrewJobDetail - scoped to the
// ~100-person active roster, fast enough to always hit live.
export async function getCrewCandidates(params: {
  crewTypeId: number | null;
  handlerId: number | null;
  crewBossId: number | null;
}): Promise<CrewCandidatesResult> {
  const raw = await runCrewOdbcRead<Omit<CrewCandidatesResult, 'fetchedAt'>>({
    operation: 'crew-candidates',
    ...params,
  });
  return { ...raw, fetchedAt: new Date().toISOString() };
}
