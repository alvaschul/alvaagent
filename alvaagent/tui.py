import datetime
import json
import os
import re
import shutil
import sys
import threading
import time

from alvaagent.config import ALVA_VERSION, DEFAULT_SKIN, active_cfg
from alvaagent.agent import _strip_xml_blocks, run_agent_stream
from alvaagent.sessions import compress_history, context_usage, context_window_for
from alvaagent.skills import skill_list
from alvaagent.tools import TOOLS, visible
from alvaagent.util import _fmt_k

# Rich backs the Hermes-style panels (pure-Python, pip-installs on Termux).
# The Hermes agent TUI renders with Rich `Panel(box=HORIZONTALS)`; we mirror
# that exactly so alvaagent reads as Hermes. `pip install rich` makes it
# available; if it's somehow absent we fall back to a tiny ANSI shim so the
# TUI still launches.
try:
    from rich.console import Console
    from rich.panel import Panel
    from rich.box import HORIZONTALS
    _CON = Console()
except Exception:  # pragma: no cover - only when rich is unavailable
    import sys as _sys
    class _ShimPanel:
        def __init__(self, *a, **k):
            self._render = (a[0] if a else "")
            self.title = k.get("title", "")
            self.border_style = k.get("border_style", "")
            self.box = k.get("box")
            self.padding = k.get("padding", (0, 0))
            self.width = k.get("width")
        def __str__(self):
            return str(self._render)
    class _ShimConsole:
        def print(self, *a, **k):
            for x in a:
                _sys.stdout.write(str(x) + "\n")
    class _ShimBox:
        HORIZONTALS = "HORIZONTALS"
    Console = _ShimConsole
    Panel = _ShimPanel
    HORIZONTALS = _ShimBox.HORIZONTALS
    _CON = Console()


# ============================================================
#  Terminal UI
# ============================================================
class C:
    RESET = "\x1b[0m"
    BOLD = "\x1b[1m"
    DIM = "\x1b[2m"
    ITALIC = "\x1b[3m"
    STRIKE = "\x1b[9m"
    CYAN = "\x1b[36m"
    GREEN = "\x1b[32m"
    YELLOW = "\x1b[33m"
    RED = "\x1b[31m"
    FG = "\x1b[38;5;%dm"   # 256-color foreground template
    BG = "\x1b[48;5;%dm"   # 256-color background template


COLOR = bool(sys.stdout.isatty()) and not os.environ.get("NO_COLOR")


# ---------------- skins (Hermes-style theming, own palettes) ----------------
# Each skin picks 256-color ANSI codes; the layout is always the same, only the
# palette changes. '/skin' lists & switches them (persisted in config.json).
SKINS = {
    "midnight": {  # default - deep-space blues
        "desc": "deep-space blues (default)",
        "accent": C.FG % 45, "user": C.FG % 220, "agent": C.FG % 81,
        "tool": C.FG % 141, "border": C.FG % 240, "chip": C.FG % 45,
        "code": C.FG % 187, "ok": C.FG % 114, "err": C.FG % 203,
        "dim": C.FG % 244,
    },
    "ember": {  # warm fire palette
        "desc": "warm embers & gold",
        "accent": C.FG % 208, "user": C.FG % 222, "agent": C.FG % 209,
        "tool": C.FG % 203, "border": C.FG % 240, "chip": C.FG % 208,
        "code": C.FG % 223, "ok": C.FG % 114, "err": C.FG % 196,
        "dim": C.FG % 244,
    },
    "ocean": {  # cool sea blues & teal
        "desc": "cool sea blues & teal",
        "accent": C.FG % 75, "user": C.FG % 51, "agent": C.FG % 117,
        "tool": C.FG % 110, "border": C.FG % 240, "chip": C.FG % 75,
        "code": C.FG % 158, "ok": C.FG % 114, "err": C.FG % 203,
        "dim": C.FG % 244,
    },
    "daylight": {  # for bright terminals - dark ink on light
        "desc": "bright terminals, dark ink",
        "accent": C.FG % 27, "user": C.FG % 130, "agent": C.FG % 27,
        "tool": C.FG % 90, "border": C.FG % 250, "chip": C.FG % 27,
        "code": C.FG % 22, "ok": C.FG % 28, "err": C.FG % 124,
        "dim": C.FG % 240,
    },
}

CUR_SKIN = SKINS[DEFAULT_SKIN]


def set_active_skin(rt):
    """Pick the persisted skin (config.json) for the rest of the session."""
    global CUR_SKIN
    CUR_SKIN = SKINS.get(rt.skin, SKINS[DEFAULT_SKIN])


def col(code, s):
    return code + s + C.RESET if COLOR and code else s


def p_info(s):
    print(col(CUR_SKIN["dim"], s))


def p_err(s):
    print(col(C.BOLD + CUR_SKIN["err"], "error") + "  " + s)


def p_ok(s):
    print(col(CUR_SKIN["ok"], s))


def p_warn(s):
    print(col(C.YELLOW, "  [!]") + "  " + s)


# ---------------- Hermes-style display (clean minimal chat) ----------------
# User turns are a compact blue '●' bullet; tool calls are small indented
# lines ('  ▸ name (args)' / '  ✓ name → summary'); agent replies stream with
# a thin blue left accent bar ('▍ ') and NO box. The only full-width Rich
# Panel left is the startup banner. The chat palette is fixed (blue night
# theme, Alva's preference) so the chat reads the same regardless of the
# /skin palette.


def _term_width():
    try:
        return max(40, shutil.get_terminal_size((80, 24)).columns)
    except Exception:
        return 80


HERMES_ACCENT = "#5EB1EF"   # sky blue  - user bullet / tool names
HERMES_BORDER = "#3D7BD6"   # steel blue - agent reply border
HERMES_TEXT   = "#E8F1FC"   # ice       - agent text / summaries
HERMES_DIM    = "#7C8DA6"   # slate     - args / chips / timestamps
HERMES_OK     = "#43C6AC"   # blue-teal - success marks
HERMES_ERR    = "#E06C75"   # soft red  - error marks (kept distinct)


def _hrgb(h):
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def _fgh(h):
    """Foreground ANSI for a hex color (respects COLOR/NO_COLOR)."""
    return ("\x1b[38;2;%d;%d;%dm" % _hrgb(h)) if COLOR else ""


def _rsth():
    return C.RESET if COLOR else ""


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _vis_len(text):
    """Visible width of a possibly-ANSI-colored string (escapes are 0 cells)."""
    return len(_ANSI_RE.sub("", text))


def _fit_line(label, budget):
    """Fit a tool line into `budget` visible cells.

    Long quoted values (URLs, paths, prompts) are middle-elided first, so a
    narrow terminal never gets an over-long line to hard-wrap mid-token.
    Anything still too long is end-truncated with an ellipsis.
    """
    if len(label) <= budget:
        return label
    spans = [(m.start(1), m.end(1))
             for m in re.finditer(r"'([^']*)'", label)]
    for start, end in sorted(spans, key=lambda s: s[1] - s[0], reverse=True):
        overflow = len(label) - budget
        if overflow <= 0:
            break
        seg = label[start:end]
        keep = len(seg) - overflow - 1  # one cell for the ellipsis
        if keep < 8:
            continue
        head = (keep + 1) // 2
        tail = keep - head
        label = (label[:start] + seg[:head] + "…"
                 + (seg[len(seg) - tail:] if tail else "") + label[end:])
    if len(label) > budget:
        label = label[:budget - 1] + "…"
    return label


def _tool_line(label, color):
    """Compact indented tool line: '  ▸ name (args)' or '  ✓ name → summary'."""
    print(_fgh(color) + "  " + _fit_line(label, _term_width() - 2) + _rsth())


def print_user_turn(text, show_ts=False):
    """Compact user scrollback: blue '●' bullet + bold text, no rule."""
    print()
    ts = (" " + datetime.datetime.now().strftime("%H:%M")) if show_ts else ""
    for i, line in enumerate(text.split("\n")):
        if i == 0:
            print(_fgh(HERMES_ACCENT) + "●" + _rsth() + " " + C.BOLD + line + _rsth()
                  + _fgh(HERMES_DIM) + ts + _rsth())
        else:
            print("  " + C.BOLD + line + _rsth())


def render_agent_panel(text, skin=None):
    """Buffered agent reply rendered with the same thin left bar as streaming."""
    sk = skin or CUR_SKIN
    w = AgentWriter(sk, sk["agent"])
    w.feed(text)
    w.close()


_MD_STYLE = {"**": "b", "__": "b", "*": "i", "_": "i", "~~": "s"}


def _md_attr_sgr(stack):
    """Combined SGR attributes for an emphasis style stack (b=bold, i=italic,
    s=strike). Emitting one code like '\\x1b[1;3m' keeps nested styles intact
    instead of a mid-span RESET clobbering the outer style."""
    codes = []
    if "b" in stack:
        codes.append("1")
    if "i" in stack:
        codes.append("3")
    if "s" in stack:
        codes.append("9")
    return "\x1b[" + ";".join(codes) + "m" if codes else ""


def _has_ansi(parts):
    return any("\x1b[" in p for p in parts)


def _md_line(text, skin):
    """Style one inline line of markdown into ANSI (CommonMark emphasis).

    **x** / __x__ -> bold, *x* / _x_ -> italic, ~~x~~ -> strikethrough,
    `x` -> inline code in the skin's code color, \\* escapes a literal marker.
    Emphasis can nest (e.g. **bold *italic* bold**) and the combined SGR is
    emitted so the outer style survives inner resets.

    Returns (rendered, parked). parked is non-empty when the line ends inside
    an unclosed emphasis/code span or on a bare opener; the caller carries it
    into the next feed() so markers split across streamed chunks still render
    as one styled span. When COLOR is off the line is returned untouched, so
    piped output keeps its original markdown characters.
    """
    if not COLOR:
        return text, ""
    n = len(text)
    out = []
    stack = []
    buf = []
    last_open = -1
    i = 0

    def flush():
        if not buf:
            return
        s = "".join(buf)
        if stack:
            out.append(_md_prefix(stack) + s)
        elif _has_ansi(out):
            out.append(C.RESET + s)
        else:
            out.append(s)
        del buf[:]

    def can_open(pos, width):
        nxt = text[pos + width] if pos + width < n else None
        prv = text[pos - 1] if pos > 0 else None
        if nxt is None:
            return True   # end of line - park; the next chunk may continue it
        if nxt in (" ", "\t"):
            return False
        if prv is not None and prv.isalnum():
            return False  # intraword: 6*7, snake_case stay literal
        return True

    def can_close(pos, width):
        prv = text[pos - 1] if pos > 0 else None
        nxt = text[pos + width] if pos + width < n else None
        if prv is None or prv in (" ", "\t"):
            return False
        if nxt is not None and nxt.isalnum():
            return False
        return True

    def park_from(pos):
        tail = "".join(out)
        if _has_ansi(out):
            tail += C.RESET
        return tail, text[pos:]

    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n and text[i + 1] in "*_~`\\":
            buf.append(text[i + 1])
            i += 2
            continue
        if ch == "`":
            j = text.find("`", i + 1)
            if j == -1:
                flush()
                return park_from(i)
            flush()
            out.append(C.RESET + skin["code"] + _md_attr_sgr(stack) + text[i + 1:j])
            out.append(C.RESET)
            i = j + 1
            continue
        if text[i:i + 3] in ("***", "___"):
            if "b" in stack and "i" in stack:
                flush()
                stack[:] = [k for k in stack if k not in ("b", "i")]
            else:
                flush()
                stack.append("b")
                stack.append("i")
                last_open = i
            i += 3
            continue
        two = text[i:i + 2]
        if two in _MD_STYLE:
            kind = _MD_STYLE[two]
            if kind in stack and can_close(i, 2):
                flush()
                while stack and stack[-1] != kind:
                    stack.pop()
                if stack:
                    stack.pop()
                i += 2
                continue
            if can_open(i, 2):
                flush()
                stack.append(kind)
                last_open = i
                i += 2
                continue
            buf.append(two)
            i += 2
            continue
        if ch in "*_":
            if "i" in stack and can_close(i, 1):
                flush()
                while stack and stack[-1] != "i":
                    stack.pop()
                if stack:
                    stack.pop()
                i += 1
                continue
            if can_open(i, 1):
                flush()
                stack.append("i")
                last_open = i
                i += 1
                continue
            buf.append(ch)
            i += 1
            continue
        buf.append(ch)
        i += 1

    if stack:
        return park_from(last_open)
    flush()
    if _has_ansi(out):
        out.append(C.RESET)
    return "".join(out), ""


def _md_prefix(stack):
    """Full SGR prefix (RESET + combined attrs) for a style stack."""
    return C.RESET + _md_attr_sgr(stack)


def style_inline(text, skin):
    """Inline markdown -> ANSI: `code`, **bold**, *italic* / _italic_, ~~strike~~.

    Applies per line (multi-line input is split and re-joined). Returns text
    untouched when colors are off, so piped/NO_COLOR output keeps its original
    markdown characters. The streaming AgentWriter uses _md_line directly so
    markers split across chunks can be parked and merged.
    """
    if "\n" in text:
        return "\n".join(_md_line(ln, skin)[0] for ln in text.split("\n"))
    return _md_line(text, skin)[0]


class AgentWriter:
    """Streams an agent response with a thin left accent bar ('▍ '), no box.

    Text flows immediately, line by line. Code fences (```) switch to dim,
    indented code with a small '─ lang' marker; the language name after the
    opening fence is captured and shown in the marker.
    """

    def __init__(self, skin, color):
        self.skin = skin
        self.color = color  # kept for API compat
        self.in_code = False
        self._code_label = None   # not None while waiting for the code-fence language
        self._pending = ""        # cross-chunk buffer for <think>/<tool_call> blocks
        self._md_pending = ""     # cross-chunk buffer for an unclosed inline marker
        self.started = False
        self.closed = False
        self.at_line_start = True

    def _filter_xml(self, chunk):
        """Hide <think>/<reasoning>/<tool_call> blocks (they're executed by
        run_agent_stream and reported as tool lines, not shown as raw text)."""
        self._pending += chunk
        clean, self._pending = _strip_xml_blocks(self._pending)
        return clean

    # ---- low-level output ----
    def _write(self, s):
        if self.at_line_start:
            self.at_line_start = False
            sys.stdout.write(_fgh(HERMES_BORDER) + "▍ " + _rsth())   # left accent bar
        sys.stdout.write(s)

    def _nl(self):
        sys.stdout.write("\n")
        self.at_line_start = True

    def _code_marker(self, lang):
        """Small dim marker opening a code block: '▍ ─ python'."""
        if not self.at_line_start:
            self._nl()
        self._write(col(self.skin["dim"], "─ " + (lang or "code").strip()))
        self._nl()

    # ---- public API ----
    def feed(self, chunk):
        if not self.started:
            self.started = True
        chunk = self._filter_xml(chunk)
        if not chunk:
            return
        parts = chunk.split("```")
        for i, part in enumerate(parts):
            if i > 0:
                self.in_code = not self.in_code
                if self.in_code:
                    if self._md_pending:
                        # emphasis can't span a code fence - flush as plain text
                        self._write(self._md_pending)
                        self._md_pending = ""
                    self._code_label = ""   # collect the language until the newline
                else:
                    self._flush_code_label()   # closing fence: no literal marker
            if part:
                if self.in_code:
                    self._write_code(part)
                else:
                    self._write_inline(part)

    def close(self):
        if self.closed:
            return
        self.closed = True
        self._pending = ""   # drop a trailing unclosed XML block
        if not self.started:
            return
        if self._md_pending:
            self._write(self._md_pending)   # flush an unclosed inline marker as text
            self._md_pending = ""
        if self.in_code:
            self.in_code = False
            self._flush_code_label()
        if not self.at_line_start:
            self._nl()

    def _flush_code_label(self):
        """Code buffered while waiting for a language newline is real code -
        never drop it (single-line blocks have no newline at all). Emits a
        clean dim '─ lang ─' marker instead of a literal ``` fence."""
        if self._code_label is None or not self._code_label.strip():
            self._code_label = None
            return
        lang = self._code_label.strip()
        self._code_label = None
        self._code_marker(lang)
        # content follows in the next feed() part

    # ---- content writers ----
    def _write_code(self, part):
        if self._code_label is not None:
            self._code_label += part
            if "\n" not in self._code_label:
                return
            label, rest = self._code_label.split("\n", 1)
            self._code_label = None
            self._code_marker(label.strip())
            part = rest
        raw = part.split("\n")
        if raw and raw[0] == "" and len(raw) > 1:
            # leading newline: break from previous line if mid-line
            if not self.at_line_start:
                self._nl()
            raw = raw[1:]
        end_nl = part.endswith("\n")
        if end_nl:
            raw = raw[:-1]   # drop trailing empty (real line break handled below)
        wrote = False
        for idx, piece in enumerate(raw):
            if idx > 0:
                self._nl()
            if piece:
                self._write(col(self.skin["code"], "  " + piece))   # indent code
                wrote = True
        if end_nl and wrote:
            self._nl()

    def _decorate(self, piece):
        """Line-level markdown: headings, horizontal rules, task checkboxes,
        bullets and blockquotes.

        Returns (styled_prefix_or_None, remainder_to_style). With colors off
        the line is returned untouched so raw markdown survives piped output.
        """
        if not COLOR:
            return None, piece
        s = self.skin
        hm = re.match(r"^#{1,6}\s+(.*)$", piece)
        if hm:  # '## Heading' -> bold accent heading
            return col(C.BOLD + s["agent"], hm.group(1)), ""
        if re.match(r"^\s*[-*_][-*_\s]{2,}$", piece):  # '---' / '***' / '___'
            return col(s["dim"], "─" * 20), ""
        cm = re.match(r"^\s*[-*]\s+\[([ xX])\]\s+(.*)$", piece)
        if cm:  # '- [x] done' / '- [ ] todo'
            mark = col(s["ok"], "✓ ") if cm.group(1) in ("x", "X") else col(s["dim"], "☐ ")
            return mark, cm.group(2)
        bm = re.match(r"^\s*[-*]\s+(.*)$", piece)
        if bm:  # '- item' -> accent bullet
            return col(s["accent"], "• "), bm.group(1)
        qm = re.match(r"^\s*>\s?(.*)$", piece)
        if qm:  # '> quote' -> bordered bar
            return col(s["border"], "│ "), qm.group(1)
        return None, piece

    def _write_inline(self, part):
        raw = part.split("\n")
        if raw and raw[0] == "" and len(raw) > 1:
            # leading newline: break from previous line if mid-line
            if not self.at_line_start:
                self._nl()
            raw = raw[1:]
        end_nl = part.endswith("\n")
        if end_nl:
            raw = raw[:-1]   # drop trailing empty (real line break handled below)
        wrote = False
        for idx, piece in enumerate(raw):
            if idx > 0:
                self._nl()
            if self._md_pending:
                piece = self._md_pending + piece   # finish the parked inline span
                self._md_pending = ""
            if piece:
                prefix, rest = self._decorate(piece)
                if prefix is not None:
                    self._write(prefix)
                rendered, parked = _md_line(rest, self.skin)
                if parked:
                    self._md_pending = parked
                if rendered:
                    self._write(rendered)
                if prefix is not None or rendered:
                    wrote = True
        if end_nl and wrote:
            self._nl()


def fmt_args(args):
    return ", ".join("%s=%r" % (k, v) for k, v in (args or {}).items())


def tool_summary(result):
    if not isinstance(result, dict):
        return str(result)[:80]
    if "result" in result:
        return str(result["result"])[:80]
    if "status" in result:
        return "HTTP %s | %s chars" % (result.get("status"), result.get("chars", "?"))
    if "exit" in result:
        snippet = (result.get("stdout") or result.get("stderr") or "").strip()
        return "exit %s%s" % (result.get("exit"), " | " + snippet[:60] if snippet else "")
    if "entries" in result:
        return "%d entries" % result.get("count", len(result.get("entries", [])))
    if "skills" in result:
        return "%d skills" % len(result.get("skills", []))
    if "path" in result and "content" in result:
        return "%s (%s chars)" % (result.get("path"), result.get("chars", 0))
    if "path" in result and result.get("ok") is True:
        return "%s [OK]" % result.get("path")
    if result.get("ok") is False:
        return str(result.get("error", "failed"))[:80]
    if "found" in result:
        return "found" if result.get("found") else "not found"
    if "matches" in result:
        return "%d matches" % result.get("count", len(result.get("matches", [])))
    if "count" in result:
        return "%d todos" % result.get("count", 0)
    if result.get("ok") is True:
        return "ok"
    return json.dumps(result)[:80]


class Spinner:
    """Tiny animated indicator; safe to start()/stop() repeatedly.

    The verb (message) can change live - 'thinking', 'streaming', 'running
    tools' - like the Hermes TUI's customizable busy verbs. stop() wakes the
    thread immediately (Event) so it can be called between every streamed
    chunk without stuttering, and disable() permanently silences it once real
    output starts streaming (otherwise the \r frames collide with the text).
    """

    def __init__(self, msg="thinking"):
        self.msg = msg
        self._stop = True
        self._dead = False
        self._wake = threading.Event()
        self._t = None
        self._lock = threading.Lock()

    def set_msg(self, msg):
        with self._lock:
            self.msg = msg

    def _run(self):
        frames = "|/-\\"
        i = 0
        while True:
            with self._lock:
                if self._dead or self._stop:
                    return
                msg = self.msg
            sys.stderr.write("\r" + msg + " " + frames[i % 4])
            sys.stderr.flush()  # \r frames must land now, not sit in the buffer
            i += 1
            self._wake.wait(0.12)
            self._wake.clear()

    def start(self):
        with self._lock:
            if self._dead or not self._stop:
                return
            self._stop = False
        self._wake.set()
        if self._t is None or not self._t.is_alive():
            self._t = threading.Thread(target=self._run, daemon=True)
            self._t.start()

    def stop(self):
        with self._lock:
            self._stop = True
        self._wake.set()
        if self._t is not None:
            self._t.join(timeout=0.5)
        if not self._dead:
            sys.stderr.write("\r" + " " * 30 + "\r")
            sys.stderr.flush()

    def disable(self):
        """Permanently stop drawing frames and clear the line (called once
        real output starts streaming, so \r frames can't collide with text)."""
        self.stop()          # clears the line while still "alive"
        with self._lock:
            self._dead = True


def tool_open(rt, name, args):
    """Tool line: '  ▸ name (args)' - bold blue name, slate args, so a call
    stands out from the reply text and its own result line."""
    a = fmt_args(args)
    label = "▸ " + name + ((" (" + a + ")") if a else "")
    fitted = _fit_line(label, _term_width() - 2)
    head = "▸ " + name
    if COLOR and fitted.startswith(head):
        print("  " + _fgh(HERMES_ACCENT) + C.BOLD + head + _rsth()
              + _fgh(HERMES_DIM) + fitted[len(head):] + _rsth())
    else:
        _tool_line(label, HERMES_DIM)


def tool_close(rt, name, status, result):
    """Close line of a tool block: '  ✓ name → summary' - bold teal/red
    mark + name, slate arrow, ice summary (readable at a glance)."""
    mark = ("✓ " if status == "done" else "✗ ")
    label = mark + name
    if result is not None:
        s = tool_summary(result).replace("\n", " ").replace("\r", " ").strip()
        s = " ".join(s.split())   # collapse runs of whitespace onto one line
        if s:
            label += " → " + s
    fitted = _fit_line(label, _term_width() - 2)
    head = mark + name
    tone = HERMES_OK if status == "done" else HERMES_ERR
    if COLOR and fitted.startswith(head) and " → " in fitted:
        print("  " + _fgh(tone) + C.BOLD + head + _rsth()
              + _fgh(HERMES_DIM) + " → " + _rsth()
              + _fgh(HERMES_TEXT) + fitted[len(head) + 3:] + _rsth())
    elif COLOR and fitted.startswith(head):
        print("  " + _fgh(tone) + C.BOLD + head + _rsth()
              + _fgh(HERMES_DIM) + fitted[len(head):] + _rsth())
    else:
        _tool_line(label, tone)


def on_tool(rt, tool_id, name, args, result, status):
    sp = rt.spinner
    if sp:
        sp.stop()
    if status == "running":
        tool_open(rt, name, args)
    else:
        tool_close(rt, name, status, result)
    if sp:
        sp.start()


def run_agent_tui(rt, history):
    """Run the agent loop with streaming output, spinner, and live tool blocks.

    Returns the 'done' payload augmented with:
      tools    - number of tool calls this turn
      elapsed  - wall-clock seconds for the turn
      streamed - whether any text was printed (so the caller can avoid
                 re-printing the answer, fixing the old double-print)
    """
    sp = Spinner("thinking")
    rt.spinner = sp
    sp.start()
    content_parts = []
    tool_count = 0
    # One AgentWriter per text segment: a segment is closed when tools (or
    # an auto-continue notice) interrupt it, and blank lines separate text
    # from tool groups, so a turn reads as reply / tools / reply instead of
    # one interleaved stream.
    writer = None
    gap = False   # a tool group just ended: blank line before more text
    t0 = time.monotonic()

    def _writer():
        nonlocal writer, gap
        if writer is None:
            if gap:
                print()
                gap = False
            writer = AgentWriter(CUR_SKIN, CUR_SKIN["agent"])
        return writer

    def _close_writer():
        nonlocal writer
        if writer is not None:
            writer.close()
            writer = None

    try:
        for evt_type, evt_data in run_agent_stream(rt, history):
            if evt_type == "text":
                sp.disable()   # kill the spinner BEFORE text lands (no \r collision)
                content_parts.append(evt_data)
                _writer().feed(evt_data)
            elif evt_type == "tool_start":
                sp.disable()
                tool_count += 1
                if writer is not None:
                    _close_writer()
                    print()   # blank line between the reply and its tools
                tool_open(rt, evt_data["name"], evt_data["args"])
            elif evt_type == "tool_end":
                tool_close(rt, evt_data["name"], evt_data["status"], evt_data["result"])
                gap = True
            elif evt_type == "notice":
                _close_writer()
                p_info(evt_data)
                gap = True
            elif evt_type == "done":
                _close_writer()
                res = dict(evt_data)
                res["tools"] = tool_count
                res["elapsed"] = time.monotonic() - t0
                res["streamed"] = bool(content_parts)
                return res
    finally:
        _close_writer()
        sp.stop()
        rt.spinner = None
    return {"content": "".join(content_parts), "history": history, "cancelled": False,
            "tools": tool_count, "elapsed": time.monotonic() - t0,
            "streamed": bool(content_parts)}


# Block wordmark generated by `pyfiglet -f block "ALVAAGENT"` (tool output,
# not hand-authored) so it reads like the Hermes HERMES_AGENT_LOGO banner.
ALVA_WORDMARK = (
    "  _|_|    _|      _|      _|    _|_|      _|_|      _|_|_|  _|_|_|_|  \n"
    "_|    _|  _|      _|      _|  _|    _|  _|    _|  _|        _|        \n"
    "_|_|_|_|  _|      _|      _|  _|_|_|_|  _|_|_|_|  _|  _|_|  _|_|_|    \n"
    "_|    _|  _|        _|  _|    _|    _|  _|    _|  _|    _|  _|        \n"
    "_|    _|  _|_|_|_|    _|      _|    _|  _|    _|    _|_|_|  _|_|_|_|  \n"
    "                        \n"
    "_|      _|  _|_|_|_|_|  \n"
    "_|_|    _|      _|      \n"
    "_|  _|  _|      _|      \n"
    "_|    _|_|      _|      \n"
    "_|      _|      _|      \n"
)

# Toolset grouping for the banner grid (mirrors Hermes' per-category tool panel).
TOOLSETS = {
    "shell":   ["run_command", "run_python"],
    "files":   ["file_read", "file_write", "file_edit", "file_list", "file_search"],
    "skills":  ["skill_list", "skill_read", "skill_save", "skill_install", "skill_sync_repo"],
    "memory":  ["memory_save", "memory_recall", "memory_search", "memory_list"],
    "todos":   ["todo_add", "todo_list", "todo_toggle", "todo_remove"],
    "web":     ["web_fetch"],
    "system":  ["calculator", "get_time"],
}


def _markup_safe(s):
    """Return plain text unchanged; callers no longer interpolate Rich markup."""
    return str(s)


def _banner_tools_lines(rt):
    """Return plain-text tool inventory lines for explicit inventory views."""
    active = set(t["function"]["name"] for t in visible(rt))
    lines = ["Available Tools"]
    for ts, names in TOOLSETS.items():
        shown = [n for n in names if n in active]
        if shown:
            lines.append("%s: %s" % (ts, ", ".join(shown)))
    hidden = len(TOOLS) - len(active)
    if hidden:
        lines.append("%d advanced tools hidden - /tools full shows them" % hidden)
    return lines


def _banner_skills_lines(rt):
    """Return plain-text skill inventory lines for explicit inventory views."""
    lines = ["", "Available Skills"]
    try:
        skills = skill_list(rt).get("skills") or []
    except Exception:
        skills = []
    if not skills:
        lines.append("saved: (none yet - ask the agent to save one)")
        return lines
    # group by category
    by_cat = {}
    for s in skills:
        cat = s.get("category") or "(flat)"
        by_cat.setdefault(cat, []).append(s)
    disp_name = lambda c: "flat" if c == "(flat)" else c
    for cat in sorted(by_cat):
        names = [str(s["name"]) for s in by_cat[cat]]
        lines.append("%s: %s" % (disp_name(cat), ", ".join(names)))
    return lines


def _home_task_lines(rt):
    """Show only the read-only notes status, phase, and next action."""
    try:
        from alvaagent.notes_summary import notes_status_summary
        summary = notes_status_summary(rt)
    except Exception:
        return ["Notes status unavailable · /notes status"]
    status = summary.get("status")
    if status is None:
        return ["Ready · no task running"]
    if summary.get("provider_outcome_unknown") or status == "blocked_uncertain":
        return ["Notes result unknown · /notes resume",
                "Phase · %s" % summary.get("stage", "unknown")]
    if status in ("active", "paused", "stopped"):
        return ["Notes %s · /notes resume" % status.replace("_", " "),
                "Phase · %s" % summary.get("stage", "unknown")]
    if status == "needs_new_task":
        return ["Notes need a new task · /notes",
                "Phase · %s" % summary.get("stage", "unknown")]
    if status in ("complete", "declined", "offline_unavailable", "failed",
                  "overwrite_declined"):
        return ["Ready · no task running"]
    return ["Notes status unavailable · /notes status"]


def _home_tone(first_line):
    """Status-dot color for the first task line (skin ok/err, else amber)."""
    if first_line.startswith("Ready"):
        return CUR_SKIN["ok"]
    if "unknown" in first_line or "unavailable" in first_line:
        return CUR_SKIN["err"]
    return C.YELLOW


# 3x5 pixel font for the wordmark - only the letters ALVAAGENT needs.
_PIXEL_FONT = {
    "A": (" █ ", "█ █", "███", "█ █", "█ █"),
    "L": ("█  ", "█  ", "█  ", "█  ", "███"),
    "V": ("█ █", "█ █", "█ █", "█ █", " █ "),
    "G": ("███", "█  ", "█ █", "█ █", "███"),
    "E": ("███", "█  ", "██ ", "█  ", "███"),
    "N": ("█ █", "███", "███", "█ █", "█ █"),
    "T": ("███", " █ ", " █ ", " █ ", " █ "),
}

# The wordmark gray is fixed (like the Hermes palette): a harness logo
# reads as neutral gray against the theme, not as another accent surface.
_LOGO_FG = C.FG % 245


def _logo_rows(width):
    """ALVAAGENT as chunky pixel letters, OpenCode-style: gray, and as
    large as the terminal allows - double-width pixels on wide screens,
    single-width at phone widths, none when it cannot fit. Returns
    (plain, styled) pairs so callers can center on visible length."""
    name = "ALVAAGENT"
    if width >= len(name) * 7 - 1 + 4:
        rows = []
        for r in range(5):
            plain = " ".join(
                "".join("██" if px == "█" else "  " for px in _PIXEL_FONT[ch][r])
                for ch in name)
            rows.append((plain, col(_LOGO_FG, plain)))
        return rows
    if width >= len(name) * 4 - 1 + 2:
        rows = []
        for r in range(5):
            plain = " ".join(_PIXEL_FONT[ch][r] for ch in name)
            rows.append((plain, col(_LOGO_FG, plain)))
        return rows
    return []


def _center(plain, styled, width):
    """Center one line: left margin computed on visible length."""
    return " " * max((width - len(plain)) // 2, 0) + styled


def _bar_row(width, left_segments, right_segments):
    """A full-bleed filled bar (dark background): segments left, segments
    right, the gap filled. Segments are (ansi_code, text) pairs sharing
    one background, concatenated manually so no inner reset kills it."""
    left_plain = "".join(t for _c, t in left_segments)
    right_plain = "".join(t for _c, t in right_segments)
    gap = " " * max(width - len(left_plain) - len(right_plain), 1)
    if not COLOR:
        return left_plain + gap + right_plain
    body = "".join(c + t for c, t in left_segments)
    body += gap
    body += "".join(c + t for c, t in right_segments)
    return (C.BG % 238) + body + C.RESET


def banner(rt):
    """Render the task-first home in the OpenCode composition: a centered
    gray pixel wordmark, the task status under it, a centered command
    block, a hint row (hint left, provider/model right) and a filled
    bottom bar (version + directory left, HOME mode right). Short
    terminals (phone keyboard open) drop the logo and the extra air.

    The copy itself is unchanged and every content line stays one unbroken
    text span, so the pinned plain-text lines remain contiguous with
    color off or stripped.
    """
    skin = CUR_SKIN
    width = _term_width()
    try:
        tall = shutil.get_terminal_size((80, 24)).lines >= 22
    except Exception:
        tall = True
    bar = min(width, 76)
    bar_margin = " " * ((width - bar) // 2)
    try:
        model = active_cfg(rt).get("model")
    except Exception:
        model = None
    cwd = os.getcwd()
    home_dir = os.path.expanduser("~")
    if cwd.startswith(home_dir):
        cwd = "~" + cwd[len(home_dir):]

    lines = []
    if tall:
        logo = _logo_rows(width)
        if logo:
            lines.append("")
            lines += [_center(p, s, width) for p, s in logo]
    caption = "ALVAAGENT  v" + ALVA_VERSION
    lines.append(_center(caption,
                         col(C.BOLD + _LOGO_FG, "ALVAAGENT")
                         + col(skin["dim"], "  v" + ALVA_VERSION),
                         width))
    task = _home_task_lines(rt)
    if task:
        if tall:
            lines.append("")
        first = "● " + task[0]
        lines.append(_center(first,
                             col(_home_tone(task[0]), "●") + " " + task[0],
                             width))
        lines += [_center(ln, col(skin["dim"], ln), width) for ln in task[1:]]
    lines.append("")
    lines.append(_center("Choose /notes or /chat",
                         col(skin["dim"], "Choose /notes or /chat"), width))
    menu = ("/notes  Summarize selected notes",
            "/chat   Open a conversation",
            "/help   More commands")
    menu_margin = " " * max((width - max(len(m) for m in menu)) // 2, 0)
    lines += [menu_margin + col(C.BOLD, entry) for entry in menu]
    lines.append("")
    hint = "type a command"
    who = "%s · %s" % (rt.cfg.get("active", "local"), model) if model else ""
    if who and len(hint) + 1 + len(who) <= bar:
        lines.append(bar_margin + col(skin["dim"], hint)
                     + " " * (bar - len(hint) - len(who))
                     + col(skin["dim"], who))
    else:
        lines.append(bar_margin + col(skin["dim"], hint))
    lines.append(bar_margin + _bar_row(
        bar,
        [(skin["dim"], " v" + ALVA_VERSION + " · " + cwd)],
        [(C.BOLD + skin["accent"], "HOME ")]))
    # Explicitly disable Rich markup: legitimate text such as [paused] must
    # remain literal, and the no-Rich shim prints the same plain text.
    _CON.print("\n".join(lines), markup=False, highlight=False, soft_wrap=True)


def render_status_bar(rt, session, elapsed, tools, history):
    """Render a one-line status footer after each agent turn (Hermes-style).

    Uses normal print flow - no raw ANSI cursor jumps, which misalign on
    Termux (no reliable terminal height). Prints a dim, boxed-style line.
    """
    cfg = active_cfg(rt)
    skin = CUR_SKIN
    tokens, window = context_usage(rt, history)
    pct = tokens * 100 // window if window else 0
    ctx_col = skin["ok"] if pct < 60 else (C.YELLOW if pct < 85 else skin["err"])
    raw = [
        session[:16],
        rt.cfg.get("active", "local") + "/" + (cfg.get("model") or "?"),
        "ctx %d%%" % pct,
        "%.1fs" % elapsed,
        "%d tool calls" % (tools or 0),
    ]
    colors = [skin["dim"], skin["dim"], ctx_col, skin["dim"], skin["dim"]]
    # On narrow screens the full chip row is longer than the terminal, which
    # then hard-wraps it mid-word. Drop the least important chips first
    # (elapsed, tool count, session) so the bar always fits on one line;
    # provider/model and the context meter are never dropped.
    width = _term_width()

    def _bar_len(idxs):
        return 2 + len(idxs) + sum(len(raw[i]) for i in idxs)

    keep = [0, 1, 2, 3, 4]
    for drop in (3, 4, 0):
        if _bar_len(keep) <= width:
            break
        keep.remove(drop)
    if _bar_len(keep) > width:
        # Last resort: shrink the provider/model chip itself.
        raw[1] = "…" + raw[1][_bar_len(keep) - width + 1:]
    parts = [col(colors[i], raw[i]) for i in keep]
    # Hermes-style footer: dim '│' prefix + space-separated chips.
    print(col(C.DIM, "  " + "│".join([""] + parts)))


def compress_now(rt, history, threshold=0.75, force=False):
    """If usage exceeds the threshold (or force=True), summarize older messages
    in place. Returns True when a compression happened; never raises on failure."""
    cfg = rt.active_cfg
    tokens, window = context_usage(rt, history)
    if window <= 0:
        p_info("(no context window configured)")
        return False
    if not force and tokens <= int(window * threshold):
        return False
    p_info("context %d%% of %s - compressing older messages..."
           % (tokens * 100 // window, _fmt_k(window)))
    sp = Spinner("compressing")
    rt.spinner = sp
    sp.start()
    try:
        new, stats = compress_history(rt, history, cfg)
    except KeyboardInterrupt:
        p_info("compression cancelled")
        return False
    except Exception as e:
        p_info("compression failed: %s" % e)
        return False
    finally:
        sp.stop()
        rt.spinner = None
    if not stats:
        if tokens > int(window * 0.6):
            p_info("(nothing to compress - a single message dominates the window; consider /new)")
        else:
            p_info("(nothing to compress)")
        return False
    history[:] = new
    p_ok("[OK] context compressed | %d earlier message%s -> summary"
         % (stats["dropped"], "" if stats["dropped"] == 1 else "s"))
    if stats.get("mode") == "fallback":
        p_info("  (offline summary - the model call failed, kept a basic note)")
    return True
