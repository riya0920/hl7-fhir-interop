"""Multiple blocking passes, and what to do with a chain of links.

TWO GAPS, AND THEY ARE THE SAME GAP FROM OPPOSITE ENDS
--------------------------------------------------------
Blocking decides which pairs are ever COMPARED. Transitive closure decides
which comparisons are allowed to COMBINE. One bounds recall from below, the
other threatens precision from above, and an MPI that gets either wrong fails
in a way no amount of scoring fixes.

BLOCKING RECALL IS A CEILING NOTHING CAN LIFT
----------------------------------------------
The single default key is (first initial of surname, birth year). A typo in
either field puts the two records in different blocks, and they are then never
compared -- no scoring improvement can recover a pair that was never proposed.
`mpi.blocks` says so in its own docstring, and there is a test for it.

The fix is not a cleverer single key. Every key has a field it depends on, and
that field can be wrong. The fix is SEVERAL INDEPENDENT keys, chosen so that a
corruption which defeats one does not defeat the others:

  surname initial + birth year   defeated by a surname typo OR a wrong year
  soundex(surname) + sex         survives most surname typos, needs sex right
  birth date exactly             survives every name error, needs the date
  postcode + given initial       survives surname AND date errors

A pair is a candidate if ANY pass proposes it. That is a union, so recall only
goes up -- and the cost is more pairs to score, which is a compute problem
rather than a correctness one.

WHY NOT JUST ONE VERY LOOSE KEY? Because block size is quadratic. A key that
puts 10,000 records in one block proposes fifty million pairs from that block
alone. Several tight keys cover more corruption patterns at a fraction of the
cost, which is exactly why real MPIs run passes rather than one wide net.

TRANSITIVE CLOSURE: THE SUPER-PATIENT
--------------------------------------
If A links to B and B links to C, is A the same person as C?

Taking the closure blindly is how an MPI builds a "super-patient" -- one
identity that has swallowed a whole family, or a ward. Each individual link
looked reasonable; the chain did not. And the failure compounds, because the
merged record then matches even more things.

Refusing to close is also wrong: it leaves the same person as three records,
which is the problem an MPI exists to solve.

`connected_components` gives the naive closure. `safe_components` is the one to
use: it refuses to merge a component that shows the signatures of a chain that
has gone wrong --

  * TOO LARGE for the population. A cluster of nine records in a feed whose
    duplicate rate is 20% is not nine copies of one person.
  * INTERNALLY INCONSISTENT. If two records in the same component actively
    DISAGREE on a strong identifier -- different dates of birth, different
    sexes -- then whatever chain connected them passed through a bad link.
  * WEAKEST-LINK. A component held together by one barely-above-threshold
    edge is a component that one clerical decision away from splitting.

A refused component is not discarded. It goes to review as a unit, which is
the honest output: "these six records are probably not all the same person,
and a human needs to say where the chain breaks."
"""

from __future__ import annotations

from mpi import normalise


# ---------------------------------------------------------------------------
# blocking
# ---------------------------------------------------------------------------

def soundex(value):
    """Classic Soundex. Cheap phonetic key, and it is not a good one.

    It is included because it is what an MPI of this vintage would use, and
    because it demonstrably survives the typo class that defeats a literal
    surname key. Its weaknesses are real and worth naming: it is tuned for
    English surnames, it treats the first letter as sacred (so `Smith`/`Xmith`
    still diverge), and it collapses genuinely different names together.

    A production system uses Double Metaphone or a learned encoder. This is a
    pass in a union of passes, where a mediocre key still adds recall.
    """
    text = normalise(value).upper()
    if not text:
        return ""
    codes = {**dict.fromkeys("BFPV", "1"), **dict.fromkeys("CGJKQSXZ", "2"),
             **dict.fromkeys("DT", "3"), "L": "4",
             **dict.fromkeys("MN", "5"), "R": "6"}
    first = text[0]
    out = []
    prev = codes.get(first, "")
    for ch in text[1:]:
        code = codes.get(ch, "")
        if code and code != prev:
            out.append(code)
        if ch not in "HW":
            prev = code
    return (first + "".join(out) + "000")[:4]


def _k_surname_year(r):
    return ("sy", normalise(r.get("last_name"))[:1],
            str(r.get("birth_date") or "")[:4])


def _k_soundex_sex(r):
    return ("ss", soundex(r.get("last_name")), normalise(r.get("sex")))


def _k_birth_date(r):
    return ("bd", str(r.get("birth_date") or "")[:10])


def _k_postal_given(r):
    return ("pg", normalise(r.get("postal_code")),
            normalise(r.get("first_name"))[:1])


# Chosen so that a corruption defeating one pass does not defeat the others.
# Each entry names what it survives, because a pass whose failure mode nobody
# can state is a pass nobody can reason about.
PASSES = [
    (_k_surname_year, "surname initial + birth year -- the original; "
                      "defeated by a surname typo or a wrong year"),
    (_k_soundex_sex, "soundex(surname) + sex -- survives most surname typos"),
    (_k_birth_date, "exact birth date -- survives every name error"),
    (_k_postal_given, "postcode + given initial -- survives surname AND "
                      "date errors"),
]


def blocks_for(records, key):
    out = {}
    for r in records:
        k = key(r)
        # A key with an empty component is not a key. Records missing the
        # field would otherwise all land in one enormous block together and
        # be compared with each other for no reason.
        if isinstance(k, tuple) and any(part == "" for part in k[1:]):
            continue
        out.setdefault(k, []).append(r)
    return out


def candidate_pairs(records, passes=None, max_block=400):
    """Union of the pairs proposed by every pass. Returns (pairs, stats).

    `max_block` drops a block that has grown pathological. Block size is
    QUADRATIC in pair count, so one 10,000-record block proposes fifty million
    pairs on its own and will dominate the run while adding almost no recall --
    a block that large means the key has stopped discriminating. Dropping it is
    reported, never silent.
    """
    passes = passes or PASSES
    seen = set()
    pairs = []
    stats = []

    for key, description in passes:
        grouped = blocks_for(records, key)
        proposed = 0
        new = 0
        skipped = 0
        for _k, group in grouped.items():
            if len(group) > max_block:
                skipped += 1
                continue
            for i in range(len(group)):
                for j in range(i + 1, len(group)):
                    a, b = group[i], group[j]
                    pid = (a["id"], b["id"]) if a["id"] < b["id"] \
                        else (b["id"], a["id"])
                    proposed += 1
                    if pid not in seen:
                        seen.add(pid)
                        pairs.append((a, b))
                        new += 1
        stats.append({"pass": description, "blocks": len(grouped),
                      "proposed": proposed, "new_pairs": new,
                      "oversized_blocks_skipped": skipped})
    return pairs, stats


def blocking_recall(records, pairs, label="person"):
    """What fraction of true duplicate pairs did the blocking even PROPOSE?

    The number that bounds everything downstream. Reported separately from
    matching recall because they fail for different reasons and the fix for one
    does nothing for the other.
    """
    truth = {}
    for r in records:
        truth.setdefault(r[label], []).append(r["id"])
    true_pairs = set()
    for ids in truth.values():
        ids = sorted(ids)
        for i in range(len(ids)):
            for j in range(i + 1, len(ids)):
                true_pairs.add((ids[i], ids[j]))

    proposed = set()
    for a, b in pairs:
        proposed.add((a["id"], b["id"]) if a["id"] < b["id"]
                     else (b["id"], a["id"]))

    found = len(true_pairs & proposed)
    return {"true_pairs": len(true_pairs), "proposed_pairs": len(proposed),
            "found": found,
            "recall": found / len(true_pairs) if true_pairs else float("nan")}


# ---------------------------------------------------------------------------
# transitive closure
# ---------------------------------------------------------------------------

def connected_components(links):
    """Naive closure: [(a, b), ...] -> [set(ids), ...].

    This is what taking the closure blindly gives you, and it is provided so
    the difference from `safe_components` is visible rather than asserted.
    """
    parent = {}

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb

    for a, b in links:
        union(a, b)

    groups = {}
    for node in parent:
        groups.setdefault(find(node), set()).add(node)
    return list(groups.values())


STRONG_FIELDS = ("birth_date", "sex")


def _disagrees(a, b, fields=STRONG_FIELDS):
    """Do two records actively contradict on a strong identifier?

    ACTIVELY -- a missing value is not a contradiction. Treating absence as
    disagreement would split exactly the sparse records an MPI most needs to
    join.
    """
    for f in fields:
        va, vb = normalise(a.get(f)), normalise(b.get(f))
        if va and vb and va != vb:
            return f
    return None


def safe_components(links, records, max_size=4, min_edge_weight=None,
                    strong_fields=STRONG_FIELDS):
    """Closure that refuses to build a super-patient.

    `links` may be (a, b) or (a, b, weight). Returns
    {"merge": [...], "review": [...]} where each entry carries the reason.

    A refused component is NOT discarded -- it goes to review as a UNIT, which
    is the honest output: "these six records are probably not all one person,
    and a human needs to say where the chain breaks."
    """
    by_id = {r["id"]: r for r in records}
    edges = []
    for link in links:
        if len(link) == 3:
            edges.append((link[0], link[1], link[2]))
        else:
            edges.append((link[0], link[1], None))

    components = connected_components([(a, b) for a, b, _w in edges])

    merge, review = [], []
    for comp in components:
        if len(comp) < 2:
            continue
        reasons = []

        if len(comp) > max_size:
            reasons.append(
                "component of %d records exceeds the plausible number of "
                "duplicates for one person (max_size=%d); a chain this long "
                "has usually passed through a bad link"
                % (len(comp), max_size))

        # internal contradiction anywhere in the component
        ids = sorted(comp)
        for i in range(len(ids)):
            for j in range(i + 1, len(ids)):
                ra, rb = by_id.get(ids[i]), by_id.get(ids[j])
                if ra is None or rb is None:
                    continue
                field = _disagrees(ra, rb, strong_fields)
                if field:
                    reasons.append(
                        "%s and %s disagree on %s -- whatever chain connected "
                        "them passed through a link that should not have been "
                        "made" % (ids[i], ids[j], field))
                    break
            if reasons and reasons[-1].startswith(ids[i]):
                break

        if min_edge_weight is not None:
            inside = [w for a, b, w in edges
                      if w is not None and a in comp and b in comp]
            if inside and min(inside) < min_edge_weight:
                reasons.append(
                    "held together by an edge of %.2f bits, below the "
                    "%.2f required -- one clerical decision from splitting"
                    % (min(inside), min_edge_weight))

        entry = {"ids": sorted(comp), "size": len(comp), "reasons": reasons}
        (review if reasons else merge).append(entry)

    return {"merge": merge, "review": review}
