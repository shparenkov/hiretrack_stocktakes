import { spawn } from 'child_process';
import path from 'path';

// Read-only access to HireTrack NX Workflows for the /workflows/ viewer. Own
// bridge script and own DSN env var (WORKFLOWS_ODBC_DSN, defaults to the
// read-only "HireTrack DSN"), unrelated to the stock-take / crew read paths.

interface BridgeResponse<T> {
  ok: boolean;
  result?: T;
  error?: string;
}

export interface WorkflowTemplateSummary {
  id: number;
  workflowId: number;
  status: number;
  statusName: string;
  modifiedAt: string | null;
  modifiedBy: number | null;
  size: number;
  runs: number;
  lastRun: string | null;
}

export interface WorkflowSummary {
  id: number;
  title: string;
  type: string;
  targetGroup: string;
  forms: number;
  archived: boolean;
  version: number;
  createdAt: string | null;
  createdBy: number | null;
  templates: WorkflowTemplateSummary[];
  targets: { id: number; label: string }[];
}

export interface WorkflowsList {
  workflows: WorkflowSummary[];
}

export interface WorkflowTemplateDetail {
  id: number;
  workflowId: number;
  status: number;
  statusName: string;
  modifiedAt: string | null;
  // Raw NX template JSON ({ MetaDataCollection, Sections }); each Section also
  // carries `qbe` ({id, name} | null) resolved from its APIKey.
  template: Record<string, unknown>;
}

function resolveBridgePath(script: string) {
  return path.resolve(process.cwd(), 'backend', 'python', script);
}

function runBridge<T>(request: Record<string, unknown>, script = 'hiretrack_workflows_read.py'): Promise<T> {
  const pythonExecutable = process.env.HIRETRACK_PYTHON || 'python';
  const timeoutMs = Number(process.env.WORKFLOWS_ODBC_TIMEOUT_MS || 90000);
  const responseLimit = Number(process.env.WORKFLOWS_ODBC_RESPONSE_LIMIT || 64_000_000);

  return new Promise<T>((resolve, reject) => {
    const child = spawn(pythonExecutable, [resolveBridgePath(script)], {
      env: process.env,
      windowsHide: true,
      stdio: ['pipe', 'pipe', 'pipe'],
    });
    let stdout = '';
    let stderr = '';
    let settled = false;

    const finish = (callback: () => void) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      callback();
    };

    const timer = setTimeout(() => {
      child.kill();
      finish(() => reject(new Error(`HireTrack workflows read timed out after ${timeoutMs}ms.`)));
    }, timeoutMs);

    child.stdout.setEncoding('utf8');
    child.stderr.setEncoding('utf8');
    child.stdout.on('data', (chunk: string) => {
      stdout += chunk;
      if (stdout.length > responseLimit) {
        child.kill();
        finish(() => reject(new Error('HireTrack workflows response exceeded the configured size limit.')));
      }
    });
    child.stderr.on('data', (chunk: string) => {
      stderr = (stderr + chunk).slice(-16_000);
    });
    child.on('error', (error) => {
      finish(() => reject(new Error(`Unable to start HireTrack workflows bridge: ${error.message}`)));
    });
    child.on('close', (code) => {
      finish(() => {
        let response: BridgeResponse<T>;
        try {
          response = JSON.parse(stdout) as BridgeResponse<T>;
        } catch {
          reject(new Error(`Invalid response from HireTrack workflows bridge: ${stderr || stdout || `exit ${code}`}`));
          return;
        }
        if (code !== 0 || !response.ok) {
          reject(new Error(response.error || stderr || `HireTrack workflows bridge exited with code ${code}.`));
          return;
        }
        resolve(response.result as T);
      });
    });

    child.stdin.end(JSON.stringify(request));
  });
}

// Small TTL cache: the list is a handful of rows, templates are tens of KB read
// in 200-char slices (hundreds of tiny queries), so don't redo that per click.
const CACHE_TTL_MS = Number(process.env.WORKFLOWS_CACHE_TTL_MS || 60_000);
const cache = new Map<string, { at: number; value: unknown }>();

async function cached<T>(key: string, force: boolean, load: () => Promise<T>): Promise<T> {
  const hit = cache.get(key);
  if (!force && hit && Date.now() - hit.at < CACHE_TTL_MS) return hit.value as T;
  const value = await load();
  cache.set(key, { at: Date.now(), value });
  return value;
}

export function getWorkflowsList(force = false): Promise<WorkflowsList> {
  return cached('list', force, () => runBridge<WorkflowsList>({ operation: 'workflows-list' }));
}

export function getWorkflowTemplate(templateId: number, force = false): Promise<WorkflowTemplateDetail> {
  return cached(`tpl:${templateId}`, force, () =>
    runBridge<WorkflowTemplateDetail>({ operation: 'workflows-template', templateId })
  );
}

export interface QbeOption {
  id: number;
  name: string;
  apiKey: string;
}

export function getQbeList(force = false): Promise<{ qbe: QbeOption[] }> {
  return cached('qbe', force, () => runBridge<{ qbe: QbeOption[] }>({ operation: 'qbe-list' }));
}

// ---- Write path (editor). Off unless WORKFLOWS_WRITE_ODBC_DSN is set: the
// bridge takes the DSN from that variable and has no default, so the viewer's
// read-only DSN can never be written through by accident.

export function workflowsWriteTarget(): string | null {
  return process.env.WORKFLOWS_WRITE_ODBC_DSN || null;
}

export interface SaveResult {
  workflowId: number;
  templateId: number;
  size: number;
  dsn: string;
}

export async function saveWorkflowTemplate(request: {
  mode: 'new' | 'update';
  sourceWorkflowId?: number;
  templateId?: number;
  title: string;
  template: unknown;
}): Promise<SaveResult> {
  if (!workflowsWriteTarget()) throw new Error('Запись в HireTrack выключена (WORKFLOWS_WRITE_ODBC_DSN не задан).');
  const result = await runBridge<SaveResult>(
    { ...request, operation: request.mode === 'new' ? 'save-new' : 'save-update' },
    'hiretrack_workflows_write.py'
  );
  cache.clear(); // list and templates changed
  return result;
}
