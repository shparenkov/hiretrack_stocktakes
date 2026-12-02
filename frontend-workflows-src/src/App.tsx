import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import type { Edge } from '@xyflow/react';
import { Canvas } from './Canvas';
import { EditPanel } from './EditPanel';
import { buildGraph, GRID, NODE_WIDTH, questionKind, sortedQuestions } from './graph';
import {
  addStage,
  applyPositions,
  connect,
  deleteStage,
  positionsFromBounds,
  removeBranchOption,
  setNext,
  validate,
  ZERO_GUID,
  type Positions,
} from './model';
import type { QbeOption, SaveResult, Section, TemplateDetail, TemplateJson, WorkflowSummary } from './types';

const STATUS_RU: Record<number, string> = {
  0: 'черновик (проверен)',
  1: 'черновик',
  2: 'опубликован',
  3: 'опубликован, используется',
  4: 'заменён новой версией',
};
const TYPE_RU: Record<string, string> = { none: '—', job: 'проект', venue: 'площадка', equipment: 'оборудование' };
const TARGET_RU: Record<string, string> = { none: 'без привязки', eqType: 'тип оборудования', barcode: 'штрихкод' };

function fmtDate(iso: string | null): string {
  if (!iso) return '—';
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? '—' : d.toLocaleDateString('ru-RU');
}

function statusTone(status: number): 'draft' | 'live' | 'old' {
  if (status === 2 || status === 3) return 'live';
  if (status === 4) return 'old';
  return 'draft';
}

// The version to open first: newest published one, else the newest of any status.
function defaultTemplateId(w: WorkflowSummary): number | null {
  const sorted = [...w.templates].sort((a, b) => b.id - a.id);
  return (sorted.find((t) => t.status === 2 || t.status === 3) ?? sorted[0])?.id ?? null;
}

function highlightPlaceholders(text: string) {
  return text.split(/(\{[^}]+\})/g).map((part, i) =>
    /^\{[^}]+\}$/.test(part) ? (
      <span key={i} className="ph">
        {part}
      </span>
    ) : (
      part
    )
  );
}

function StagePanel({ section, onClose }: { section: Section; onClose: () => void }) {
  return (
    <aside className="panel">
      <div className="panel-head">
        <h3>{section.Title || '(без названия)'}</h3>
        <button className="icon-btn" onClick={onClose} aria-label="Закрыть">
          ×
        </button>
      </div>
      <div className="panel-tags">
        {section.IsStart && <span className="tag tag-start">старт</span>}
        {section.Branch && <span className="tag tag-branch">ветвление по баллам</span>}
      </div>
      {section.qbe && (
        <p className="panel-qbe">
          Действие: <b>{section.qbe.name}</b> <span className="muted">(QBE #{section.qbe.id})</span>
        </p>
      )}
      <ol className="panel-questions">
        {sortedQuestions(section).map((q) => {
          const k = questionKind(q);
          return (
            <li key={q.ID}>
              <div className="q-kind">
                {k.icon} {k.kind}
                {q.OutputOnly && <span className="muted"> · только вывод</span>}
              </div>
              <div className="q-text">{highlightPlaceholders(q.Text || q.Title || '')}</div>
              {q.Responses.filter((r) => r.Text !== 'User ignored this stage').length > 0 && (
                <div className="q-resp">
                  {q.Responses.filter((r) => r.Text !== 'User ignored this stage').map((r) => (
                    <span key={r.ID} className="chip">
                      {r.Text} · балл {r.Score}
                    </span>
                  ))}
                </div>
              )}
            </li>
          );
        })}
      </ol>
    </aside>
  );
}

interface SaveDialogProps {
  workflow: WorkflowSummary;
  status: number;
  writeEnabled: boolean;
  blockers: number;
  busy: boolean;
  error: string | null;
  onSave: (mode: 'new' | 'update', title: string) => void;
  onCancel: () => void;
}

function SaveDialog({ workflow, status, writeEnabled, blockers, busy, error, onSave, onCancel }: SaveDialogProps) {
  const canUpdate = status === 0 || status === 1;
  // a new copy is the safe default; overwriting a draft is an explicit choice
  const [mode, setMode] = useState<'new' | 'update'>('new');
  const [title, setTitle] = useState(`${workflow.title} (копия)`);
  const pick = (m: 'new' | 'update') => {
    setMode(m);
    setTitle(m === 'update' ? workflow.title : `${workflow.title} (копия)`);
  };
  return (
    <div className="modal-backdrop">
      <div className="modal">
        <h3>Сохранить в HireTrack</h3>
        <label className="radio">
          <input type="radio" checked={mode === 'new'} onChange={() => pick('new')} /> Новая копия-черновик
          <span className="muted small"> — исходный воркфлоу не меняется</span>
        </label>
        <label className={`radio${canUpdate ? '' : ' disabled'}`}>
          <input type="radio" checked={mode === 'update'} disabled={!canUpdate} onChange={() => pick('update')} /> Перезаписать этот черновик
          <span className="muted small">{canUpdate ? '' : ' — только для черновиков'}</span>
        </label>
        <label className="field">
          <span>Название воркфлоу</span>
          <input value={title} maxLength={100} onChange={(e) => setTitle(e.target.value)} />
        </label>
        <p className="muted small">
          Сохраняется как черновик (в NX его можно открыть, проверить и опубликовать). Тип, привязка и оборудование копируются из исходного воркфлоу.
        </p>
        {!writeEnabled && <p className="error-inline">Запись в HireTrack на сервере выключена.</p>}
        {blockers > 0 && <p className="error-inline">Сначала исправьте ошибки ({blockers}).</p>}
        {error && <p className="error-inline">{error}</p>}
        <div className="modal-actions">
          <button className="btn" onClick={onCancel} disabled={busy}>
            Отмена
          </button>
          <button className="btn btn-primary" disabled={busy || !writeEnabled || blockers > 0 || !title.trim()} onClick={() => onSave(mode, title.trim())}>
            {busy ? 'Сохраняю…' : 'Сохранить'}
          </button>
        </div>
      </div>
    </div>
  );
}

export function App() {
  const [workflows, setWorkflows] = useState<WorkflowSummary[]>([]);
  const [writeEnabled, setWriteEnabled] = useState(false);
  const [fetchedAt, setFetchedAt] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [loadingList, setLoadingList] = useState(true);
  const [templateId, setTemplateId] = useState<number | null>(null);
  const [detail, setDetail] = useState<TemplateDetail | null>(null);
  const [loadingTemplate, setLoadingTemplate] = useState(false);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [showArchived, setShowArchived] = useState(false);
  const [qbeList, setQbeList] = useState<QbeOption[]>([]);

  const [draft, setDraft] = useState<TemplateJson | null>(null); // working copy while editing
  const [dirty, setDirty] = useState(false);
  const [positions, setPositions] = useState<Positions>({});
  const [layoutTick, setLayoutTick] = useState(0); // bumps to re-fit the view after a layout reset
  const [reloadTick, setReloadTick] = useState(0);
  const [showIssues, setShowIssues] = useState(false);
  const [snap, setSnap] = useState(true);
  const [selectedEdge, setSelectedEdge] = useState<Edge | null>(null);
  const [saving, setSaving] = useState(false);
  const [saveOpen, setSaveOpen] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);
  const pendingPositions = useRef<Positions | null>(null);

  const editing = draft !== null;
  const template = draft ?? detail?.template ?? null;

  const loadList = useCallback(async (refresh = false) => {
    setLoadingList(true);
    try {
      const res = await fetch(`/api/workflows${refresh ? '?refresh=1' : ''}`, { credentials: 'same-origin' });
      if (!res.ok) throw new Error((await res.json().catch(() => ({}))).error || `HTTP ${res.status}`);
      const body = await res.json();
      setWorkflows(body.workflows);
      setWriteEnabled(Boolean(body.writeEnabled));
      setFetchedAt(body.fetchedAt);
      setError(null);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setLoadingList(false);
    }
  }, []);

  useEffect(() => {
    void loadList();
    fetch('/api/workflows/qbe', { credentials: 'same-origin' })
      .then((r) => (r.ok ? r.json() : { qbe: [] }))
      .then((b) => setQbeList(b.qbe ?? []))
      .catch(() => undefined);
  }, [loadList]);

  // open the template from the URL hash (#t=7) once the list is known
  useEffect(() => {
    if (templateId !== null || workflows.length === 0) return;
    const m = /t=(\d+)/.exec(window.location.hash);
    const fromHash = m ? Number(m[1]) : null;
    const known = workflows.some((w) => w.templates.some((t) => t.id === fromHash));
    setTemplateId(known ? fromHash : defaultTemplateId(workflows[0]));
  }, [workflows, templateId]);

  useEffect(() => {
    if (templateId === null) return;
    window.history.replaceState(null, '', `#t=${templateId}`);
    let cancelled = false;
    setLoadingTemplate(true);
    setSelectedId(null);
    fetch(`/api/workflows/templates/${templateId}${reloadTick ? '?refresh=1' : ''}`, { credentials: 'same-origin' })
      .then(async (res) => {
        if (!res.ok) throw new Error((await res.json().catch(() => ({}))).error || `HTTP ${res.status}`);
        return res.json() as Promise<TemplateDetail>;
      })
      .then((d) => {
        if (cancelled) return;
        setDetail(d);
        setDraft(null);
        setDirty(false);
        setPositions(pendingPositions.current ?? {});
        pendingPositions.current = null;
        setError(null);
      })
      .catch((e) => {
        if (!cancelled) setError(e instanceof Error ? e.message : String(e));
      })
      .finally(() => {
        if (!cancelled) setLoadingTemplate(false);
      });
    return () => {
      cancelled = true;
    };
  }, [templateId, reloadTick]);

  useEffect(() => {
    if (!dirty) return;
    const warn = (e: BeforeUnloadEvent) => e.preventDefault();
    window.addEventListener('beforeunload', warn);
    return () => window.removeEventListener('beforeunload', warn);
  }, [dirty]);

  const currentWorkflow = useMemo(
    () => workflows.find((w) => w.templates.some((t) => t.id === templateId)) ?? null,
    [workflows, templateId]
  );
  const currentTemplateSummary = currentWorkflow?.templates.find((t) => t.id === templateId) ?? null;

  const graph = useMemo(() => (template ? buildGraph(template, positions) : null), [template, positions]);
  const selectedSection = useMemo(() => template?.Sections.find((s) => s.ID === selectedId) ?? null, [template, selectedId]);
  const issues = useMemo(() => (template && editing ? validate(template) : []), [template, editing]);
  const errorCount = issues.filter((i) => i.level === 'error').length;
  const visible = workflows.filter((w) => showArchived || !w.archived);

  const currentPositions = useCallback((): Positions => {
    const out: Positions = {};
    graph?.nodes.forEach((n) => (out[n.id] = { x: n.position.x, y: n.position.y }));
    return out;
  }, [graph]);

  const confirmLeave = () => !dirty || window.confirm('Есть несохранённые правки. Отбросить их?');
  const openTemplate = (id: number | null) => {
    if (id === null || id === templateId || !confirmLeave()) return;
    setTemplateId(id);
  };

  const onMove = (id: string, pos: { x: number; y: number }) => {
    // freeze every stage where it is now, so later edits never re-run the auto layout
    setPositions((prev) => ({ ...currentPositions(), ...prev, [id]: pos }));
    if (editing) setDirty(true);
  };

  const startEdit = () => {
    if (!detail) return;
    setPositions(currentPositions());
    setDraft(structuredClone(detail.template));
    setDirty(false);
    setNotice(null);
  };
  const cancelEdit = () => {
    if (!confirmLeave()) return;
    setDraft(null);
    setDirty(false);
    setSaveOpen(false);
    setSelectedId(null);
  };
  const change = (t: TemplateJson) => {
    setDraft(t);
    setDirty(true);
  };

  const onAddStage = () => {
    if (!draft) return;
    const pos = currentPositions();
    const xs = Object.values(pos).map((p) => p.x);
    const ys = Object.values(pos).map((p) => p.y);
    const at = {
      x: Math.round(((xs.length ? Math.max(...xs) : 0) + NODE_WIDTH + 80) / GRID) * GRID,
      y: Math.round((ys.length ? Math.min(...ys) : 0) / GRID) * GRID,
    };
    const { template: next, id } = addStage(draft, 'Новый этап', at);
    setPositions({ ...pos, [id]: at });
    change(next);
    setSelectedId(id);
  };
  const onDeleteStage = (id: string) => {
    if (!draft) return;
    const name = draft.Sections.find((s) => s.ID === id)?.Title || 'этап';
    if (!window.confirm(`Удалить «${name}»? Связи с ним тоже исчезнут.`)) return;
    change(deleteStage(draft, id));
    setSelectedId(null);
  };
  const onConnect = (source: string, target: string, handle: string | null) => {
    if (draft) change(connect(draft, source, target, handle));
  };
  const onEdgesDelete = (edges: Edge[]) => {
    if (!draft) return;
    let next = draft;
    for (const e of edges) {
      if (e.data?.kind === 'branch') next = removeBranchOption(next, e.source, e.id);
      else next = setNext(next, e.source, ZERO_GUID);
    }
    change(next);
    setSelectedEdge(null);
  };

  // Delete / Backspace remove the selected connection (not while typing in a field).
  // Stages are only removed by their own button.
  useEffect(() => {
    if (!editing || !selectedEdge) return;
    const onKey = (ev: KeyboardEvent) => {
      if (ev.key !== 'Delete' && ev.key !== 'Backspace') return;
      const t = ev.target as HTMLElement | null;
      if (t && (t.tagName === 'INPUT' || t.tagName === 'TEXTAREA' || t.tagName === 'SELECT' || t.isContentEditable)) return;
      ev.preventDefault();
      onEdgesDelete([selectedEdge]);
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  });

  const layoutAuto = () => {
    setPositions({});
    setLayoutTick((n) => n + 1);
  };
  const alignToGrid = () => {
    const pos = currentPositions();
    const aligned: Positions = {};
    for (const [id, p] of Object.entries(pos)) aligned[id] = { x: Math.round(p.x / GRID) * GRID, y: Math.round(p.y / GRID) * GRID };
    setPositions(aligned);
    if (editing) setDirty(true);
  };
  const layoutFromNx = () => {
    if (!template) return;
    setPositions(positionsFromBounds(template));
    setLayoutTick((n) => n + 1);
  };

  const doSave = async (mode: 'new' | 'update', title: string) => {
    if (!draft || !currentWorkflow || templateId === null) return;
    setSaving(true);
    setSaveError(null);
    try {
      const pos = currentPositions();
      const res = await fetch('/api/workflows/save', {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          mode,
          sourceWorkflowId: currentWorkflow.id,
          templateId,
          title,
          template: applyPositions(draft, pos),
        }),
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(body.error || `HTTP ${res.status}`);
      const saved = body as SaveResult;
      pendingPositions.current = pos;
      setSaveOpen(false);
      setNotice(
        `Сохранено в HireTrack: воркфлоу №${saved.workflowId}, шаблон №${saved.templateId} (черновик). Откройте его в NX и проверьте.`
      );
      await loadList(true);
      if (saved.templateId === templateId) setReloadTick((n) => n + 1);
      else {
        setDirty(false);
        setTemplateId(saved.templateId);
      }
    } catch (e) {
      setSaveError(e instanceof Error ? e.message : String(e));
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="app">
      <header className="toolbar">
        <h1>Воркфлоу HireTrack</h1>
        <span className="hint">
          {editing ? 'Редактирование (пока только у вас в браузере)' : 'Просмотр'}
          {fetchedAt ? ` · данные на ${new Date(fetchedAt).toLocaleTimeString('ru-RU')}` : ''}
        </span>
        <span className="spacer" />
        <button className="btn" onClick={() => void loadList(true)} disabled={loadingList || editing}>
          {loadingList ? 'Загрузка…' : 'Обновить'}
        </button>
      </header>
      <div className="body">
        <nav className="side">
          <ul className="wf-list">
            {visible.map((w) => {
              const latest = w.templates.find((t) => t.id === defaultTemplateId(w));
              const runs = w.templates.reduce((n, t) => n + t.runs, 0);
              return (
                <li key={w.id}>
                  <button
                    className={`wf-item${currentWorkflow?.id === w.id ? ' active' : ''}`}
                    onClick={() => openTemplate(defaultTemplateId(w))}
                  >
                    <span className="wf-title">{w.title}</span>
                    <span className="wf-meta">
                      {latest && <span className={`dot dot-${statusTone(latest.status)}`} />}
                      {latest ? STATUS_RU[latest.status] : 'нет шаблонов'}
                    </span>
                    <span className="wf-meta muted">
                      {TYPE_RU[w.type] ?? w.type} · запусков: {runs}
                    </span>
                  </button>
                </li>
              );
            })}
          </ul>
          {workflows.some((w) => w.archived) && (
            <label className="small muted check">
              <input type="checkbox" checked={showArchived} onChange={(e) => setShowArchived(e.target.checked)} /> показать архивные
            </label>
          )}
        </nav>

        <main className="main">
          {error && <div className="error">Ошибка: {error}</div>}
          {notice && (
            <div className="notice">
              {notice}{' '}
              <button className="icon-btn" onClick={() => setNotice(null)} aria-label="Закрыть">
                ×
              </button>
            </div>
          )}
          {currentWorkflow && (
            <header className="bar">
              <div>
                <h2>{currentWorkflow.title}</h2>
                <div className="bar-meta small muted">
                  {TYPE_RU[currentWorkflow.type] ?? currentWorkflow.type} · привязка:{' '}
                  {TARGET_RU[currentWorkflow.targetGroup] ?? currentWorkflow.targetGroup}
                  {currentWorkflow.targets.length > 0 && (
                    <>
                      {': '}
                      {currentWorkflow.targets.map((t) => t.label).join(', ')}
                    </>
                  )}
                  {' · создан '}
                  {fmtDate(currentWorkflow.createdAt)}
                </div>
              </div>
              <div className="bar-tools">
                <label className="small">
                  Версия шаблона{' '}
                  <select value={templateId ?? ''} onChange={(e) => openTemplate(Number(e.target.value))} disabled={editing}>
                    {[...currentWorkflow.templates]
                      .sort((a, b) => b.id - a.id)
                      .map((t) => (
                        <option key={t.id} value={t.id}>
                          №{t.id} · {STATUS_RU[t.status]} · {fmtDate(t.modifiedAt)} · запусков {t.runs}
                        </option>
                      ))}
                  </select>
                </label>
                {!editing && (
                  <button className="btn btn-primary" onClick={startEdit} disabled={!detail || loadingTemplate}>
                    Редактировать
                  </button>
                )}
              </div>
            </header>
          )}

          {editing && (
            <div className="editbar">
              <span className="tag tag-edit">редактирование{dirty ? ' · есть правки' : ''}</span>
              <button className="btn" onClick={onAddStage}>
                + этап
              </button>
              <span className="small muted edit-hint" title="Потяните от выходной точки справа к левой точке другого этапа. У ветвления своя точка на каждую ветку, «+» добавляет новую. Delete удаляет выделенную связь.">связь: от выходной точки к левой точке другого этапа</span>
              <span className="spacer" />
              {selectedEdge && (
                <button className="btn btn-danger-inline" onClick={() => onEdgesDelete([selectedEdge])}>
                  Удалить связь
                </button>
              )}
              {issues.length > 0 && (
                <button className={`btn issues-btn${errorCount ? ' has-errors' : ''}`} onClick={() => setShowIssues((v) => !v)}>
                  {errorCount ? `ошибок: ${errorCount}` : ''}
                  {errorCount && issues.length > errorCount ? ' · ' : ''}
                  {issues.length > errorCount ? `замечаний: ${issues.length - errorCount}` : ''}
                </button>
              )}
              <button className="btn" onClick={cancelEdit}>
                Отмена
              </button>
              <button
                className="btn btn-primary"
                onClick={() => {
                  setSaveError(null);
                  setSaveOpen(true);
                }}
                disabled={!dirty}
              >
                Сохранить…
              </button>
            </div>
          )}
          {editing && showIssues && issues.length > 0 && (
            <ul className="issues">
              {issues.map((i, n) => (
                <li key={n} className={`issue issue-${i.level}`} onClick={() => i.stageId && setSelectedId(i.stageId)}>
                  <b>{i.level === 'error' ? 'Ошибка' : 'Замечание'}:</b> {i.text}
                </li>
              ))}
            </ul>
          )}

          <div className="canvas">
            {loadingTemplate && <div className="overlay">Читаю шаблон…</div>}
            {!loadingTemplate && !graph && !error && <div className="overlay muted">Выберите воркфлоу слева</div>}
            {graph && (
              <Canvas
                nodes={graph.nodes}
                edges={graph.edges}
                viewKey={`${detail?.id}:${layoutTick}:${editing ? 'e' : 'v'}`}
                selectedId={selectedId}
                editing={editing}
                snap={snap}
                onSelect={setSelectedId}
                onMove={onMove}
                onConnect={onConnect}
                onEdgesDelete={onEdgesDelete}
                onEdgeSelect={setSelectedEdge}
              />
            )}
            {graph && (
              <div className="layout-tools">
                <span className="small muted">Раскладка:</span>
                <button className="btn btn-small" onClick={layoutAuto}>
                  авто
                </button>
                <button className="btn btn-small" onClick={layoutFromNx} title="Позиции блоков, как они сохранены в NX">
                  как в NX
                </button>
                <span className="tools-sep" />
                <label className="small check-inline">
                  <input type="checkbox" checked={snap} onChange={(e) => setSnap(e.target.checked)} /> привязка к сетке
                </label>
                <button className="btn btn-small" onClick={alignToGrid} title="Подвинуть все блоки к узлам сетки">
                  выровнять
                </button>
              </div>
            )}
            {selectedSection && template && editing && (
              <EditPanel
                key={selectedSection.ID}
                template={template}
                section={selectedSection}
                qbe={qbeList}
                onChange={change}
                onDelete={() => onDeleteStage(selectedSection.ID)}
                onClose={() => setSelectedId(null)}
              />
            )}
            {selectedSection && !editing && <StagePanel section={selectedSection} onClose={() => setSelectedId(null)} />}
          </div>
        </main>
      </div>
      {saveOpen && currentWorkflow && currentTemplateSummary && (
        <SaveDialog
          workflow={currentWorkflow}
          status={currentTemplateSummary.status}
          writeEnabled={writeEnabled}
          blockers={errorCount}
          busy={saving}
          error={saveError}
          onSave={(mode, title) => void doSave(mode, title)}
          onCancel={() => setSaveOpen(false)}
        />
      )}
    </div>
  );
}
