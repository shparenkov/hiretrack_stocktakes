#!/usr/bin/env python
"""Write bridge for the Workflows editor. Saves ONE workflow template per call.

Operations (JSON on stdin):
  save-new     {sourceWorkflowId, title, template}  -> new WorkFlows row (copy of the
               source's type/target group/forms/targets) + new WorkFlowTemplates row,
               Status 1 (designing, not validated). Never touches existing rows.
  save-update  {templateId, title, template}        -> overwrites the Template of a
               template that is still a draft (Status 0/1) and renames its workflow.

The target DSN comes from WORKFLOWS_WRITE_ODBC_DSN and there is no default: the
Node side only calls this bridge when it is configured. Everything runs in one
transaction and is read back (200-char SUBSTRING slices, because a long CLOB
fetched in one SELECT loses a character through this driver) before COMMIT.
"""
import json
import os
import sys

import pyodbc

ZERO = "{00000000-0000-0000-0000-000000000000}"
SLICE = 200
USER_ID = int(os.environ.get("WORKFLOWS_WRITE_USER_ID", "5"))
sys.stdin.reconfigure(encoding="utf-8")
sys.stdout.reconfigure(encoding="utf-8")


def validate(tpl):
    """Structural checks; anything that fails here would make a template NX can't open."""
    assert isinstance(tpl, dict) and isinstance(tpl.get("Sections"), list) and tpl["Sections"], "no stages"
    ids = {s["ID"] for s in tpl["Sections"]}
    assert len(ids) == len(tpl["Sections"]), "duplicate stage ids"
    assert any(s.get("IsStart") for s in tpl["Sections"]), "no start stage"
    for s in tpl["Sections"]:
        name = s.get("Title") or s["ID"]
        assert s["NextID"] == ZERO or s["NextID"] in ids, f"stage '{name}': bad NextID"
        if s.get("Branch"):
            assert s["NextID"] == ZERO, f"stage '{name}': branching stage must not have NextID"
            assert s["BranchOptions"], f"stage '{name}': branching stage has no options"
        else:
            assert not s["BranchOptions"], f"stage '{name}': options on a non-branching stage"
        for b in s["BranchOptions"]:
            assert b["NextID"] in ids and b["OwnerID"] == s["ID"], f"stage '{name}': bad branch option"
        qids = {q["ID"] for q in s["Questions"]}
        assert len(qids) == len(s["Questions"]), f"stage '{name}': duplicate question ids"
        for q in s["Questions"]:
            assert q["SectionID"] == s["ID"], f"stage '{name}': question SectionID mismatch"
            assert q["NextID"] == ZERO or q["NextID"] in qids, f"stage '{name}': bad question NextID"


def serialize(tpl, title):
    for s in tpl["Sections"]:
        s.pop("qbe", None)  # display-only annotation added by the read bridge
    meta = {m["Name"]: m for m in tpl.setdefault("MetaDataCollection", [])}
    if "Title" in meta:
        meta["Title"]["Data"] = title
    if "TemplateStatus" in meta:
        meta["TemplateStatus"]["Data"] = 1
    # same format as the proven trial template: \u-escaped, 2-space indent, CRLF
    return json.dumps(tpl, ensure_ascii=True, indent=2).replace("\n", "\r\n")


def read_back(cur, template_id, length):
    parts = []
    for off in range(1, length + 1, SLICE):
        cur.execute(f"SELECT SUBSTRING(Template FROM {off} FOR {SLICE}) FROM WorkFlowTemplates WHERE IDX = ?", template_id)
        parts.append(cur.fetchone()[0] or "")
    return "".join(parts).rstrip("\x00")


def save_new(cur, req):
    title = (req.get("title") or "").strip()
    assert title and len(title) <= 100, "title must be 1-100 chars"
    cur.execute("SELECT COUNT(*) FROM WorkFlows WHERE Title = ?", title)
    assert cur.fetchone()[0] == 0, f"workflow with title '{title}' already exists"
    cur.execute(
        "SELECT CAST(WorkFlowType AS INTEGER), CAST(WorkFlowTargetGroup AS INTEGER), Forms FROM WorkFlows WHERE IDX = ?",
        int(req["sourceWorkflowId"]),
    )
    src = cur.fetchone()
    assert src, "source workflow not found"
    tpl = req["template"]
    validate(tpl)
    text = serialize(tpl, title)
    cur.execute(
        "INSERT INTO WorkFlows (Title, WorkFlowType, WorkFlowTargetGroup, Forms, xCreatedBy, Archived, WritesExternalData, Version, SaveMode) "
        "VALUES (?, ?, ?, ?, ?, FALSE, FALSE, 1, 0)",
        title, src[0], src[1], src[2], USER_ID,
    )
    cur.execute("SELECT MAX(IDX) FROM WorkFlows WHERE Title = ?", title)
    workflow_id = cur.fetchone()[0]
    cur.execute(
        "INSERT INTO WorkFlowTemplates (xWorkFlow, xModifiedBy, Template, Status) VALUES (?, ?, ?, 1)",
        workflow_id, USER_ID, text,
    )
    cur.execute("SELECT MAX(IDX) FROM WorkFlowTemplates WHERE xWorkFlow = ?", workflow_id)
    template_id = cur.fetchone()[0]
    cur.execute("SELECT xTargetID FROM WorkFlowTargets WHERE xWorkFlowID = ?", int(req["sourceWorkflowId"]))
    for (target_id,) in cur.fetchall():
        cur.execute("INSERT INTO WorkFlowTargets (xWorkFlowID, xTargetID) VALUES (?, ?)", workflow_id, target_id)
    return workflow_id, template_id, text


def save_update(cur, req):
    template_id = int(req["templateId"])
    cur.execute(
        "SELECT xWorkFlow, CAST(Status AS INTEGER) FROM WorkFlowTemplates WHERE IDX = ?", template_id
    )
    row = cur.fetchone()
    assert row, "template not found"
    workflow_id, status = row
    assert status in (0, 1), f"template is not a draft (status {status}); save as a new copy instead"
    title = (req.get("title") or "").strip()
    assert title and len(title) <= 100, "title must be 1-100 chars"
    cur.execute("SELECT COUNT(*) FROM WorkFlows WHERE Title = ? AND IDX <> ?", title, workflow_id)
    assert cur.fetchone()[0] == 0, f"workflow with title '{title}' already exists"
    tpl = req["template"]
    validate(tpl)
    text = serialize(tpl, title)
    cur.execute("UPDATE WorkFlows SET Title = ? WHERE IDX = ?", title, workflow_id)
    cur.execute(
        "UPDATE WorkFlowTemplates SET Template = ?, Status = 1, xModifiedBy = ?, ModifiedDate = CURRENT_TIMESTAMP WHERE IDX = ?",
        text, USER_ID, template_id,
    )
    return workflow_id, template_id, text


def main():
    req = json.load(sys.stdin)
    dsn = os.environ.get("WORKFLOWS_WRITE_ODBC_DSN")
    if not dsn:
        raise ValueError("WORKFLOWS_WRITE_ODBC_DSN is not set; writing is disabled")
    op = req.get("operation")
    if op not in ("save-new", "save-update"):
        raise ValueError(f"Unsupported workflows write operation: {op}")
    conn = pyodbc.connect(f"DSN={dsn};", autocommit=False, timeout=60)
    conn.setdecoding(pyodbc.SQL_CHAR, encoding="cp1251")
    conn.setdecoding(pyodbc.SQL_WCHAR, encoding="cp1251")
    cur = conn.cursor()
    try:
        workflow_id, template_id, text = (save_new if op == "save-new" else save_update)(cur, req)
        back = read_back(cur, template_id, len(text))
        assert back == text, "stored template differs from what was sent"
        cur.execute("SELECT CAST(Status AS SMALLINT) FROM WorkFlowTemplates WHERE IDX = ?", template_id)
        assert cur.fetchone()[0] == 1, "unexpected template status"
        json.loads(back)
        conn.commit()
        json.dump(
            {"ok": True, "result": {"workflowId": workflow_id, "templateId": template_id, "size": len(text), "dsn": dsn}},
            sys.stdout, ensure_ascii=False,
        )
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        json.dump({"ok": False, "error": str(error)}, sys.stdout, ensure_ascii=False)
        sys.exit(1)
