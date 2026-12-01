// Shapes returned by /api/workflows (see backend/src/services/hiretrack-workflows-read.ts)
// plus the part of the NX template JSON this viewer understands.

export interface TemplateSummary {
  id: number;
  workflowId: number;
  status: number;
  statusName: string;
  modifiedAt: string | null;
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
  templates: TemplateSummary[];
  targets: { id: number; label: string }[];
}

export interface Response {
  ID: string;
  Text: string;
  Score: number;
  IsDefault: boolean;
  ScoringAction: number;
}

export interface Question {
  ID: string;
  Title: string;
  Text: string;
  LinkableType: number; // 1 header, 2 narrative, 3 image, 4 input, 5 yes/no
  InputType: number; // for LinkableType 4: 0 text, 5 date, 8 photo
  YesNoType: number;
  SortOrder: number;
  NextID: string;
  OutputOnly: boolean;
  Responses: Response[];
}

export interface BranchOption {
  ID: string;
  NextID: string;
  TargetScore: number;
  TargetScoreEvaluator: number;
}

export interface Section {
  ID: string;
  Title: string;
  IsStart: boolean;
  Branch: boolean;
  NextID: string;
  SortOrder: number;
  APIKey: string;
  qbe: { id: number; name: string } | null;
  Questions: Question[];
  BranchOptions: BranchOption[];
  QBERunStatus?: string;
}

export interface TemplateJson {
  MetaDataCollection: { Name: string; Data: unknown }[];
  Sections: Section[];
}

export interface TemplateDetail {
  id: number;
  workflowId: number;
  status: number;
  statusName: string;
  modifiedAt: string | null;
  template: TemplateJson;
}
