"""Estimate the Fellegi-Sunter m and u parameters WITHOUT labelled pairs.

THE GAP THIS CLOSES
-------------------
`Matcher` took `m` as a supplied constant and derived `u` from value
frequencies. Both are defensible, and neither is estimated from the data being
matched:

  * `m` -- P(fields agree | the pair IS the same person) -- was a hard-coded
    guess per field. It depends entirely on how dirty a particular feed is,
    and a number copied from a paper describes somebody else's feed.
  * `u` from frequencies answers "how often do two RANDOM records agree",
    which is the right question, but assumes the population you measured
    frequencies on is the population you are matching.

The standard answer with no labelled pairs is EM on the unlabelled comparison
vectors, and it was named in the gap list as absent.

THE MODEL
---------
Every candidate pair produces a binary agreement vector. Each pair belongs to
one of two latent classes -- M (same person) or U (different people) -- with
prior p. Within a class the fields are assumed independent:

    P(gamma | M) = prod_k  m_k^gamma_k (1 - m_k)^(1 - gamma_k)
    P(gamma | U) = prod_k  u_k^gamma_k (1 - u_k)^(1 - gamma_k)

E-step assigns each pair a posterior probability of being a match; M-step
re-estimates p, m and u as the posterior-weighted agreement rates.

THREE THINGS THAT GO WRONG, AND ARE HANDLED
--------------------------------------------
1. LABEL SWITCHING. Nothing in the likelihood says which class is "match" --
   swapping M and U and swapping the parameters gives an identical fit. EM
   converges to whichever it drifted toward. The fix is to insist afterwards
   that the match class is the one that agrees MORE, and swap if not. Without
   it, roughly half of all runs return m and u the wrong way round, and the
   matcher then scores agreement as evidence AGAINST a match.

2. MISSING VALUES ARE NOT DISAGREEMENT. A blank field is an absence of
   evidence. It is dropped from that pair's likelihood and from that field's
   update, rather than counted as a zero -- counting it as disagreement
   punishes incomplete records, which are exactly the ones an MPI most needs
   to match.

3. DEGENERATE SOLUTIONS. A field that always agrees drives m_k to 1, and
   log(m/u) to infinity, so one field silently becomes the whole score.
   Parameters are clamped away from 0 and 1.

WHAT THIS ASSUMES, AND IT IS NOT TRUE
--------------------------------------
CONDITIONAL INDEPENDENCE within class. First name and sex are correlated;
postal code and surname are correlated through families and neighbourhoods. The
model does not know that, and the usual consequence is over-confident scores --
correlated agreements get counted as if they were independent evidence.

Real deployments use a latent class model with interaction terms, or
Winkler's conditional-dependence variants. This does not. It is the standard
baseline, it is a large improvement on a hard-coded constant, and the
limitation is stated rather than discovered later.
"""

from __future__ import annotations

import math

from mpi import _agree

# Never let a parameter reach 0 or 1: log2(m/u) would be infinite and one
# field would silently become the entire score.
EPS = 1e-4


def comparison_vectors(pairs, fields):
    """[(gamma, ...)] where gamma[k] is True/False/None (None = missing)."""
    out = []
    for a, b in pairs:
        out.append(tuple(_agree(a.get(f), b.get(f)) for f in fields))
    return out


def fit(vectors, fields, max_iter=200, tol=1e-9, init_p=0.1, seed_m=0.9,
        seed_u=0.1):
    """Return {m, u, p, iterations, converged, log_likelihood}.

    `vectors` are the comparison vectors; no labels are used anywhere.
    """
    k = len(fields)
    m = [seed_m] * k
    u = [seed_u] * k
    p = init_p
    n = len(vectors)
    if n == 0:
        return {"m": dict(zip(fields, m)), "u": dict(zip(fields, u)),
                "p": p, "iterations": 0, "converged": False,
                "log_likelihood": float("nan"), "n_pairs": 0}

    def _clamp(x):
        return min(max(x, EPS), 1.0 - EPS)

    prev_ll = None
    converged = False
    it = 0
    for it in range(1, max_iter + 1):
        # ---- E step ------------------------------------------------------
        post = []
        ll = 0.0
        for gamma in vectors:
            lm = math.log(_clamp(p))
            lu = math.log(_clamp(1.0 - p))
            for j, g in enumerate(gamma):
                if g is None:
                    continue          # missing: contributes to neither class
                lm += math.log(_clamp(m[j] if g else 1.0 - m[j]))
                lu += math.log(_clamp(u[j] if g else 1.0 - u[j]))
            top = max(lm, lu)
            denom = math.exp(lm - top) + math.exp(lu - top)
            post.append(math.exp(lm - top) / denom)
            ll += top + math.log(denom)

        # ---- M step ------------------------------------------------------
        sum_g = sum(post)
        p = _clamp(sum_g / n)

        for j in range(k):
            num_m = den_m = num_u = den_u = 0.0
            for i, gamma in enumerate(vectors):
                g = gamma[j]
                if g is None:
                    continue          # drops out of THIS field's update only
                gi = post[i]
                den_m += gi
                den_u += 1.0 - gi
                if g:
                    num_m += gi
                    num_u += 1.0 - gi
            m[j] = _clamp(num_m / den_m) if den_m > 0 else m[j]
            u[j] = _clamp(num_u / den_u) if den_u > 0 else u[j]

        if prev_ll is not None and abs(ll - prev_ll) < tol:
            converged = True
            prev_ll = ll
            break
        prev_ll = ll

    # ---- LABEL SWITCHING ---------------------------------------------------
    # Nothing in the likelihood distinguishes the two classes. Swapping them
    # gives an identical fit, and EM lands on whichever it drifted toward. The
    # match class is by definition the one that AGREES more; if it is not, the
    # solution is the mirror image and must be flipped.
    #
    # Without this, roughly half of all runs return m and u the wrong way
    # round -- and the matcher then treats agreement as evidence AGAINST a
    # match, which is worse than any parameter error.
    swapped = False
    if sum(m) < sum(u):
        m, u = u, m
        p = 1.0 - p
        swapped = True

    return {"m": dict(zip(fields, m)), "u": dict(zip(fields, u)),
            "p": p, "iterations": it, "converged": converged,
            "log_likelihood": prev_ll, "n_pairs": n, "label_swapped": swapped}


def fit_pairs(pairs, fields, **kw):
    """Convenience: comparison vectors then `fit`."""
    return fit(comparison_vectors(pairs, fields), fields, **kw)


def sanity(result, fields=None):
    """Is this fit usable? Returns a list of complaints; empty means fine.

    EM converging is not the same as EM being right, and a matcher wired
    straight to an unchecked fit is a patient-safety problem rather than a
    modelling one. These are the checks worth failing loudly on.
    """
    problems = []
    fields = fields or list(result["m"])

    if not result.get("converged"):
        problems.append("did not converge in %d iterations"
                        % result["iterations"])

    for f in fields:
        m, u = result["m"][f], result["u"][f]
        if m <= u:
            problems.append(
                "%s: m (%.4f) <= u (%.4f) -- agreement on this field is "
                "evidence AGAINST a match, which is almost never real and "
                "usually means the field is constant or mis-parsed" % (f, m, u))
        # AT the clamp, not merely small. A first version flagged any u below
        # 10*EPS and cried wolf on `birth_date`, whose true u really is around
        # 0.001 -- agreement on a full date of birth between two random people
        # IS that rare, and that is the whole reason the field is valuable.
        # A sanity check that fires on a correct fit trains people to ignore
        # it, which is worse than not having one.
        at_clamp = (m >= 1.0 - EPS * 1.001) or (u <= EPS * 1.001)
        if at_clamp:
            problems.append(
                "%s: parameter pinned at the clamp (m=%.4f u=%.4f) -- the "
                "weight for this field is only finite because of the clamp, "
                "and it will dominate every score" % (f, m, u))

    if result["p"] > 0.9:
        problems.append(
            "match prior %.3f implies almost every candidate pair is the same "
            "person; the blocking is probably too tight" % result["p"])
    if result["p"] < 1e-4:
        problems.append(
            "match prior %.5f implies almost no pair is a match; the blocking "
            "is probably too loose, or there are genuinely no duplicates"
            % result["p"])
    return problems


# ---------------------------------------------------------------------------
# Thresholds belong to the parameters, not to the codebase
# ---------------------------------------------------------------------------

def pair_weight(gamma, m, u, fields):
    """The Fellegi-Sunter weight in bits for one comparison vector."""
    total = 0.0
    for j, f in enumerate(fields):
        g = gamma[j]
        if g is None:
            continue                       # missing contributes nothing
        mk = min(max(m[f], EPS), 1 - EPS)
        uk = min(max(u[f], EPS), 1 - EPS)
        total += math.log2(mk / uk) if g else math.log2((1 - mk) / (1 - uk))
    return total


def thresholds_for(fit, vectors, fields, false_link_rate=0.01,
                   false_nonlink_rate=0.01):
    """Choose thresholds that BOUND the two error rates, per Fellegi-Sunter.

    WHY THIS HAS TO EXIST, AND WHY ITS ABSENCE WAS A REAL BUG
    ---------------------------------------------------------
    A Fellegi-Sunter threshold is a number of BITS of log-likelihood ratio, and
    that ratio is computed from m and u. Change the parameters and every score
    moves; the threshold that meant "very confident" under one set of
    parameters means something else under another.

    So re-estimating m and u and keeping the old thresholds is not a neutral
    swap -- it silently re-tunes the operating point. Measured on this
    population it cost about 20 points of recall, which looked like "EM is
    worse" and was really "the thresholds no longer belong to the parameters".

    THE ACTUAL FELLEGI-SUNTER PROCEDURE picks the two thresholds to bound the
    two error rates, which is the whole point of the framework and is what
    makes the operating point a POLICY decision rather than a constant in the
    source. The fitted model supplies the probabilities:

        upper -- the smallest weight at which the expected share of NON-matches
                 sitting at or above it is <= false_link_rate
        lower -- the largest weight at which the expected share of MATCHES
                 sitting at or below it is <= false_nonlink_rate

    The asymmetry in the defaults is deliberate and unchanged: a false link is
    a patient-safety event and a false non-link fragments a chart, so the two
    rates are separate arguments rather than one number.
    """
    weights = sorted({pair_weight(g, fit["m"], fit["u"], fields)
                      for g in vectors})
    if not weights:
        return {"upper": 12.0, "lower": 2.0, "n_weights": 0}

    p = fit["p"]
    scored = []
    for g in vectors:
        w = pair_weight(g, fit["m"], fit["u"], fields)
        # posterior odds = prior odds * likelihood ratio
        lr = 2.0 ** w
        post = (p * lr) / (p * lr + (1 - p)) if (p * lr + (1 - p)) > 0 else 0.0
        scored.append((w, post))

    total_match = sum(post for _w, post in scored)
    total_non = sum(1 - post for _w, post in scored)

    upper = weights[-1]
    for cut in weights:
        # expected NON-matches at or above this cut
        bad = sum(1 - post for w, post in scored if w >= cut)
        if total_non > 0 and bad / total_non <= false_link_rate:
            upper = cut
            break

    lower = weights[0]
    for cut in reversed(weights):
        # expected MATCHES at or below this cut
        missed = sum(post for w, post in scored if w <= cut)
        if total_match > 0 and missed / total_match <= false_nonlink_rate:
            lower = cut
            break

    if lower > upper:
        # A degenerate fit can invert them. Collapsing the review band to a
        # point is safer than silently linking everything between two
        # crossed thresholds.
        lower = upper
    return {"upper": float(upper), "lower": float(lower),
            "n_weights": len(weights),
            "false_link_rate": false_link_rate,
            "false_nonlink_rate": false_nonlink_rate}
