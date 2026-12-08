"""Mail-trigger probe on Claude Test ONLY. Install / remove a harmless trigger that calls SendEmail() when a user, working in a
real NX client on the TEST alias, saves an equipment type whose Description contains the marker MAILTEST.
Recipient = the owner (Bitrix user 4's e-mail); nothing is printed or stored about addresses.
Usage: python email_trigger_probe_claude_test.py <install|remove> <out.json>"""
import json, os, sys, pyodbc
here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(here, "..", "python") if os.path.isdir(os.path.join(here, "..", "python")) else here)
MODE, OUT = sys.argv[1], sys.argv[2]
os.environ.update({"REPAIR_EVENTS_DSN": "Claude Test", "REPAIR_EVENTS_RECIPIENTS": "4"})
import repair_events_worker as w
cfg = w.Config()
conn = pyodbc.connect("DSN=Claude Test", autocommit=True); cur = conn.cursor()
res = {"mode": MODE}
cur.execute('DROP TRIGGER IF EXISTS "Claude_trMailProbe"')
if MODE == "install":
    me = (w.bitrix(cfg, "user.get", {"ID": 4}) or [{}])[0].get("EMAIL", "").strip().replace("'", "")
    assert me
    src = '''CREATE TRIGGER "Claude_trMailProbe"
AFTER UPDATE OF "Description" ON "Hetype"
REFERENCING NEW AS n
BEGIN
  DECLARE vX INTEGER;
  TRY
    IF n."Description" LIKE '%%MAILTEST%%' THEN
      SELECT SendEmail('%s', 'HireTrack mail trigger probe (Claude Test)', 'Probe: SendEmail() fired from a DB trigger inside a real NX client session. No action needed.', '<p>Probe: <b>SendEmail()</b> fired from a DB trigger inside a real NX client session. No action needed.</p>', FALSE, FALSE) FROM #dummy;
    END IF;
  CATCH TRUE
    SET vX = NULL;
  END;
END;''' % me
    cur.execute(src)
    cur.execute("SELECT TRIGGER_NAME, TRIGGER_TARGET FROM #Triggers WHERE TRIGGER_NAME = 'Claude_trMailProbe'")
    res["installed"] = [list(map(str, r)) for r in cur.fetchall()]
else:
    cur.execute("SELECT COUNT(*) FROM #Triggers WHERE TRIGGER_NAME = 'Claude_trMailProbe'")
    res["still_present"] = cur.fetchone()[0]
json.dump(res, open(OUT, "w", encoding="utf-8"), indent=1)
print(json.dumps(res))
