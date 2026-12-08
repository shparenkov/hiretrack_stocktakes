"""Manual repair-event test on PROD (writable DSN "Claude") - touches ONLY the user's test item TEST-SN-12345 (Itemref 11948).
  python prod_repair_test.py <create-logged|create-active|close|cleanup|status> <out.json>
create-logged : CreateNewRepair(..., inactive) + fault text + reporter  -> "logged" event
create-active : CreateNewRepair(..., active)                            -> "activated" event (no scanner involved)
close         : closes the open repair of the item                      -> "closed" event
cleanup       : deletes the test repair rows (ServData/Sort) of this item and restores Item.CommissionStatus/Lastservice
Reporter = HT user whose e-mail equals Bitrix user 4's e-mail, so a mention can only ever tag the owner."""
import json, os, sys, pyodbc
ITEM, BARCODE = 11948, "TEST-SN-12345"
ACTION, OUT = sys.argv[1], sys.argv[2]
conn = pyodbc.connect("DSN=Claude", autocommit=True); cur = conn.cursor()

def rows(sql, *p):
    cur.execute(sql, *p); cols = [c[0] for c in cur.description]; return [dict(zip(cols, r)) for r in cur.fetchall()]

it = rows("SELECT Itemref, Barcode, Type, Homelocation, Currency, CAST(CommissionStatus AS SMALLINT) AS CS, Lastservice FROM Item WHERE Itemref = ?", ITEM)[0]
assert it["Barcode"] == BARCODE, it
res = {"action": ACTION, "item": {k: str(v) for k, v in it.items()}}

def open_repair():
    r = rows("SELECT Recordno, xRepairLineRef FROM ServData WHERE Itemref = ? AND CAST(ServiceType AS SMALLINT) = 1 AND CompletedDate IS NULL ORDER BY Recordno DESC", ITEM)
    return r[0] if r else None

def reporter():
    here = os.path.dirname(os.path.abspath(__file__))
    sys.path.insert(0, os.path.join(here, "..", "python") if os.path.isdir(os.path.join(here, "..", "python")) else here)
    os.environ.update({"REPAIR_EVENTS_DSN": "HireTrack DSN", "REPAIR_EVENTS_RECIPIENTS": "4"})
    import repair_events_worker as w
    cfg = w.Config()
    me = (w.bitrix(cfg, "user.get", {"ID": 4}) or [{}])[0].get("EMAIL", "").strip().lower()
    for r in rows("SELECT UserName, Email FROM Users WHERE Active = TRUE"):
        if me and (r["Email"] or "").strip().lower() == me:
            return r["UserName"]
    return "prod-test"

if ACTION in ("create-logged", "create-active"):
    assert open_repair() is None, "item already has an open repair"
    assert it["CS"] == 0, "item is not available (CommissionStatus %s)" % it["CS"]
    active = ACTION == "create-active"
    cur.execute("{CALL CreateNewRepair(?,?,?,?,?,?)}", it["Type"], it["Homelocation"], it["Homelocation"], it["Currency"] or 0, ITEM, active)
    o = open_repair(); rec, line = o["Recordno"], o["xRepairLineRef"]
    text = "TEST: repair-events prod check (" + ACTION + "), safe to ignore"
    cur.execute("UPDATE Sort SET Notes = ? WHERE Lineref = ?", text, line)
    if active:
        cur.execute("UPDATE ServData SET Notes = ? WHERE Recordno = ?", text, rec)
    cur.execute("UPDATE ServData SET xReportedBy = ? WHERE Recordno = ?", reporter(), rec)
    res.update({"recordno": rec, "lineref": line})
elif ACTION == "close":
    o = open_repair(); assert o, "no open repair"
    cur.execute("UPDATE ServData SET CompletedDate = CURRENT_TIMESTAMP, RepairAction = 1, xRepairLineRef = NULL WHERE Recordno = ?", o["Recordno"])
    res["closed"] = o["Recordno"]
elif ACTION == "cleanup":
    assert open_repair() is None, "close the repair first"
    old = rows("SELECT Recordno, Notes FROM ServData WHERE Itemref = ? AND CAST(ServiceType AS SMALLINT) = 1 AND CompletedDate IS NOT NULL AND xReportedBy IS NOT NULL AND Recordno > ?", ITEM, int(sys.argv[3]))
    res["rows_to_delete"] = [r["Recordno"] for r in old]
    for r in old:
        cur.execute("DELETE FROM ServData WHERE Recordno = ?", r["Recordno"])
    res["note"] = "Sort rows / Item status NOT touched here; run status and decide"
res["open_repair"] = open_repair()
res["item_now"] = rows("SELECT CAST(CommissionStatus AS SMALLINT) AS CS FROM Item WHERE Itemref = ?", ITEM)[0]
res["trigger_logs"] = rows("SELECT Idx, Record_ID FROM Trigger_logs ORDER BY Idx")
json.dump(res, open(OUT, "w", encoding="utf-8"), indent=1, default=str)
print(json.dumps(res, default=str)[:2000])
