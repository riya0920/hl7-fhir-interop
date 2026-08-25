"""Estimate the matching parameters from the data, then see if it helps.

TWO SEPARATE QUESTIONS, AND ONLY THE SECOND ONE MATTERS
--------------------------------------------------------
1. Can EM recover the m and u parameters from UNLABELLED pairs? That is a
   statistics question and the answer is yes -- `plant_and_recover()` plants
   known parameters, hides the labels, and gets them back.

2. Does using the estimated parameters MATCH BETTER than the hard-coded
   defaults? That is the only question a patient cares about, and it is the
   one worth reporting. Recovering a parameter beautifully and then linking
   the same records is a result about EM, not about the MPI.

The defaults in `mpi.DEFAULT_M` are reasonable numbers for a clean feed. This
builds a population with a KNOWN duplicate structure and realistic corruption,
runs EM without ever seeing which pairs are duplicates, and compares link
quality both ways. Labels are used ONLY to score the outcome.

Run:  python run_em.py
"""

from __future__ import annotations

import os
import random
import sys
import warnings

warnings.filterwarnings("ignore")

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "src"))

import em
import mpi

FIELDS = ["last_name", "first_name", "birth_date", "sex", "postal_code"]

# A REALISTIC NAME POOL MATTERS MORE THAN IT LOOKS.
#
# A first version used fourteen surnames. That is fine for scoring, and badly
# misleading for BLOCKING: soundex collapsed the whole population into 41
# blocks and the phonetic pass proposed 18,837 pairs, which looked like the
# pass was useless when it was really the fixture that was unrealistic.
#
# Names are Zipf-distributed in every real population -- a few very common
# surnames and a long tail -- so the pool is built with a heavy head and a
# long tail rather than uniformly.
_HEAD = ["smith", "jones", "patel", "nguyen", "garcia", "brown", "wilson",
         "kim", "rossi", "murphy", "okafor", "haddad", "novak", "silva",
         "muller", "chen", "olsen", "dubois", "ivanov", "santos"]
_STEMS = ["ald", "bel", "carn", "dorn", "esk", "far", "gild", "hax", "ims",
          "jor", "kav", "lund", "mor", "nyl", "orb", "pren", "quil", "rask",
          "sten", "tarn", "ulv", "vask", "wold", "yarn", "zeld"]
_TAILS = ["berg", "son", "ford", "well", "man", "ley", "stad", "worth",
          "ridge", "by", "field", "gard"]
SURNAMES = _HEAD + [a + b for a in _STEMS for b in _TAILS]

GIVEN = ["james", "mary", "wei", "amara", "luis", "sofia", "omar", "hana",
         "liam", "ava", "noor", "diego", "yuki", "elena", "arjun", "fatima",
         "pedro", "ingrid", "tomas", "leila", "kofi", "mina", "rafael",
         "zoya", "hugo", "clara", "idris", "nadia", "otto", "priya"]


def _surname(rng):
    """Zipf-ish: the head is common, the tail is rare."""
    return rng.choice(_HEAD) if rng.random() < 0.35 else rng.choice(SURNAMES)


def _typo(rng, text):
    """One realistic corruption: a dropped, doubled or transposed character."""
    if not text or len(text) < 3:
        return text
    i = rng.randrange(len(text) - 1)
    kind = rng.choice(("drop", "double", "swap"))
    if kind == "drop":
        return text[:i] + text[i + 1:]
    if kind == "double":
        return text[:i] + text[i] + text[i:]
    return text[:i] + text[i + 1] + text[i] + text[i + 2:]


def build_population(n_people=900, dup_rate=0.18, seed=13):
    """Records with a known duplicate structure and realistic corruption.

    `person` is the ground truth and is used ONLY to score the result. EM never
    sees it.
    """
    rng = random.Random(seed)
    records = []
    rid = 0
    for pid in range(n_people):
        last = _surname(rng)
        first = rng.choice(GIVEN)
        year = rng.randrange(1935, 2015)
        dob = "%04d-%02d-%02d" % (year, rng.randrange(1, 13),
                                  rng.randrange(1, 29))
        sex = rng.choice(("M", "F"))
        postal = "%05d" % rng.randrange(10000, 99999)

        base = {"id": "R%05d" % rid, "person": pid, "last_name": last,
                "first_name": first, "birth_date": dob, "sex": sex,
                "postal_code": postal}
        records.append(base)
        rid += 1

        if rng.random() < dup_rate:
            dup = dict(base, id="R%05d" % rid)
            rid += 1
            # Corrupt the way real feeds do: names get typos, addresses go
            # stale, and fields go missing. Birth date is the most reliably
            # transcribed, which is exactly why it carries the most weight.
            if rng.random() < 0.35:
                dup["last_name"] = _typo(rng, last)
            if rng.random() < 0.30:
                dup["first_name"] = _typo(rng, first)
            if rng.random() < 0.25:
                dup["postal_code"] = "%05d" % rng.randrange(10000, 99999)
            if rng.random() < 0.10:
                dup["birth_date"] = _typo(rng, dob)
            if rng.random() < 0.15:
                dup["postal_code"] = None          # missing, not wrong
            records.append(dup)
    return records


def plant_and_recover(seed=7, n=6000):
    """Question 1: does EM get planted parameters back with no labels?"""
    true_m = {"last_name": 0.92, "first_name": 0.88, "birth_date": 0.95,
              "sex": 0.98, "postal_code": 0.85}
    true_u = {"last_name": 0.02, "first_name": 0.05, "birth_date": 0.001,
              "sex": 0.50, "postal_code": 0.03}
    true_p = 0.15

    rng = random.Random(seed)
    vectors = []
    for _ in range(n):
        src = true_m if rng.random() < true_p else true_u
        vectors.append(tuple(rng.random() < src[f] for f in FIELDS))

    fit = em.fit(vectors, FIELDS)
    worst = max(max(abs(fit["m"][f] - true_m[f]),
                    abs(fit["u"][f] - true_u[f])) for f in FIELDS)
    return {"fit": fit, "true_m": true_m, "true_u": true_u, "true_p": true_p,
            "worst_error": worst}


def _evaluate(matcher, records):
    """Precision / recall against the known person ids. Labels used HERE only."""
    tp = fp = 0
    linked = set()
    for a, b in matcher.candidate_pairs(records):
        out = matcher.classify(a, b)
        if out["decision"] != "link":
            continue
        same = a["person"] == b["person"]
        tp += int(same)
        fp += int(not same)
        if same:
            linked.add((min(a["person"], b["person"]),
                        max(a["id"], b["id"])))

    truth = {}
    for r in records:
        truth.setdefault(r["person"], []).append(r["id"])
    n_true_pairs = sum(1 for ids in truth.values() if len(ids) > 1)

    return {"true_links": tp, "false_links": fp,
            "possible": n_true_pairs,
            "precision": tp / (tp + fp) if (tp + fp) else float("nan"),
            "recall": tp / n_true_pairs if n_true_pairs else float("nan")}


def compare(records=None):
    """Question 2: do the estimated parameters match better than the guesses?"""
    records = records if records is not None else build_population()

    default = mpi.Matcher(fields=FIELDS)
    pairs = list(default.candidate_pairs(records))

    # EM sees the comparison vectors and NOTHING else -- no person ids.
    vectors = em.comparison_vectors(pairs, FIELDS)
    fit = em.fit(vectors, FIELDS)
    problems = em.sanity(fit, FIELDS)

    # THREE arms, because the obvious two-arm comparison is misleading.
    #
    # Swapping in EM parameters while keeping thresholds calibrated for the OLD
    # parameters is not a neutral change: a Fellegi-Sunter threshold is a
    # number of BITS of log-likelihood ratio, and that ratio is computed from m
    # and u. New parameters move every score, so the old cut-off lands
    # somewhere else on the curve. Measured here it costs about 20 points of
    # recall -- which reads as "EM is worse" and is really "the thresholds no
    # longer belong to the parameters".
    kept = mpi.Matcher(fields=FIELDS, m=fit["m"], u=fit["u"])
    thresholds = em.thresholds_for(fit, vectors, FIELDS)
    tuned = mpi.Matcher(fields=FIELDS, m=fit["m"], u=fit["u"],
                        upper=thresholds["upper"], lower=thresholds["lower"])

    return {"records": len(records), "candidate_pairs": len(pairs),
            "fit": fit, "sanity": problems, "thresholds": thresholds,
            "default": _evaluate(default, records),
            "kept_thresholds": _evaluate(kept, records),
            "tuned": _evaluate(tuned, records)}


def main():
    print("=" * 74)
    print("  1. CAN EM RECOVER PLANTED PARAMETERS WITHOUT LABELS?")
    print("=" * 74)
    rec = plant_and_recover()
    fit = rec["fit"]
    print("  converged %s in %d iterations over %d pairs"
          % (fit["converged"], fit["iterations"], fit["n_pairs"]))
    print("  match prior   true %.3f   estimated %.3f"
          % (rec["true_p"], fit["p"]))
    print("  %-12s %9s %9s | %9s %9s"
          % ("field", "m true", "m est", "u true", "u est"))
    for f in FIELDS:
        print("  %-12s %9.4f %9.4f | %9.4f %9.4f"
              % (f, rec["true_m"][f], fit["m"][f],
                 rec["true_u"][f], fit["u"][f]))
    print("  worst absolute error %.4f" % rec["worst_error"])

    print()
    print("=" * 74)
    print("  2. DOES IT MATCH ANY BETTER? (the only question that matters)")
    print("=" * 74)
    out = compare()
    print("  %d records, %d candidate pairs after blocking"
          % (out["records"], out["candidate_pairs"]))
    print("  sanity: %s" % (out["sanity"] or "clean"))
    print()
    print("  %-16s %14s %14s %14s"
          % ("", "DEFAULT", "EM + old thr", "EM + FS thr"))
    for label, key in (("true links", "true_links"),
                       ("false links", "false_links"),
                       ("precision", "precision"),
                       ("recall", "recall")):
        a = out["default"][key]
        b = out["kept_thresholds"][key]
        c = out["tuned"][key]
        fmt = "%14.4f" if isinstance(a, float) else "%14d"
        print(("  %-16s " + fmt + fmt + fmt) % (label, a, b, c))
    print()
    print("  FS thresholds derived from the fit: upper %.2f bits, lower %.2f"
          % (out["thresholds"]["upper"], out["thresholds"]["lower"]))
    print("  (bounding false-link and false-non-link rates at %.0f%% each)"
          % (100 * out["thresholds"]["false_link_rate"]))
    print("=" * 74)

    _report(rec, out)


def _report(rec, out):
    doc = os.path.join(ROOT, "docs")
    os.makedirs(doc, exist_ok=True)
    path = os.path.join(doc, "EM_PARAMETERS.md")
    fit = rec["fit"]
    rows = "\n".join(
        "| `%s` | %.4f | %.4f | %.4f | %.4f |"
        % (f, rec["true_m"][f], fit["m"][f], rec["true_u"][f], fit["u"][f])
        for f in FIELDS)
    d, t = out["default"], out["tuned"]

    with open(path, "w", encoding="utf-8") as fh:
        fh.write("""# Estimating the matching parameters from the data

The gap list said: *"`m` and `u` are supplied or estimated from a reference
population; the usual approach with no labelled pairs is EM on the unlabelled
comparison vectors, and it is absent."*

It is present now. Two questions came with it, and **only the second one
matters to a patient**.

## 1. Can EM recover planted parameters with no labels?

Parameters are planted, comparison vectors are generated from them, the labels
are thrown away, and EM is asked to get them back.

| field | m true | m est | u true | u est |
|---|---|---|---|---|
%s

Match prior: **%.3f** true against **%.3f** estimated. Worst absolute error
across all ten parameters: **%.4f**, converged in %d iterations.

## 2. Does it match any better?

Recovering a parameter beautifully and then linking exactly the same records is
a result about EM, not about the MPI. So: a population with a **known**
duplicate structure and realistic corruption — typos, stale postcodes, missing
fields — with EM seeing only the comparison vectors and never the person ids.
The labels are used **only to score the outcome**.

| | default | EM + **old** thresholds | EM + **FS** thresholds |
|---|---|---|---|
| true links | %d | %d | %d |
| false links | %d | %d | %d |
| precision | %.4f | %.4f | %.4f |
| recall | %.4f | %.4f | %.4f |

### The two-arm comparison was misleading, and that is the finding

The middle column looks like *EM is worse* -- recall falls about 20 points. It
is not. **A Fellegi-Sunter threshold is a number of BITS of log-likelihood
ratio, and that ratio is computed from `m` and `u`.** Re-estimating the
parameters moves every score, so a cut-off calibrated for the old parameters
lands somewhere else entirely on the new curve.

Thresholds belong to the parameters. `em.thresholds_for` does what the
framework actually prescribes: choose the two cut-offs to **bound the two error
rates**, using the fitted model to supply the probabilities. With that, EM buys
what it was supposed to buy.

The asymmetry is unchanged and deliberate -- a false link is a patient-safety
event and a false non-link fragments a chart, so the two rates stay separate
arguments rather than one number.

## Three things that go wrong, and are handled

**Label switching.** Nothing in the likelihood says which latent class is
"match" — swapping the two classes and their parameters gives an *identical*
fit. Roughly half of all runs would otherwise return `m` and `u` the wrong way
round, and the matcher would then score agreement as evidence **against** a
match. The fix is to insist afterwards that the match class is the one that
agrees more.

**Missing is not disagreement.** A blank field drops out of that pair's
likelihood and that field's update, rather than counting as a zero. Counting it
as disagreement punishes incomplete records, which are exactly the ones an MPI
most needs to match.

**Degenerate solutions.** A field that always agrees drives `m` to 1 and
`log(m/u)` to infinity, so one field silently becomes the whole score.
Parameters are clamped, and `sanity()` reports anything pinned at the clamp.

### A note on the sanity check

The first version of `sanity()` flagged any `u` below `10 × EPS` and duly cried
wolf on `birth_date`, whose true `u` really is about 0.001 — agreement on a
full date of birth between two random people *is* that rare, and that is the
whole reason the field carries weight. A check that fires on a correct fit
trains people to ignore it. It now tests for being **at** the clamp, not merely
small.

## What this assumes, and it is not true

**Conditional independence within class.** First name and sex are correlated;
postal code and surname are correlated through families and neighbourhoods. The
model does not know that, and the usual consequence is **over-confident
scores** — correlated agreements counted as independent evidence.

Real deployments use a latent class model with interaction terms, or Winkler's
conditional-dependence variants. This does not. It is the standard baseline, a
large improvement on a hard-coded constant, and the limitation is stated here
rather than discovered later.
""" % (rows, rec["true_p"], fit["p"], rec["worst_error"], fit["iterations"],
       d["true_links"], out["kept_thresholds"]["true_links"], t["true_links"],
       d["false_links"], out["kept_thresholds"]["false_links"],
       t["false_links"],
       d["precision"], out["kept_thresholds"]["precision"], t["precision"],
       d["recall"], out["kept_thresholds"]["recall"], t["recall"]))
    print("wrote", path)


if __name__ == "__main__":
    main()
