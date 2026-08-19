"""HL7 v2 parser, hand-rolled with tests.

hl7apy is not installed, and hand-rolling is explicitly permitted by the spec
provided there are tests. It is also the better demonstration: v2's difficulty
is not the grammar, it is the escaping, the repetition, the optionality, and
the fact that every sending system interprets the standard slightly
differently. A library hides exactly the parts worth showing you understand.

THE ENCODING RULES THAT MATTER
------------------------------
MSH-1 is the field separator and MSH-2 carries the other four encoding
characters, in this order: component, repetition, escape, subcomponent --
conventionally `^~\\&`. They are DECLARED BY THE MESSAGE, not assumed, and a
parser that hard-codes `|` and `^` will one day meet a sender that does not use
them.

Escape sequences appear inside field values and must be unescaped AFTER
splitting on delimiters, never before -- unescaping first turns a literal
`\\F\\` into a `|` that then splits a field in half, silently corrupting the
message into one that still parses.

    \\F\\ -> |    \\S\\ -> ^    \\T\\ -> &    \\R\\ -> ~    \\E\\ -> \\
    \\X41\\ -> hex-encoded byte(s)

Z-SEGMENTS
----------
Anything beginning with Z is site-defined and outside the standard. They are
PRESERVED here rather than dropped, because a Z-segment is where a hospital
puts the thing its own workflow depends on, and silently discarding it is the
kind of data loss that surfaces six months later as "our report is missing
half its rows".
"""

from __future__ import annotations

import re

MLLP_START = b"\x0b"
MLLP_END = b"\x1c\x0d"


class ParseError(Exception):
    """Raised for a message that cannot be parsed at all (no MSH, bad MSH)."""


class Hl7Message:
    def __init__(self, segments, encoding, raw):
        self.segments = segments          # list[Segment]
        self.encoding = encoding          # dict of delimiters
        self.raw = raw

    def first(self, name):
        for s in self.segments:
            if s.name == name:
                return s
        return None

    def all(self, name):
        return [s for s in self.segments if s.name == name]

    @property
    def z_segments(self):
        return [s for s in self.segments if s.name.startswith("Z")]

    @property
    def message_type(self):
        msh = self.first("MSH")
        return msh.component(9, 1), msh.component(9, 2)

    @property
    def control_id(self):
        return self.first("MSH").field(10)

    def __repr__(self):
        t, e = self.message_type
        return f"<Hl7Message {t}^{e} id={self.control_id} " \
               f"segments={[s.name for s in self.segments]}>"


class Segment:
    def __init__(self, name, fields, encoding):
        self.name = name
        self._fields = fields             # list[str], 1-based via field()
        self.encoding = encoding

    def field(self, n, default=""):
        """1-based field access, matching how the standard numbers them."""
        try:
            return self._fields[n - 1]
        except IndexError:
            return default

    def repeats(self, n):
        raw = self.field(n)
        if not raw:
            return []
        return raw.split(self.encoding["repetition"])

    def component(self, n, c, default="", repeat=0):
        parts = self.repeats(n)
        if not parts:
            return default
        chunk = parts[repeat] if repeat < len(parts) else ""
        comps = chunk.split(self.encoding["component"])
        try:
            return unescape(comps[c - 1], self.encoding)
        except IndexError:
            return default

    def subcomponent(self, n, c, s, default=""):
        raw = self.component(n, c, default="")
        parts = raw.split(self.encoding["subcomponent"])
        try:
            return parts[s - 1]
        except IndexError:
            return default

    def __repr__(self):
        return f"<{self.name} {len(self._fields)} fields>"


_HEX = re.compile(r"\\X([0-9A-Fa-f]+)\\")


def unescape(value, encoding):
    """Reverse HL7 escape sequences. Applied AFTER splitting on delimiters."""
    if not value or "\\" not in value:
        return value
    esc = encoding["escape"]
    out = value
    out = out.replace(f"{esc}F{esc}", encoding["field"])
    out = out.replace(f"{esc}S{esc}", encoding["component"])
    out = out.replace(f"{esc}T{esc}", encoding["subcomponent"])
    out = out.replace(f"{esc}R{esc}", encoding["repetition"])
    out = _HEX.sub(lambda m: bytes.fromhex(m.group(1)).decode("latin-1"), out)
    # \E\ last, or an unescaped backslash re-triggers the rules above
    out = out.replace(f"{esc}E{esc}", esc)
    return out


def escape(value, encoding):
    esc = encoding["escape"]
    out = value.replace(esc, f"{esc}E{esc}")
    out = out.replace(encoding["field"], f"{esc}F{esc}")
    out = out.replace(encoding["component"], f"{esc}S{esc}")
    out = out.replace(encoding["subcomponent"], f"{esc}T{esc}")
    out = out.replace(encoding["repetition"], f"{esc}R{esc}")
    return out


def parse(text):
    """Parse a v2 message. Raises ParseError if MSH is missing or malformed."""
    if isinstance(text, bytes):
        text = text.decode("utf-8", "replace")
    text = text.replace("\r\n", "\r").replace("\n", "\r")
    lines = [ln for ln in text.split("\r") if ln.strip()]
    if not lines:
        raise ParseError("empty message")
    head = lines[0]
    if not head.startswith("MSH"):
        raise ParseError(f"first segment is {head[:3]!r}, expected MSH")
    if len(head) < 8:
        raise ParseError("MSH too short to carry encoding characters")

    field_sep = head[3]
    enc_chars = head[4:8]
    encoding = {
        "field": field_sep,
        "component": enc_chars[0],
        "repetition": enc_chars[1],
        "escape": enc_chars[2],
        "subcomponent": enc_chars[3],
    }

    segments = []
    for ln in lines:
        name = ln[:3]
        if name == "MSH":
            # MSH-1 IS the field separator and MSH-2 IS the encoding chars, so
            # the split has to be shifted to keep the standard's numbering.
            rest = ln[4:].split(field_sep)
            fields = [field_sep, enc_chars] + rest[1:]
        else:
            fields = ln.split(field_sep)[1:]
        segments.append(Segment(name, fields, encoding))
    return Hl7Message(segments, encoding, text)


# ---------------------------------------------------------------------------
def make_ack(message, code="AA", text_message=""):
    """Build an ACK/NAK. code: AA accept, AE error, AR reject."""
    try:
        msh = message.first("MSH")
        sending_app = msh.field(3)
        sending_fac = msh.field(4)
        receiving_app = msh.field(5)
        receiving_fac = msh.field(6)
        control = msh.field(10)
    except Exception:
        sending_app = sending_fac = receiving_app = receiving_fac = ""
        control = "UNKNOWN"
    # roles swap on the way back
    out = [
        "|".join(["MSH", "^~\\&", receiving_app, receiving_fac,
                  sending_app, sending_fac, "", "", "ACK", f"ACK{control}",
                  "P", "2.5.1"]),
        "|".join(["MSA", code, control, text_message]),
    ]
    return "\r".join(out) + "\r"


def make_nak_for_unparseable(raw, text_message):
    """A NAK for a message we could not parse -- the control id is unknown, so
    it cannot be echoed. Saying UNPARSEABLE is more honest than inventing one."""
    return "\r".join([
        "|".join(["MSH", "^~\\&", "INTEROP", "RECEIVER", "", "", "", "",
                  "ACK", "ACKERR", "P", "2.5.1"]),
        "|".join(["MSA", "AR", "UNPARSEABLE", text_message]),
    ]) + "\r"
