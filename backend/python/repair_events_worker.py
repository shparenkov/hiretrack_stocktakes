#!/usr/bin/env python
"""Repair events -> Bitrix notifier (own poller of Trigger_logs).

HireTrack DB triggers (backend/sql/repair-triggers/) write one row per repair lifecycle event into
Trigger_logs, one APIKey per event:  logged / activated / closed  (trigger QBEs "Repair ... (trigger)").
This worker polls Trigger_logs, enriches each event from ServData/Item/Hetype/Eqlists and sends
  logged    -> one-line chat message from the Hiretrack bot: item + who added it (mentioned as a Bitrix user)
  activated -> an ordinary Bitrix task (full details in its description) + one-line chat message with the task link
  closed    -> one-line chat message
  text edits -> (no trigger: the worker notices them) the description of the Bitrix task is rewritten and a comment is added
Chat texts are deliberately SHORT (user feedback 2026-12-06: people stop reading long messages).
Reads the DB only (SELECT). Writes only to Bitrix and to its own state file.

Safety (user rule 2026-12-05): during tests every notification goes ONLY to Bitrix user 4.
Recipients come from REPAIR_EVENTS_RECIPIENTS (default "4"); any other id is refused unless
REPAIR_EVENTS_ROLLOUT=1 is set explicitly.

Rollout (2026-12-06, user's decision): the Bitrix task gets executors REPAIR_EVENTS_ASSIGNEES (first = responsible, the rest
co-executors) and auditors = active members of Bitrix department REPAIR_EVENTS_WATCH_DEPT (the warehouse) + the project manager
(JOBS.SalesPerson of the job the equipment was on, mapped HT user -> Bitrix by e-mail/name). The bot writes the chat message to all
of them; REPAIR_EVENTS_RECIPIENTS (the owner) keeps receiving a copy of every message.

Config (env):
  REPAIR_EVENTS_DSN            ODBC DSN, default "Claude Test"   (prod read-only DSN: "HireTrack DSN")
  REPAIR_EVENTS_RECIPIENTS     comma list of Bitrix user ids that get a copy of everything, default "4"
  REPAIR_EVENTS_ASSIGNEES      Bitrix ids of the task executors, e.g. "59,115" (needs ROLLOUT=1)
  REPAIR_EVENTS_WATCHERS       explicit Bitrix ids of the auditors, e.g. "57,113" (needs ROLLOUT=1)
  REPAIR_EVENTS_WATCH_DEPT     Bitrix department id whose active members become auditors, e.g. "21" (needs ROLLOUT=1)
  REPAIR_EVENTS_NOTIFY_MANAGER "1" (default) = project manager of the job is an auditor and gets the messages
  REPAIR_EVENTS_ROLLOUT        "1" to allow recipients other than 4
  REPAIR_EVENTS_BITRIX_CONFIG  path to connector hiretrack.config.json (bitrix.baseUrl = incoming webhook)
  REPAIR_EVENTS_BITRIX_WEBHOOK webhook base URL (alternative to the config file)
  REPAIR_EVENTS_BOT_ID         Bitrix bot id, default 193 ("Hiretrack")
  REPAIR_EVENTS_BOT_CLIENT_ID  bot CLIENT_ID, default "hiretrack_connector" (imbot.* calls fail without it)
  REPAIR_EVENTS_STATE          state json (cursor, task ids), default C:\\Services\\data\\repair-events-<dsn>.json
  REPAIR_EVENTS_POLL_SEC       poll interval, default 30
  REPAIR_EVENTS_DRY_RUN        "1" = compose and log, send nothing
CLI: --once (single pass, default is a loop), --backfill (first run: start from the beginning, not from MAX(Idx)).
Cyrillic never goes to the console: it is written to the log file (utf-8).
"""
import datetime
import hashlib
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

import pyodbc

EVENTS = {  # QBE name written by install_on_claude_test.py -> event id
    "Repair logged (trigger)": "logged",
    "Repair activated (trigger)": "activated",
    "Repair closed (trigger)": "closed",
}
MAX_ATTEMPTS = 5
SLICE = 200
NOTES_DEEP_SEC = 300   # full text comparison of every open repair at least this often (the cheap signature runs every pass)


def _norm_guid(value):
    return str(value).strip("{}").upper()


class Config:
    def __init__(self):
        e = os.environ
        self.dsn = e.get("REPAIR_EVENTS_DSN", "Claude Test")
        self.recipients = [int(x) for x in re.split(r"[,\s]+", e.get("REPAIR_EVENTS_RECIPIENTS", "4").strip()) if x]
        self.rollout = e.get("REPAIR_EVENTS_ROLLOUT") == "1"
        self.bot_id = int(e.get("REPAIR_EVENTS_BOT_ID", "193"))
        self.bot_client_id = e.get("REPAIR_EVENTS_BOT_CLIENT_ID", "hiretrack_connector")
        self.poll_sec = int(e.get("REPAIR_EVENTS_POLL_SEC", "30"))
        self.dry_run = e.get("REPAIR_EVENTS_DRY_RUN") == "1"
        slug = re.sub(r"[^a-z0-9]+", "-", self.dsn.lower()).strip("-")
        self.state_path = e.get("REPAIR_EVENTS_STATE", r"C:\Services\data\repair-events-%s.json" % slug)
        self.webhook = e.get("REPAIR_EVENTS_BITRIX_WEBHOOK", "")
        if not self.webhook:
            path = e.get("REPAIR_EVENTS_BITRIX_CONFIG", r"C:\Services\hiretrack_bitrix_connector\hiretrack.config.json")
            with open(path, encoding="utf-8") as f:
                self.webhook = (json.load(f).get("bitrix") or {}).get("baseUrl", "")
        if not self.webhook:
            raise SystemExit("Bitrix webhook is not configured")
        if not self.webhook.endswith("/"):
            self.webhook += "/"
        self.portal = re.match(r"^(https?://[^/]+)", self.webhook).group(1)
        self.log_path = os.path.splitext(self.state_path)[0] + ".log"
        # rollout participants (real colleagues). self.recipients stay the "copies" (the owner) that always get every message.
        self.assignees = [int(x) for x in re.split(r"[,\s]+", e.get("REPAIR_EVENTS_ASSIGNEES", "").strip()) if x]
        self.watch_dept = e.get("REPAIR_EVENTS_WATCH_DEPT", "").strip()
        self.watchers = [int(x) for x in re.split(r"[,\s]+", e.get("REPAIR_EVENTS_WATCHERS", "").strip()) if x]
        self.notify_manager = e.get("REPAIR_EVENTS_NOTIFY_MANAGER", "1") == "1"
        if (any(r != 4 for r in self.recipients) or self.assignees or self.watch_dept or self.watchers) and not self.rollout:
            raise SystemExit("Refusing recipients other than 4 (or assignees/watchers) without REPAIR_EVENTS_ROLLOUT=1")
        if not self.recipients:
            raise SystemExit("No recipients configured")


def log(cfg, msg):
    line = "%s %s" % (datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    os.makedirs(os.path.dirname(cfg.log_path) or ".", exist_ok=True)
    with open(cfg.log_path, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def load_state(cfg):
    try:
        with open(cfg.state_path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return None


def save_state(cfg, state):
    os.makedirs(os.path.dirname(cfg.state_path) or ".", exist_ok=True)
    tmp = cfg.state_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    os.replace(tmp, cfg.state_path)


# ---------------------------------------------------------------- Bitrix
def bitrix(cfg, method, payload):
    req = urllib.request.Request(
        cfg.webhook + method + ".json", data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = json.loads(e.read().decode("utf-8", "replace") or "{}")
        raise RuntimeError("Bitrix %s HTTP %s: %s" % (method, e.code, body.get("error_description") or body.get("error")))
    if body.get("error"):
        raise RuntimeError("Bitrix %s: %s %s" % (method, body.get("error"), body.get("error_description", "")))
    return body.get("result")


def _unique(ids):
    seen, out = set(), []
    for i in ids:
        if i and i not in seen:
            seen.add(i)
            out.append(i)
    return out


def send_chat(cfg, text, people=(), task_id=None):
    """One bot message to every person of the repair + the owner's copy. '{TASK}' in the text becomes a link to the task
    built for each reader (the link path carries the reader's own user id). One unreachable person never blocks the rest;
    the event is retried only when nobody at all could be reached."""
    ids, errors, targets = [], [], _unique(list(people) + cfg.recipients)
    for user in targets:
        body = text.replace("{TASK}", task_ref(cfg, user, task_id)) if task_id else text.replace("{TASK}", "")
        if cfg.dry_run:
            log(cfg, "DRY chat -> %s: %s" % (user, body.replace("\n", " | ")))
            continue
        try:
            ids.append(bitrix(cfg, "imbot.message.add", {"BOT_ID": cfg.bot_id, "CLIENT_ID": cfg.bot_client_id,
                                                         "DIALOG_ID": str(user), "MESSAGE": body}))
        except RuntimeError as exc:
            errors.append((user, str(exc)))
            log(cfg, "chat to %s failed: %s" % (user, exc))
    if errors and not ids:
        raise RuntimeError("no recipient could be reached: %s" % errors[0][1])
    return ids


def create_task(cfg, title, description, assignees=(), auditors=()):
    """One ordinary task. Responsible = first assignee (owner when no rollout), co-executors = the other assignees,
    auditors = watchers. The task is created by the webhook owner (Bitrix user 4)."""
    responsible = list(assignees) or [cfg.recipients[0]]
    if cfg.dry_run:
        log(cfg, "DRY task: %s | responsible=%s co=%s auditors=%s" % (title, responsible[0], responsible[1:], list(auditors)))
        return []
    fields = {"TITLE": title, "DESCRIPTION": description, "RESPONSIBLE_ID": responsible[0], "PRIORITY": 1}
    if responsible[1:]:
        fields["ACCOMPLICES"] = responsible[1:]
    auds = [a for a in _unique(auditors) if a not in responsible]
    if auds:
        fields["AUDITORS"] = auds
    res = bitrix(cfg, "tasks.task.add", {"fields": fields})
    task = (res or {}).get("task") or {}
    tid = task.get("id") or (res or {}).get("id")
    return [{"user": responsible[0], "taskId": int(tid) if tid else None}]


def complete_tasks(cfg, made):
    """The repair left the repair state in HireTrack -> finish the Bitrix task(s) this worker created for it.
    A task that is already completed or was deleted by hand is left alone. Returns the tasks closed by this call.
    Transient Bitrix errors are raised so the event is retried."""
    closed = []
    for m in made:
        tid = m.get("taskId")
        if not tid:
            continue
        if cfg.dry_run:
            log(cfg, "DRY complete task %s" % tid)
            closed.append(m)
            continue
        try:
            res = bitrix(cfg, "tasks.task.get", {"taskId": tid, "select": ["ID", "STATUS"]})
            task = (res or {}).get("task") or {}
        except RuntimeError as exc:
            if "not found" in str(exc).lower() or "access denied" in str(exc).lower():
                log(cfg, "task %s not available (%s), skipped" % (tid, exc))
                continue
            raise
        if not task:
            log(cfg, "task %s not found, skipped" % tid)
            continue
        if str(task.get("status")) in ("5", "6"):  # already completed / deferred-closed by a person
            continue
        try:
            bitrix(cfg, "task.commentitem.add", {"TASKID": tid, "FIELDS": {"POST_MESSAGE": "Ремонт завершён в HireTrack, задача закрыта автоматически."}})
        except RuntimeError as exc:  # the comment is a courtesy: never block the completion
            log(cfg, "comment on task %s failed: %s" % (tid, exc))
        bitrix(cfg, "tasks.task.complete", {"taskId": tid})
        closed.append(m)
    return closed


def task_ref(cfg, user, task_id):
    """Short clickable BB-code link instead of the bare URL: 'задача [URL=...]№123[/URL]'."""
    return "задача [URL=%s]№%s[/URL]" % (task_link(cfg, user, task_id), task_id)


def task_link(cfg, user, task_id):
    return "%s/company/personal/user/%s/tasks/task/view/%s/" % (cfg.portal, user, task_id)


# ---------------------------------------------------------------- HireTrack reads
def connect(cfg):
    return pyodbc.connect("DSN=" + cfg.dsn, autocommit=True)


def q(cur, sql, *params):
    cur.execute(sql, *params)
    cols = [c[0] for c in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def read_clob(cur, table, column, key_column, key):
    """CLOBs come back one character short past ~200 chars: read in slices (see hiretrack_workflows_read.py)."""
    try:
        cur.execute("SELECT CHAR_LENGTH(%s) FROM %s WHERE %s = ?" % (column, table, key_column), key)
        row = cur.fetchone()
        length = row[0] if row and row[0] else 0
        parts = []
        for off in range(1, length + 1, SLICE):
            cur.execute("SELECT SUBSTRING(%s FROM %d FOR %d) FROM %s WHERE %s = ?" % (column, off, SLICE, table, key_column), key)
            parts.append(cur.fetchone()[0] or "")
        return "".join(parts).rstrip("\x00").strip()
    except pyodbc.Error:
        return ""


def event_keys(cur):
    keys = {}
    for r in q(cur, "SELECT QBEName, APIKey FROM QBE WHERE CAST(QueryType AS SMALLINT) = 9"):
        if r["QBEName"] in EVENTS:
            keys[_norm_guid(r["APIKey"])] = EVENTS[r["QBEName"]]
    return keys


def repair_details(cur, record_no, event):
    rows = q(cur, "SELECT ItemRef, xType, xReportedBy, xBadEqlno, xRepairLineRef, CompletedDate FROM ServData WHERE Recordno = ?", record_no)
    if not rows:
        return None
    sd = rows[0]
    d = {"recordNo": record_no, "reportedBy": (sd["xReportedBy"] or "").strip() if sd["xReportedBy"] else "",
         "completedDate": sd["CompletedDate"], "barcode": "", "serial": "", "equipment": "", "eqlist": "", "client": "",
         "job": "", "fault": "", "salesperson": None}
    if sd["ItemRef"]:
        it = q(cur, "SELECT Barcode, SerialNo FROM Item WHERE ItemRef = ?", sd["ItemRef"])
        if it:
            d["barcode"] = (it[0]["Barcode"] or "").strip()
            d["serial"] = (it[0]["SerialNo"] or "").strip()
    if sd["xType"]:
        h = q(cur, "SELECT Description FROM Hetype WHERE Type = ?", sd["xType"])
        if h:
            d["equipment"] = (h[0]["Description"] or "").strip()
    if sd["xBadEqlno"]:
        e = q(cur, "SELECT Eql_name, Client_name, Job_no FROM Eqlists WHERE Eql_no = ?", sd["xBadEqlno"])
        if e:
            d["eqlist"] = (e[0]["Eql_name"] or "").strip()
            d["client"] = (e[0]["Client_name"] or "").strip()
            if e[0]["Job_no"]:
                j = q(cur, "SELECT Job_Ref, Job_Title, SalesPerson FROM JOBS WHERE JobNo = ?", e[0]["Job_no"])
                if j:
                    d["salesperson"] = j[0]["SalesPerson"]
                    d["job"] = ("%s %s" % ((j[0]["Job_Ref"] or "").strip(), (j[0]["Job_Title"] or "").strip())).strip()
    # fault text lives in ServData.Notes AND Sort.Notes. People edit the Sort line (prod 1966: Sort.Notes is the corrected
    # text, ServData.Notes the stale first one), tickets/QBE 157 fill ServData.Notes -> the non-empty Sort text wins.
    sd_text = read_clob(cur, "ServData", "Notes", "Recordno", record_no)
    so_text = read_clob(cur, "Sort", "Notes", "Lineref", sd["xRepairLineRef"]) if sd["xRepairLineRef"] else ""
    d["sdNotes"], d["soNotes"], d["line"] = sd_text, so_text, sd["xRepairLineRef"]
    d["fault"] = so_text or sd_text
    # who added it: a repair added straight in the NX client has no xReportedBy -> the HT user who last touched its Sort line
    d["addedBy"] = d["reportedBy"]
    if not d["addedBy"] and sd["xRepairLineRef"]:
        s = q(cur, "SELECT xLastModifiedBy FROM Sort WHERE Lineref = ?", sd["xRepairLineRef"])
        if s and s[0]["xLastModifiedBy"]:
            u = q(cur, "SELECT UserName FROM Users WHERE UID = ?", s[0]["xLastModifiedBy"])
            if u and u[0]["UserName"]:
                d["addedBy"] = u[0]["UserName"].strip()
    return d



# ---------------------------------------------------------------- reporter -> Bitrix user
_reporter_cache = {}


def resolve_reporter(cfg, cur, name):
    """HT ServData.xReportedBy (UserName or crew full name) -> '[USER=id]Name[/USER]' or plain text.
    Match order: HT Users.Email -> Bitrix user.get by EMAIL; else Bitrix user.search by the name when it is unambiguous."""
    name = (name or "").strip()
    if not name:
        return ""
    if name in _reporter_cache:
        return _reporter_cache[name]
    found = None
    try:
        email = ""
        u = q(cur, "SELECT Email FROM Users WHERE UserName = ?", name)
        if u and u[0]["Email"]:
            email = u[0]["Email"].strip()
        if email:
            res = bitrix(cfg, "user.get", {"FILTER": {"EMAIL": email}}) or []
            if len(res) == 1:
                found = res[0]
        if not found:
            res = bitrix(cfg, "user.search", {"FIND": name}) or []
            if len(res) == 1:
                found = res[0]
        if not found and " " in name:
            # HT crew/user names look like "К. Назаров": search by the surname, then narrow by the first-name initial
            parts = name.replace(".", ". ").split()
            initial, surname = parts[0].rstrip(".").lower(), parts[-1]
            res = [u for u in (bitrix(cfg, "user.search", {"FIND": surname}) or [])
                   if (u.get("LAST_NAME") or "").strip().lower() == surname.lower()]
            res = [u for u in res if (u.get("NAME") or "").strip().lower().startswith(initial)]
            if len(res) == 1:
                found = res[0]
    except Exception as exc:  # noqa: BLE001 - a failed lookup must not block the notification
        log(cfg, "reporter lookup failed for %r: %s" % (name, exc))
    if found:
        full = " ".join(("%s %s" % (found.get("NAME", ""), found.get("LAST_NAME", ""))).split()) or name
        text = "[USER=%s]%s[/USER]" % (found["ID"], full)
    else:
        text = name
    _reporter_cache[name] = text
    return text


# ---------------------------------------------------------------- who takes part
_dept_cache = {}
_manager_cache = {}


def dept_members(cfg, dept):
    """Active Bitrix users of a department (cached 10 min). A failed lookup yields nobody rather than blocking the event."""
    hit = _dept_cache.get(dept)
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    ids = []
    try:
        start = 0
        while True:
            res = bitrix(cfg, "user.get", {"FILTER": {"UF_DEPARTMENT": int(dept), "ACTIVE": True}, "start": start})
            ids += [int(u["ID"]) for u in (res or [])]
            if not res or len(res) < 50:
                break
            start += 50
    except Exception as exc:  # noqa: BLE001
        log(cfg, "department %s lookup failed: %s" % (dept, exc))
        return hit[1] if hit else []
    _dept_cache[dept] = (time.time(), ids)
    return ids


def manager_bitrix_id(cfg, cur, ht_uid):
    """JOBS.SalesPerson (HT Users.UID) -> Bitrix user id: by e-mail, else by an unambiguous name search."""
    if not ht_uid:
        return None
    if ht_uid in _manager_cache:
        return _manager_cache[ht_uid]
    found = None
    try:
        u = q(cur, "SELECT UserName, Email FROM Users WHERE UID = ?", ht_uid)
        if u:
            if (u[0]["Email"] or "").strip():
                res = bitrix(cfg, "user.get", {"FILTER": {"EMAIL": u[0]["Email"].strip()}}) or []
                if len(res) == 1:
                    found = int(res[0]["ID"])
            if not found:
                m = re.search(r"\[USER=(\d+)\]", resolve_reporter(cfg, cur, (u[0]["UserName"] or "").strip()))
                found = int(m.group(1)) if m else None
    except Exception as exc:  # noqa: BLE001
        log(cfg, "manager lookup failed for HT user %s: %s" % (ht_uid, exc))
    if found:
        _manager_cache[ht_uid] = found
    return found


def participants(cfg, cur, d, event=None):
    """-> (assignees, auditors): who the task is given to and who watches it. Both empty unless rolled out.
    The project manager is added for activated/closed only: a fresh Logged Fault goes to the repair team (assignees + watchers)."""
    assignees = list(cfg.assignees)
    auditors = []
    auditors += cfg.watchers
    if cfg.watch_dept:
        auditors += dept_members(cfg, cfg.watch_dept)
    if cfg.notify_manager and event != "logged" and (cfg.assignees or cfg.watch_dept or cfg.watchers):
        mgr = manager_bitrix_id(cfg, cur, d.get("salesperson"))
        if mgr:
            auditors.append(mgr)
    auditors = [a for a in _unique(auditors) if a not in assignees]
    return assignees, auditors


# ---------------------------------------------------------------- messages
def describe(d):
    name = d["equipment"] or "оборудование"
    code = d["barcode"] or "без штрихкода"
    lines = ["Оборудование: %s" % name, "Штрихкод: %s%s" % (code, (" (с/н %s)" % d["serial"]) if d["serial"] else "")]
    if d["job"]:
        lines.append("Проект: %s" % d["job"])
    if d["eqlist"] or d["client"]:
        lines.append("Список: %s%s" % (d["eqlist"] or "-", (" · " + d["client"]) if d["client"] else ""))
    if d["addedBy"]:
        lines.append("Добавил: %s" % d["addedBy"])
    lines.append("Описание: %s" % (d["fault"] or "не указано"))
    lines.append("Ремонт в HireTrack: №%s" % d["recordNo"])
    return lines


def handle(cfg, cur, state, event, rec_no):
    d = repair_details(cur, rec_no, event)
    if d is None:
        log(cfg, "event %s: ServData %s not found, skipped" % (event, rec_no))
        return
    tasks = state.setdefault("tasks", {})
    what = "%s (%s)" % (d["equipment"] or "Оборудование", d["barcode"] or "без штрихкода")
    project = d["job"]
    assignees, auditors = participants(cfg, cur, d, event)
    people = _unique(assignees + auditors)
    if event == "logged":
        who = resolve_reporter(cfg, cur, d["addedBy"])
        text = ("На проекте %s обнаружена неисправность." % project) if project else "Обнаружена неисправность."
        text += " Оборудование %s добавлено, требует проверки." % what
        send_chat(cfg, text + ((" Добавил: " + who) if who else ""), people)
    elif event == "activated":
        key = str(rec_no)
        if key not in tasks:
            tasks[key] = create_task(cfg, "Ремонт: " + what, "\n".join(describe(d)), assignees, auditors)
            state.setdefault("notes", {})[key] = {"sd": _h(d["sdNotes"]), "so": _h(d["soNotes"]), "text": _h(d["fault"]), "sig": "", "deep": 0}
        made = tasks.get(key) or []
        text = ("Оборудование с проекта %s принято в ремонт: %s." % (project, what)) if project else ("Оборудование принято в ремонт: %s." % what)
        who = resolve_reporter(cfg, cur, d["addedBy"])
        if who:
            text += " Добавил: " + who + "."
        task_id = made[0].get("taskId") if made else None
        if task_id:
            text += " Создана {TASK}"
        send_chat(cfg, text, people, task_id)
    elif event == "closed":
        text = "Ремонт закрыт: %s%s." % (what, (" (проект %s)" % project) if project else "")
        closed_tasks = complete_tasks(cfg, tasks.get(str(rec_no)) or [])
        task_id = closed_tasks[0]["taskId"] if closed_tasks else None
        if task_id:
            text += " Закрыта {TASK}"
        send_chat(cfg, text, people, task_id)


# ---------------------------------------------------------------- description edits
def _h(text):
    return hashlib.md5((text or "").strip().encode("utf-8")).hexdigest()


def _flat(text):
    """Comparable form of a text: no BB-code/HTML tags and entities, one-space whitespace, lower case."""
    t = re.sub(r"\[/?[a-z]+[^\]]*\]|<[^>]+>", " ", html.unescape(text or ""), flags=re.I)
    return re.sub(r"\s+", " ", t).strip().lower()


def _task_info(cfg, tid):
    """-> Bitrix task dict, or None when it is gone / not visible (then there is nothing to update)."""
    try:
        res = bitrix(cfg, "tasks.task.get", {"taskId": tid, "select": ["ID", "STATUS", "DESCRIPTION"]})
    except RuntimeError as exc:
        if "not found" in str(exc).lower() or "access denied" in str(exc).lower():
            return None
        raise
    return (res or {}).get("task") or None


def task_has_text(cfg, made, fault):
    """True when nothing needs to be done: every live task of the repair already shows the text (or is completed/gone)."""
    for m in made:
        if not m.get("taskId"):
            continue
        task = _task_info(cfg, m["taskId"])
        if not task or str(task.get("status")) in ("5", "6"):
            continue
        if _flat(fault) not in _flat(task.get("description")):
            return False
    return True


def push_description(cfg, cur, rec_no, made, fault, by_sort, comment=True):
    """Rewrite the task description with the new fault text and add a comment (the comment is what notifies the people).
    comment=False: silent catch-up of tasks created before the watcher existed (no burst of notifications)."""
    with_comment = comment
    d = repair_details(cur, rec_no, "updated")
    if d is None:
        return
    d["fault"] = fault
    description = "\n".join(describe(d))
    editor = ""
    if by_sort and d.get("line"):
        s = q(cur, "SELECT xLastModifiedBy FROM Sort WHERE Lineref = ?", d["line"])
        if s and s[0]["xLastModifiedBy"]:
            u = q(cur, "SELECT UserName FROM Users WHERE UID = ?", s[0]["xLastModifiedBy"])
            editor = (u[0]["UserName"] or "").strip() if u else ""
    comment_text = "Описание ремонта изменено в HireTrack%s:\n%s" % ((" (изменил: %s)" % editor) if editor else "", fault or "не указано")
    for m in made:
        tid = m.get("taskId")
        if not tid:
            continue
        if cfg.dry_run:
            log(cfg, "DRY update description of task %s: %s" % (tid, (fault or "")[:120].replace("\n", " | ")))
            continue
        task = _task_info(cfg, tid)
        if not task or str(task.get("status")) in ("5", "6"):
            log(cfg, "task %s is gone or completed, description not updated" % tid)
            continue
        bitrix(cfg, "tasks.task.update", {"taskId": tid, "fields": {"DESCRIPTION": description}})
        if with_comment:
            try:
                bitrix(cfg, "task.commentitem.add", {"TASKID": tid, "FIELDS": {"POST_MESSAGE": comment_text}})
            except RuntimeError as exc:  # the comment is a courtesy: the description is already updated
                log(cfg, "comment on task %s failed: %s" % (tid, exc))
        log(cfg, "description of task %s updated (repair %s)" % (tid, rec_no))


def sync_descriptions(cfg, cur, state):
    """HireTrack has no trigger for text edits and the Sort table cannot get one without exclusive access, so the worker watches
    the open repairs that have a task: Sort.LastModified + both Notes lengths are a cheap signature (one query per pass); on a
    change - and for every repair every NOTES_DEEP_SEC - the two texts are compared by hash.  An edited text goes to the task.
    A repair that has a task from before this watcher existed is reconciled once against the text the Bitrix task shows."""
    tasks = state.get("tasks") or {}
    notes = state.setdefault("notes", {})
    ids = [int(k) for k, made in tasks.items() if any(m.get("taskId") for m in (made or []))]
    if not ids:
        return 0
    rows = []
    for i in range(0, len(ids), 100):
        chunk = ",".join(str(x) for x in ids[i:i + 100])
        rows += q(cur, "SELECT SD.Recordno, SD.xRepairLineRef, CHAR_LENGTH(SD.Notes) AS sdn, S.LastModified, CHAR_LENGTH(S.Notes) AS son "
                       "FROM ServData SD LEFT JOIN Sort S ON S.Lineref = SD.xRepairLineRef "
                       "WHERE SD.CompletedDate IS NULL AND SD.Recordno IN (%s)" % chunk)
    now, pushed, dirty = time.time(), 0, False
    for r in rows:
        key = str(r["Recordno"])
        sig = "%s|%s|%s" % (r["LastModified"], r["sdn"], r["son"])
        ent = notes.get(key)
        if ent and ent.get("sig") == sig and now - ent.get("deep", 0) < NOTES_DEEP_SEC:
            continue
        sd = read_clob(cur, "ServData", "Notes", "Recordno", r["Recordno"])
        so = read_clob(cur, "Sort", "Notes", "Lineref", r["xRepairLineRef"]) if r["xRepairLineRef"] else ""
        made = tasks.get(key) or []
        dirty = True
        try:
            if ent is None:  # task from before the watcher: compare once with what the Bitrix task shows
                fault = so or sd
                if fault and not task_has_text(cfg, made, fault):
                    push_description(cfg, cur, r["Recordno"], made, fault, by_sort=False, comment=False)
                    pushed += 1
                notes[key] = {"sd": _h(sd), "so": _h(so), "text": _h(fault), "sig": sig, "deep": now}
            else:
                new = None
                if so and _h(so) != ent["so"]:   # an emptied Sort.Notes is the check-in copy to ServData, not an edit
                    new, by_sort = so, True
                elif sd and _h(sd) != ent["sd"]:
                    new, by_sort = sd, False
                if new is not None and _h(new) != ent["text"]:
                    push_description(cfg, cur, r["Recordno"], made, new, by_sort)
                    pushed += 1
                    ent["text"] = _h(new)
                ent.update({"sd": _h(sd), "so": _h(so), "sig": sig, "deep": now})
        except Exception as exc:  # noqa: BLE001 - leave the entry untouched, so the next pass retries
            fails = state.setdefault("notes_fail", {})
            fails[key] = fails.get(key, 0) + 1
            log(cfg, "description sync failed for repair %s (attempt %d): %s" % (key, fails[key], exc))
            if fails[key] >= MAX_ATTEMPTS and ent is not None:   # stop hammering Bitrix: accept the current text as seen
                ent.update({"sd": _h(sd), "so": _h(so), "sig": sig, "deep": now})
                fails.pop(key, None)
        else:
            state.get("notes_fail", {}).pop(key, None)
    if dirty:
        save_state(cfg, state)
    return pushed


# ---------------------------------------------------------------- main loop
def run_once(cfg, backfill=False):
    conn = connect(cfg)
    try:
        cur = conn.cursor()
        keys = event_keys(cur)
        if len(keys) < len(EVENTS):
            log(cfg, "WARNING: only %d of %d trigger QBEs found in %s" % (len(keys), len(EVENTS), cfg.dsn))
        state = load_state(cfg)
        if state is None:
            start = 0
            if not backfill:
                cur.execute("SELECT COALESCE(MAX(Idx), 0) FROM Trigger_logs")
                start = cur.fetchone()[0]
            state = {"cursor": start, "tasks": {}, "attempts": {}}
            save_state(cfg, state)
            log(cfg, "state initialised, cursor=%s (%s)" % (start, "backfill" if backfill else "from now"))
        cur.execute("SELECT Idx, APIKey, Record_ID FROM Trigger_logs WHERE Idx > ? ORDER BY Idx", state["cursor"])
        pending = [(r[0], keys.get(_norm_guid(r[1])), r[2]) for r in cur.fetchall()]
        done = 0
        for idx, event, rec_no in pending:
            if event is None:  # another trigger's row (e.g. the old Jobs test trigger): just move on
                state["cursor"] = idx
                save_state(cfg, state)
                continue
            try:
                handle(cfg, cur, state, event, rec_no)
            except Exception as exc:  # noqa: BLE001 - keep the loop alive, retry later
                n = state["attempts"].get(str(idx), 0) + 1
                state["attempts"][str(idx)] = n
                log(cfg, "FAILED idx=%s event=%s rec=%s attempt %d: %s" % (idx, event, rec_no, n, exc))
                if n < MAX_ATTEMPTS:
                    save_state(cfg, state)
                    break  # keep order: retry this event on the next pass
                log(cfg, "giving up on idx=%s after %d attempts" % (idx, n))
            state["cursor"] = idx
            state["attempts"].pop(str(idx), None)
            save_state(cfg, state)
            log(cfg, "done idx=%s event=%s rec=%s%s" % (idx, event, rec_no, " (dry-run)" if cfg.dry_run else ""))
            done += 1
        try:
            sync_descriptions(cfg, cur, state)
        except Exception as exc:  # noqa: BLE001 - text sync must never stop the event loop
            log(cfg, "description sync pass failed: %s" % exc)
        return done
    finally:
        conn.close()


def main():
    cfg = Config()
    backfill = "--backfill" in sys.argv
    log(cfg, "start dsn=%s recipients=%s dry_run=%s" % (cfg.dsn, cfg.recipients, cfg.dry_run))
    if "--once" in sys.argv:
        print("processed", run_once(cfg, backfill))
        return
    while True:
        try:
            run_once(cfg, backfill)
        except Exception as exc:  # noqa: BLE001
            log(cfg, "pass failed: %s" % exc)
        time.sleep(cfg.poll_sec)


if __name__ == "__main__":
    main()
