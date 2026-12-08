"""Install / remove / inspect the repair-event triggers (3 trigger QBEs + 3 DB triggers).  Idempotent.

  python install_repair_triggers.py <install|remove|status> <out.json> [--dsn "Claude Test"] [--prod-go] [--only logged,activated,closed]

  --only limits WHICH DB triggers are created (QBEs are always all three). "logged" = Claude_trRepairLogged on ServData INSERT: emits
  "logged" for a new inactive repair and "activated" for a repair created directly active. "activated" = Claude_trRepairActivated
  (Sort.Defcon 1->4 = the warehouse check-in scan). "closed" = Claude_trRepairClosed.

* Default DSN is "Claude Test".  Any other DSN (i.e. PROD, writable DSN "Claude") is refused unless --prod-go is passed;
  pass it ONLY after the user's explicit go for the production database.
* No Cyrillic, no secrets and no APIKeys are written to the output (only QBE ids and trigger names).
* remove = DROP the 3 triggers, delete the 3 QBEs and the Trigger_logs rows of their keys (full rollback).
Events: logged (Sort.Defcon 1 repair created), activated (Defcon 1 -> 4 = accepted at the warehouse, or created directly active),
closed (ServData.CompletedDate set).  Trigger bodies are wrapped in TRY/CATCH so a failure can never break the client's transaction."""
import json, sys, pyodbc

args = sys.argv[1:]
MODE, OUT = args[0], args[1]
DSN = args[args.index("--dsn") + 1] if "--dsn" in args else "Claude Test"
if DSN != "Claude Test" and "--prod-go" not in args:
    raise SystemExit("Refusing to touch DSN %r without --prod-go (needs the user's explicit go)" % DSN)
conn = pyodbc.connect("DSN=" + DSN, autocommit=True); cur = conn.cursor()
log = {"dsn": DSN, "mode": MODE, "steps": []}

def step(name, fn):
    try:
        r = fn(); log["steps"].append([name, "ok"]); return r
    except Exception as e:
        log["steps"].append([name, "ERR", str(e)[:300]]); return None

EVENTS = [("logged", "Repair logged (trigger)"), ("activated", "Repair activated (trigger)"), ("closed", "Repair closed (trigger)")]
TRIGGER_NAMES = ["Claude_trRepairLogged", "Claude_trRepairActivated", "Claude_trRepairClosed"]

def qbe_rows():
    out = {}
    for ev, name in EVENTS:
        cur.execute("SELECT IDX, APIKey FROM QBE WHERE QBEName = ?", name); r = cur.fetchone()
        if r:
            out[ev] = {"idx": r[0], "key": str(r[1]).strip("{}").upper()}
    return out

def installed_triggers():
    cur.execute("SELECT TRIGGER_NAME, TRIGGER_TARGET FROM #Triggers WHERE TRIGGER_NAME LIKE 'Claude_trRepair%'")
    return [[r[0], r[1]] for r in cur.fetchall()]

if MODE == "status":
    k = qbe_rows(); log["qbes"] = {e: v["idx"] for e, v in k.items()}; log["triggers"] = installed_triggers()
    cur.execute("SELECT COUNT(*) FROM Trigger_logs"); log["trigger_logs_total"] = cur.fetchone()[0]

elif MODE == "remove":
    for t in TRIGGER_NAMES:
        step("drop " + t, lambda t=t: cur.execute('DROP TRIGGER IF EXISTS "%s"' % t))
    keys = qbe_rows()
    if keys:
        ks = ",".join("GUID'{%s}'" % v["key"] for v in keys.values())
        step("delete Trigger_logs rows", lambda: cur.execute("DELETE FROM Trigger_logs WHERE APIKey IN (%s)" % ks))
        for ev, v in keys.items():
            step("delete QBE %s" % ev, lambda v=v: cur.execute("DELETE FROM QBE WHERE IDX = ?", v["idx"]))
    log["triggers"] = installed_triggers(); log["qbes"] = {e: v["idx"] for e, v in qbe_rows().items()}

elif MODE == "install":
    keys = qbe_rows()
    for ev, name in EVENTS:
        if ev not in keys:
            step("insert QBE " + ev, lambda name=name: cur.execute(
                "INSERT INTO QBE (QBEName, xQBECategory, QBESQL, QueryTimeOut, QBEDashBoard, DefaultItem, QueryType, CustomSyntax, \"System\", Published) "
                "VALUES (?, 16, 'SELECT 1', 10, 0, FALSE, 9, TRUE, FALSE, TRUE)", name))
    keys = qbe_rows()
    if len(keys) != 3:
        raise SystemExit("QBE rows missing after insert: %s" % log["steps"])
    for ev, name in EVENTS:  # standard Navigator trigger-QBE shape: Id = Trigger_logs.Idx, ORDER BY Id DESC
        sql = ('SELECT T."Idx" AS Id, T."Record_ID" AS ServiceRecordNo, T."CreatedTime" AS EventTime, SD.ItemRef AS ItemRef, I.Barcode AS Barcode, '
               'I.SerialNo AS SerialNumber, H.Description AS EquipmentName, SD.xReportedBy AS ReportedBy, SD.xBadEqlno AS BadEqlistId, '
               'SD.xRepairLineRef AS RepairLineRef, SD.CompletedDate AS CompletedDate\r\n'
               'FROM "Trigger_logs" T\r\nLEFT JOIN ServData SD ON SD.Recordno = T."Record_ID"\r\nLEFT JOIN Item I ON I.ItemRef = SD.ItemRef\r\n'
               'LEFT JOIN Hetype H ON H.Type = SD.xType\r\n'
               "WHERE T.\"APIKey\" = GUID'{%s}'\r\nORDER BY T.\"Idx\" DESC;" % keys[ev]["key"])
        step("update QBE sql " + ev, lambda sql=sql, ev=ev: cur.execute("UPDATE QBE SET QBESQL = ? WHERE IDX = ?", sql, keys[ev]["idx"]))
    K = {e: keys[e]["key"] for e in keys}
    TRIGGERS = {
    "Claude_trRepairLogged": '''CREATE TRIGGER "Claude_trRepairLogged"
AFTER INSERT ON "ServData"
REFERENCING NEW AS n
BEGIN
  DECLARE vDefcon SMALLINT;
  TRY
    IF n."ServiceType" = 1 THEN
      SET vDefcon = (SELECT Defcon FROM "Sort" WHERE Lineref = n.xRepairLineRef);
      IF vDefcon = 1 THEN
        INSERT INTO "Trigger_logs" ("APIKey", "Record_ID") VALUES (GUID'{%(logged)s}', n.Recordno);
      ELSEIF vDefcon = 4 THEN
        INSERT INTO "Trigger_logs" ("APIKey", "Record_ID") VALUES (GUID'{%(activated)s}', n.Recordno);
      END IF;
    END IF;
  CATCH TRUE
    SET vDefcon = NULL;
  END;
END;''' % K,
    "Claude_trRepairActivated": '''CREATE TRIGGER "Claude_trRepairActivated"
AFTER UPDATE OF "Defcon" ON "Sort"
REFERENCING OLD AS o NEW AS n
BEGIN
  DECLARE vRec INTEGER;
  TRY
    IF (n.Eqlno = 0) AND (o.Defcon = 1) AND (n.Defcon = 4) THEN
      SET vRec = (SELECT TOP 1 Recordno FROM "ServData" WHERE xRepairLineRef = n.Lineref);
      IF vRec IS NOT NULL THEN
        INSERT INTO "Trigger_logs" ("APIKey", "Record_ID") VALUES (GUID'{%(activated)s}', vRec);
      END IF;
    END IF;
  CATCH TRUE
    SET vRec = NULL;
  END;
END;''' % K,
    "Claude_trRepairClosed": '''CREATE TRIGGER "Claude_trRepairClosed"
AFTER UPDATE OF "CompletedDate" ON "ServData"
REFERENCING OLD AS o NEW AS n
BEGIN
  DECLARE vX INTEGER;
  TRY
    IF (n."ServiceType" = 1) AND (o.CompletedDate IS NULL) AND (n.CompletedDate IS NOT NULL) THEN
      INSERT INTO "Trigger_logs" ("APIKey", "Record_ID") VALUES (GUID'{%(closed)s}', n.Recordno);
    END IF;
  CATCH TRUE
    SET vX = NULL;
  END;
END;''' % K,
    }
    only = set(args[args.index("--only") + 1].split(",")) if "--only" in args else {"logged", "activated", "closed"}
    wanted = {"Claude_trRepairLogged": "logged", "Claude_trRepairActivated": "activated", "Claude_trRepairClosed": "closed"}
    log["only"] = sorted(only)
    for name, src in TRIGGERS.items():
        if wanted[name] not in only:
            continue
        step("drop " + name, lambda name=name: cur.execute('DROP TRIGGER IF EXISTS "%s"' % name))
        step("create " + name, lambda src=src: cur.execute(src))
    log["triggers"] = installed_triggers(); log["qbes"] = {e: v["idx"] for e, v in keys.items()}
else:
    raise SystemExit("mode must be install|remove|status")

json.dump(log, open(OUT, "w", encoding="utf-8"), indent=1)
print(json.dumps(log))
