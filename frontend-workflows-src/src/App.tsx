import { useCallback, useEffect, useMemo, useState } from 'react';
import {
  Background,
  Controls,
  Handle,
  MarkerType,
  MiniMap,
  Position,
  ReactFlow,
  type Node,
  type NodeProps,
} from '@xyflow/react';
import { buildGraph, questionKind, sortedQuestions, type StageNodeData } from './graph';
import type { Section, TemplateDetail, WorkflowSummary } from './types';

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

function StageNode({ data, selected }: NodeProps<Node<StageNodeData>>) {
  const { section, rows, isEnd } = data;
  return (
    <div className={`stage${selected ? ' selected' : ''}${section.IsStart ? ' start' : ''}`}>
      <Handle type="target" position={Position.Left} />
      <div className="stage-head">
        <span className="stage-title" title={section.Title}>
          {section.Title || '(без названия)'}
        </span>
        {section.IsStart && <span className="tag tag-start">старт</span>}
        {section.Branch && <span className="tag tag-branch">ветвление</span>}
        {isEnd && <span className="tag tag-end">конец</span>}
      </div>
      <ul className="stage-rows">
        {rows.length === 0 && <li className="row muted">нет вопросов</li>}
        {rows.map((r) => (
          <li className="row" key={r.id} title={`${r.kind}: ${r.text}`}>
            <span className="row-icon">{r.icon}</span>
            <span className="row-text">{r.text || r.kind}</span>
          </li>
        ))}
      </ul>
      {section.qbe && (
        <div className="stage-qbe" title="Действие (QBE) при прохождении этапа">
          ⚙ {section.qbe.name}
        </div>
      )}
      <Handle type="source" position={Position.Right} />
    </div>
  );
}

const nodeTypes = { stage: StageNode };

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

export function App() {
  const [workflows, setWorkflows] = useState<WorkflowSummary[]>([]);
  const [fetchedAt, setFetchedAt] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loadingList, setLoadingList] = useState(true);
  const [templateId, setTemplateId] = useState<number | null>(null);
  const [detail, setDetail] = useState<TemplateDetail | null>(null);
  const [loadingTemplate, setLoadingTemplate] = useState(false);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [showArchived, setShowArchived] = useState(false);

  const loadList = useCallback(async (refresh = false) => {
    setLoadingList(true);
    try {
      const res = await fetch(`/api/workflows${refresh ? '?refresh=1' : ''}`, { credentials: 'same-origin' });
      if (!res.ok) throw new Error((await res.json().catch(() => ({}))).error || `HTTP ${res.status}`);
      const body = await res.json();
      setWorkflows(body.workflows);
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
    fetch(`/api/workflows/templates/${templateId}`, { credentials: 'same-origin' })
      .then(async (res) => {
        if (!res.ok) throw new Error((await res.json().catch(() => ({}))).error || `HTTP ${res.status}`);
        return res.json() as Promise<TemplateDetail>;
      })
      .then((d) => {
        if (!cancelled) {
          setDetail(d);
          setError(null);
        }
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
  }, [templateId]);

  const currentWorkflow = useMemo(
    () => workflows.find((w) => w.templates.some((t) => t.id === templateId)) ?? null,
    [workflows, templateId]
  );

  const graph = useMemo(() => (detail ? buildGraph(detail.template) : null), [detail]);
  const selectedSection = useMemo(
    () => detail?.template.Sections.find((s) => s.ID === selectedId) ?? null,
    [detail, selectedId]
  );
  const visible = workflows.filter((w) => showArchived || !w.archived);

  return (
    <div className="app">
      <header className="toolbar">
        <h1>Воркфлоу HireTrack</h1>
        <span className="hint">
          Только просмотр{fetchedAt ? ` · данные на ${new Date(fetchedAt).toLocaleTimeString('ru-RU')}` : ''}
        </span>
        <span className="spacer" />
        <button className="btn" onClick={() => void loadList(true)} disabled={loadingList}>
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
                  onClick={() => setTemplateId(defaultTemplateId(w))}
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
        {currentWorkflow && (
          <header className="bar">
            <div>
              <h2>{currentWorkflow.title}</h2>
              <div className="bar-meta small muted">
                {TYPE_RU[currentWorkflow.type] ?? currentWorkflow.type} · привязка: {TARGET_RU[currentWorkflow.targetGroup] ?? currentWorkflow.targetGroup}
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
            <label className="small">
              Версия шаблона{' '}
              <select value={templateId ?? ''} onChange={(e) => setTemplateId(Number(e.target.value))}>
                {[...currentWorkflow.templates]
                  .sort((a, b) => b.id - a.id)
                  .map((t) => (
                    <option key={t.id} value={t.id}>
                      №{t.id} · {STATUS_RU[t.status]} · {fmtDate(t.modifiedAt)} · запусков {t.runs}
                    </option>
                  ))}
              </select>
            </label>
          </header>
        )}
        <div className="canvas">
          {loadingTemplate && <div className="overlay">Читаю шаблон…</div>}
          {!loadingTemplate && !graph && !error && <div className="overlay muted">Выберите воркфлоу слева</div>}
          {graph && (
            <ReactFlow
              key={detail?.id}
              nodes={graph.nodes.map((n) => ({ ...n, selected: n.id === selectedId }))}
              edges={graph.edges.map((e) => ({
                ...e,
                markerEnd: { type: MarkerType.ArrowClosed },
                className: e.data?.kind === 'branch' ? 'edge-branch' : 'edge-next',
              }))}
              nodeTypes={nodeTypes}
              nodesConnectable={false}
              elementsSelectable
              onNodeClick={(_, n) => setSelectedId(n.id)}
              onPaneClick={() => setSelectedId(null)}
              fitView
              fitViewOptions={{ padding: 0.15 }}
              minZoom={0.2}
              proOptions={{ hideAttribution: true }}
            >
              <Background gap={20} />
              <Controls showInteractive={false} />
              <MiniMap pannable zoomable className="minimap" nodeColor="#8a93a3" nodeStrokeWidth={0} maskColor="rgba(120,130,150,0.18)" style={{ width: 160, height: 100 }} />
            </ReactFlow>
          )}
          {selectedSection && <StagePanel section={selectedSection} onClose={() => setSelectedId(null)} />}
        </div>
      </main>
      </div>
    </div>
  );
}
