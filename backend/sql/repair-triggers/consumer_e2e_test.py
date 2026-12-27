"""End-to-end test of repair_events_worker on Claude Test ONLY.
Creates a repair in Claude Test (logged -> activated -> closed), runs the worker after each step, then cleans up
(test DB rows, Trigger_logs rows, the Bitrix test task, temp state). Notifications go to Bitrix user 4 only.
Usage: python consumer_e2e_test.py <dry|live> <out.json>"""
import json, os, sys, tempfile
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "python") if os.path.isdir(os.path.join(HERE, "..", "python")) else HERE)
import pyodbc
MODE, OUT = sys.argv[1], sys.argv[2]
tmp = tempfile.mkdtemp(prefix="repair_e2e_")
os.environ.update({"REPAIR_EVENTS_DSN": "Claude Test", "REPAIR_EVENTS_RECIPIENTS": "4",
                   "REPAIR_EVENTS_STATE": os.path.join(tmp, "state.json"), "REPAIR_EVENTS_DRY_RUN": "1" if MODE == "dry" else "0"})
os.environ.pop("REPAIR_EVENTS_ROLLOUT", None)
import repair_events_worker as w
cfg = w.Config()
assert cfg.dsn == "Claude Test" and cfg.recipients == [4]
conn = pyodbc.connect("DSN=Claude Test", autocommit=True); cur = conn.cursor()
res = {"mode": MODE, "steps": []}

def rows(sql, *p):
    cur.execute(sql, *p); cols = [c[0] for c in cur.description]; return [dict(zip(cols, r)) for r in cur.fetchall()]

cand = rows("SELECT TOP 40 Itemref, Type, Homelocation, Lastservice, Currency FROM Item WHERE CAST(CommissionStatus AS SMALLINT) = 0 AND Type IS NOT NULL AND Homelocation IS NOT NULL AND Deleted = FALSE AND BarcodeType = 0")
open_items = {r["Itemref"] for r in rows("SELECT Itemref FROM ServData WHERE CAST(ServiceType AS SMALLINT) = 1 AND CompletedDate IS NULL")}
c = [x for x in cand if x["Itemref"] not in open_items][0]
snap = rows("SELECT CAST(CommissionStatus AS SMALLINT) AS CS, Lastservice FROM Item WHERE Itemref = ?", c["Itemref"])[0]
rec = line = None
try:
    res["steps"].append(["init pass", w.run_once(cfg)])          # creates state at MAX(Idx), nothing to send
    cur.execute("{CALL CreateNewRepair(?,?,?,?,?,?)}", c["Type"], c["Homelocation"], c["Homelocation"], c["Currency"] or 0, c["Itemref"], False)
    sd = rows("SELECT TOP 1 Recordno, xRepairLineRef FROM ServData WHERE Itemref = ? AND CAST(ServiceType AS SMALLINT) = 1 AND CompletedDate IS NULL ORDER BY Recordno DESC", c["Itemref"])[0]
    rec, line = sd["Recordno"], sd["xRepairLineRef"]
    cur.execute("UPDATE Sort SET Notes = ? WHERE Lineref = ?", "TEST: no signal after the cable was bent (consumer e2e)", line)
    # reporter = the HT user whose e-mail equals Bitrix user 4's e-mail (so the mention can only ever tag the owner)
    reporter = "e2e-test"
    try:
        me = (w.bitrix(cfg, "user.get", {"ID": 4}) or [{}])[0].get("EMAIL", "").strip().lower()
        for r in rows("SELECT UserName, Email FROM Users WHERE Active = TRUE"):
            if me and (r["Email"] or "").strip().lower() == me:
                reporter = r["UserName"]; break
    except Exception as e:
        res.setdefault("cleanup_err", []).append("reporter lookup: " + str(e)[:120])
    res["reporter_is_owner"] = reporter != "e2e-test"
    cur.execute("UPDATE ServData SET xReportedBy = ? WHERE Recordno = ?", reporter, rec)
    res["steps"].append(["logged -> worker", w.run_once(cfg)])
    cur.execute("CALL SetRepairActive(%d,%d)" % (line, c["Itemref"]))
    res["steps"].append(["activated -> worker", w.run_once(cfg)])
    # description edits after the task exists: Sort.Notes (what people edit), then ServData.Notes, then no change at all
    def pushes():
        try: return open(cfg.log_path, encoding="utf-8").read().count("description of task")
        except FileNotFoundError: return 0
    def task_text():
        st1 = json.load(open(cfg.state_path, encoding="utf-8"))
        tid = [m["taskId"] for made in (st1.get("tasks") or {}).values() for m in made if m.get("taskId")][0]
        return (w.bitrix(cfg, "tasks.task.get", {"taskId": tid, "select": ["ID", "DESCRIPTION"]}) or {}).get("task", {}).get("description", "")
    if MODE == "live":
        p0 = pushes()
        cur.execute("UPDATE Sort SET Notes = ?, LastModified = CURRENT_TIMESTAMP WHERE Lineref = ?", "TEST edit one: cable is also bent near the plug", line)
        w.run_once(cfg)
        res["edit_sort"] = {"pushed": pushes() - p0, "task_has_text": "edit one" in task_text()}
        p1 = pushes()
        cur.execute("UPDATE ServData SET Notes = ? WHERE Recordno = ?", "TEST edit two: also dusty inside", rec)
        w.run_once(cfg)
        res["edit_servdata"] = {"pushed": pushes() - p1, "task_has_text": "edit two" in task_text()}
        p2 = pushes()
        w.run_once(cfg)
        res["no_change_pushed"] = pushes() - p2
    cur.execute("UPDATE ServData SET CompletedDate = CURRENT_TIMESTAMP, RepairAction = 1, xRepairLineRef = NULL WHERE Recordno = ?", rec)
    res["steps"].append(["closed -> worker", w.run_once(cfg)])
    if MODE == "live":  # the Bitrix task made on "activated" must now be completed (STATUS 5)
        st0 = json.load(open(cfg.state_path, encoding="utf-8"))
        res["task_status_after_close"] = [
            ((w.bitrix(cfg, "tasks.task.get", {"taskId": m["taskId"], "select": ["ID", "STATUS"]}) or {}).get("task") or {}).get("status")
            for made in (st0.get("tasks") or {}).values() for m in made if m.get("taskId")]
    res["steps"].append(["second pass (must be 0)", w.run_once(cfg)])
    st = json.load(open(cfg.state_path, encoding="utf-8"))
    res["state"] = {"cursor": st["cursor"], "tasks": st.get("tasks")}
finally:
    # cleanup: Bitrix test tasks created by this run, DB rows, events, temp state
    try:
        st = json.load(open(cfg.state_path, encoding="utf-8"))
        for made in (st.get("tasks") or {}).values():
            for m in made:
                if m.get("taskId") and MODE == "live":
                    try: w.bitrix(cfg, "tasks.task.delete", {"taskId": m["taskId"]}); res.setdefault("deleted_tasks", []).append(m["taskId"])
                    except Exception as e: res.setdefault("cleanup_err", []).append(str(e)[:200])
    except Exception as e:
        res.setdefault("cleanup_err", []).append("state: " + str(e)[:150])
    if rec:
        for sql, p in (("DELETE FROM ServData WHERE Recordno = ?", (rec,)), ("DELETE FROM Sort WHERE Lineref = ?", (line,))):
            try: cur.execute(sql, *p)
            except Exception as e: res.setdefault("cleanup_err", []).append(str(e)[:150])
        try: cur.execute("UPDATE Item SET CommissionStatus = ?, Lastservice = ? WHERE Itemref = ?", snap["CS"], snap["Lastservice"], c["Itemref"])
        except Exception as e: res.setdefault("cleanup_err", []).append(str(e)[:150])
    keys = w.event_keys(cur)
    if keys:
        cur.execute("DELETE FROM Trigger_logs WHERE APIKey IN (%s)" % ",".join("GUID'{%s}'" % k for k in keys))
    res["after"] = {"trigger_logs": rows("SELECT COUNT(*) AS n FROM Trigger_logs")[0]["n"], "servdata_left": rows("SELECT COUNT(*) AS n FROM ServData WHERE Recordno = ?", rec)[0]["n"] if rec else 0,
                    "item": rows("SELECT CAST(CommissionStatus AS SMALLINT) AS CS FROM Item WHERE Itemref = ?", c["Itemref"])[0]}
    res["log_file"] = cfg.log_path
    json.dump(res, open(OUT, "w", encoding="utf-8"), indent=1, default=str)
    print(json.dumps(res, default=str)[:2500])
