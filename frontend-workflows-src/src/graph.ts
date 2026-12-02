import dagre from '@dagrejs/dagre';
import type { Edge, Node } from '@xyflow/react';
import type { Question, Section, TemplateJson } from './types';
import type { Positions } from './model';

const ZERO_GUID = '{00000000-0000-0000-0000-000000000000}';
export const NODE_WIDTH = 250;
const HEADER_HEIGHT = 40;
const ROW_HEIGHT = 24;
const FOOTER_HEIGHT = 8;

export interface StageNodeData extends Record<string, unknown> {
  section: Section;
  rows: QuestionRow[];
  isEnd: boolean;
}

export interface QuestionRow {
  id: string;
  kind: string; // short label of the question type
  icon: string;
  text: string;
}

export function questionKind(q: Question): { kind: string; icon: string } {
  switch (q.LinkableType) {
    case 1:
      return { kind: 'Заголовок', icon: 'H' };
    case 2:
      return { kind: 'Текст', icon: '¶' };
    case 3:
      return { kind: 'Картинка', icon: '▣' };
    case 4:
      if (q.InputType === 8) return { kind: 'Фото', icon: '◉' };
      if (q.InputType === 5) return { kind: 'Дата', icon: '▦' };
      if (q.InputType === 0) return { kind: 'Ввод текста', icon: '✎' };
      return { kind: `Ввод (тип ${q.InputType})`, icon: '✎' };
    case 5:
      return q.YesNoType === 1 ? { kind: 'Да / Нет', icon: '?' } : { kind: 'Галочка', icon: '☑' };
    default:
      return { kind: `Тип ${q.LinkableType}`, icon: '·' };
  }
}

export function sortedQuestions(section: Section): Question[] {
  return [...section.Questions].sort((a, b) => a.SortOrder - b.SortOrder);
}

function rowsOf(section: Section): QuestionRow[] {
  return sortedQuestions(section).map((q) => ({
    id: q.ID,
    ...questionKind(q),
    text: (q.Text || q.Title || '').replace(/\r?\n/g, ' '),
  }));
}

// Label for a branch edge: for a yes/no stage the score maps to the answer text
// ("Да"/"Нет") of the matching response; otherwise show the raw score. The
// evaluator codes other than 0 (equals) are not documented, so they are shown
// as-is rather than guessed.
function branchLabel(section: Section, score: number, evaluator: number): string {
  const yn = sortedQuestions(section)
    .filter((q) => q.LinkableType === 5 && q.YesNoType === 1)
    .at(-1);
  const answer = yn?.Responses.find((r) => r.Score === score && r.Text !== 'User ignored this stage');
  let label = answer ? answer.Text : `балл ${score}`;
  if (evaluator !== 0) label += ` · условие ${evaluator}`;
  return label;
}

// `positions` overrides the automatic (dagre) layout for the stages it knows.
export function buildGraph(template: TemplateJson, positions: Positions = {}): { nodes: Node<StageNodeData>[]; edges: Edge[] } {
  const sections = [...template.Sections].sort((a, b) => a.SortOrder - b.SortOrder);
  const byId = new Map(sections.map((s) => [s.ID, s]));
  const edges: Edge[] = [];

  for (const s of sections) {
    if (s.NextID && s.NextID !== ZERO_GUID && byId.has(s.NextID)) {
      edges.push({
        id: `${s.ID}->${s.NextID}`,
        source: s.ID,
        target: s.NextID,
        type: 'smoothstep',
        data: { kind: 'next' },
      });
    }
    for (const b of s.BranchOptions) {
      if (b.NextID && b.NextID !== ZERO_GUID && byId.has(b.NextID)) {
        edges.push({
          id: `${b.ID}`,
          source: s.ID,
          target: b.NextID,
          type: 'smoothstep',
          label: branchLabel(s, b.TargetScore, b.TargetScoreEvaluator),
          data: { kind: 'branch', score: b.TargetScore },
        });
      }
    }
  }

  const outgoing = new Set(edges.map((e) => e.source));
  const dims = new Map<string, number>();
  const g = new dagre.graphlib.Graph();
  g.setGraph({ rankdir: 'LR', nodesep: 36, ranksep: 70, marginx: 20, marginy: 20 });
  g.setDefaultEdgeLabel(() => ({}));
  for (const s of sections) {
    const h = HEADER_HEIGHT + Math.max(1, s.Questions.length) * ROW_HEIGHT + FOOTER_HEIGHT + (s.qbe ? 26 : 0);
    dims.set(s.ID, h);
    g.setNode(s.ID, { width: NODE_WIDTH, height: h });
  }
  for (const e of edges) g.setEdge(e.source, e.target);
  dagre.layout(g);

  const nodes: Node<StageNodeData>[] = sections.map((s) => {
    const p = g.node(s.ID);
    const h = dims.get(s.ID) ?? 80;
    return {
      id: s.ID,
      type: 'stage',
      position: positions[s.ID] ?? { x: p.x - NODE_WIDTH / 2, y: p.y - h / 2 },
      data: { section: s, rows: rowsOf(s), isEnd: !outgoing.has(s.ID) },
    };
  });
  return { nodes, edges };
}
