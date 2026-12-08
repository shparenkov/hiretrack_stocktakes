"""Webhook probe on PROD (DSN "Claude"). Approved by the user on 2026-12-05. Touches ONLY probe rows:
  QBE "Webhook probe (trigger)" (QueryType 9), one WebHooks row for its key, one Trigger_logs row for its key.
Modes:  install | fire | status | rollback.   Usage: python webhook_probe_prod.py <mode> <out.json> [url]
Nothing here touches ServData/Sort/Item or any real trigger."""
import json, sys, pyodbc
DSN = "Claude"
MODE, OUT = sys.argv[1], sys.argv[2]
URL = sys.argv[3] if len(sys.argv) > 3 else "http://127.0.0.1:3099/hook/probe"
NAME = "Webhook probe (trigger)"
conn = pyodbc.connect("DSN=" + DSN, autocommit=True); cur = conn.cursor()
log = {"mode": MODE, "steps": []}

def qbe_row():
    cur.execute("SELECT IDX, APIKey FROM QBE WHERE QBEName = ?", NAME); r = cur.fetchone()
    return (r[0], str(r[1]).strip("{}").upper()) if r else (None, None)

def wh_rows(key):
    cur.execute("SELECT Idx, APIKey, WebHookURL, Active FROM WebHooks")
    return [(r[0], str(r[1]).strip("{}").upper(), r[2], r[3]) for r in cur.fetchall() if str(r[1]).strip("{}").upper() == key]

def tl_rows(key):
    cur.execute("SELECT Idx, APIKey, Record_ID, CreatedTime, Posted FROM Trigger_logs")
    return [(r[0], str(r[1]).strip("{}").upper(), r[2], str(r[3]), r[4]) for r in cur.fetchall() if str(r[1]).strip("{}").upper() == key]

idx, key = qbe_row()
if MODE == "install":
    if idx is None:
        cur.execute("INSERT INTO QBE (QBEName, xQBECategory, QBESQL, QueryTimeOut, QBEDashBoard, DefaultItem, QueryType, CustomSyntax, \"System\", Published) "
                    "VALUES (?, 16, 'SELECT 1', 10, 0, FALSE, 9, TRUE, FALSE, TRUE)", NAME)
        idx, key = qbe_row(); log["steps"].append("QBE inserted")
    sql = ('SELECT T."Idx" AS Id, T."Record_ID" AS RecordId, T."CreatedTime" AS EventTime\r\nFROM "Trigger_logs" T\r\n'
           "WHERE T.\"APIKey\" = GUID'{%s}'\r\nORDER BY T.\"Idx\" DESC;" % key)
    cur.execute("UPDATE QBE SET QBESQL = ? WHERE IDX = ?", sql, idx); log["steps"].append("QBE sql set")
    if not wh_rows(key):
        cur.execute("INSERT INTO WebHooks (APIKey, WebHookURL, Active) VALUES (GUID'{%s}', ?, TRUE)" % key, URL)
        log["steps"].append("WebHooks inserted")
elif MODE == "fire":
    if idx is None: raise SystemExit("no probe QBE")
    rec = int(sys.argv[4]) if len(sys.argv) > 4 else 0
    cur.execute("INSERT INTO Trigger_logs (APIKey, Record_ID) VALUES (GUID'{%s}', %d)" % (key, rec)); log["steps"].append("Trigger_logs inserted rec=%d" % rec)
elif MODE == "seturl":
    for r in wh_rows(key):
        cur.execute("UPDATE WebHooks SET WebHookURL = ? WHERE Idx = ?", URL, r[0]); log["steps"].append("WebHooks %s url set" % r[0])
elif MODE == "rollback":
    for r in tl_rows(key):
        cur.execute("DELETE FROM Trigger_logs WHERE Idx = ?", r[0]); log["steps"].append("deleted Trigger_logs %s" % r[0])
    for r in wh_rows(key):
        cur.execute("DELETE FROM WebHooks WHERE Idx = ?", r[0]); log["steps"].append("deleted WebHooks %s" % r[0])
    if idx is not None:
        cur.execute("DELETE FROM QBE WHERE IDX = ?", idx); log["steps"].append("deleted QBE %s" % idx)
    idx, key = qbe_row()
log["qbe_idx"] = idx
log["qbe_key_tail"] = key[-6:] if key else None   # key itself is not written to output
if key:
    log["webhooks"] = [[r[0], r[2][:30] + "***", r[3]] for r in wh_rows(key)]
    log["trigger_logs"] = [[r[0], r[2], r[3], r[4]] for r in tl_rows(key)]
cur.execute("SELECT COUNT(*) FROM Trigger_logs"); log["trigger_logs_total"] = cur.fetchone()[0]
cur.execute("SELECT COUNT(*) FROM WebHooks"); log["webhooks_total"] = cur.fetchone()[0]
json.dump(log, open(OUT, "w"), indent=1)
print(json.dumps(log))
