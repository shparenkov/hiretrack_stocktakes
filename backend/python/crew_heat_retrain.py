# -*- coding: utf-8 -*-
"""Quarterly self-retraining of the Crew Bookings "градусник" (crew_heat.py).

Fully self-contained: pulls the history it needs from HireTrack (READ-ONLY, same
DSN/decoding as the Crew Bookings bridge, light indexed queries only: one JOBS
scan, Company, jobtypes and one `JobLogs WHERE xJob = ?` per job - no GROUP BY,
no big IN lists), builds the point-in-time snapshots, fits the logistic
regression with the SAME feature code the live bridge uses, checks the
candidate on a rolling hold-out year and replaces crew_heat_model.json ONLY if
every quality gate passes. The previous model is always archived first.

Run by the scheduled task "HiretrackCrewHeatRetrain" (1st of Jan/Apr/Jul/Oct,
05:30, SYSTEM) - see deploy notes in the project memory. Manual use:

    python -X utf8 crew_heat_retrain.py            # real run (swaps if gates pass)
    python -X utf8 crew_heat_retrain.py --dry-run  # candidate + report only

Outputs (next to this file / in the service logs dir):
    crew_heat_model.candidate.json   - what was trained this run (always)
    crew_heat_retrain_last.json      - result of the last run (shown in the page help)
    crew_heat_model_archive/         - previous models, one file per swap
    ../../logs/crew_heat_retrain.log - human-readable log
The bridge starts a fresh python process per request, so a swapped model is
live for the next request without restarting anything.
"""
import argparse
import collections
import json
import math
import os
import shutil
import sys
import time
import traceback
from datetime import datetime, timedelta

import pyodbc

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import crew_heat as H  # noqa: E402

MODEL_PATH = os.path.join(HERE, "crew_heat_model.json")
CANDIDATE_PATH = os.path.join(HERE, "crew_heat_model.candidate.json")
LAST_PATH = os.path.join(HERE, "crew_heat_retrain_last.json")
ARCHIVE_DIR = os.path.join(HERE, "crew_heat_model_archive")
LOG_DIR = os.path.abspath(os.path.join(HERE, "..", "..", "logs"))

DSN = os.environ.get("CREW_ODBC_DSN", "HireTrack DSN")
HISTORY_FROM = datetime(2023, 1, 1)   # same history window as the first training
HOLDOUT_DAYS = 365                    # rolling honest test: last year, trained on the rest
HORIZONS = [45, 30, 21, 14, 10, 7, 5, 3, 2, 1]
MIN_TYPE_ROWS = 150                   # a job type becomes a feature when it has this many snapshots
MAX_TYPES = 7

# Quality gates (see _gates). Baseline = hold-out AUC measured at the first
# training (2026-12-04, trained < 2026, tested on 2026).
GATE_MIN_AUC = 0.75
GATE_MIN_LIFT_OVER_STATUS = 0.03
GATE_MAX_DROP_VS_PREVIOUS = 0.03
BASELINE_AUC = 0.80
GATE_MIN_ROWS_VS_PREVIOUS = 0.8
GATE_MAX_ABS_WEIGHT = 8.0
GATE_MIN_DISTINCT_SCORES = 6

STAT = {"Запрос": 1, "Бронь": 2, "Подтверждено": 3, "В работе": 4, "Завершено": 5, "Отмена": -1,
        "Ignore": -2, "Disregard": 0, "Подтвержден (внутренний)": 6}
WON = {3, 4, 5, -3}


def log(msg):
    line = "%s  %s" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    print(line, flush=True)
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(os.path.join(LOG_DIR, "crew_heat_retrain.log"), "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


# ----------------------------------------------------------------- extraction
def extract(now):
    """Read-only pull. Returns (jobs, events_by_job, partners, type_names)."""
    conn = pyodbc.connect("DSN=%s;Timeout=60000;" % DSN, timeout=60, autocommit=True)
    conn.setdecoding(pyodbc.SQL_CHAR, encoding="cp1251")
    conn.setdecoding(pyodbc.SQL_WCHAR, encoding="cp1251")
    cur = conn.cursor()
    try:
        cur.execute("SELECT CompanyCounter, CompanyName FROM Company")
        partners = {r[0] for r in cur.fetchall() if r[1] and ("Расткин" in r[1] or "Веденичев" in r[1])}

        cur.execute("SELECT Type_idx, Type_Desc FROM jobtypes")
        type_names = {r[0]: (r[1] or "").strip() for r in cur.fetchall()}

        cur.execute(
            'SELECT JobNo, Status, "Type", Client, CreatedDate, "Due Out", "Due Back" FROM JOBS WHERE CreatedDate >= ?',
            HISTORY_FROM,
        )
        jobs = [dict(jn=r[0], status=r[1], type=r[2], client=r[3], created=r[4], dueout=r[5], dueback=r[6])
                for r in cur.fetchall()]
        log("JOBS since %s: %d" % (HISTORY_FROM.date(), len(jobs)))

        events = {}
        t0 = time.time()
        for i, j in enumerate(jobs):
            cur.execute(
                'SELECT "ChangeDate","ChangeNarrative","ChangeInfo" FROM JobLogs '
                "WHERE xJob = ? AND \"ChangedTableName\" = 'Jobs'",
                j["jn"],
            )
            keep = []
            for ts, narrative, info in cur.fetchall():
                narrative = narrative or ""
                if ts and (narrative.endswith(": STATUS") or "NEW QUOTE GENERATED" in narrative):
                    keep.append((ts, narrative, info or ""))
            if keep:
                events[j["jn"]] = keep
            if (i + 1) % 1000 == 0:
                log("  JobLogs %d/%d (%.0fs)" % (i + 1, len(jobs), time.time() - t0))
        log("JobLogs done: %d jobs with events, %.0fs" % (len(events), time.time() - t0))
        return jobs, events, partners, type_names
    finally:
        conn.close()


# ------------------------------------------------------------ snapshot rows
def _parse_status(info):
    old = new = None
    for ln in info.splitlines():
        ln = ln.strip()
        if ln.startswith("Old Status = "):
            old = STAT.get(ln[13:].strip())
        elif ln.startswith("New Status = "):
            new = STAT.get(ln[13:].strip())
    return old, new


def build_rows(raw_jobs, events, partners, now):
    jobs = {}
    for j in raw_jobs:
        created, dueout, dueback = j["created"], j["dueout"], j["dueback"]
        evs = sorted(events.get(j["jn"], []), key=lambda e: e[0])
        st_tl, quotes, init = [], [], None
        for ts, narrative, info in evs:
            if narrative.endswith(": STATUS"):
                o, nw = _parse_status(info)
                if init is None:
                    init = o
                if nw is not None:
                    st_tl.append((ts, nw))
            elif "NEW QUOTE GENERATED" in narrative:
                price = None
                for ln in info.splitlines():
                    ln = ln.strip()
                    if ln.startswith("New Price = "):
                        try:
                            price = float(ln[12:])
                        except ValueError:
                            pass
                quotes.append((ts, price))
        if init is None:
            init = j["status"]
        fin = j["status"]
        confirm_ts = cancel_ts = None
        if init in WON:
            confirm_ts = created
        for ts, s in st_tl:
            if s in WON and confirm_ts is None:
                confirm_ts = ts
            if s == -1 and cancel_ts is None:
                cancel_ts = ts
        jobs[j["jn"]] = dict(jn=j["jn"], created=created, dueout=dueout, dueback=dueback, type=j["type"],
                             client=j["client"], init=init, fin=fin, st_tl=st_tl, quotes=quotes,
                             confirm_ts=confirm_ts, cancel_ts=cancel_ts)

    def excluded(x):
        if x["fin"] in (-2, 0, 6) or x["init"] in (-2, 0, 6):
            return True
        if x["client"] in partners:
            return True
        if x["dueout"] is None or x["created"] is None:
            return True
        if max([p for _, p in x["quotes"] if p] or [0]) >= 20_000_000:
            return True
        return False

    for x in jobs.values():
        x["excl"] = excluded(x)
        if x["excl"]:
            x["outcome"], x["decision_ts"] = None, None
            continue
        if x["fin"] in WON:
            x["outcome"] = 1
            x["decision_ts"] = x["confirm_ts"] or x["created"]
        elif x["fin"] == -1:
            x["outcome"] = 0
            x["decision_ts"] = x["cancel_ts"] or x["created"]
        elif x["fin"] in (1, 2):
            lastq = max([t for t, _ in x["quotes"]] or [x["created"]])
            last_act = max([lastq] + [t for t, _ in x["st_tl"]] + [x["created"]])
            if x["dueout"] < now or (now - last_act).days > 45:
                x["outcome"] = 0   # stale = lost (user rule 2026-11-28)
                x["decision_ts"] = max(x["dueout"], last_act) if x["dueout"] < now else last_act + timedelta(days=45)
            else:
                x["outcome"], x["decision_ts"] = None, None   # still open
        else:
            x["outcome"], x["decision_ts"] = None, None

    hist = collections.defaultdict(list)
    for x in jobs.values():
        if not x["excl"] and x["outcome"] is not None and x["client"] is not None:
            hist[x["client"]].append((x["decision_ts"], x["outcome"], x["jn"]))

    def status_at(x, t):
        s, last = x["init"], x["created"]
        for ts, ns in x["st_tl"]:
            if ts <= t:
                s, last = ns, ts
            else:
                break
        return s, last

    dec = [x for x in jobs.values() if not x["excl"] and x["outcome"] is not None]
    if not dec:
        raise RuntimeError("no decided jobs in the history pull")
    p0 = sum(x["outcome"] for x in dec) / len(dec)

    rows = []
    for x in dec:
        for D in HORIZONS:
            t = x["dueout"] - timedelta(days=D)
            if t < x["created"] or t >= now:
                continue
            s, last = status_at(x, t)
            if s not in (1, 2):
                continue   # already decided at that moment - not a prioritisation candidate
            qs = [(ts, p) for ts, p in x["quotes"] if ts <= t]
            nq = len(qs)
            lastq = qs[-1][0] if qs else None
            lastp = None
            for ts, p in reversed(qs):
                if p:
                    lastp = p
                    break
            ch = [(dts, o, jn) for dts, o, jn in hist.get(x["client"], []) if dts < t and jn != x["jn"]]
            rows.append(dict(
                jn=x["jn"], D=D, t=t, dueout=x["dueout"], y=x["outcome"], status=s, type=x["type"],
                age=(t - x["created"]).total_seconds() / 86400,
                since_change=(t - last).total_seconds() / 86400,
                nq=nq, has_q=1 if nq else 0,
                since_q=((t - lastq).total_seconds() / 86400) if lastq else 0.0,
                price=lastp or 0.0,
                n_prev=len(ch), w_prev=sum(o for _, o, _ in ch),
                dur=((x["dueback"] - x["dueout"]).total_seconds() / 86400) if x["dueback"] else 0.0,
            ))
    return rows, p0, len(jobs), len(dec)


# ------------------------------------------------------------------ training
def _solve(A, b):
    n = len(b)
    M = [row[:] + [b[i]] for i, row in enumerate(A)]
    for i in range(n):
        p = max(range(i, n), key=lambda k: abs(M[k][i]))
        M[i], M[p] = M[p], M[i]
        piv = M[i][i]
        for j in range(i, n + 1):
            M[i][j] /= piv
        for k in range(n):
            if k != i:
                f = M[k][i]
                if f:
                    for j in range(i, n + 1):
                        M[k][j] -= f * M[i][j]
    return [M[i][n] for i in range(n)]


def fit(Xm, y, lam=3.0, iters=40):
    """Ridge-regularised logistic regression (Newton), standardised inputs."""
    n, k = len(Xm), len(Xm[0])
    mu = [sum(x[j] for x in Xm) / n for j in range(k)]
    sd = [math.sqrt(sum((x[j] - mu[j]) ** 2 for x in Xm) / n) or 1.0 for j in range(k)]
    Z = [[1.0] + [(x[j] - mu[j]) / sd[j] for j in range(k)] for x in Xm]
    w = [0.0] * (k + 1)
    for _ in range(iters):
        g = [0.0] * (k + 1)
        Hm = [[0.0] * (k + 1) for _ in range(k + 1)]
        for z, yy in zip(Z, y):
            s = sum(a * b for a, b in zip(w, z))
            p = 1 / (1 + math.exp(-max(min(s, 30), -30)))
            e = yy - p
            wt = p * (1 - p)
            for i in range(k + 1):
                g[i] += e * z[i]
                zi = z[i] * wt
                for j in range(i, k + 1):
                    Hm[i][j] += zi * z[j]
        for i in range(k + 1):
            for j in range(i):
                Hm[i][j] = Hm[j][i]
        for i in range(1, k + 1):
            g[i] -= lam * w[i]
            Hm[i][i] += lam
        step = _solve(Hm, g)
        w = [a + b for a, b in zip(w, step)]
        if max(abs(s) for s in step) < 1e-6:
            break
    return w, mu, sd


def predict(w, mu, sd, Xm):
    out = []
    for x in Xm:
        s = w[0] + sum(w[j + 1] * (x[j] - mu[j]) / sd[j] for j in range(len(x)))
        out.append(1 / (1 + math.exp(-max(min(s, 30), -30))))
    return out


def auc(p, y):
    idx = sorted(range(len(p)), key=lambda i: p[i])
    ranks = [0.0] * len(p)
    i = 0
    while i < len(idx):
        j = i
        while j + 1 < len(idx) and p[idx[j + 1]] == p[idx[i]]:
            j += 1
        r = (i + j) / 2 + 1
        for k in range(i, j + 1):
            ranks[idx[k]] = r
        i = j + 1
    pos = sum(y)
    neg = len(y) - pos
    return (sum(r for r, yy in zip(ranks, y) if yy) - pos * (pos + 1) / 2) / (pos * neg)


def train(rows, p0, type_names, now):
    tc = collections.Counter(r["type"] for r in rows)
    top_types = [t for t, c in tc.most_common() if c >= MIN_TYPE_ROWS and t is not None][:MAX_TYPES]
    cfg = {"p0": p0, "A": 3.0, "top_types": top_types}
    names = H.feature_names(cfg)

    def X(rs):
        return [[H.build_features(r, cfg)[n] for n in names] for r in rs]

    cut = now - timedelta(days=HOLDOUT_DAYS)
    tr = [r for r in rows if r["dueout"] < cut]
    te = [r for r in rows if r["dueout"] >= cut]
    yte = [r["y"] for r in te]
    metrics = {"holdout_cut": cut.strftime("%Y-%m-%d"), "holdout_train_n": len(tr), "holdout_n": len(te),
               "holdout_pos": sum(yte)}
    if len(te) >= 300 and 30 <= sum(yte) <= len(te) - 30 and len(tr) >= 1000:
        w, mu, sd = fit(X(tr), [r["y"] for r in tr])
        metrics["holdout_auc"] = auc(predict(w, mu, sd, X(te)), yte)
        ws, mus, sds = fit([[1.0 if r["status"] == 2 else 0.0] for r in tr], [r["y"] for r in tr])
        metrics["status_auc"] = auc(predict(ws, mus, sds, [[1.0 if r["status"] == 2 else 0.0] for r in te]), yte)
    else:
        metrics["holdout_auc"] = None
        metrics["status_auc"] = None

    w, mu, sd = fit(X(rows), [r["y"] for r in rows])
    model = {"version": 1, "trained": now.strftime("%Y-%m-%d"), "n_rows": len(rows), "p0": p0, "A": 3.0,
             "top_types": top_types,
             "type_names": {str(t): type_names.get(t, "") for t in top_types},
             "names": names, "w": w, "mu": mu, "sd": sd,
             "holdout_auc": metrics["holdout_auc"], "status_auc": metrics["status_auc"],
             "holdout_n": metrics["holdout_n"], "holdout_cut": metrics["holdout_cut"], "retrain": "auto"}
    dist = collections.Counter(H.heat_for(r, model)["score"] for r in rows)
    metrics["distinct_scores"] = len(dist)
    metrics["score_distribution"] = dict(sorted(dist.items()))
    return model, metrics


# --------------------------------------------------------------------- gates
def gates(model, metrics, previous):
    """Returns a list of human-readable reasons the candidate must be REJECTED
    (empty list = accepted)."""
    bad = []
    a, s = metrics.get("holdout_auc"), metrics.get("status_auc")
    if a is None:
        bad.append("не хватило данных для честной проверки на последнем годе (holdout)")
    else:
        if a < GATE_MIN_AUC:
            bad.append("качество AUC %.3f ниже порога %.2f" % (a, GATE_MIN_AUC))
        if s is not None and a < s + GATE_MIN_LIFT_OVER_STATUS:
            bad.append("AUC %.3f почти не лучше простого «статус Бронь/Запрос» (%.3f)" % (a, s))
        base = (previous or {}).get("holdout_auc") or BASELINE_AUC
        if a < base - GATE_MAX_DROP_VS_PREVIOUS:
            bad.append("AUC %.3f заметно хуже прежней модели (%.3f)" % (a, base))
    if previous and previous.get("n_rows") and model["n_rows"] < GATE_MIN_ROWS_VS_PREVIOUS * previous["n_rows"]:
        bad.append("примеров стало %d против %d — выгрузка истории неполная" % (model["n_rows"], previous["n_rows"]))
    if not all(math.isfinite(x) for x in model["w"] + model["mu"] + model["sd"]):
        bad.append("в весах есть нечисловые значения")
    elif max(abs(x) for x in model["w"][1:]) > GATE_MAX_ABS_WEIGHT:
        bad.append("слишком большой вес признака (> %.0f)" % GATE_MAX_ABS_WEIGHT)
    if metrics["distinct_scores"] < GATE_MIN_DISTINCT_SCORES:
        bad.append("градусник почти не различает работы (разных значений: %d)" % metrics["distinct_scores"])
    return bad


def _write_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="train and report, never replace the live model")
    args = ap.parse_args()
    now = datetime.now()
    result = {"run_at": now.strftime("%Y-%m-%d %H:%M"), "dry_run": args.dry_run, "accepted": False,
              "reasons": [], "error": None}
    try:
        log("=== retrain start%s ===" % (" (dry-run)" if args.dry_run else ""))
        previous = None
        if os.path.exists(MODEL_PATH):
            with open(MODEL_PATH, "r", encoding="utf-8") as fh:
                previous = json.load(fh)
        raw_jobs, events, partners, type_names = extract(now)
        rows, p0, njobs, ndec = build_rows(raw_jobs, events, partners, now)
        log("jobs %d, decided (non-excluded) %d, snapshot rows %d, p0=%.3f" % (njobs, ndec, len(rows), p0))
        model, metrics = train(rows, p0, type_names, now)
        log("holdout (since %s, n=%d): AUC %s, status-only AUC %s; types %s; distinct scores %d" % (
            metrics["holdout_cut"], metrics["holdout_n"],
            "%.3f" % metrics["holdout_auc"] if metrics["holdout_auc"] is not None else "n/a",
            "%.3f" % metrics["status_auc"] if metrics["status_auc"] is not None else "n/a",
            model["top_types"], metrics["distinct_scores"]))
        _write_json(CANDIDATE_PATH, model)
        reasons = gates(model, metrics, previous)
        result.update({"metrics": metrics, "n_rows": model["n_rows"], "holdout_auc": metrics["holdout_auc"],
                       "status_auc": metrics["status_auc"], "top_types": model["top_types"]})
        if reasons:
            result["reasons"] = reasons
            log("REJECTED, keeping the current model: " + "; ".join(reasons))
        elif args.dry_run:
            result["reasons"] = ["dry-run: проверки пройдены, модель не заменялась"]
            log("dry-run: gates passed, live model NOT replaced")
        else:
            os.makedirs(ARCHIVE_DIR, exist_ok=True)
            if os.path.exists(MODEL_PATH):
                shutil.copy2(MODEL_PATH, os.path.join(ARCHIVE_DIR, "crew_heat_model.%s.json" % now.strftime("%Y%m%d-%H%M")))
            _write_json(MODEL_PATH, model)
            result["accepted"] = True
            log("ACCEPTED: live model replaced (trained %s, %d rows, AUC %.3f)" % (model["trained"], model["n_rows"], model["holdout_auc"]))
    except Exception as exc:  # noqa: BLE001 - last-run file must record any failure
        result["error"] = "%s: %s" % (type(exc).__name__, exc)
        log("FAILED: " + traceback.format_exc())
    if not args.dry_run:
        _write_json(LAST_PATH, result)
    else:
        _write_json(LAST_PATH.replace("_last.json", "_dryrun.json"), result)
    log("=== retrain end ===")
    return 1 if result["error"] else 0


if __name__ == "__main__":
    sys.exit(main())
