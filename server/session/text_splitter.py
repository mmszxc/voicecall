"""text_splitter.py — Streaming sentence splitter for TTS pipelining.

Rules (in priority order):
1. ASCII "..." normalised to unicode ellipsis "…" before processing.
2. Split at sentence-end punctuation when buffer has real content.
   Consecutive sentence-end chars (e.g. "！！") and trailing quotes
   after a sentence-end are merged into the same sentence.
3. English period followed by a space (and word >= 3 letters) -> split.
4. FIRST-CHUNK STRATEGY (applied to the very first sentence only):
   - Split at any comma/pause when buffer length >= first_min (default 4).
   - Hard-cut at first_max (default 10) if no pause found, preferring the
     last space/comma boundary at index >= first_min-1.
   - Hard-cut is DEFERRED (pending_cut): the decision is postponed until the
     next character arrives so both sides of the cut can be inspected.
   - Both first_min and first_max are configurable constructor arguments.
5. After the first sentence: split at comma/pause when buffer >= MAX_LEN (40),
   with preference for the last comma; hard-cut if none (also deferred).

Hard-cut deferred-cut safety rules (applied at resolution time):
A. No mid-token split: if cut falls between two ASCII token chars
   ([A-Za-z0-9._:/?#&=%@+-]), extend cut forward to token boundary
   (up to _MAX_TOKEN_EXTEND=24 extra chars, then force-cut).
B. Digit + Chinese unit: a digit followed immediately by one of
   年月日时分秒斤元个次点% stays in the same chunk.
C. Trailing punctuation absorption: the char immediately after the
   cut is a sentence-end or comma/pause -> absorb it ("10字+1标点" rule).
D. Opening bracket/quote not at chunk tail.
E. Closing bracket/quote absorbed into chunk.

Prosody note: first_max=10 -> avg ~1.95 s first TTS. first_max=8 -> ~1.80 s
but may cut mid-word. Raise first_max to 12 for more natural declarative openers.
"""
from __future__ import annotations

import re
from typing import List, Optional, Tuple

SENTENCE_END   = frozenset('。!?！？；;\n…')
COMMA_PAUSE    = frozenset(',、，')
TRAILING_QUOTE = frozenset('"\'》」』”')
MAX_LEN        = 40

_FIRST_MIN_DEFAULT = 4
_FIRST_MAX_DEFAULT = 10

_CONTENT_RE = re.compile(r'[^\s\W]', re.UNICODE)

# ASCII token chars: letters/digits and URL/email/version/email-local-part punct.
# '+' supports user.name+tag@example.com; '-' supports v1.2.3-beta.4.
_TOKEN_RE = re.compile(r'[A-Za-z0-9._:/?#&=%@+\-]')
_MAX_TOKEN_EXTEND = 24  # max extra chars accumulated beyond the base cut position

# Chinese unit chars that must stay attached to a preceding digit (rule B).
# '%' also included (ASCII but unit-like, e.g. 12.5%).
_CN_UNIT = frozenset('年月日时分秒斤元个次点%')

# Closing brackets/quotes absorbed into the preceding chunk (rule E).
_CLOSING_BRACKET = frozenset('”’》」』）)】〉')
# Opening brackets/quotes that must not be left at chunk tail (rule D).
_OPENING_BRACKET = frozenset('“‘《「『（(【〈')


def _finish_cut(buf: str, pos: int, min_pos: int = 0) -> int:
    """Apply post-cut adjustments D/C/E to a proposed cut position.

    Order is D first, then C, then E — this ensures that when an opening
    bracket sits immediately before the cut position, D backs the cut up
    BEFORE C would absorb any trailing punctuation (preventing a scenario
    where C advances pos past the opening bracket and D then checks the
    wrong character, leaving an opening bracket stranded at chunk tail).
    """
    n = len(buf)
    # D: opening bracket/quote must not be left at chunk tail (run FIRST)
    if pos > min_pos and pos <= n and buf[pos - 1] in _OPENING_BRACKET:
        pos -= 1
    # C: absorb one trailing sentence-end or pause into the chunk
    if pos < n and (buf[pos] in SENTENCE_END or buf[pos] in COMMA_PAUSE):
        pos += 1
    # E: absorb closing bracket/quote into chunk
    if pos < n and buf[pos] in _CLOSING_BRACKET:
        pos += 1
    return pos


def has_content(text: str) -> bool:
    """True if text contains at least one word character (not pure punctuation/space)."""
    return bool(_CONTENT_RE.search(text))


class SentenceSplitter:
    """Stateful splitter: call feed() with each text chunk; flush() at stream end.

    Parameters
    ----------
    first_min : int
        Minimum buffer length before a comma/pause triggers first split.  Default 4.
    first_max : int
        Target hard-cut length for the first chunk.  The cut is deferred until the
        next character arrives to check both sides (lookahead).  Default 10.
    """

    def __init__(self, first_min: int = _FIRST_MIN_DEFAULT,
                 first_max: int = _FIRST_MAX_DEFAULT) -> None:
        self._buf: str = ''
        self._is_first: bool = True
        self._just_split: bool = False
        self._first_min = first_min
        self._first_max = first_max
        # Deferred hard-cut position (None = not pending).
        # Set when n reaches first_max/MAX_LEN with no natural boundary;
        # resolved on the NEXT char once both sides of the cut are known.
        self._pending_cut: Optional[int] = None

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def feed(self, text: str) -> List[str]:
        """Feed a text chunk. Returns zero or more complete sentences."""
        sentences: List[str] = []
        i = 0
        while i < len(text):
            ch = text[i]
            i += 1

            # 1. Normalise ASCII "..." -> unicode ellipsis
            if ch == '.' and self._buf.endswith('..'):
                self._buf = self._buf[:-2] + '…'
                result = self._try_split()
                if result is not None:
                    sentence, rem = result
                    sentences.append(sentence)
                    self._buf = rem
                    self._is_first = False
                    self._just_split = True
                continue

            # 2. After a split: merge consecutive sentence-end or trailing quotes
            #    ONLY when:
            #    (a) the previous sentence itself ended with a sentence-end char, AND
            #    (b) self._buf is empty — i.e., the split was clean with no remainder.
            #    If buf is non-empty (pending-cut left a remainder), chars in buf
            #    came before the current char in the original input, so merging the
            #    current char into the previous sentence would reorder characters.
            if self._just_split and (ch in SENTENCE_END or ch in TRAILING_QUOTE):
                if (not self._buf
                        and sentences and sentences[-1]
                        and sentences[-1][-1] in SENTENCE_END):
                    sentences[-1] += ch
                    continue
                # Buf non-empty, no prior sentence this call, or prior sentence
                # ended at comma — clear flag and fall through normally.
                self._just_split = False

            self._just_split = False

            # 3. English period + space -> sentence boundary (word >= 3 alpha)
            if ch == ' ' and self._buf.endswith('.') and len(self._buf) >= 2:
                prev = self._buf[-2]
                if prev.isalpha():
                    stripped = self._buf[:-1]
                    parts = stripped.split()
                    word_before = parts[-1] if parts else ''
                    if len(word_before) >= 3 and word_before.isalpha():
                        sentences.append(self._buf)
                        self._buf = ''
                        self._is_first = False
                        self._just_split = True
                        continue

            self._buf += ch
            result = self._try_split()
            if result is not None:
                sentence, remainder = result
                sentences.append(sentence)
                self._buf = remainder
                self._is_first = False
                self._just_split = True

        return sentences

    def flush(self) -> List[str]:
        """Flush remaining buffer. Resolves any pending deferred cut."""
        result: List[str] = []
        buf = self._buf
        if buf:
            if self._pending_cut is not None:
                pc = self._pending_cut
                n = len(buf)
                min_pos = self._first_min if self._is_first else 1
                if pc < n:
                    pc = _finish_cut(buf, pc, min_pos)
                else:
                    pc = n  # cut at buffer end
                self._pending_cut = None
                p1 = buf[:pc].strip()
                p2 = buf[pc:].strip()
                if p1:
                    result.append(p1)
                if p2:
                    result.append(p2)
            else:
                b = buf.strip()
                if b:
                    result.append(b)
        self._buf = ''
        self._just_split = False
        self._pending_cut = None
        return result

    # ------------------------------------------------------------------
    # Internal split logic
    # ------------------------------------------------------------------

    def _try_split(self) -> Optional[Tuple[str, str]]:
        buf = self._buf
        if not buf:
            return None
        ch = buf[-1]
        n = len(buf)

        # === 0. Resolve pending deferred hard-cut (lookahead) ===
        # This runs FIRST so that the char just added (buf[pc]) can be inspected.
        if self._pending_cut is not None:
            pc = self._pending_cut
            if pc < n:
                # Rule B: digit + Chinese unit -> absorb one more char
                if buf[pc] in _CN_UNIT and buf[pc - 1].isdigit():
                    new_pc = pc + 1
                    self._pending_cut = new_pc
                    base = self._first_max if self._is_first else MAX_LEN
                    if new_pc - base >= _MAX_TOKEN_EXTEND:
                        cut = _finish_cut(buf, min(new_pc, n),
                                          self._first_min if self._is_first else 1)
                        self._pending_cut = None
                        return buf[:cut], buf[cut:]
                    return None
                # Rule A: both sides are ASCII token chars -> extend
                if _TOKEN_RE.match(buf[pc - 1]) and _TOKEN_RE.match(buf[pc]):
                    new_pc = pc + 1
                    self._pending_cut = new_pc
                    base = self._first_max if self._is_first else MAX_LEN
                    if new_pc - base >= _MAX_TOKEN_EXTEND:
                        cut = _finish_cut(buf, min(new_pc, n),
                                          self._first_min if self._is_first else 1)
                        self._pending_cut = None
                        return buf[:cut], buf[cut:]
                    return None
                # Not mid-token and not CN unit: safe to cut now
                cut = _finish_cut(buf, pc,
                                  self._first_min if self._is_first else 1)
                self._pending_cut = None
                return buf[:cut], buf[cut:]
            # pc >= n: char at cut position not yet arrived; keep accumulating
            return None

        # === 1. Sentence-end: always split (clears any previous just_split state) ===
        if ch in SENTENCE_END:
            if has_content(buf):
                return buf, ''
            return None

        # === 2. First-sentence rules ===
        if self._is_first:
            # 2a. Comma/pause at >= first_min
            if ch in COMMA_PAUSE and has_content(buf) and n >= self._first_min:
                return buf, ''

            # 2b. Hard-cut zone: prefer last space/comma boundary, else defer
            if n >= self._first_max:
                if ch in COMMA_PAUSE and has_content(buf):
                    return buf, ''
                for k in range(n - 1, self._first_min - 2, -1):
                    if buf[k] in (' ', '\t') or buf[k] in COMMA_PAUSE:
                        return buf[:k + 1], buf[k + 1:]
                # No natural boundary found: set deferred cut, wait for next char
                self._pending_cut = self._first_max
                return None

            return None

        # === 3. Subsequent sentences: MAX_LEN logic ===
        if n >= MAX_LEN:
            if ch in COMMA_PAUSE:
                return buf, ''
            last_comma = -1
            for k in range(n - 1, -1, -1):
                if buf[k] in COMMA_PAUSE:
                    last_comma = k
                    break
            if last_comma >= 0:
                return buf[:last_comma + 1], buf[last_comma + 1:]
            # No natural boundary: set deferred cut, wait for next char
            self._pending_cut = MAX_LEN
            return None

        return None
