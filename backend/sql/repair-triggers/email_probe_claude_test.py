"""SendEmail() probe on Claude Test ONLY. Sends ONE test mail, to the owner (Bitrix user 4's e-mail) only.
Sender = the HT user whose e-mail equals the owner's (UniqueClientID option), falling back to the plain session.
No addresses/GUIDs are printed or stored in the output.  Usage: python email_probe_claude_test.py <out.json>"""
import json, os, sys, time, pyodbc
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "python") if os.path.isdir(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "python")) else os.path.dirname(os.path.abspath(__file__)))
os.environ.update({"REPAIR_EVENTS_DSN": "Claude Test", "REPAIR_EVENTS_RECIPIENTS": "4"})
import repair_events_worker as w
cfg = w.Config()
assert cfg.dsn == "Claude Test"
OUT = sys.argv[1]
conn = pyodbc.connect("DSN=Claude Test", autocommit=True); cur = conn.cursor()
res = {}
me = (w.bitrix(cfg, "user.get", {"ID": 4}) or [{}])[0].get("EMAIL", "").strip()
res["owner_email_found"] = bool(me)
cur.execute("SELECT COUNT(*) FROM EmailSentMessages"); before = cur.fetchone()[0]
sender = None
cur.execute("SELECT UID, UserName, Email, SMTP_UserName, ServerLoginID FROM Users WHERE Active = TRUE")
for r in cur.fetchall():
    if me and (r[2] or "").strip().lower() == me.lower():
        sender = {"uid": r[0], "has_smtp": bool((r[3] or "").strip()), "login_id": str(r[4]).strip("{}") if r[4] else None}
res["sender_found"] = bool(sender); res["sender_has_smtp"] = bool(sender and sender["has_smtp"])
SUBJECT = "Тест HireTrack: оборудование принято в ремонт"
TEXT = "Тестовое письмо из Claude Test: проверка SendEmail() из SQL. Ничего делать не нужно."
HTML = "<p>Тестовое письмо из <b>Claude Test</b>: проверка SendEmail() из SQL. Ничего делать не нужно.</p>"
def send(prefix):
    sql = prefix + "SELECT SendEmail(?, ?, ?, ?, FALSE, FALSE) FROM #dummy"
    cur.execute(sql, me, SUBJECT, TEXT, HTML)
    row = cur.fetchone()
    return str(row[0])[:200] if row else None
attempts = []
try:
    attempts.append(["plain session", send("")])
except Exception as e:
    attempts.append(["plain session ERR", str(e).replace(me, "<addr>")[:300]])
cur.execute("SELECT COUNT(*) FROM EmailSentMessages"); mid = cur.fetchone()[0]
if mid == before and sender and sender["login_id"]:
    try:
        attempts.append(["as owner (UniqueClientID)", send("#OPT::SESSION::UniqueClientID='{%s}'\n" % sender["login_id"])])
    except Exception as e:
        attempts.append(["as owner ERR", str(e).replace(me, "<addr>")[:300]])
time.sleep(5)
cur.execute("SELECT COUNT(*) FROM EmailSentMessages"); after = cur.fetchone()[0]
res.update({"attempts": attempts, "emails_before": before, "emails_after": after})
json.dump(res, open(OUT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
print(json.dumps(res, ensure_ascii=False)[:1500])
