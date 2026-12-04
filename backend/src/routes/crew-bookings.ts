import { Request, Response, Router } from 'express';
import { z } from 'zod';
import {
  getCrewBookingsData,
  getCrewCandidates,
  getCrewJobDetail,
  getCrewJobEquipment,
  searchCrewJobs,
} from '../services/hiretrack-crew-read';
import { crewEquipmentFileName, renderCrewEquipmentXlsx } from '../services/crew-equipment-xlsx';
import {
  assignCrewPosition,
  setCrewRoleNote,
  setCrewShiftNote,
  syncCrewShifts,
  unassignCrewPosition,
} from '../services/hiretrack-crew-write';

// Sent back on every position write so the bridge can detect that HireTrack
// (or another browser tab) already changed this position since the page
// last loaded it - see check_not_stale() in hiretrack_crew_write.py.
const staleCheckFields = {
  expectedStatus: z.enum(['Unprocessed', 'Pencilled', 'Booked']).optional(),
  expectedAssignee: z.string().nullable().optional(),
};

const assignSchema = z.object({
  positionId: z.coerce.number().int(),
  personName: z.string().min(1),
  offerStatus: z.enum(['pencilled', 'booked']),
  ...staleCheckFields,
});

const unassignSchema = z.object({
  positionId: z.coerce.number().int(),
  ...staleCheckFields,
});

const syncShiftsSchema = z.object({
  positionId: z.coerce.number().int(),
  ...staleCheckFields,
});

const roleNoteSchema = z.object({
  crewId: z.coerce.number().int(),
  notes: z.string().max(4000),
});

const shiftNoteSchema = z.object({
  shiftId: z.coerce.number().int(),
  notes: z.string().max(4000),
});

export const crewBookingsRouter = Router();

// The write bridge raises a plain ValueError with a "CONFLICT: " prefix
// when the optimistic-concurrency check fails - surfaced as 409 so the
// frontend can show a distinct "data is stale, refresh" message instead of
// a generic failure.
function handleWriteError(res: Response, error: unknown) {
  const message = error instanceof Error ? error.message : String(error);
  const conflictPrefix = 'CONFLICT: ';
  if (message.startsWith(conflictPrefix)) {
    res.status(409).json({ error: message.slice(conflictPrefix.length), conflict: true });
    return;
  }
  res.status(502).json({ error: message });
}

const isoDatePattern = /^\d{4}-\d{2}-\d{2}$/;

crewBookingsRouter.get('/data', async (req: Request, res: Response) => {
  const windowStart = typeof req.query.windowStart === 'string' ? req.query.windowStart : '';
  const windowEnd = typeof req.query.windowEnd === 'string' ? req.query.windowEnd : '';
  if (!isoDatePattern.test(windowStart) || !isoDatePattern.test(windowEnd)) {
    res.status(400).json({ error: "'windowStart' and 'windowEnd' query params (YYYY-MM-DD) are required" });
    return;
  }
  try {
    const forceRefresh = req.query.refresh === '1' || req.query.refresh === 'true';
    const data = await getCrewBookingsData({ windowStart, windowEnd, forceRefresh });
    res.json(data);
  } catch (error) {
    res.status(502).json({ error: error instanceof Error ? error.message : String(error) });
  }
});

// Global search by job number / title - independent of the date window and
// the status filter. GET /search?term=7675&term=Звери (repeat `term`).
crewBookingsRouter.get('/search', async (req: Request, res: Response) => {
  const raw = req.query.term;
  const terms = (Array.isArray(raw) ? raw : raw === undefined ? [] : [raw])
    .filter((t): t is string => typeof t === 'string')
    .map((t) => t.trim().slice(0, 80))
    .filter((t) => t.length > 0)
    .slice(0, 8);
  try {
    const data = await searchCrewJobs(terms);
    res.json(data);
  } catch (error) {
    res.status(502).json({ error: error instanceof Error ? error.message : String(error) });
  }
});

crewBookingsRouter.get('/job-detail', async (req: Request, res: Response) => {
  const jobRef = typeof req.query.jobRef === 'string' ? req.query.jobRef : '';
  if (!jobRef) {
    res.status(400).json({ error: "'jobRef' query param is required" });
    return;
  }
  try {
    const data = await getCrewJobDetail(jobRef);
    res.json(data);
  } catch (error) {
    res.status(502).json({ error: error instanceof Error ? error.message : String(error) });
  }
});

// Excel export of one job's equipment lists - see crew-equipment-xlsx.ts.
crewBookingsRouter.get('/job-equipment.xlsx', async (req: Request, res: Response) => {
  const jobRef = typeof req.query.jobRef === 'string' ? req.query.jobRef : '';
  if (!jobRef) {
    res.status(400).json({ error: "'jobRef' query param is required" });
    return;
  }
  try {
    const data = await getCrewJobEquipment(jobRef);
    // One timestamp for both the file name and the "Выгружено" line inside.
    const generatedAt = new Date();
    const xlsx = await renderCrewEquipmentXlsx(data, generatedAt);
    // The name is Cyrillic - RFC 5987 filename* carries the real one (the
    // frontend reads it back from this header), plain ASCII fallback for
    // clients that ignore it. encodeURIComponent leaves ' ( ) * alone, which
    // RFC 5987 does not allow unescaped.
    const filename = crewEquipmentFileName(data.job, generatedAt);
    const encodedName = encodeURIComponent(filename).replace(
      /['()*]/g,
      (c) => `%${c.charCodeAt(0).toString(16).toUpperCase()}`
    );
    res.setHeader('Content-Type', 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet');
    res.setHeader('Content-Disposition', `attachment; filename="equipment.xlsx"; filename*=UTF-8''${encodedName}`);
    res.setHeader('Content-Length', String(xlsx.length));
    res.send(xlsx);
  } catch (error) {
    res.status(502).json({ error: error instanceof Error ? error.message : String(error) });
  }
});

function parseOptionalId(value: unknown): number | null {
  if (typeof value !== 'string' || value === '') {
    return null;
  }
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : null;
}

crewBookingsRouter.get('/candidates', async (req: Request, res: Response) => {
  try {
    const data = await getCrewCandidates({
      crewTypeId: parseOptionalId(req.query.crewTypeId),
      handlerId: parseOptionalId(req.query.handlerId),
      crewBossId: parseOptionalId(req.query.crewBossId),
    });
    res.json(data);
  } catch (error) {
    res.status(502).json({ error: error instanceof Error ? error.message : String(error) });
  }
});

crewBookingsRouter.post('/assign', async (req: Request, res: Response) => {
  const parsed = assignSchema.safeParse(req.body);
  if (!parsed.success) {
    res.status(400).json({ error: parsed.error.message });
    return;
  }
  try {
    const result = await assignCrewPosition(parsed.data);
    res.json(result);
  } catch (error) {
    handleWriteError(res, error);
  }
});

crewBookingsRouter.post('/unassign', async (req: Request, res: Response) => {
  const parsed = unassignSchema.safeParse(req.body);
  if (!parsed.success) {
    res.status(400).json({ error: parsed.error.message });
    return;
  }
  try {
    const result = await unassignCrewPosition(parsed.data);
    res.json(result);
  } catch (error) {
    handleWriteError(res, error);
  }
});

crewBookingsRouter.post('/sync-shifts', async (req: Request, res: Response) => {
  const parsed = syncShiftsSchema.safeParse(req.body);
  if (!parsed.success) {
    res.status(400).json({ error: parsed.error.message });
    return;
  }
  try {
    const result = await syncCrewShifts(parsed.data);
    res.json(result);
  } catch (error) {
    handleWriteError(res, error);
  }
});

crewBookingsRouter.post('/role-note', async (req: Request, res: Response) => {
  const parsed = roleNoteSchema.safeParse(req.body);
  if (!parsed.success) {
    res.status(400).json({ error: parsed.error.message });
    return;
  }
  try {
    const result = await setCrewRoleNote(parsed.data);
    res.json(result);
  } catch (error) {
    res.status(502).json({ error: error instanceof Error ? error.message : String(error) });
  }
});

crewBookingsRouter.post('/shift-note', async (req: Request, res: Response) => {
  const parsed = shiftNoteSchema.safeParse(req.body);
  if (!parsed.success) {
    res.status(400).json({ error: parsed.error.message });
    return;
  }
  try {
    const result = await setCrewShiftNote(parsed.data);
    res.json(result);
  } catch (error) {
    res.status(502).json({ error: error instanceof Error ? error.message : String(error) });
  }
});
