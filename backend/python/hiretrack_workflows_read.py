#!/usr/bin/env python
"""Read-only bridge for the Workflows viewer page.

Reads HireTrack NX Workflows (WorkFlows / WorkFlowTemplates / WorkFlowTargets /
WorkFlowInstances) and the QBE names stages can call. SELECT only.

Gotcha: fetching a long CLOB with one SELECT through this ODBC driver drops one
character at position ~200 and appends a NUL, so template JSON is always read in
200-character SUBSTRING slices (verified byte-exact against what was written).
"""
import json
import os
import sys

import pyodbc

DSN = os.environ.get("WORKFLOWS_ODBC_DSN", "HireTrack DSN")
QUERY_TIMEOUT = int(os.environ.get("WORKFLOWS_ODBC_QUERY_TIMEOUT", "60"))
SLICE = 200
sys.stdin.reconfigure(encoding="utf-8")
sys.stdout.reconfigure(encoding="utf-8")  # Node reads stdout as UTF-8; the Windows pipe default is the ANSI code page

# TWorkFlowTemplateStatus (see WorkFlowTemplates.Status DESCRIPTION)
TEMPLATE_STATUS = {
    0: "designing-validated",
    1: "designing-not-validated",
    2: "published-unused",
    3: "published-used",
    4: "superseded",
}
TYPE_NAME = {0: "none", 1: "job", 2: "venue", 3: "equipment"}
TARGET_GROUP_NAME = {0: "none", 1: "eqType", 2: "barcode"}


def _iso(value):
    return value.isoformat() if hasattr(value, "isoformat") else value


def read_clob(cursor, table, column, idx):
    cursor.execute(f"SELECT CHAR_LENGTH({column}) FROM {table} WHERE IDX = ?", idx)
    row = cursor.fetchone()
    length = row[0] if row and row[0] else 0
    parts = []
    for offset in range(1, length + 1, SLICE):
        cursor.execute(
            f"SELECT SUBSTRING({column} FROM {offset} FOR {SLICE}) FROM {table} WHERE IDX = ?", idx
        )
        parts.append(cursor.fetchone()[0] or "")
    return "".join(parts).rstrip("\x00")


def read_list(cursor):
    cursor.execute(
        "SELECT IDX, Title, CAST(WorkFlowType AS SMALLINT), CAST(WorkFlowTargetGroup AS SMALLINT), Forms, "
        "Archived, CAST(Version AS INTEGER), CreationDate, xCreatedBy FROM WorkFlows ORDER BY IDX"
    )
    workflows = {}
    for r in cursor.fetchall():
        workflows[r[0]] = {
            "id": r[0],
            "title": r[1],
            "type": TYPE_NAME.get(r[2], str(r[2])),
            "targetGroup": TARGET_GROUP_NAME.get(r[3], str(r[3])),
            "forms": r[4],
            "archived": bool(r[5]),
            "version": r[6],
            "createdAt": _iso(r[7]),
            "createdBy": r[8],
            "templates": [],
            "targets": [],
        }

    cursor.execute(
        "SELECT IDX, xWorkFlow, CAST(Status AS SMALLINT), ModifiedDate, xModifiedBy, CHAR_LENGTH(Template) "
        "FROM WorkFlowTemplates ORDER BY IDX"
    )
    templates = {}
    for r in cursor.fetchall():
        tpl = {
            "id": r[0],
            "workflowId": r[1],
            "status": r[2],
            "statusName": TEMPLATE_STATUS.get(r[2], str(r[2])),
            "modifiedAt": _iso(r[3]),
            "modifiedBy": r[4],
            "size": r[5],
            "runs": 0,
            "lastRun": None,
        }
        templates[r[0]] = tpl
        if r[1] in workflows:
            workflows[r[1]]["templates"].append(tpl)

    cursor.execute(
        "SELECT xWorkFlowTemplate, COUNT(*), MAX(RunDate) FROM WorkFlowInstances "
        "WHERE Status = 2 GROUP BY xWorkFlowTemplate"
    )
    for r in cursor.fetchall():
        if r[0] in templates:
            templates[r[0]]["runs"] = r[1]
            templates[r[0]]["lastRun"] = _iso(r[2])

    cursor.execute("SELECT xWorkFlowID, xTargetID FROM WorkFlowTargets ORDER BY IDX")
    raw_targets = cursor.fetchall()
    for wf_id, target_id in raw_targets:
        wf = workflows.get(wf_id)
        if not wf:
            continue
        label = None
        if wf["targetGroup"] == "eqType":
            cursor.execute("SELECT Description FROM Hetype WHERE Type = ?", target_id)
            row = cursor.fetchone()
            label = row[0] if row else None
        elif wf["targetGroup"] == "barcode":
            cursor.execute(
                "SELECT I.Barcode, H.Description FROM Item I LEFT JOIN Hetype H ON H.Type = I.Type WHERE I.ItemRef = ?",
                target_id,
            )
            row = cursor.fetchone()
            label = f"{row[0]} - {row[1]}" if row else None
        wf["targets"].append({"id": target_id, "label": label or f"#{target_id}"})

    return {"workflows": list(workflows.values())}


def read_template(cursor, template_id):
    cursor.execute(
        "SELECT IDX, xWorkFlow, CAST(Status AS SMALLINT), ModifiedDate FROM WorkFlowTemplates WHERE IDX = ?",
        template_id,
    )
    row = cursor.fetchone()
    if not row:
        raise ValueError(f"Template {template_id} not found")
    template = json.loads(read_clob(cursor, "WorkFlowTemplates", "Template", template_id))

    # QBE names for stages that run an action (Section.APIKey).
    cursor.execute("SELECT IDX, QBEName, APIKey FROM QBE")
    qbe_by_key = {}
    for idx, name, key in cursor.fetchall():
        qbe_by_key.setdefault(str(key).upper(), {"id": idx, "name": name})
    zero = "{00000000-0000-0000-0000-000000000000}"
    for section in template.get("Sections", []):
        key = str(section.get("APIKey", "")).upper()
        # the all-zero GUID means "no action" (several unrelated QBEs also carry it)
        section["qbe"] = None if key in ("", zero) else qbe_by_key.get(key)

    return {
        "id": row[0],
        "workflowId": row[1],
        "status": row[2],
        "statusName": TEMPLATE_STATUS.get(row[2], str(row[2])),
        "modifiedAt": _iso(row[3]),
        "template": template,
    }


def read_qbe_list(cursor):
    cursor.execute("SELECT IDX, QBEName, APIKey FROM QBE ORDER BY QBEName")
    zero = "{00000000-0000-0000-0000-000000000000}"
    return {
        "qbe": [
            {"id": r[0], "name": r[1], "apiKey": str(r[2])}
            for r in cursor.fetchall()
            if str(r[2]).upper() not in ("", zero)  # stages can only call a QBE by a real key
        ]
    }


def main():
    request = json.load(sys.stdin)
    operation = request.get("operation")

    connection = pyodbc.connect(
        f"DSN={DSN};Timeout={QUERY_TIMEOUT * 1000};",
        timeout=QUERY_TIMEOUT,
        autocommit=True,
    )
    connection.setdecoding(pyodbc.SQL_CHAR, encoding="cp1251")
    connection.setdecoding(pyodbc.SQL_WCHAR, encoding="cp1251")
    try:
        cursor = connection.cursor()
        if operation == "workflows-list":
            result = read_list(cursor)
        elif operation == "workflows-template":
            result = read_template(cursor, int(request.get("templateId")))
        elif operation == "qbe-list":
            result = read_qbe_list(cursor)
        else:
            raise ValueError(f"Unsupported workflows read operation: {operation}")
        json.dump({"ok": True, "result": result}, sys.stdout, ensure_ascii=False)
    finally:
        connection.close()


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        json.dump({"ok": False, "error": str(error)}, sys.stdout, ensure_ascii=False)
