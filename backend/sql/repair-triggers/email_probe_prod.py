"""ONE SendEmail() test mail from the PROD database, to the owner only (Bitrix user 4's e-mail), sent as the HT user whose
e-mail equals the owner's. Approved by the user 2026-12-06. No addresses/GUIDs are printed or stored.
Usage: python email_probe_prod.py <out.json> [dsn]   (default dsn "HireTrack DSN" = read-only; pass "Claude" if the read-only login refuses)"""
import json, os, sys, time, pyodbc
here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(here, "..", "python") if os.path.isdir(os.path.join(here, "..", "python")) else here)
DSN = sys.argv[2] if len(sys.argv) > 2 else "HireTrack DSN"
os.environ.update({"REPAIR_EVENTS_DSN": DSN, "REPAIR_EVENTS_RECIPIENTS": "4"})
import repair_events_worker as w
cfg = w.Config()
res = {"dsn": DSN}
me = (w.bitrix(cfg, "user.get", {"ID": 4}) or [{}])[0].get("EMAIL", "").strip()
conn = pyodbc.connect("DSN=" + DSN, autocommit=True); cur = conn.cursor()
cur.execute("SELECT COUNT(*) FROM EmailSentMessages"); before = cur.fetchone()[0]
sender = None
cur.execute("SELECT UID, Email, SMTP_UserName, ServerLoginID FROM Users WHERE Active = TRUE")
for r in cur.fetchall():
    if me and (r[1] or "").strip().lower() == me.lower():
        sender = {"has_smtp": bool((r[2] or "").strip()), "login_id": str(r[3]).strip("{}") if r[3] else None}
res["sender_found"] = bool(sender); res["sender_has_smtp"] = bool(sender and sender["has_smtp"])
if not (sender and sender["login_id"]):
    res["error"] = "no sender"
else:
    sql = "#OPT::SESSION::UniqueClientID='{%s}'\nSELECT SendEmail(?, ?, ?, ?, FALSE, FALSE) FROM #dummy" % sender["login_id"]
    try:
        cur.execute(sql, me, "Тест HireTrack (прод): SendEmail из SQL",
                    "Тестовое письмо из боевой базы HireTrack: проверка SendEmail() из SQL. Ничего делать не нужно.",
                    "<p>Тестовое письмо из <b>боевой базы</b> HireTrack: проверка SendEmail() из SQL. Ничего делать не нужно.</p>")
        row = cur.fetchone()
        res["returned"] = "address" if row and row[0] and "@" in str(row[0]) else str(row[0] if row else None)[:200]
    except Exception as e:
        res["error"] = str(e).replace(me, "<addr>")[:400]
    time.sleep(5)
    cur.execute("SELECT COUNT(*) FROM EmailSentMessages"); res["emails_before_after"] = [before, cur.fetchone()[0]]
json.dump(res, open(sys.argv[1], "w", encoding="utf-8"), ensure_ascii=False, indent=1)
print(json.dumps(res, ensure_ascii=False)[:800])
