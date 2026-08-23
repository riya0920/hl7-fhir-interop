"""Probabilistic record matching -- the part an MPI actually does.

WHAT THE README CALLED THE ACTUAL HARD PROBLEM
-----------------------------------------------
"Merge has no probabilistic matching. A40 is applied when a source system tells
us to merge. Deciding *whether* two records are the same person -- the actual
hard problem, and where an MPI lives -- is not attempted."

THE FELLEGI-SUNTER MODEL, AND WHY IT IS NOT A SIMILARITY SCORE
---------------------------------------------------------------
The naive approach scores field similarity and thresholds it. That throws away
the only thing that makes matching tractable: HOW SURPRISING AN AGREEMENT IS.

Two records agreeing on surname "Smith" is weak evidence. Two agreeing on
"Oyelaran" is strong evidence, and the difference is not a property of the
comparison -- it is a property of the population. Fellegi-Sunter makes that
explicit with two probabilities per field:

    m = P(fields agree | the records ARE the same person)
        -- driven by data quality: typos, nicknames, transcription
    u = P(fields agree | the records are NOT the same person)
        -- driven by the population: how common the value is

and the weight of an agreement is log2(m/u), of a disagreement log2((1-m)/(1-u)).
Weights sum across fields into a log-likelihood ratio. A field with u near 1
(sex agrees half the time by chance) contributes almost nothing however well it
matches, which is correct and is exactly what a similarity score gets wrong.

FREQUENCY-BASED u IS THE PART WORTH HAVING
--------------------------------------------
`u` is computed PER VALUE where the data supports it, not per field. Agreeing on
a surname held by 4% of the population is worth about 4.6 bits; agreeing on one
held by 0.01% is worth about 13. Using a single field-level `u` averages those
together and systematically under-weights the rare agreements that actually
identify people.

THREE OUTCOMES, NOT TWO
------------------------
Fellegi-Sunter's real contribution is the middle band. Above the upper threshold
is an automatic link; below the lower one is an automatic non-link; BETWEEN THEM
IS CLERICAL REVIEW, and a system that collapses that band into a binary is
choosing which error to make silently.

In an MPI the two errors are not symmetric and not comparable:

    FALSE LINK      two patients' records merge. One person's allergies,
                    medications and history now appear on another's chart. This
                    is a patient-safety event and it is very hard to unpick --
                    `merge.unmerge()` exists precisely because it happens.
    FALSE NON-LINK  one person has two charts. Their history is fragmented and
                    a clinician may act on half of it.

Both are harmful; the first is worse and much harder to reverse. So the default
thresholds here are ASYMMETRIC, and the module refuses to auto-link in the grey
band rather than picking the more likely answer.

WHAT THIS IS NOT
----------------
No EM estimation of m and u from unlabelled data (the usual approach when no
training pairs exist), no blocking strategy beyond a simple key, no
transitive-closure handling of link chains, no household detection, no
name-standardisation dictionary, no phonetic encoding beyond a simple one, and
no active-learning loop from clerical decisions. Real MPIs (Initiate, NextGate)
are largely those parts.
"""

from __future__ import annotations

import math
import re
from collections import Counter

# Defaults. m is a data-quality claim; u is a population claim, and only u is
# estimated from data here.
DEFAULT_M = {"last_name": 0.92, "first_name": 0.88, "birth_date": 0.95,
             "sex": 0.98, "postal_code": 0.85, "ssn_last4": 0.90}
DEFAULT_U = {"last_name": 0.01, "first_name": 0.02, "birth_date": 0.0003,
             "sex": 0.50, "postal_code": 0.01, "ssn_last4": 0.0001}

# ASYMMETRIC BY DESIGN. A false link is a patient-safety event; a false
# non-link fragments a chart. Both are harmful, the first is worse and much
# harder to reverse, so the bar for an automatic link sits well above the bar
# for an automatic non-link and the gap between them goes to a human.
UPPER_THRESHOLD = 12.0     # bits; auto-link above
LOWER_THRESHOLD = 2.0      # bits; auto-non-link below


def normalise(value):
    if value is None:
        return ""
    return re.sub(r"[^a-z0-9]", "", str(value).strip().lower())


def _agree(a, b):
    a, b = normalise(a), normalise(b)
    if not a or not b:
        return None                      # MISSING, not disagreement
    return a == b


def estimate_u(records, field):
    """P(agree | not a match), estimated per value from the population.

    For a field with value frequencies f_v, the chance two random records agree
    is sum(f_v^2) -- the Simpson index. Per VALUE it is simply f_v, which is
    what makes agreeing on a rare surname worth more than agreeing on a common
    one.

    Returned as a dict plus a fallback, because a value not seen in the
    reference population has no frequency and must not be treated as
    infinitely rare -- that would make a single typo the strongest evidence in
    the comparison.
    """
    values = [normalise(r.get(field)) for r in records]
    values = [v for v in values if v]
    if not values:
        return {}, DEFAULT_U.get(field, 0.01)
    counts = Counter(values)
    n = len(values)
    per_value = {v: c / n for v, c in counts.items()}
    overall = sum(p * p for p in per_value.values())
    return per_value, max(overall, 1e-6)


class Matcher:
    """Fellegi-Sunter scoring with frequency-based u."""

    def __init__(self, reference=None, m=None, u=None, fields=None,
                 upper=UPPER_THRESHOLD, lower=LOWER_THRESHOLD):
        self.fields = fields or list(DEFAULT_M)
        self.m = dict(DEFAULT_M, **(m or {}))
        self.u = dict(DEFAULT_U, **(u or {}))
        self.upper, self.lower = upper, lower
        self.freq = {}
        if reference:
            for f in self.fields:
                self.freq[f] = estimate_u(reference, f)

    def _u_for(self, field, value):
        if field not in self.freq:
            return self.u.get(field, 0.01)
        per_value, fallback = self.freq[field]
        v = normalise(value)
        # An unseen value is NOT infinitely rare. Treating it that way would
        # make a single typo the strongest evidence in the comparison.
        return per_value.get(v, fallback)

    def score(self, a, b):
        """Log-likelihood ratio in bits, with the per-field contributions."""
        total, detail = 0.0, []
        for f in self.fields:
            agreed = _agree(a.get(f), b.get(f))
            m = self.m.get(f, 0.9)
            if agreed is None:
                # MISSING CONTRIBUTES ZERO, not a disagreement penalty. A blank
                # field is an absence of evidence; scoring it as disagreement
                # punishes incomplete records, which are exactly the ones an
                # MPI most needs to match.
                detail.append({"field": f, "outcome": "missing", "weight": 0.0})
                continue
            u = self._u_for(f, a.get(f))
            u = min(max(u, 1e-6), 0.999999)
            if agreed:
                w = math.log2(m / u)
                detail.append({"field": f, "outcome": "agree", "weight": w,
                               "u": u})
            else:
                w = math.log2((1 - m) / (1 - u))
                detail.append({"field": f, "outcome": "disagree", "weight": w})
            total += w
        return {"score": total, "fields": detail}

    def classify(self, a, b):
        s = self.score(a, b)
        v = s["score"]
        if v >= self.upper:
            decision, why = "link", (
                f"score {v:.1f} bits is at or above the auto-link threshold "
                f"of {self.upper}")
        elif v <= self.lower:
            decision, why = "non-link", (
                f"score {v:.1f} bits is at or below the auto-non-link "
                f"threshold of {self.lower}")
        else:
            decision, why = "clerical-review", (
                f"score {v:.1f} bits falls in the grey band "
                f"({self.lower}, {self.upper}). REFUSED rather than resolved: "
                f"a false link merges two patients' charts, which is a "
                f"patient-safety event and hard to unpick, and a system that "
                f"collapses this band into a binary is choosing which error "
                f"to make silently.")
        return {**s, "decision": decision, "why": why,
                "upper": self.upper, "lower": self.lower}

    def blocks(self, records, key=None):
        """Group records so only plausible pairs are compared.

        Without blocking this is O(n^2) -- a million records is 5x10^11
        comparisons. The default key is (first initial of surname, birth year),
        which is cheap and has an obvious failure: A RECORD WITH A TYPO IN
        EITHER FIELD LANDS IN THE WRONG BLOCK AND IS NEVER COMPARED. Blocking
        recall is the ceiling on matching recall, and no scoring improvement can
        recover a pair the blocking never proposed. Real MPIs run several
        independent blocking passes for exactly this reason; this runs one.
        """
        key = key or (lambda r: (normalise(r.get("last_name"))[:1],
                                 str(r.get("birth_date") or "")[:4]))
        out = {}
        for r in records:
            out.setdefault(key(r), []).append(r)
        return out

    def candidate_pairs(self, records, key=None):
        pairs = []
        for _k, group in self.blocks(records, key).items():
            for i in range(len(group)):
                for j in range(i + 1, len(group)):
                    pairs.append((group[i], group[j]))
        return pairs


def review_queue(matcher, records, key=None):
    """Everything the matcher refused to decide, worst-first.

    The output an MPI actually produces. A matcher that returns only its links
    hides its uncertainty; the queue is where the uncertainty is visible and
    where a human is the control.
    """
    rows = []
    for a, b in matcher.candidate_pairs(records, key):
        r = matcher.classify(a, b)
        if r["decision"] == "clerical-review":
            rows.append({"a": a.get("id"), "b": b.get("id"),
                         "score": r["score"], "why": r["why"],
                         "fields": r["fields"]})
    return sorted(rows, key=lambda x: -x["score"])
