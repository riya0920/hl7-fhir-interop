"""Generate FHIR resource narrative -- the human-readable half of a resource.

WHY dom-6 EXISTS AND IS NOT BUREAUCRACY
----------------------------------------
Every FHIR DomainResource carries an optional `text` element: XHTML meant for a
human. The `dom-6` invariant recommends one, and the official validator raised
it 34 times against this project's output.

It is easy to dismiss as a formatting rule. It is not. The narrative is the
part a clinician can actually READ when the structured data is unfamiliar,
partially mapped, or from a system whose extensions the receiver does not
understand. In a v2-to-FHIR bridge that is the normal case, not the edge case:
a receiver that cannot interpret a Z-segment extension can still read the
sentence that says what was in it.

THE RULE THAT MATTERS: NARRATIVE MUST NOT SAY MORE THAN THE DATA
-----------------------------------------------------------------
The failure mode is a narrative that disagrees with the structured content --
it is the half a human reads, so when they disagree the human is wrong in a way
nobody can audit. `generated` status is an assertion that the text was derived
from the resource and adds nothing; honouring it means:

  * every sentence comes from a field that is actually present
  * a missing field produces NO sentence, rather than "unknown" -- inventing
    the word "unknown" is adding content
  * nothing is inferred, summarised or rounded

XHTML ESCAPING IS A SECURITY BOUNDARY, NOT A FORMATTING DETAIL
----------------------------------------------------------------
The narrative is XHTML and gets rendered. A patient name of
`<script>alert(1)</script>` -- or, far more likely, a name containing a literal
`&` or `<` from a v2 feed -- must not be able to break out of the text node.
Every value is escaped, and there is a test with a hostile name.
"""

from __future__ import annotations

import re

XHTML_NS = "http://www.w3.org/1999/xhtml"

_ESCAPES = (("&", "&amp;"), ("<", "&lt;"), (">", "&gt;"),
            ('"', "&quot;"), ("'", "&apos;"))


def escape(value):
    """XHTML-escape a value. `&` first, or the other escapes get re-escaped."""
    text = "" if value is None else str(value)
    for raw, esc in _ESCAPES:
        text = text.replace(raw, esc)
    return text


def _human_name(name):
    if not name:
        return None
    parts = []
    given = name.get("given") or []
    if given:
        parts.append(" ".join(str(g) for g in given))
    if name.get("family"):
        parts.append(str(name["family"]))
    return " ".join(parts) or None


def _coding_text(concept):
    """Prefer `text` -- it is what the SOURCE said. Fall back to a display."""
    if not concept:
        return None
    if concept.get("text"):
        return str(concept["text"])
    for coding in concept.get("coding") or []:
        if coding.get("display"):
            return str(coding["display"])
        if coding.get("code"):
            return str(coding["code"])
    return None


def _rows_for(resource):
    """(label, value) pairs, ONLY for fields that are present.

    A missing field yields no row. Emitting "unknown" would be adding content
    the resource does not contain, which is exactly what `generated` status
    promises not to do.
    """
    rtype = resource.get("resourceType")
    rows = []

    def add(label, value):
        if value not in (None, "", [], {}):
            rows.append((label, value))

    if rtype == "Patient":
        names = resource.get("name") or []
        add("Name", _human_name(names[0]) if names else None)
        add("Gender", resource.get("gender"))
        add("Date of birth", resource.get("birthDate"))
        for ident in (resource.get("identifier") or [])[:3]:
            label = _coding_text(ident.get("type")) or "Identifier"
            value = ident.get("value")
            if value:
                system = ident.get("system")
                add(label, "%s (%s)" % (value, system) if system else value)

    elif rtype == "Encounter":
        add("Status", resource.get("status"))
        klass = resource.get("class") or {}
        add("Class", klass.get("display") or klass.get("code"))
        types = resource.get("type") or []
        add("Type", _coding_text(types[0]) if types else None)
        period = resource.get("period") or {}
        add("Start", period.get("start"))
        add("End", period.get("end"))

    elif rtype == "Observation":
        add("Status", resource.get("status"))
        add("Code", _coding_text(resource.get("code")))
        quantity = resource.get("valueQuantity") or {}
        if quantity.get("value") is not None:
            unit = quantity.get("unit") or quantity.get("code") or ""
            add("Value", ("%s %s" % (quantity["value"], unit)).strip())
        add("Value", _coding_text(resource.get("valueCodeableConcept")))
        add("Value", resource.get("valueString"))
        add("Effective", resource.get("effectiveDateTime"))
        for interp in (resource.get("interpretation") or [])[:1]:
            add("Interpretation", _coding_text(interp))

    else:
        # Unknown type: say only what is universally true of a resource. A
        # guessed layout for a type this does not model would be a narrative
        # asserting a structure nobody checked.
        add("Status", resource.get("status"))

    return rows


def build(resource):
    """Return the resource with a `generated` narrative added.

    A copy is returned rather than mutating in place: a caller that keeps a
    reference to the original should not find it changed underneath.
    """
    rows = _rows_for(resource)
    rtype = escape(resource.get("resourceType") or "Resource")

    if not rows:
        # Nothing to say. `empty` is the honest status -- it means "there is
        # no narrative", where an empty `generated` div would claim a narrative
        # was derived and came out blank.
        div = ('<div xmlns="%s"><p>%s: no narrative content available.</p>'
               '</div>' % (XHTML_NS, rtype))
        text = {"status": "empty", "div": div}
    else:
        cells = "".join(
            "<tr><td>%s</td><td>%s</td></tr>" % (escape(label), escape(value))
            for label, value in rows)
        div = ('<div xmlns="%s"><p><b>%s</b></p><table>%s</table></div>'
               % (XHTML_NS, rtype, cells))
        text = {"status": "generated", "div": div}

    out = dict(resource)
    out["text"] = text
    return out


def add_to_all(resources):
    return [build(r) for r in resources]


def check(resource):
    """Does the narrative say anything the structured data does not?

    A cheap containment check, not a proof. It catches the realistic failure --
    somebody hand-editing a div, or a template drifting from the fields it
    claims to render -- rather than a determined inconsistency.
    """
    text = resource.get("text") or {}
    div = text.get("div") or ""
    problems = []

    if text.get("status") == "generated":
        for _label, value in _rows_for(resource):
            if escape(value) not in div:
                problems.append(
                    "narrative does not contain %r, which is in the "
                    "structured data" % value)

    # A bare < or > in the TEXT NODES means an unescaped value broke out of
    # its cell. Tags are stripped with a regex rather than by listing them: a
    # first version removed the literal "<div" and missed
    # `<div xmlns="...">`, so it reported an unescaped ">" on EVERY resource.
    # A check that fires on correct output is worse than no check -- the same
    # cry-wolf failure `em.sanity` had, made twice in one session.
    text_only = re.sub(r"<[^>]*>", "", div)
    for raw in ("<", ">"):
        if raw in text_only:
            problems.append(
                "unescaped %r survived into a narrative text node -- a value "
                "has broken out of its cell and the div will not parse as "
                "XHTML" % raw)
            break
    return problems
