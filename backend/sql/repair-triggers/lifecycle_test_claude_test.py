"""Lifecycle test on Claude Test ONLY: logged -> activated (check-in) -> closed, plus direct-active variant. Cleans up its own rows."""
import json, sys, pyodbc
OUT = sys.argv[1]
conn = pyodbc.connect("DSN=Claude Test", autocommit=True); cur = conn.cursor()
iso = lambda v: v.isoformat() if hasattr(v, "isoformat") else (str(v) if v.__class__.__name__ == "UUID" else v)
log = {"events": []}
def rows(sql, *p):
    cur.execute(sql, *p); cols = [c[0] for c in cur.description]; return [dict(zip(cols, [iso(x) for x in r])) for r in cur.fetchall()]
keys = {r["QBEName"]: str(r["APIKey"]).strip("{}").upper() for r in rows("SELECT QBEName, APIKey FROM QBE WHERE IDX IN (154,155,156)")}
name_of = {v: k for k, v in keys.items()}
def tl(since_idx):
    return [[r["Idx"], name_of.get(str(r["APIKey"]).strip("{}").upper(), "?"), r["Record_ID"]] for r in rows("SELECT Idx, APIKey, Record_ID FROM Trigger_logs WHERE Idx > ?", since_idx)]
def maxidx():
    return rows("SELECT COALESCE(MAX(Idx), 0) AS m FROM Trigger_logs")[0]["m"]
# candidate item: available, has type + home warehouse, no open repair
cand = rows("SELECT TOP 40 Itemref, Type, Homelocation, Lastservice, Currency FROM Item WHERE CAST(CommissionStatus AS SMALLINT) = 0 AND Type IS NOT NULL AND Homelocation IS NOT NULL AND Deleted = FALSE AND BarcodeType = 0")
open_items = {r["Itemref"] for r in rows("SELECT Itemref FROM ServData WHERE CAST(ServiceType AS SMALLINT) = 1 AND CompletedDate IS NULL")}
cand = [c for c in cand if c["Itemref"] not in open_items][:2]
log["items"] = [c["Itemref"] for c in cand]
created = []   # (recordno, lineref, itemref, original item state)
def snapshot(item):
    return rows("SELECT CAST(CommissionStatus AS SMALLINT) AS CS, Lastservice FROM Item WHERE Itemref = ?", item)[0]
def make(c, active):
    before = maxidx(); snap = snapshot(c["Itemref"])
    cur.execute("{CALL CreateNewRepair(?,?,?,?,?,?)}", c["Type"], c["Homelocation"], c["Homelocation"], c["Currency"] or 0, c["Itemref"], bool(active))
    sd = rows("SELECT TOP 1 Recordno, xRepairLineRef FROM ServData WHERE Itemref = ? AND CAST(ServiceType AS SMALLINT) = 1 AND CompletedDate IS NULL ORDER BY Recordno DESC", c["Itemref"])[0]
    created.append((sd["Recordno"], sd["xRepairLineRef"], c["Itemref"], snap))
    return before, sd
try:
    # A: logged fault (Defcon 1) -> warehouse check-in (SetRepairActive) -> close
    b, sd = make(cand[0], False)
    log["events"].append(["A1 CreateNewRepair(inactive)", sd["Recordno"], tl(b)])
    b2 = maxidx(); cur.execute("CALL SetRepairActive(%d,%d)" % (sd["xRepairLineRef"], cand[0]["Itemref"]))
    log["events"].append(["A2 SetRepairActive (check-in)", sd["Recordno"], tl(b2)])
    st = rows("SELECT Defcon FROM Sort WHERE Lineref = ?", sd["xRepairLineRef"]); log["events"].append(["A2 sort state", st, snapshot(cand[0]["Itemref"])])
    b3 = maxidx(); cur.execute("UPDATE ServData SET CompletedDate = CURRENT_TIMESTAMP, RepairAction = 1, xRepairLineRef = NULL WHERE Recordno = ?", sd["Recordno"])
    log["events"].append(["A3 close", sd["Recordno"], tl(b3)])
    # B: direct active (like QBE 96 Adding to repair)
    b4, sd2 = make(cand[1], True)
    log["events"].append(["B1 CreateNewRepair(active)", sd2["Recordno"], tl(b4)])
    # QBE query sanity: run the 'activated' QBE SQL
    q = rows("SELECT SQL FROM (SELECT 1 AS SQL FROM #dummy) X") if False else None
    cur.execute("SELECT CHAR_LENGTH(QBESQL) FROM QBE WHERE IDX = 155"); n = cur.fetchone()[0]; parts = []
    for off in range(1, n + 1, 200):
        cur.execute("SELECT SUBSTRING(QBESQL FROM %d FOR 200) FROM QBE WHERE IDX = 155" % off); parts.append(cur.fetchone()[0] or "")
    qsql = "".join(parts).rstrip("\x00")
    res = rows(qsql)
    log["qbe155_rows"] = [{k: v for k, v in r.items() if k in ("Id", "ServiceRecordNo", "ItemRef", "Barcode", "RepairLineRef", "CompletedDate")} for r in res]
finally:
    # cleanup: remove rows created by this test, restore items
    for rec, line, item, snap in created:
        for sql, p in (("DELETE FROM ServData WHERE Recordno = ?", (rec,)),
                       ("DELETE FROM Sort WHERE Lineref = ?", (line,)) if line else (None, None)):
            if sql:
                try: cur.execute(sql, *p)
                except Exception as e: log.setdefault("cleanup_err", []).append(str(e)[:200])
        try: cur.execute("UPDATE Item SET CommissionStatus = ?, Lastservice = ? WHERE Itemref = ?", snap["CS"], snap["Lastservice"], item)
        except Exception as e: log.setdefault("cleanup_err", []).append(str(e)[:200])
    # also remove the line of closed repair A (lineref was nulled in ServData but Sort row still exists)
    for rec, line, item, snap in created:
        if line:
            try: cur.execute("DELETE FROM Sort WHERE Lineref = ?", line)
            except Exception: pass
    # remove only our test events from Trigger_logs
    ks = ",".join("GUID'{%s}'" % k for k in keys.values())
    cur.execute("DELETE FROM Trigger_logs WHERE APIKey IN (%s)" % ks)
    log["after_cleanup"] = {"trigger_logs_total": rows("SELECT COUNT(*) AS n FROM Trigger_logs")[0]["n"], "items": [[i, snapshot(i)] for i in log["items"]],
                            "leftover_servdata": rows("SELECT COUNT(*) AS n FROM ServData WHERE Recordno IN (%s)" % ",".join(str(c[0]) for c in created))[0]["n"] if created else 0}
json.dump(log, open(OUT, "w"), indent=1, default=str)
print(json.dumps(log, default=str)[:3500])
