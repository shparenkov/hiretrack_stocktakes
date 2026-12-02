import { useState } from 'react';
import { questionKind, sortedQuestions } from './graph';
import {
  addBranchOption,
  addQuestion,
  deleteQuestion,
  moveQuestion,
  QUESTION_KINDS,
  removeBranchOption,
  setBranch,
  setNext,
  updateBranchOption,
  updateQuestionText,
  updateStage,
  ZERO_GUID,
} from './model';
import type { QbeOption, Section, TemplateJson } from './types';

interface Props {
  template: TemplateJson;
  section: Section;
  qbe: QbeOption[];
  onChange: (t: TemplateJson) => void;
  onDelete: () => void;
  onClose: () => void;
}

export function EditPanel({ template, section, qbe, onChange, onDelete, onClose }: Props) {
  const [newKind, setNewKind] = useState('yn');
  const others = template.Sections.filter((s) => s.ID !== section.ID);
  const hasYesNo = section.Questions.some((q) => q.LinkableType === 5 && q.YesNoType === 1);
  const stageOption = (s: Section) => (
    <option key={s.ID} value={s.ID}>
      {s.Title || '(без названия)'}
    </option>
  );

  return (
    <aside className="panel panel-edit">
      <div className="panel-head">
        <h3>Этап</h3>
        <button className="icon-btn" onClick={onClose} aria-label="Закрыть">
          ×
        </button>
      </div>

      <label className="field">
        <span>Название</span>
        <input value={section.Title} onChange={(e) => onChange(updateStage(template, section.ID, { Title: e.target.value }))} />
      </label>
      <div className="field-row">
        <label className="check-inline">
          <input
            type="checkbox"
            checked={section.IsStart}
            onChange={(e) => onChange(updateStage(template, section.ID, { IsStart: e.target.checked }))}
          />{' '}
          стартовый
        </label>
        <label className="check-inline">
          <input type="checkbox" checked={section.Branch} onChange={(e) => onChange(setBranch(template, section.ID, e.target.checked))} />{' '}
          ветвление по ответу
        </label>
      </div>

      {!section.Branch && (
        <label className="field">
          <span>Следующий этап</span>
          <select value={section.NextID} onChange={(e) => onChange(setNext(template, section.ID, e.target.value))}>
            <option value={ZERO_GUID}>— конец —</option>
            {others.map(stageOption)}
          </select>
        </label>
      )}

      <label className="field">
        <span>Действие при прохождении (QBE)</span>
        <select
          value={section.qbe?.id ?? ''}
          onChange={(e) => {
            const q = qbe.find((x) => x.id === Number(e.target.value));
            onChange(
              updateStage(template, section.ID, q ? { APIKey: q.apiKey, qbe: { id: q.id, name: q.name } } : { APIKey: ZERO_GUID, qbe: null })
            );
          }}
        >
          <option value="">— нет —</option>
          {/* keep a stage's current action visible even if the list has not loaded */}
          {section.qbe && !qbe.some((q) => q.id === section.qbe!.id) && <option value={section.qbe.id}>{section.qbe.name}</option>}
          {qbe.map((q) => (
            <option key={q.id} value={q.id}>
              {q.name}
            </option>
          ))}
        </select>
      </label>

      {section.Branch && (
        <section className="edit-block">
          <h4>Ветки</h4>
          {section.BranchOptions.length === 0 && <p className="muted small">Нет веток. Протяните связь от этапа или добавьте ниже.</p>}
          {section.BranchOptions.map((b) => (
            <div className="branch-row" key={b.ID}>
              <span className="small muted">если</span>
              {hasYesNo ? (
                <select
                  value={b.TargetScore}
                  onChange={(e) => onChange(updateBranchOption(template, section.ID, b.ID, { TargetScore: Number(e.target.value) }))}
                >
                  <option value={1}>Да (балл 1)</option>
                  <option value={0}>Нет (балл 0)</option>
                  {![0, 1].includes(b.TargetScore) && <option value={b.TargetScore}>балл {b.TargetScore}</option>}
                </select>
              ) : (
                <input
                  className="score-input"
                  type="number"
                  value={b.TargetScore}
                  onChange={(e) => onChange(updateBranchOption(template, section.ID, b.ID, { TargetScore: Number(e.target.value) }))}
                />
              )}
              {b.TargetScoreEvaluator !== 0 && <span className="small muted">условие {b.TargetScoreEvaluator}</span>}
              <span className="small muted">→</span>
              <select value={b.NextID} onChange={(e) => onChange(updateBranchOption(template, section.ID, b.ID, { NextID: e.target.value }))}>
                {template.Sections.map(stageOption)}
              </select>
              <button className="icon-btn" title="Убрать ветку" onClick={() => onChange(removeBranchOption(template, section.ID, b.ID))}>
                ×
              </button>
            </div>
          ))}
          <button
            className="btn btn-small"
            disabled={others.length === 0}
            onClick={() => onChange(addBranchOption(template, section.ID, (others.find((s) => !s.IsStart) ?? others[0]).ID))}
          >
            + ветка
          </button>
        </section>
      )}

      <section className="edit-block">
        <h4>Вопросы</h4>
        {section.Questions.length === 0 && <p className="muted small">В этапе пока нет вопросов.</p>}
        <ol className="edit-questions">
          {sortedQuestions(section).map((q, i, arr) => {
            const k = questionKind(q);
            return (
              <li key={q.ID}>
                <div className="q-head">
                  <span className="q-kind">
                    {k.icon} {k.kind}
                  </span>
                  <span className="q-tools">
                    <button className="icon-btn" disabled={i === 0} title="Выше" onClick={() => onChange(moveQuestion(template, section.ID, q.ID, -1))}>
                      ↑
                    </button>
                    <button
                      className="icon-btn"
                      disabled={i === arr.length - 1}
                      title="Ниже"
                      onClick={() => onChange(moveQuestion(template, section.ID, q.ID, 1))}
                    >
                      ↓
                    </button>
                    <button className="icon-btn" title="Удалить вопрос" onClick={() => onChange(deleteQuestion(template, section.ID, q.ID))}>
                      ×
                    </button>
                  </span>
                </div>
                <textarea
                  rows={q.LinkableType === 1 ? 1 : 2}
                  value={q.Text}
                  placeholder={q.LinkableType === 3 ? 'Картинку здесь менять нельзя' : 'Текст'}
                  disabled={q.LinkableType === 3}
                  onChange={(e) => onChange(updateQuestionText(template, section.ID, q.ID, e.target.value))}
                />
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
        <div className="add-row">
          <select value={newKind} onChange={(e) => setNewKind(e.target.value)}>
            {QUESTION_KINDS.map((k) => (
              <option key={k.key} value={k.key}>
                {k.label}
              </option>
            ))}
          </select>
          <button className="btn btn-small" onClick={() => onChange(addQuestion(template, section.ID, newKind))}>
            + вопрос
          </button>
        </div>
        <p className="muted small">
          В тексте работают подстановки, например <span className="ph">{'{Eq Description}'}</span> — название оборудования.
        </p>
      </section>

      <button className="btn btn-danger" onClick={onDelete}>
        Удалить этап
      </button>
    </aside>
  );
}
