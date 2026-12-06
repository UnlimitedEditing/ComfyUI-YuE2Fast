"""Turn ABC notation typed or pasted into a chat prompt into text YuE2 can use as a score."""
import re

# Chat frontends may flatten newlines, so these two stand in for them: a literal backslash-n and "@@"
# (ABC never uses "@@"). Real newlines pass through untouched.
NEWLINE_MARKERS = ("\\n", "@@")

_FENCE = re.compile(r"```[A-Za-z0-9_-]*[ \t]*\n?(.*?)```", re.S)
_FIELD_START = re.compile(r"[ \t]+(?=(?:[XTCMLQVPZNOR]|K|[wW]):)")
_KEY_LINE_END = re.compile(
    r"(?m)^(K:[ \t]*[A-G][#b]?(?:[ \t]*(?:major|minor|maj|min|mix|dor|phr|lyd|loc|ion|aeo|m)\b)?)[ \t]+(?=\S)")


def looks_like_abc(text):
    """False for a stray value (e.g. a number left in the slot): no bar line and no `X:`-style field."""
    return "|" in (text or "") or bool(re.search(r"(?:^|\s|@@|\\n)[A-Za-z]:", text or ""))


def _received(text):
    shown = text if len(text) <= 200 else text[:200] + "..."
    return f"received {len(text)} chars: {shown!r}"


def normalize_abc(text):
    """Return (abc, notes). Raises ValueError if the text can't be a score."""
    notes = []
    t = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    fence = _FENCE.search(t)
    if fence:
        t = fence.group(1).strip()
        notes.append("removed code fence")
    # Graydient's options parser splits on "/", so a slot value is cut at the first slash (M:7/8, L:1/8,
    # Q:1/4=132). ";" stands in for "/" (ABC doesn't use ";"). "$$" is accepted too, but Graydient cuts
    # slot values there as well, so it only helps other frontends.
    for slash in ("$$", ";"):
        if slash in t:
            t = t.replace(slash, "/")
            notes.append(f"slash marker {slash!r}")
    for marker in NEWLINE_MARKERS:
        if marker in t:
            t = t.replace(marker, "\n")
            notes.append(f"newline marker {marker!r}")
    if "\n" not in t and re.search(r"(?:^|\s)K:", t):
        # Fully flattened: header and lyric fields each start a line, and the key ends the header line.
        # Body line breaks and "%" comments can't be recovered -- send real newlines when possible.
        t = _FIELD_START.sub("\n", t)
        t = _KEY_LINE_END.sub(r"\1\n", t)
        notes.append("rebuilt line breaks from flattened text")
    t = "\n".join(line.strip() for line in t.split("\n")).strip()
    if not re.search(r"(?m)^K:", t):
        raise ValueError("abc_text needs a 'K:' key line (e.g. K:Am) before the music. This is the /slot2 text; "
                         "if it stops short, a '/' cut it off (write '/' as ';'). Leave /slot2 out to use an "
                         "attached score PNG. " + _received(text))
    if "|" not in t:
        raise ValueError("abc_text has no bar lines ('|') -- is it really ABC notation? " + _received(text))
    return t, notes


# ---- instrumental: silence the vocal voice of a native-dialect score --------------------------------
# Port of makeInstrumental() in docs/index.html (the Score Studio's "Instr" button): the `V: Vocal`
# voice becomes rests with the chord symbols kept at their onsets; the score's other voice is untouched.
_TOKEN = re.compile(r'"[^"]*"|\[[A-Za-z]:[^\]]*\]|[_^=]*[A-Ga-g][\',]*\d*-?|z\d*|Z\d*|\s+|.')
_MULTS = (48, 32, 24, 16, 12, 8, 6, 4, 3, 2, 1)
_VOCAL_SECTIONS = {"verse", "prechorus", "chorus", "postchorus", "bridge"}
_VOCAL_WORDS = re.compile(r"\b(?:vocals?|vocalists?|singers?|singing|choir|rapper|rap)\b", re.I)
_NEGATED = re.compile(r"\b(?:no|without|non)\b|instrumental", re.I)


def _rests(n):
    out = ""
    for m in _MULTS:
        while n >= m:
            out += "z" + ("" if m == 1 else str(m))
            n -= m
    return out


def _bar_units(meter, unit):
    num, den = (meter or "4/4").split("/")
    return float(num) / float(den) * float((unit or "1/8").split("/")[1])


def _token_dur(tok):
    m = re.search(r"(\d+)-?$", tok)
    return int(m.group(1)) if m else 1


def _instrumental_bar(bar, want):
    t = bar.strip()
    if not t or re.fullmatch(r"Z\d*", t):
        return bar
    pos, last, out, kept = 0, 0, "", []
    for tok in _TOKEN.findall(t):
        if tok.startswith('"'):
            kept.append((pos, tok))
        elif re.match(r"\[[A-Za-z]:", tok):
            kept.append((pos, tok))  # inline M:/K:/L: changes must survive
        elif re.match(r"[_^=]*[A-Ga-g]", tok) or tok.startswith("z"):
            pos += _token_dur(tok)
    if not any(tok.startswith('"') for _, tok in kept):
        return "Z" if not kept else "".join(tok for _, tok in kept) + "Z"
    for at, tok in kept:
        if at > last:
            out += _rests(at - last)
            last = at
        out += tok
    return out + _rests(max(0, int(round(want)) - last))


def make_instrumental(abc):
    """Return the score with its `V: Vocal` voice replaced by rests (chords kept) and vocal-type
    sections (verse/chorus/...) renamed `interlude`, as the Score Studio does per section."""
    lines = abc.replace("\r", "").split("\n")
    meter = unit = None
    voice = None
    out = []
    for line in lines:
        m = re.match(r"^M:\s*(\S+)", line)
        if m:
            meter = m.group(1)
        m = re.match(r"^L:\s*(\S+)", line)
        if m:
            unit = m.group(1)
        sec = re.match(r"^%\s*(.+?)\s*$", line)
        if sec:
            voice = None
            base = re.sub(r"\d+$", "", re.sub(r"[^a-z0-9]", "", sec.group(1).lower()))
            out.append("% interlude" if base in _VOCAL_SECTIONS else line)
            continue
        v = re.match(r"^V:\s*(\S+)", line)
        if v:
            voice = v.group(1)
            out.append(line)
            continue
        if voice != "Vocal" or re.match(r"^[A-Za-z]:", line):
            out.append(line)
            continue
        want = _bar_units(meter, unit)
        out.append("|".join(_instrumental_bar(bar, want) for bar in line.split("|")))
    return "\n".join(out)


def instrumental_style(style):
    """Drop comma-separated vocal descriptors (only when there are several) and say it plainly."""
    parts = [p.strip() for p in (style or "").split(",") if p.strip()]
    if len(parts) > 1:
        parts = [p for p in parts if _NEGATED.search(p) or not _VOCAL_WORDS.search(p)]
    lowered = " ".join(parts).lower()
    if "instrumental" not in lowered:
        parts.append("instrumental")
    if not re.search(r"\bno (?:lead )?vocals?\b", lowered):
        parts.append("no vocals")
    return ", ".join(parts)


# ---- vocals only: the mirror image of make_instrumental -----------------------------------------------
_CHORD = re.compile(r'"[^"]*"')
_INSTRUMENT_WORDS = re.compile(
    r"\b(?:piano|guitars?|drums?|bass|synths?|strings?|orchestra\w*|violins?|cellos?|horns?|brass|"
    r"percussion|beats?|keys|organ|pads?|backing|band|instrumental)\b", re.I)
_NO_INSTRUMENTS = re.compile(r"a cappella|acapella|no instruments?", re.I)


def _rest_bar(bar, want):
    t = bar.strip()
    if not t or re.fullmatch(r"Z\d*", t):
        return bar
    inline = "".join(re.findall(r"\[[A-Za-z]:[^\]]*\]", t))  # inline M:/K:/L: changes must survive
    return inline + _rests(max(1, int(round(want))))


def make_vocals_only(abc):
    """Return the score with every non-Vocal voice (the instrument voice) replaced by rests and the chord
    symbols removed from the `V: Vocal` voice, so the model plans a bare sung melody."""
    meter = unit = voice = None
    out = []
    for line in abc.replace("\r", "").split("\n"):
        m = re.match(r"^M:\s*(\S+)", line)
        if m:
            meter = m.group(1)
        m = re.match(r"^L:\s*(\S+)", line)
        if m:
            unit = m.group(1)
        if re.match(r"^%", line):
            voice = None
            out.append(line)
            continue
        v = re.match(r"^V:\s*(\S+)", line)
        if v:
            voice = v.group(1)
            out.append(line)
            continue
        if voice is None or re.match(r"^[A-Za-z]:", line):
            out.append(line)
        elif voice == "Vocal":
            out.append(_CHORD.sub("", line))
        else:
            want = _bar_units(meter, unit)
            out.append("|".join(_rest_bar(bar, want) for bar in line.split("|")))
    return "\n".join(out)


def vocals_only_style(style):
    """Drop instrument descriptors (only when several parts remain) and say a cappella plainly."""
    parts = [p.strip() for p in (style or "").split(",") if p.strip()]
    if len(parts) > 1:
        kept = [p for p in parts if not _INSTRUMENT_WORDS.search(p) or _NO_INSTRUMENTS.search(p)]
        parts = kept or parts[:1]
    lowered = " ".join(parts).lower()
    if not _NO_INSTRUMENTS.search(lowered):
        parts += ["a cappella", "solo vocals", "no instruments"]
    return ", ".join(parts)


_PLAN_TAG = re.compile(r"^\[\s*(intro|verse|pre-chorus|chorus|bridge|outro)(?:\s+(\d+:\d{2})\s*-\s*(\d+:\d{2}))?\s*\]$", re.I)


def clean_section_plan(lyrics):
    """Normalise lyrics for the instrumental-cot LoRA: one lowercase tag per line, optional m:ss-m:ss
    timings, nothing else (the LoRA never saw lyric text, notes or literal backslash-n). Anything
    unusable -> the bare "[instrumental]" caption."""
    text = (lyrics or "").replace("\n", "\n").replace("@@", "\n")
    lines = []
    for raw in text.splitlines():
        m = _PLAN_TAG.match(raw.strip())
        if m:
            tag = m.group(1).lower()
            lines.append(f"[{tag} {m.group(2)}-{m.group(3)}]" if m.group(2) else f"[{tag}]")
    return "\n".join(lines) or "[instrumental]"
