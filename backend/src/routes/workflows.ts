import { Request, Response, Router } from 'express';
import {
  getQbeList,
  getWorkflowsList,
  getWorkflowTemplate,
  saveWorkflowTemplate,
  workflowsWriteTarget,
} from '../services/hiretrack-workflows-read';

// Viewer + draft editor for HireTrack NX Workflows. Reads go through the
// read-only DSN; the only write is POST /save (new draft copy, or overwrite of a
// template that is still a draft) and it needs WORKFLOWS_WRITE_ODBC_DSN.

export const workflowsRouter = Router();

function message(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

workflowsRouter.get('/', async (req: Request, res: Response) => {
  try {
    res.json({
      ...(await getWorkflowsList(req.query.refresh === '1')),
      writeEnabled: workflowsWriteTarget() !== null,
      fetchedAt: new Date().toISOString(),
    });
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

workflowsRouter.get('/qbe', async (req: Request, res: Response) => {
  try {
    res.json(await getQbeList(req.query.refresh === '1'));
  } catch (error) {
    res.status(502).json({ error: message(error) });
  }
});

workflowsRouter.post('/save', async (req: Request, res: Response) => {
  if (!workflowsWriteTarget()) {
    res.status(403).json({ error: 'Запись в HireTrack выключена на сервере.' });
    return;
  }
  const body = req.body ?? {};
  const mode = body.mode;
  const title = typeof body.title === 'string' ? body.title.trim() : '';
  if ((mode !== 'new' && mode !== 'update') || !title || typeof body.template !== 'object' || body.template === null) {
    res.status(400).json({ error: 'mode (new|update), title and template are required' });
    return;
  }
  const sourceWorkflowId = Number(body.sourceWorkflowId);
  const templateId = Number(body.templateId);
  if (mode === 'new' && !Number.isInteger(sourceWorkflowId)) {
    res.status(400).json({ error: 'sourceWorkflowId is required for a new copy' });
    return;
  }
  if (mode === 'update' && !Number.isInteger(templateId)) {
    res.status(400).json({ error: 'templateId is required to update a draft' });
    return;
  }
  try {
    res.json(await saveWorkflowTemplate({ mode, sourceWorkflowId, templateId, title, template: body.template }));
  } catch (error) {
    res.status(422).json({ error: message(error) });
  }
});
