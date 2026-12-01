import { Request, Response, Router } from 'express';
import { getWorkflowsList, getWorkflowTemplate } from '../services/hiretrack-workflows-read';

// Viewer for HireTrack NX Workflows. Read-only: nothing here writes to
// HireTrack (the editor, when it comes, will be a separate write path).

export const workflowsRouter = Router();

function message(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

workflowsRouter.get('/', async (req: Request, res: Response) => {
  try {
    res.json({ ...(await getWorkflowsList(req.query.refresh === '1')), fetchedAt: new Date().toISOString() });
  } catch (error) {
    res.status(502).json({ error: message(error) });
  }
});

workflowsRouter.get('/templates/:id', async (req: Request, res: Response) => {
  const id = Number(req.params.id);
  if (!Number.isInteger(id) || id <= 0) {
    res.status(400).json({ error: 'invalid template id' });
    return;
  }
  try {
    res.json(await getWorkflowTemplate(id, req.query.refresh === '1'));
  } catch (error) {
    res.status(502).json({ error: message(error) });
  }
});
