import json
import os
import sys
from datetime import date, datetime

import pyodbc

import crew_heat

# Read-only bridge for the Crew Bookings page. Separate script/DSN from
# hiretrack_stocktake_read.py on purpose - unrelated tables/queries, and this
# one needs cp1251 decoding (Cyrillic job titles, phase titles, crew names)
# which the stocktake queries happen not to need.

DSN = os.environ.get("CREW_ODBC_DSN", "HireTrack DSN")
QUERY_TIMEOUT = int(os.environ.get("CREW_ODBC_QUERY_TIMEOUT", "60"))
sys.stdin.reconfigure(encoding="utf-8")
sys.stdout.reconfigure(encoding="utf-8")


def display_name(surname, forename):
    # Фамилия Имя (surname first) - Name2.FullName itself stores "Forename
    # Surname" and can't be reordered in place, so every person-facing name
    # in this app is built from the separate SURNAME/FORENAME columns
    # instead of trusting FullName's own word order.
    surname = (surname or "").strip()
    forename = (forename or "").strip()
    return f"{surname} {forename}".strip()


def _candidate_jobs(cursor, window_start, window_end):
    # Shared by the list and per-job detail: every NewCrewing job whose own
    # [Due Out, Due Back] span overlaps the caller-supplied window. Used to
    # be a fixed "today .. today+60" horizon regardless of what the user had
    # selected in the UI - meaning a job whose real dates were more than ~2
    # months in the past or future could never appear no matter what date
    # range someone navigated to. Confirmed live (2026-09-10, job Р7124МСК,
    # a single real one-day booking on 2026-08-04 with a person actually
    # assigned): the user explicitly wants "any job per the selected date
    # filter, no matter how far in the past or future" - so the window IS
    # the filter now, not an internal cap layered on top of it.
    #
    # 2026-12-04: a job ALSO qualifies when any of its CREW days (CrewActivities
    # .ActivityDate) falls in the window, even if its own dates don't. HireTrack
    # does not move crew days when a manager later changes the job's dates, so
    # crew can sit far from the job (job Р7675МСК: job 13-14.12, crew 13-15.11)
    # and used to be invisible in every normal window. The crew-day lookup is
    # cheap (ActivityDate is indexed): ~0.02s + ~0.13s for the header->job hop.
    select_cols = (
        'JobNo, Job_Ref, Job_Title, Status, "Due Out", "Due Back", xCrewManager, '
        'Client, "Type", Venue, "Handler", "SalesPerson", CreatedDate'
    )
    cursor.execute(
        f"""
        SELECT {select_cols}
        FROM JOBS
        WHERE NewCrewing = TRUE
          AND Status IN (1, 2, 3, 4, 6)
          AND "Due Out" <= ?
          AND "Due Back" >= ?
        """,
        window_end,
        window_start,
    )
    rows = cursor.fetchall()
    have = {r[0] for r in rows}

    cursor.execute(
        "SELECT xArea FROM CrewActivities WHERE ActivityDate >= ? AND ActivityDate <= ?",
        window_start,
        window_end,
    )
    areas = list({r[0] for r in cursor.fetchall()})
    crew_job_nos = set()
    for chunk in _chunks(areas, 40):
        cursor.execute(
            f'SELECT XJob FROM Crew_header WHERE Idx IN ({",".join("?" * len(chunk))})', chunk
        )
        crew_job_nos.update(r[0] for r in cursor.fetchall())
    missing = [n for n in crew_job_nos if n not in have]
    for chunk in _chunks(missing, 40):
        cursor.execute(
            f"""
            SELECT {select_cols}
            FROM JOBS
            WHERE NewCrewing = TRUE
              AND Status IN (1, 2, 3, 4, 6)
              AND JobNo IN ({",".join("?" * len(chunk))})
            """,
            chunk,
        )
        rows.extend(cursor.fetchall())
    rows.sort(key=lambda r: r[4] or datetime.min)
    return rows


def _chunks(items, size):
    # Small IN lists only - the engine falls off a cliff on big ones (see
    # read_crew_list's notes) and is fragile in general.
    for i in range(0, len(items), size):
        yield items[i : i + size]


# Crew starting/ending this many days or more outside the job's own dates is
# flagged in the UI (1-2 days of set-up / strike around a job is normal).
CREW_OUTSIDE_TOLERANCE_DAYS = 3


HEAT_HISTORY_FROM = datetime(2023, 1, 1)  # same history window the model was trained on


def _heat_scores(cursor, jobs):
    """Градусник (0-10) for every Запрос/Бронь job in `jobs` - see crew_heat.py.

    Cost (measured live 2026-12-04): one full scan of JOBS (~7k rows, 0.16s)
    for client track records + one indexed JobLogs lookup per scored job
    (~7ms each) - deliberately NO IN(...) lists or GROUP BYs (the engine is
    fragile, see the project notes). Returns {Job_Ref: heat dict}.
    """
    model = crew_heat.load_model()
    now = datetime.now()

    # Warehouse partners are out of the external funnel. Matched in Python
    # (Company is ~900 rows) so no Cyrillic literal has to travel inside SQL.
    cursor.execute("SELECT CompanyCounter, CompanyName FROM Company")
    partners = {
        r[0] for r in cursor.fetchall() if r[1] and ("Расткин" in r[1] or "Веденичев" in r[1])
    }

    # Every job since 2023: client track record (won / decided) as of now.
    cursor.execute(
        'SELECT JobNo, Status, Client, "Due Out" FROM JOBS WHERE CreatedDate >= ?', HEAT_HISTORY_FROM
    )
    history = {}  # client -> list of (JobNo, won 0/1)
    for r in cursor.fetchall():
        st, client, due_out = r[1], r[2], r[3]
        if client is None or client in partners:
            continue
        if st in crew_heat.WON_STATUSES:
            won = 1
        elif st == -1:
            won = 0
        elif st in (1, 2) and due_out is not None and due_out < now:
            won = 0  # stale Запрос/Бронь counts as lost (user rule 2026-11-28)
        else:
            continue  # still open, ignored, internal confirmation, ...
        history.setdefault(client, []).append((r[0], won))

    # Created dates only for the scored jobs (tiny lookup per job below).
    out = {}
    for j in jobs:
        status = j[3]
        if status not in (1, 2) or j[4] is None:
            continue
        job_no = j[0]
        created = j[12] or j[4]
        cursor.execute(
            'SELECT "ChangeDate","ChangeNarrative","ChangeInfo" FROM JobLogs WHERE xJob = ? AND "ChangedTableName" = \'Jobs\'',
            job_no,
        )
        last_change = created
        quotes = []
        for ts, narrative, info in cursor.fetchall():
            narrative = narrative or ""
            if narrative.endswith(": STATUS"):
                if ts and ts <= now and ts > last_change:
                    last_change = ts
            elif "NEW QUOTE GENERATED" in narrative and ts and ts <= now:
                price = None
                for line in (info or "").splitlines():
                    line = line.strip()
                    if line.startswith("New Price = "):
                        try:
                            price = float(line[12:])
                        except ValueError:
                            pass
                quotes.append((ts, price))
        quotes.sort(key=lambda q: q[0])
        last_price = 0.0
        for _, p in reversed(quotes):
            if p:
                last_price = p
                break
        prior = [w for (no, w) in history.get(j[7], []) if no != job_no]
        due_out, due_back = j[4], j[5]
        row = {
            "status": status,
            "D": (due_out - now).total_seconds() / 86400.0,
            "age": (now - created).total_seconds() / 86400.0,
            "since_change": (now - last_change).total_seconds() / 86400.0,
            "has_q": 1 if quotes else 0,
            "nq": len(quotes),
            "since_q": ((now - quotes[-1][0]).total_seconds() / 86400.0) if quotes else 0.0,
            "price": last_price,
            "n_prev": len(prior),
            "w_prev": sum(prior),
            "dur": ((due_back - due_out).total_seconds() / 86400.0) if due_back else 0.0,
            "type": j[8],
        }
        out[(j[1] or "").strip()] = crew_heat.heat_for(row, model)
    return out


def _build_jobs(cursor, jobs, include_empty=False):
    # Turns raw JOBS rows (column layout of _candidate_jobs) into the job dicts
    # the page renders. Shared by the window list (read_crew_list) and the
    # global search (read_job_search); include_empty=True keeps jobs that have
    # no crew data at all (search must still find them, the window list hides
    # them as sale/admin records). Returns (result_jobs, heat_error).
    #
    # Lightweight job list ONLY - JOBS/Crew_header/CrewActivities, deliberately
    # never CrewPositions/CrewShifts. Confirmed live (2026-08-31): neither
    # CrewPositions.xCrewRequest nor CrewShifts.xPosition has an index, and a
    # bulk "WHERE ... IN (...)" against either one falls off a cliff once the
    # candidate-id list gets past a couple hundred entries - 374 ids measured
    # at 39s, 82 ids (the single largest job in the dataset) at 0.45s. That's
    # not a proportional slowdown, it's a cliff, so the fix isn't a smaller
    # global query - it's not doing the global query at all. Position/shift
    # detail is fetched on demand, scoped to one job at a time, in
    # read_job_detail() below - triggered by the frontend when a job row is
    # actually expanded.
    #
    # Bounding _candidate_jobs() to the requested window (rather than
    # fetching every NewCrewing job ever, unbounded) matters for the same
    # reason: confirmed live (2026-09-10) there are 4667 NewCrewing jobs
    # total across HireTrack's history vs. ~80 in a typical current window,
    # and the downstream Crew_header/CrewActivities bulk lookups below scale
    # with however many candidate jobs come out of this function.
    job_nos = [j.JobNo for j in jobs]

    cursor.execute("SELECT Defcon_idx, Defcon_text, SortOrder FROM defcon")
    defcon_rows = cursor.fetchall()
    defcon = {r.Defcon_idx: r.Defcon_text for r in defcon_rows}
    defcon_rank = {r.Defcon_idx: r.SortOrder for r in defcon_rows}

    headers_by_job = {}
    if job_nos:
        cursor.execute(
            f'SELECT Idx, XJob FROM Crew_header WHERE XJob IN ({",".join("?" * len(job_nos))})',
            job_nos,
        )
        for h in cursor.fetchall():
            headers_by_job.setdefault(h.XJob, []).append(h.Idx)

    all_header_ids = [hid for hs in headers_by_job.values() for hid in hs]

    # Just the date range per header (not positions/shifts) - cheap even in
    # bulk (confirmed live: 12063 rows across 82 headers in 0.7s), used only
    # to compute each job's activity-span bar while collapsed.
    activity_dates_by_header = {}
    if all_header_ids:
        cursor.execute(
            f"""
            SELECT xArea, ActivityDate
            FROM CrewActivities WHERE xArea IN ({",".join("?" * len(all_header_ids))})
            """,
            all_header_ids,
        )
        for a in cursor.fetchall():
            activity_dates_by_header.setdefault(a.xArea, []).append(a.ActivityDate)

    manager_ids = list({j.xCrewManager for j in jobs if j.xCrewManager})
    managers = {}
    if manager_ids:
        cursor.execute(
            f'SELECT NameCounter, SURNAME, FORENAME FROM Name2 WHERE NameCounter IN ({",".join("?" * len(manager_ids))})',
            manager_ids,
        )
        managers = {r.NameCounter: display_name(r.SURNAME, r.FORENAME) for r in cursor.fetchall()}

    # JOBS."SalesPerson" = Users.UID (the HireTrack staff account that owns
    # the project, e.g. "А. Сажин") - NOT a Name2 crew person like
    # xCrewManager above. Shown in the grid instead of the Crew Boss column
    # (2026-12-04, user: "вместо крюбос - чей проект"). One tiny key-lookup
    # query over a ~45-row table.
    salesperson_ids = list({j[11] for j in jobs if j[11]})
    salespeople = {}
    if salesperson_ids:
        cursor.execute(
            f'SELECT UID, UserName FROM Users WHERE UID IN ({",".join("?" * len(salesperson_ids))})',
            salesperson_ids,
        )
        salespeople = {r.UID: (r.UserName or "").strip() for r in cursor.fetchall()}

    client_ids = list({j[7] for j in jobs if j[7]})
    clients = {}
    if client_ids:
        cursor.execute(
            f'SELECT CompanyCounter, CompanyName FROM Company WHERE CompanyCounter IN ({",".join("?" * len(client_ids))})',
            client_ids,
        )
        clients = {r.CompanyCounter: (r.CompanyName or "").strip() for r in cursor.fetchall()}

    type_ids = list({j[8] for j in jobs if j[8]})
    job_types = {}
    if type_ids:
        cursor.execute(
            f'SELECT Type_idx, Type_Desc FROM jobtypes WHERE Type_idx IN ({",".join("?" * len(type_ids))})',
            type_ids,
        )
        job_types = {r.Type_idx: (r.Type_Desc or "").strip() for r in cursor.fetchall()}

    venue_ids = list({j[9] for j in jobs if j[9]})
    venues = {}
    if venue_ids:
        cursor.execute(
            f'SELECT IDX, VenueName FROM venue WHERE IDX IN ({",".join("?" * len(venue_ids))})',
            venue_ids,
        )
        venues = {r.IDX: (r.VenueName or "").strip() for r in cursor.fetchall()}

    # Градусник must never take the job list down: any failure just means
    # "no score" (heat = null in the UI) plus a heatError string for debugging.
    heat_by_ref = {}
    heat_error = None
    try:
        heat_by_ref = _heat_scores(cursor, jobs)
    except Exception as exc:  # noqa: BLE001
        heat_error = "%s: %s" % (type(exc).__name__, exc)

    result_jobs = []
    for j in jobs:
        header_ids = headers_by_job.get(j.JobNo, [])
        all_dates = [d for hid in header_ids for d in activity_dates_by_header.get(hid, [])]
        # Skip jobs with no Crew_header at all, or headers with no
        # CrewActivities - both checks are free (already-fetched bulk
        # data), unlike checking for real CrewPositions (see this
        # function's docstring). Confirmed live (2026-08-31): jobs like
        # "Наследие - продажа" have NewCrewing=TRUE but zero Crew_header
        # rows - they're not crew jobs at all, just sale/admin records that
        # happen to match the base filter, and used to be silently dropped
        # by the old code's "if not phases: continue" - this restores that
        # without reintroducing the slow per-job query.
        #
        # Deliberately NOT also excluding jobs whose activity dates are
        # entirely in the past relative to "today" - that used to be a
        # filter here (removed 2026-09-10, see _candidate_jobs' docstring):
        # the caller-supplied window is the only date-based filter now, so
        # a window that includes a past date genuinely shows past jobs.
        no_crew = not header_ids or not all_dates
        if no_crew and not include_empty:
            continue
        due_out = j[4] or j[12]
        due_back = j[5] or due_out
        if no_crew:
            activity_start = due_out.date()
            activity_end = due_back.date()
            crew_outside = None
        else:
            activity_start = min(all_dates)
            activity_end = max(all_dates)
            # Crew days outside the job's own dates (HireTrack does not move
            # crew days when the job's dates are edited afterwards).
            before = (due_out.date() - activity_start).days if activity_start < due_out.date() else 0
            after = (activity_end - due_back.date()).days if activity_end > due_back.date() else 0
            crew_outside = (
                {"before": before, "after": after}
                if max(before, after) >= CREW_OUTSIDE_TOLERANCE_DAYS
                else None
            )
        result_jobs.append(
            {
                "id": (j[1] or "").strip(),
                "status": defcon.get(j[3], str(j[3])),
                "statusRank": defcon_rank.get(j[3], 0),
                "name": (j[2] or "").strip(),
                "start": due_out.date().isoformat(),
                "end": due_back.date().isoformat(),
                "activityStart": activity_start.isoformat(),
                "activityEnd": activity_end.isoformat(),
                "noCrew": no_crew,
                "crewOutside": crew_outside,
                "crewBoss": managers.get(j[6], "Unassigned"),
                "salesperson": salespeople.get(j[11]) or "—",
                "heat": heat_by_ref.get((j[1] or "").strip()),
                "client": clients.get(j[7]) or "—",
                "jobType": job_types.get(j[8]) or "—",
                "venue": venues.get(j[9]) or "—",
                # Raw ids for the optional affinity feature (see
                # read_crew_candidates) - crewBossId is Name2.NameCounter
                # (same person as the crewBoss display name above),
                # handlerId is Users.UID (JOBS."Handler" - a HireTrack
                # internal staff account, unrelated to Name2/crew people;
                # confirmed live it's populated on ~99.5% of jobs, while
                # xCrewManager/crewBoss is frequently NULL in this
                # installation's data).
                "crewBossId": j[6],
                "handlerId": j[10],
                # Populated on demand by read_job_detail() when this job's
                # row is expanded in the UI - see this function's docstring.
                "phases": [],
            }
        )

    return result_jobs, heat_error


def read_crew_list(cursor, window_start, window_end):
    # See _build_jobs for the performance notes (never CrewPositions/
    # CrewShifts in bulk) and _candidate_jobs for what makes a job "in the
    # window" (its own dates OR any of its crew days).
    jobs = _candidate_jobs(cursor, window_start, window_end)
    result_jobs, heat_error = _build_jobs(cursor, jobs)
    cursor.execute(
        "SELECT SURNAME, FORENAME FROM Name2 WHERE CREW = TRUE AND (Archived IS NULL OR Archived = FALSE)"
    )
    crew_roster = sorted(
        {display_name(r.SURNAME, r.FORENAME) for r in cursor.fetchall() if (r.SURNAME or "").strip() or (r.FORENAME or "").strip()}
    )
    result = {"jobs": result_jobs, "crewRoster": crew_roster, "heatModel": _heat_model_info()}
    if heat_error:
        result["heatError"] = heat_error
    return result


def _heat_model_info():
    """Who/when trained the градусник + how the last automatic quarterly
    retrain went (written by crew_heat_retrain.py) - shown in the page help.
    Never raises: this is informational only."""
    info = {}
    try:
        model = crew_heat.load_model()
        info = {"trained": model.get("trained"), "holdoutAuc": model.get("holdout_auc"), "nRows": model.get("n_rows")}
        last_path = os.path.join(os.path.dirname(crew_heat.MODEL_PATH), "crew_heat_retrain_last.json")
        if os.path.exists(last_path):
            with open(last_path, "r", encoding="utf-8") as fh:
                last = json.load(fh)
            info["lastRun"] = {
                "runAt": last.get("run_at"),
                "accepted": bool(last.get("accepted")),
                "reasons": last.get("reasons") or [],
                "error": last.get("error"),
            }
    except Exception:  # noqa: BLE001
        pass
    return info


# Latin look-alikes -> Cyrillic, so "P7675MSK" finds "Р7675МСК" (job refs start
# with a CYRILLIC letter and end in Cyrillic suffixes; people type either).
_HOMOGLYPHS = str.maketrans("abcehkmoptxy", "авсенкмортху")
SEARCH_LIMIT = 60
SEARCH_MIN_TERM = 2


def _norm_search(text):
    return (text or "").lower().replace("ё", "е").translate(_HOMOGLYPHS)


def read_job_search(cursor, terms):
    # Global job search by number / title, deliberately IGNORING the date
    # window and the status filter (user, 2026-12-04: "если мы вводим номер
    # проекта, мы в любом случае его находим"). One full scan of JOBS (7k rows,
    # ~0.1s) filtered in Python, so no Cyrillic ever travels inside SQL and
    # nothing here can hit a slow plan. Any term matching Job_Ref or Job_Title
    # (substring, case-insensitive) selects the job; newest first, capped.
    needles = [_norm_search(t.strip()) for t in (terms or []) if len((t or "").strip()) >= SEARCH_MIN_TERM][:8]
    if not needles:
        return {"jobs": [], "notCrewing": [], "truncated": False}
    cursor.execute(
        """
        SELECT JobNo, Job_Ref, Job_Title, Status, "Due Out", "Due Back", xCrewManager,
               Client, "Type", Venue, "Handler", "SalesPerson", CreatedDate, NewCrewing
        FROM JOBS
        """
    )
    matches = []
    for r in cursor.fetchall():
        hay = _norm_search("%s %s" % (r[1] or "", r[2] or ""))
        if any(n in hay for n in needles):
            matches.append(r)
    matches.sort(key=lambda r: r[4] or r[12] or datetime.min, reverse=True)
    truncated = len(matches) > SEARCH_LIMIT
    matches = matches[:SEARCH_LIMIT]
    crewing = [r for r in matches if r[13]]
    not_crewing = [(r[1] or "").strip() for r in matches if not r[13]]
    result_jobs, heat_error = _build_jobs(cursor, crewing, include_empty=True)
    result = {"jobs": result_jobs, "notCrewing": not_crewing, "truncated": truncated}
    if heat_error:
        result["heatError"] = heat_error
    return result


def read_job_detail(cursor, job_ref):
    # Position/shift detail for exactly ONE job, scoped tightly enough
    # (one job's own headers/crew/positions) to stay fast against the
    # unindexed CrewPositions/CrewShifts columns - see read_crew_list's
    # docstring. Fetched on demand when a job row is expanded, and
    # re-fetched periodically while it stays expanded (kept fresh without
    # needing a page-wide manual refresh).
    if not job_ref:
        raise ValueError("crew-job-detail requires 'jobRef'")

    cursor.execute("SELECT JobNo FROM JOBS WHERE Job_Ref = ?", job_ref)
    job = cursor.fetchone()
    if not job:
        raise ValueError(f"No job with Job_Ref = {job_ref!r}")

    cursor.execute("SELECT Idx, Title FROM Crew_header WHERE XJob = ?", job.JobNo)
    headers = cursor.fetchall()
    header_ids = [h.Idx for h in headers]

    # Filters on Crew.Job_no rather than Header IN (...) - confirmed via
    # strings analysis of the HireTrack NX client binary (2026-09-01) that
    # Crew.Job_no has a real index ("jobidx" in db.sql) and is exactly what
    # the vendor's own client filters on for this same join; Header has no
    # such index.
    crew_by_header = {}
    cursor.execute('SELECT Idx, Header, "Type", "Notes" FROM Crew WHERE Job_no = ? ORDER BY Idx', job.JobNo)
    for c in cursor.fetchall():
        crew_by_header.setdefault(c.Header, []).append(c)

    all_crew_ids = [c.Idx for cs in crew_by_header.values() for c in cs]
    all_type_ids = list({c.Type for cs in crew_by_header.values() for c in cs if c.Type is not None})

    positions_by_crew = {}
    if all_crew_ids:
        cursor.execute(
            f"""
            SELECT IDX, xCrewRequest, xPerson, CAST(Status AS SMALLINT) AS Status, Description
            FROM CrewPositions WHERE xCrewRequest IN ({",".join("?" * len(all_crew_ids))})
            ORDER BY xCrewRequest, IDX
            """,
            all_crew_ids,
        )
        for p in cursor.fetchall():
            positions_by_crew.setdefault(p.xCrewRequest, []).append(p)

    all_position_ids = [p.IDX for ps in positions_by_crew.values() for p in ps]
    all_person_ids = list({p.xPerson for ps in positions_by_crew.values() for p in ps if p.xPerson})

    shifts_by_position = {}
    if all_position_ids:
        cursor.execute(
            f"""
            SELECT IDX, xActivity, xPosition, CAST(BookingState AS SMALLINT) AS BookingState,
                   CAST(Status AS SMALLINT) AS Status, "Notes"
            FROM CrewShifts WHERE xPosition IN ({",".join("?" * len(all_position_ids))})
            """,
            all_position_ids,
        )
        for s in cursor.fetchall():
            shifts_by_position.setdefault(s.xPosition, []).append(s)

    activities_by_header = {}
    if header_ids:
        cursor.execute(
            f"""
            SELECT IDX, xArea, ActivityDate, Description
            FROM CrewActivities WHERE xArea IN ({",".join("?" * len(header_ids))})
            ORDER BY xArea, ActivityDate
            """,
            header_ids,
        )
        for a in cursor.fetchall():
            activities_by_header.setdefault(a.xArea, []).append(a)

    names = {}
    if all_person_ids:
        cursor.execute(
            f'SELECT NameCounter, SURNAME, FORENAME FROM Name2 WHERE NameCounter IN ({",".join("?" * len(all_person_ids))})',
            all_person_ids,
        )
        names = {r.NameCounter: display_name(r.SURNAME, r.FORENAME) for r in cursor.fetchall()}

    crewtypes = {}
    if all_type_ids:
        cursor.execute(
            f'SELECT Crewindex, CrewText FROM CREWTYPE WHERE Crewindex IN ({",".join("?" * len(all_type_ids))})',
            all_type_ids,
        )
        crewtypes = {r.Crewindex: (r.CrewText or "").strip() for r in cursor.fetchall()}

    phases = []
    for h in headers:
        acts = activities_by_header.get(h.Idx, [])
        if not acts:
            continue
        dates = [a.ActivityDate for a in acts]
        p_start, p_end = min(dates), max(dates)
        span = (p_end - p_start).days + 1
        # Calendar offset from the phase start, NOT the activity's ordinal:
        # an area can have no CrewActivities row for some dates (days deleted
        # in HT, e.g. 7619: 15-19.12 missing), and the frontend places
        # qtyPerDay[i] at phase.start + i days. The ordinal (enumerate)
        # shifted every shift after a gap earlier by the number of missing
        # days (2026-12-08, project 7619: 20.12 shown at 15.12).
        date_index = {a.ActivityDate: (a.ActivityDate - p_start).days for a in acts}
        act_date_by_id = {a.IDX: a.ActivityDate for a in acts}

        positions_out = []
        for c in crew_by_header.get(h.Idx, []):
            role_text = crewtypes.get(c.Type, f"Type {c.Type}")
            role_notes = (c.Notes or "").strip()
            for p in positions_by_crew.get(c.Idx, []):
                qty = [0] * span
                shift_ids = [None] * span
                shift_notes = [""] * span
                shift_statuses = [None] * span
                for s in shifts_by_position.get(p.IDX, []):
                    if s.BookingState == 2:  # cancelled
                        continue
                    d = act_date_by_id.get(s.xActivity)
                    if d and d in date_index:
                        idx = date_index[d]
                        qty[idx] = 1
                        shift_ids[idx] = s.IDX
                        shift_notes[idx] = (s.Notes or "").strip()
                        shift_statuses[idx] = s.Status
                assignee = names.get(p.xPerson) if p.xPerson else None
                position_status = {0: "Unprocessed", 2: "Pencilled", 3: "Booked"}.get(p.Status, "Unprocessed")
                positions_out.append(
                    {
                        "positionId": p.IDX,
                        "role": role_text,
                        # Raw CrewType id for the optional affinity feature
                        # (see read_crew_candidates) - role/position above
                        # are only the resolved display text.
                        "crewTypeId": c.Type,
                        "position": role_text,
                        "description": (p.Description or "").strip(),
                        "status": position_status,
                        "assignee": assignee,
                        "qtyPerDay": qty,
                        "crewId": c.Idx,
                        "roleNotes": role_notes,
                        "shiftIds": shift_ids,
                        "shiftNotes": shift_notes,
                        "shiftStatuses": shift_statuses,
                    }
                )
        if positions_out:
            phases.append(
                {
                    "name": h.Title or "Crew",
                    "start": p_start.isoformat(),
                    "end": p_end.isoformat(),
                    "positions": positions_out,
                }
            )

    return {"jobRef": job_ref, "phases": phases}


def read_crew_candidates(cursor, crew_type_id, handler_id, crew_boss_id):
    # Optional affinity/skills enrichment for the assignee picker - off by
    # default in the UI (a toggle), fetched separately from the main list/
    # detail flow above since it's a distinct concern (see the "Surface
    # crew affinity..." plan, 2026-09-01). Mirrors a query pattern found via
    # strings analysis of the HireTrack NX client binary itself
    # (nx_client_strings/sql_context_blocks.txt:10539-10557): CrewPeopleLkp
    # for a per-role rating, CrewPeopleAttributes/CrewAttributes for
    # skills/certifications, CrewAffinities (two independent LinkType
    # dimensions - 0=Handler tied to Users.UID, 1=CrewBoss tied to
    # Name2.NameCounter) for compatibility scores. Deliberately never joins
    # all of this in one big query - separate small bulk lookups scoped to
    # the ~100-person active roster, merged in Python, matching this
    # bridge's existing style and avoiding any risk of the NexusDB
    # parameterized-string-equality-plus-OR/IS-NULL quirk documented
    # elsewhere in this file's write-side sibling.
    cursor.execute(
        "SELECT NameCounter, SURNAME, FORENAME FROM Name2 WHERE CREW = TRUE AND (Archived IS NULL OR Archived = FALSE)"
    )
    people = [p for p in cursor.fetchall() if (p.SURNAME or "").strip() or (p.FORENAME or "").strip()]
    person_ids = [p.NameCounter for p in people]

    ratings = {}
    if crew_type_id is not None and person_ids:
        placeholders = ",".join("?" * len(person_ids))
        cursor.execute(
            f"SELECT xPerson, MyRating FROM CrewPeopleLkp WHERE xCrewType = ? AND xPerson IN ({placeholders})",
            crew_type_id,
            *person_ids,
        )
        ratings = {r.xPerson: r.MyRating for r in cursor.fetchall()}

    today = date.today()
    attributes_by_person = {}
    if person_ids:
        placeholders = ",".join("?" * len(person_ids))
        cursor.execute(
            f"""
            SELECT PA.xPerson, PA.ExpiryDate, PA.Valid, A.Description
            FROM CrewPeopleAttributes PA
            INNER JOIN CrewAttributes A ON PA.xCrewAttribute = A.IDX
            WHERE PA.xPerson IN ({placeholders})
            """,
            *person_ids,
        )
        for row in cursor.fetchall():
            if not row.Valid:
                continue
            attributes_by_person.setdefault(row.xPerson, []).append(
                {
                    "description": (row.Description or "").strip(),
                    "expiryDate": row.ExpiryDate.isoformat() if row.ExpiryDate else None,
                    "expired": bool(row.ExpiryDate and row.ExpiryDate < today),
                }
            )

    def fetch_affinity(link_type, link_id):
        if link_id is None or not person_ids:
            return {}
        placeholders = ",".join("?" * len(person_ids))
        cursor.execute(
            f"""
            SELECT xPerson, CAST(Score AS SMALLINT) AS Score, ScoreIsNegative
            FROM CrewAffinities
            WHERE LinkType = ? AND xLink = ? AND xPerson IN ({placeholders})
            """,
            link_type,
            link_id,
            *person_ids,
        )
        return {r.xPerson: {"score": r.Score, "isNegative": bool(r.ScoreIsNegative)} for r in cursor.fetchall()}

    handler_affinity = fetch_affinity(0, handler_id)  # TAffinityLinkType.altHandler
    crew_boss_affinity = fetch_affinity(1, crew_boss_id)  # TAffinityLinkType.altCrewBoss

    candidates = []
    for p in people:
        candidates.append(
            {
                "name": display_name(p.SURNAME, p.FORENAME),
                "rating": ratings.get(p.NameCounter, 0),
                "attributes": attributes_by_person.get(p.NameCounter, []),
                "handlerAffinity": handler_affinity.get(p.NameCounter),
                "crewBossAffinity": crew_boss_affinity.get(p.NameCounter),
            }
        )
    return {"candidates": candidates}


def _parse_date(value, field_name):
    if not value:
        raise ValueError(f"crew-data requires '{field_name}'")
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise ValueError(f"Invalid '{field_name}': {value!r}") from error


# Eqlists/Sort statuses the vendor's own UI treats as "not really there"
# (defcon: -2 Ignore, -1 Отмена, 0 Disregard) - lists/lines in these states
# are left out of the equipment export.
DEAD_DEFCON = (-2, -1, 0)


def _in_chunks(cursor, sql_template, ids, extra_params=()):
    # Small PK-lookup tables only (Hetype/category/FreeText) - chunked so a
    # long item list never becomes one huge IN (...).
    rows = []
    ids = list(ids)
    for i in range(0, len(ids), 200):
        chunk = ids[i : i + 200]
        cursor.execute(sql_template.format(ph=",".join("?" * len(chunk))), *extra_params, *chunk)
        rows.extend(cursor.fetchall())
    return rows


def read_job_equipment(cursor, job_ref):
    # Equipment list for ONE job, for the crew-bookings Excel export.
    # Measured live (2026-10-12): "Sort WHERE Eqlno = ?" is ~12ms (Eqlno IS
    # indexed), but the same lookup written as "Eqlno IN (...)" plus LEFT
    # JOINs to Hetype/category/FreeText/EqSections took ~15s regardless of
    # how many lines came back (planner falls back to a scan of the 200k-row
    # Sort table). So: one plain "=" query per list, and item/category/
    # section names resolved with separate small primary-key lookups here.
    if not job_ref:
        raise ValueError("crew-job-equipment requires 'jobRef'")

    cursor.execute(
        'SELECT JobNo, Job_Ref, Job_Title, Status, "Due Out", "Due Back", xCrewManager, Client, Venue '
        "FROM JOBS WHERE Job_Ref = ?",
        job_ref,
    )
    job = cursor.fetchone()
    if not job:
        raise ValueError(f"No job with Job_Ref = {job_ref!r}")

    cursor.execute("SELECT Defcon_idx, Defcon_text FROM defcon")
    defcon = {r.Defcon_idx: (r.Defcon_text or "").strip() for r in cursor.fetchall()}

    manager = ""
    if job.xCrewManager:
        cursor.execute("SELECT SURNAME, FORENAME FROM Name2 WHERE NameCounter = ?", job.xCrewManager)
        m = cursor.fetchone()
        if m:
            manager = display_name(m.SURNAME, m.FORENAME)
    client = ""
    if job.Client:
        cursor.execute("SELECT CompanyName FROM Company WHERE CompanyCounter = ?", job.Client)
        c = cursor.fetchone()
        client = (c.CompanyName or "").strip() if c else ""
    venue = ""
    if job.Venue:
        cursor.execute("SELECT VenueName FROM venue WHERE IDX = ?", job.Venue)
        v = cursor.fetchone()
        venue = (v.VenueName or "").strip() if v else ""

    cursor.execute(
        'SELECT Eql_no, Eql_Title, Eql_name, "DateOut", "DateBack", Defcon FROM Eqlists WHERE Job_no = ? ORDER BY Eql_no',
        job.JobNo,
    )
    eqlists = [e for e in cursor.fetchall() if e.Defcon not in DEAD_DEFCON]

    lines_by_list = {}
    sections_by_list = {}
    type_ids, cat_ids, free_ids = set(), set(), set()
    for e in eqlists:
        cursor.execute(
            "SELECT Lineref, Type, Quant, ChargeQuantity, Xcat, Defcon, Virt, sectionID, xFreeText, SortOrder, "
            "RecType, Notes, xSubhireEarmarkFor FROM Sort WHERE Eqlno = ?",
            e.Eql_no,
        )
        kept = []
        for s in cursor.fetchall():
            # Same exclusions the vendor's own pick/prep queries use: virtual
            # kit components, "composite prep modified" helper rows (17),
            # subhire-earmark placeholders - plus cancelled lines.
            if s.Virt or s.RecType == 17 or s.xSubhireEarmarkFor is not None or s.Defcon in DEAD_DEFCON:
                continue
            kept.append(s)
            if s.Type is not None:
                type_ids.add(s.Type)
            if s.Xcat is not None:
                cat_ids.add(s.Xcat)
            if s.xFreeText:
                free_ids.add(s.xFreeText)
        lines_by_list[e.Eql_no] = kept
        cursor.execute("SELECT idx, SectionText, sortOrder FROM EqSections WHERE xEqlno = ?", e.Eql_no)
        sections_by_list[e.Eql_no] = {
            r.idx: ((r.SectionText or "").strip(), r.sortOrder or 0) for r in cursor.fetchall()
        }

    type_rows = _in_chunks(cursor, "SELECT Type, Description, DefNominal FROM Hetype WHERE Type IN ({ph})", type_ids)
    type_names = {r.Type: (r.Description or "").strip() for r in type_rows}
    # The item's default nominal doubles as its equipment group in this
    # database (code "05" = "Барабанное оборудование", "07" = radio, ...). The
    # export shows the nominal's description, not the bare code.
    nominal_ids = {r.DefNominal for r in type_rows if r.DefNominal}
    nominal_descriptions = {
        r.IDX: (r.NominalDescription or "").strip()
        for r in _in_chunks(cursor, "SELECT IDX, NominalDescription FROM NOMINAL WHERE IDX IN ({ph})", nominal_ids)
    }
    type_nominal = {r.Type: nominal_descriptions.get(r.DefNominal, "") for r in type_rows}
    cat_names = {
        r.Category: (r.Description or "").strip()
        for r in _in_chunks(cursor, "SELECT Category, Description FROM category WHERE Category IN ({ph})", cat_ids)
    }
    free_text = {
        r.idx: (r.fText or "").strip()
        for r in _in_chunks(cursor, "SELECT idx, fText FROM FreeText WHERE idx IN ({ph})", free_ids)
    }

    lists_out = []
    for e in eqlists:
        sections = sections_by_list[e.Eql_no]
        grouped = {}
        for s in lines_by_list[e.Eql_no]:
            name = free_text.get(s.xFreeText, "") if s.RecType == 0 else type_names.get(s.Type, f"Type {s.Type}")
            if not name:
                continue
            # Confirmed live (2026-10-12, job 5562): some normal lines have
            # Quant = 0 but ChargeQuantity > 0 - they're on the quote (the
            # physical count lives on kit components we skip as Virt), so
            # fall back to the charged quantity rather than showing "0".
            # Lines with neither are empty placeholders - dropped.
            quantity = 0 if s.RecType == 0 else (s.Quant or s.ChargeQuantity or 0)
            if s.RecType != 0 and quantity == 0:
                continue
            grouped.setdefault(s.sectionID, []).append(
                {
                    "sortOrder": s.SortOrder or 0,
                    "name": name,
                    "nominalDescription": "" if s.RecType == 0 else type_nominal.get(s.Type, ""),
                    "category": cat_names.get(s.Xcat, ""),
                    "quantity": quantity,
                    "notes": (s.Notes or "").strip(),
                    "isFreeText": s.RecType == 0,
                }
            )
        sections_out = []
        for section_id, lines in sorted(
            grouped.items(), key=lambda kv: sections.get(kv[0], ("", 0))[1]
        ):
            lines.sort(key=lambda l: l["sortOrder"])
            sections_out.append({"title": sections.get(section_id, ("", 0))[0], "lines": lines})
        lists_out.append(
            {
                "title": (e.Eql_Title or "").strip() or (e.Eql_name or "").strip(),
                "reference": (e.Eql_name or "").strip(),
                "status": defcon.get(e.Defcon, str(e.Defcon)),
                "dateOut": e.DateOut.isoformat() if e.DateOut else None,
                "dateBack": e.DateBack.isoformat() if e.DateBack else None,
                "sections": sections_out,
            }
        )

    return {
        "job": {
            "reference": (job.Job_Ref or "").strip(),
            "title": (job.Job_Title or "").strip(),
            "status": defcon.get(job.Status, str(job.Status)),
            "dueOut": job[4].isoformat() if job[4] else None,
            "dueBack": job[5].isoformat() if job[5] else None,
            "crewBoss": manager,
            "client": client,
            "venue": venue,
        },
        "eqlists": lists_out,
    }


def read_linkable_companies(cursor):
    # Backs the client-links page (Bitrix "Заказчики" <-> HireTrack Company
    # matching). One row per HireTrack company that appears on at least one
    # job as client / venue / payer (JOBS.Client / JOBS.Venue /
    # JOBS.xTaxAddress - payer lives in xTaxAddress, see the Bitrix
    # connector's field_map.js), with job counts per role. Three cheap
    # GROUP BYs on JOBS (measured fast) instead of one join.
    counts = {"client": {}, "venue": {}, "payer": {}}
    queries = (
        ("client", 'SELECT "Client", COUNT(*) FROM JOBS GROUP BY "Client"'),
        ("venue", 'SELECT "Venue", COUNT(*) FROM JOBS GROUP BY "Venue"'),
        # Venue follows the Bitrix connector's rule (2026-10-31): JOBS.Venue
        # when set, otherwise HireTrack's auto-filled xMainVenue.
        ("venue", 'SELECT "xMainVenue", COUNT(*) FROM JOBS WHERE "Venue" IS NULL GROUP BY "xMainVenue"'),
        ("payer", 'SELECT "xTaxAddress", COUNT(*) FROM JOBS GROUP BY "xTaxAddress"'),
    )
    for role, sql in queries:
        cursor.execute(sql)
        for company_id, count in cursor.fetchall():
            if company_id is not None:
                key = int(company_id)
                counts[role][key] = counts[role].get(key, 0) + int(count)
    used = set()
    for role_counts in counts.values():
        used.update(role_counts)
    cursor.execute(
        'SELECT CompanyCounter, CompanyName, Town, MainTelephone, EmailAddress, Archived FROM Company'
    )
    companies = []
    for row in cursor.fetchall():
        company_id = int(row[0])
        if company_id not in used:
            continue
        companies.append(
            {
                "id": company_id,
                "name": (row[1] or "").strip(),
                "town": (row[2] or "").strip(),
                "phone": (row[3] or "").strip(),
                "email": (row[4] or "").strip(),
                "archived": bool(row[5]),
                "jobs": {role: counts[role].get(company_id, 0) for role in counts},
            }
        )
    companies.sort(key=lambda c: -(c["jobs"]["client"] + c["jobs"]["venue"] + c["jobs"]["payer"]))
    return companies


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
        if operation == "crew-data":
            window_start = _parse_date(request.get("windowStart"), "windowStart")
            window_end = _parse_date(request.get("windowEnd"), "windowEnd")
            result = read_crew_list(cursor, window_start, window_end)
        elif operation == "crew-job-search":
            result = read_job_search(cursor, request.get("terms"))
        elif operation == "crew-job-detail":
            result = read_job_detail(cursor, request.get("jobRef"))
        elif operation == "linkable-companies":
            result = read_linkable_companies(cursor)
        elif operation == "crew-job-equipment":
            result = read_job_equipment(cursor, request.get("jobRef"))
        elif operation == "crew-candidates":
            result = read_crew_candidates(
                cursor, request.get("crewTypeId"), request.get("handlerId"), request.get("crewBossId")
            )
        else:
            raise ValueError(f"Unsupported crew read operation: {operation}")
        json.dump({"ok": True, "result": result}, sys.stdout, ensure_ascii=False)
    finally:
        connection.close()


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        json.dump({"ok": False, "error": str(error)}, sys.stdout, ensure_ascii=False)
        sys.exit(1)
