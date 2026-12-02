// Pure edit operations on an NX workflow template (the JSON the NX client reads).
// Every function returns a new template; the input is never mutated.
import { PROTO_BRANCH_OPTION, PROTO_QUESTIONS, PROTO_RESPONSES, PROTO_SECTION } from './prototypes';
import type { Question, Section, TemplateJson } from './types';

export const ZERO_GUID = '{00000000-0000-0000-0000-000000000000}';

// NX designer boxes are 100x50 on a coarse grid; our stage cards are bigger, so
// positions are scaled when they are read from / written to Section.Bounds.
export const NX_SCALE_X = 2.5;
export const NX_SCALE_Y = 2.5;

export type Positions = Record<string, { x: number; y: number }>;

export const QUESTION_KINDS: { key: string; label: string }[] = [
  { key: 'header', label: 'Заголовок' },
  { key: 'narr', label: 'Текст (пояснение)' },
  { key: 'text', label: 'Ввод текста' },
  { key: 'photo', label: 'Фото' },
  { key: 'date', label: 'Дата' },
  { key: 'yn', label: 'Да / Нет' },
  { key: 'check', label: 'Галочка' },
];

export function newGuid(): string {
  return `{${crypto.randomUUID().toUpperCase()}}`;
}

const clone = <T,>(v: T): T => structuredClone(v);

function boundsOf(l: number, t: number) {
  const left = Math.max(0, Math.round(l));
  const top = Math.max(0, Math.round(t));
  return {
    Left: left,
    Top: top,
    Right: left + 100,
    Bottom: top + 50,
    TopLeft: { X: left, Y: top },
    BottomRight: { X: left + 100, Y: top + 50 },
  };
}

// Re-establish SortOrder and the NextID chain between a stage's questions.
function relink(section: Section): void {
  section.Questions.forEach((q, i) => {
    q.SortOrder = i;
    q.SectionID = section.ID;
    q.NextID = section.Questions[i + 1]?.ID ?? ZERO_GUID;
  });
}

function mapSection(t: TemplateJson, id: string, fn: (s: Section) => void): TemplateJson {
  const next = clone(t);
  const s = next.Sections.find((x) => x.ID === id);
  if (s) fn(s);
  return next;
}

export function addStage(t: TemplateJson, title: string, at: { x: number; y: number }): { template: TemplateJson; id: string } {
  const next = clone(t);
  const s: Section = clone(PROTO_SECTION);
  s.ID = newGuid();
  s.Title = title;
  s.SortOrder = next.Sections.length;
  s.Bounds = boundsOf(at.x / NX_SCALE_X, at.y / NX_SCALE_Y) as never;
  s.qbe = null;
  s.Questions = [];
  s.BranchOptions = [];
  next.Sections.push(s);
  return { template: next, id: s.ID };
}

export function deleteStage(t: TemplateJson, id: string): TemplateJson {
  const next = clone(t);
  next.Sections = next.Sections.filter((s) => s.ID !== id);
  for (const s of next.Sections) {
    if (s.NextID === id) s.NextID = ZERO_GUID;
    s.BranchOptions = s.BranchOptions.filter((b) => b.NextID !== id);
  }
  next.Sections.forEach((s, i) => (s.SortOrder = i));
  return next;
}

export function updateStage(t: TemplateJson, id: string, patch: Partial<Pick<Section, 'Title' | 'IsStart' | 'APIKey'>> & { qbe?: Section['qbe'] }): TemplateJson {
  return mapSection(t, id, (s) => Object.assign(s, patch));
}

export function setBranch(t: TemplateJson, id: string, branch: boolean): TemplateJson {
  return mapSection(t, id, (s) => {
    s.Branch = branch;
    if (branch) {
      // a branching stage routes only through its options
      s.NextID = ZERO_GUID;
    } else {
      s.BranchOptions = [];
    }
  });
}

export function setNext(t: TemplateJson, id: string, target: string): TemplateJson {
  return mapSection(t, id, (s) => {
    s.NextID = target || ZERO_GUID;
  });
}

function hasYesNo(s: Section): boolean {
  return s.Questions.some((q) => q.LinkableType === 5 && q.YesNoType === 1);
}

export function addBranchOption(t: TemplateJson, stageId: string, target: string): TemplateJson {
  return mapSection(t, stageId, (s) => {
    const used = new Set(s.BranchOptions.map((b) => b.TargetScore));
    // yes/no stage: Да = 1, Нет = 0; otherwise the next free whole score
    const candidates = hasYesNo(s) ? [1, 0] : [0, 1, 2, 3, 4, 5];
    const score = candidates.find((c) => !used.has(c)) ?? Math.max(...used, 0) + 1;
    const o = clone(PROTO_BRANCH_OPTION);
    o.ID = newGuid();
    o.OwnerID = s.ID;
    o.NextID = target;
    o.TargetScore = score;
    o.TargetScoreEvaluator = 0;
    o.SortOrder = s.BranchOptions.length;
    o.Title = `Branch Option #${s.BranchOptions.length + 1}`;
    o.Text = o.Title;
    s.BranchOptions.push(o);
  });
}

export function updateBranchOption(
  t: TemplateJson,
  stageId: string,
  optionId: string,
  patch: { NextID?: string; TargetScore?: number }
): TemplateJson {
  return mapSection(t, stageId, (s) => {
    const o = s.BranchOptions.find((b) => b.ID === optionId);
    if (o) Object.assign(o, patch);
  });
}

export function removeBranchOption(t: TemplateJson, stageId: string, optionId: string): TemplateJson {
  return mapSection(t, stageId, (s) => {
    s.BranchOptions = s.BranchOptions.filter((b) => b.ID !== optionId);
    s.BranchOptions.forEach((b, i) => (b.SortOrder = i));
  });
}

// Dragging a connection between two stages: a branching stage gets a new option,
// a linear one gets its single "next" replaced.
// The output point it starts from decides what happens: a branch's own point
// re-targets that branch, the "+" point adds a new one, "next" sets the next stage.
export function connect(t: TemplateJson, source: string, target: string, handle?: string | null): TemplateJson {
  const s = t.Sections.find((x) => x.ID === source);
  if (!s || source === target) return t;
  if (!s.Branch) return setNext(t, source, target);
  const option = s.BranchOptions.find((b) => b.ID === handle);
  return option ? updateBranchOption(t, source, option.ID, { NextID: target }) : addBranchOption(t, source, target);
}

export function addQuestion(t: TemplateJson, stageId: string, kind: string): TemplateJson {
  return mapSection(t, stageId, (s) => {
    const q: Question = clone(PROTO_QUESTIONS[kind]);
    const label = QUESTION_KINDS.find((k) => k.key === kind)?.label ?? kind;
    q.ID = newGuid();
    q.SectionID = s.ID;
    q.Title = `${label} #${s.Questions.length + 1}`;
    q.Text = '';
    q.Bounds = boundsOf(4 + 180 * s.Questions.length, 60) as never;
    if (kind === 'yn') {
      q.Responses = clone(PROTO_RESPONSES).map((r: Question['Responses'][number] & { QuestionID: string }) => ({
        ...r,
        ID: newGuid(),
        QuestionID: q.ID,
      }));
    } else {
      q.Responses = [];
    }
    s.Questions.push(q);
    relink(s);
  });
}

export function updateQuestionText(t: TemplateJson, stageId: string, questionId: string, text: string): TemplateJson {
  return mapSection(t, stageId, (s) => {
    const q = s.Questions.find((x) => x.ID === questionId);
    if (q) q.Text = text;
  });
}

export function moveQuestion(t: TemplateJson, stageId: string, questionId: string, delta: -1 | 1): TemplateJson {
  return mapSection(t, stageId, (s) => {
    const sorted = [...s.Questions].sort((a, b) => a.SortOrder - b.SortOrder);
    const i = sorted.findIndex((q) => q.ID === questionId);
    const j = i + delta;
    if (i < 0 || j < 0 || j >= sorted.length) return;
    [sorted[i], sorted[j]] = [sorted[j], sorted[i]];
    s.Questions = sorted;
    relink(s);
  });
}

export function deleteQuestion(t: TemplateJson, stageId: string, questionId: string): TemplateJson {
  return mapSection(t, stageId, (s) => {
    s.Questions = s.Questions.filter((q) => q.ID !== questionId);
    relink(s);
  });
}

// ---- positions <-> Section.Bounds

export function positionsFromBounds(t: TemplateJson): Positions {
  const out: Positions = {};
  for (const s of t.Sections) {
    const b = (s as unknown as { Bounds?: { Left: number; Top: number } }).Bounds;
    if (b) out[s.ID] = { x: b.Left * NX_SCALE_X, y: b.Top * NX_SCALE_Y };
  }
  return out;
}

export function applyPositions(t: TemplateJson, positions: Positions): TemplateJson {
  const next = clone(t);
  for (const s of next.Sections) {
    const p = positions[s.ID];
    if (p) s.Bounds = boundsOf(p.x / NX_SCALE_X, p.y / NX_SCALE_Y) as never;
  }
  return next;
}

// ---- validation (the backend repeats the structural checks)

export interface Issue {
  level: 'error' | 'warn';
  text: string;
  stageId?: string;
}

export function validate(t: TemplateJson): Issue[] {
  const issues: Issue[] = [];
  const ids = new Set(t.Sections.map((s) => s.ID));
  if (t.Sections.length === 0) issues.push({ level: 'error', text: 'В воркфлоу нет ни одного этапа' });
  if (t.Sections.length > 0 && !t.Sections.some((s) => s.IsStart)) {
    issues.push({ level: 'error', text: 'Не отмечен стартовый этап' });
  }
  for (const s of t.Sections) {
    const name = s.Title || '(без названия)';
    if (!s.Title.trim()) issues.push({ level: 'warn', text: 'У этапа нет названия', stageId: s.ID });
    if (s.NextID !== ZERO_GUID && !ids.has(s.NextID)) {
      issues.push({ level: 'error', text: `«${name}»: ссылка на несуществующий этап`, stageId: s.ID });
    }
    if (s.Branch && s.BranchOptions.length === 0) {
      issues.push({ level: 'error', text: `«${name}»: ветвление без единой ветки`, stageId: s.ID });
    }
    if (s.Branch && !s.Questions.some((q) => q.LinkableType === 5)) {
      issues.push({ level: 'warn', text: `«${name}»: ветвление без вопроса Да/Нет — по какому баллу выбирать ветку?`, stageId: s.ID });
    }
    const scores = s.BranchOptions.map((b) => `${b.TargetScore}/${b.TargetScoreEvaluator}`);
    if (new Set(scores).size !== scores.length) {
      issues.push({ level: 'warn', text: `«${name}»: две ветки с одним и тем же условием`, stageId: s.ID });
    }
  }
  // stages nobody leads to (and that are not a start) will never be shown
  const reachable = new Set<string>();
  const queue = t.Sections.filter((s) => s.IsStart).map((s) => s.ID);
  while (queue.length) {
    const id = queue.pop()!;
    if (reachable.has(id)) continue;
    reachable.add(id);
    const s = t.Sections.find((x) => x.ID === id);
    if (!s) continue;
    if (s.NextID !== ZERO_GUID) queue.push(s.NextID);
    for (const b of s.BranchOptions) queue.push(b.NextID);
  }
  if (t.Sections.some((s) => s.IsStart)) {
    for (const s of t.Sections) {
      if (!reachable.has(s.ID)) {
        issues.push({ level: 'warn', text: `«${s.Title || '(без названия)'}»: на этот этап никто не ведёт`, stageId: s.ID });
      }
    }
  }
  return issues;
}
