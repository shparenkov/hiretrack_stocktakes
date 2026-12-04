# -*- coding: utf-8 -*-
"""Crew Bookings "градусник": a 0-10 score of how likely a job in status
Запрос/Бронь is to actually happen, so logisticians know which job to staff
first (decision made 2026-12-04, see the research notes in the project memory).

This module is the ONE place where the features are defined. The offline
training script and the live read bridge both import it, so training and
serving can never disagree about what a feature means.

Model = small logistic regression (weights in crew_heat_model.json, retrained
from HireTrack history every so often). Inputs are only things the user can
see in HireTrack at the moment of looking: status, days to the event, the
quote/status history of the job, and the client's earlier track record.
Deliberately NOT used: the sales manager, discount, deal size, and anything
from the crew module itself (assigned people are a consequence of
confirmation, not a cause).
"""
import json
import math
import os

MODEL_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "crew_heat_model.json")

# Training only ever saw jobs 1..45 days before the event; clamp so a job far
# in the future (or already started) is scored like the nearest seen case.
D_MIN, D_MAX = 1.0, 45.0

# Statuses that count as "the work happened" when judging a client's history
# (3 Подтверждено, 4 В работе, 5/-3 Завершено).
WON_STATUSES = (3, 4, 5, -3)


def build_features(r, model):
    """r: dict with status, D, age, since_change, has_q, nq, since_q, price,
    n_prev, w_prev, dur, type. Returns an ordered dict name -> value."""
    p0 = model["p0"]
    a = model["A"]
    f = {}
    f["status_booking"] = 1.0 if r["status"] == 2 else 0.0
    f["ln_days_to_event"] = math.log(min(max(r["D"], D_MIN), D_MAX))
    f["ln_age"] = math.log1p(max(r["age"], 0.0))
    f["ln_since_change"] = math.log1p(max(r["since_change"], 0.0))
    f["has_quote"] = float(r["has_q"])
    f["n_quotes"] = float(min(r["nq"], 6))
    f["ln_since_quote"] = math.log1p(max(r["since_q"], 0.0))
    f["ln_price"] = math.log1p(r["price"]) if r["price"] else 0.0
    f["new_client"] = 1.0 if r["n_prev"] == 0 else 0.0
    f["ln_prev_jobs"] = math.log1p(r["n_prev"])
    f["client_rate"] = (r["w_prev"] + a * p0) / (r["n_prev"] + a) - p0
    f["ln_duration"] = math.log1p(max(r["dur"], 0.0))
    for t in model["top_types"]:
        f["type_%s" % t] = 1.0 if r["type"] == t else 0.0
    return f


def feature_names(model):
    return ["status_booking", "ln_days_to_event", "ln_age", "ln_since_change", "has_quote",
            "n_quotes", "ln_since_quote", "ln_price", "new_client", "ln_prev_jobs", "client_rate",
            "ln_duration"] + ["type_%s" % t for t in model["top_types"]]


# feature -> explanation group
GROUP = {
    "status_booking": "status",
    "ln_days_to_event": "days",
    "ln_age": "age",
    "ln_since_change": "change",
    "has_quote": "quote", "n_quotes": "quote", "ln_since_quote": "quote", "ln_price": "quote",
    "new_client": "client", "ln_prev_jobs": "client", "client_rate": "client",
    "ln_duration": "dur",
}


def score(r, model):
    """Returns (probability, {group: contribution to the logit})."""
    f = build_features(r, model)
    names = model["names"]
    z = model["w"][0]
    contrib = {}
    for i, n in enumerate(names):
        val = f.get(n, 0.0)
        term = model["w"][i + 1] * (val - model["mu"][i]) / (model["sd"][i] or 1.0)
        z += term
        g = GROUP.get(n, "type")
        contrib[g] = contrib.get(g, 0.0) + term
    z = max(min(z, 30.0), -30.0)
    return 1.0 / (1.0 + math.exp(-z)), contrib


def _days(x):
    return int(round(x))


def reasons(r, contrib, model, limit=3):
    """Plain-Russian reasons, strongest first. sign=+1 raises the score,
    -1 lowers it. Weak contributions are skipped."""
    out = []
    for g, c in sorted(contrib.items(), key=lambda kv: -abs(kv[1])):
        if abs(c) < 0.12:
            continue
        sign = 1 if c > 0 else -1
        if g == "client":
            if r["n_prev"] == 0:
                text = "новый клиент, истории нет"
            else:
                text = "клиент подтверждал %d из %d прошлых работ" % (r["w_prev"], r["n_prev"])
        elif g == "status":
            text = "статус «Бронь»" if r["status"] == 2 else "пока только «Запрос»"
        elif g == "quote":
            if not r["has_q"]:
                text = "КП ещё не отправляли"
            else:
                text = "последнее КП %d дн. назад" % _days(r["since_q"])
        elif g == "change":
            text = "статус не менялся %d дн." % _days(r["since_change"])
        elif g == "days":
            d = _days(min(max(r["D"], 0), 999))
            # An undecided job is MORE likely to happen when the event is
            # still far away (most last-minute undecided ones end up dead).
            text = ("до события ещё %d дн., время есть" % d) if sign > 0 else ("до события всего %d дн." % d)
        elif g == "age":
            text = "работе %d дн." % _days(r["age"])
        elif g == "dur":
            text = "длительность %d дн." % _days(r["dur"])
        else:
            tname = model.get("type_names", {}).get(str(r["type"]), "")
            text = ("тип «%s»" % tname) if tname else "тип работы"
        out.append({"text": text, "sign": sign})
        if len(out) >= limit:
            break
    return out


def heat_for(r, model):
    p, contrib = score(r, model)
    return {
        "score": int(max(0, min(10, round(p * 10)))),
        "pct": int(round(p * 100)),
        "reasons": reasons(r, contrib, model),
    }


_MODEL_CACHE = {}


def load_model(path=None):
    path = path or MODEL_PATH
    m = _MODEL_CACHE.get(path)
    if m is None:
        with open(path, "r", encoding="utf-8") as fh:
            m = json.load(fh)
        _MODEL_CACHE[path] = m
    return m
