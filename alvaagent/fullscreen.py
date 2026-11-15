"""Fullscreen UI - an OpenCode-style repaint app (stdlib curses only).

One process owns the whole screen: a header bar (view title left, provider
/ model / context right), a scrolling transcript, a slash-command popover
above a boxed input (mode + model line inside, like OpenCode's prompt),
and a keybinding footer. User turns are filled panels with a blue left
edge; agent replies are plain text; tool calls are single gray lines.

The agent core is untouched. Chat turns run through repl.send_message
with the rt.ui_run_turn renderer hook, slash commands through
repl.handle_line with sys.stdout captured into the transcript, and
permissions through rt.on_permission backed by a curses modal that reuses
commands._perm_select (same options, same session bookkeeping as the
classic ask_permission). Commands that need the real terminal (provider
setup, pickers, the notes workflow) are handed the terminal via curses
prog-mode save/restore and run their classic flow.

The transcript model, the wrapping and the line editor are pure Python
and unit-tested without a terminal. When curses or a usable terminal is
missing, run_app returns False and repl.main falls back to the classic
scrollback UI.
"""
import os
import queue
import os
import re
import sys
import threading
import time

try:
    import curses
except Exception:  # pragma: no cover - platforms without curses
    curses = None

from alvaagent.agent import _strip_xml_blocks, run_agent_stream
from alvaagent.client import cancel_agent
from alvaagent.commands import _perm_select, ask_permission, slash_suggestions
from alvaagent.config import ALVA_VERSION, HISTORY_PATH, active_cfg
from alvaagent.permissions import permission_key
from alvaagent.repl import ReplState, _history_file_lines, handle_line
from alvaagent.sessions import context_usage, load_session, save_session
from alvaagent.store import get as store_get, ACTIVE_SESSION_KEY
from alvaagent.tools import sync_tool_mode
from alvaagent.tui import (_home_task_lines, _logo_rows, fmt_args,
                           set_active_skin, tool_summary)
import alvaagent.tui as _tui
from alvaagent.util import _fmt_k

# Commands whose classic flow reads the terminal directly (input, getpass,
# pickers, the notes consent flow). In fullscreen they get the terminal
# via an endwin handoff instead of the captured dispatch.
_INTERACTIVE_COMMANDS = frozenset({
    "/config", "/provider", "/models", "/multi", "/notes", "/install_skill",
})

_POP_MAX = 6          # popover rows, mirroring the LineReader suggestions
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")

# style key -> (fg hex, bg hex or None, bold). The blue night palette,
# same hexes as the classic chat theme in tui.py.
_STYLES = {
    "text":   ("#E8F1FC", None, False),
    "bold":   ("#E8F1FC", None, True),
    "dim":    ("#7C8DA6", None, False),
    "accent": ("#5EB1EF", None, False),
    "accent_b": ("#5EB1EF", None, True),
    "steel":  ("#3D7BD6", None, False),
    "ok":     ("#43C6AC", None, False),
    "ok_b":   ("#43C6AC", None, True),
    "err":    ("#E06C75", None, False),
    "warn":   ("#E5C07B", None, False),
    "tool":   ("#7C8DA6", None, False),
    "logo":   ("#A8ADB5", None, False),
    "logo_b": ("#A8ADB5", None, True),
    "user":   ("#E8F1FC", "#22262D", True),
    "user_edge": ("#5EB1EF", "#22262D", False),
    "panel":  ("#E8F1FC", "#22262D", False),
    "panel_dim": ("#7C8DA6", "#22262D", False),
    "header": ("#E8F1FC", "#22262D", True),
    "header_dim": ("#7C8DA6", "#22262D", False),
    "header_accent": ("#5EB1EF", "#22262D", True),
    "sel":    ("#0B0E13", "#5EB1EF", True),
}

# nearest xterm-256 indices when the terminal cannot define exact colors
_FALLBACK_256 = {
    "#E8F1FC": 255, "#7C8DA6": 103, "#5EB1EF": 75, "#3D7BD6": 68,
    "#43C6AC": 79, "#E06C75": 204, "#E5C07B": 179, "#A8ADB5": 248,
    "#22262D": 236, "#0B0E13": 232,
}


def _wrap_text(text, width):
    """Word-wrap one logical line to `width` cells (hard-splitting words
    that are longer than a full row). Returns visual lines."""
    if width <= 0:
        return [text]
    out = []
    for raw in text.split("\n"):
        if raw == "":
            out.append("")
            continue
        line = ""
        for word in raw.split(" "):
            while len(word) > width:
                if line:
                    out.append(line)
                    line = ""
                out.append(word[:width])
                word = word[width:]
            if not line:
                line = word
            elif len(line) + 1 + len(word) <= width:
                line += " " + word
            else:
                out.append(line)
                line = word
        out.append(line)
    return out


_MD_HEADING = re.compile(r"^#{1,6}\s+(.*)$")
_MD_QUOTE = re.compile(r"^>\s?(.*)$")
_MD_BULLET = re.compile(r"^(\s*)([-*+]|\d{1,3}[.)])(\s+)(.*)$")


def _md_inline(text, base="text", strong="bold"):
    """Split one source line into (text, style) spans: **bold** becomes
    bold spans and `code` becomes accent spans, markers removed.
    Unmatched markers stay literal (a half-streamed reply just renders
    plain until the closing marker arrives)."""
    spans = []
    buf = ""
    i = 0
    while i < len(text):
        if text.startswith("**", i):
            j = text.find("**", i + 2)
            if j > i + 2:
                if buf:
                    spans.append((buf, base))
                    buf = ""
                spans.append((text[i + 2:j], strong))
                i = j + 2
                continue
        if text[i] == "`":
            j = text.find("`", i + 1)
            if j > i + 1:
                if buf:
                    spans.append((buf, base))
                    buf = ""
                spans.append((text[i + 1:j], "accent"))
                i = j + 1
                continue
        buf += text[i]
        i += 1
    if buf:
        spans.append((buf, base))
    return spans or [("", base)]


def _md_spans(text):
    """Markdown-lite rendering of a reply: one span list per source
    line. Headings render bold without the #'s, quotes dim, list
    markers dim with the item text parsed inline."""
    out = []
    for raw in text.split("\n"):
        m = _MD_HEADING.match(raw)
        if m:
            out.append(_md_inline(m.group(1), base="bold", strong="bold"))
            continue
        m = _MD_QUOTE.match(raw)
        if m:
            out.append(_md_inline(m.group(1), base="dim", strong="bold"))
            continue
        m = _MD_BULLET.match(raw)
        if m:
            head = m.group(1) + m.group(2) + " "
            out.append([(head, "dim")] + _md_inline(m.group(4)))
            continue
        out.append(_md_inline(raw))
    return out


def _wrap_spans(spans, width):
    """Word-wrap styled spans to `width` cells (same greedy rules and
    hard-splitting as _wrap_text). Returns a list of span lists."""
    if width <= 0:
        return [spans]
    chars = [(ch, st) for text, st in spans for ch in text]
    lines = []
    line = []
    word = []

    def flush_word():
        nonlocal line, word
        if not word:
            return
        while len(word) > width:
            if line:
                lines.append(line)
                line = []
            lines.append(word[:width])
            word = word[width:]
        if not line:
            line = list(word)
        elif len(line) + 1 + len(word) <= width:
            line = line + [(" ", word[0][1])] + word
        else:
            lines.append(line)
            line = list(word)
        word = []

    for ch, st in chars:
        if ch == " ":
            flush_word()
        else:
            word.append((ch, st))
    flush_word()
    if line or not lines:
        lines.append(line)
    out = []
    for ln in lines:
        merged = []
        for ch, st in ln:
            if merged and merged[-1][1] == st:
                merged[-1] = (merged[-1][0] + ch, st)
            else:
                merged.append((ch, st))
        out.append(merged)
    return out


class Transcript:
    """The scrollable conversation model: an ordered list of items that
    render to styled rows for a given width.

    Item kinds: "user" (filled panel), "text" (agent reply, grows while
    streaming), "tool" (one gray line, updated in place on completion),
    "line" (a plain captured/info line), "home" (the task-home
    composition). Rows are (spans, bg_style) where spans are
    (text, style_key) pairs and bg_style fills the rest of the row.
    """

    def __init__(self):
        self.items = []
        self._version = 0
        self._cache = {}
        self._text_item = None      # open streaming reply item
        self._xml_pending = ""
        self._tool_item = None      # latest tool line, updated on close
        self._captured_user = False

    # -- mutation ------------------------------------------------------
    def _add(self, item):
        self.items.append(item)
        self._version += 1
        return item

    def touch(self):
        """Invalidate the render cache (external state the home
        composition reads may have changed, e.g. after an endwin command)."""
        self._version += 1

    def add_home(self):
        self._text_item = None
        self._captured_user = False
        # Re-showing home (e.g. plain text sent from home, which the
        # classic flow answers by re-printing the banner) must not stack
        # a second identical composition under the first: when the
        # latest home screen is still the tail screen — only info lines
        # after it — the fresh one replaces it. A home screen with real
        # conversation after it stays as scrollback.
        for i in range(len(self.items) - 1, -1, -1):
            if self.items[i]["kind"] == "home":
                if all(it["kind"] == "line" for it in self.items[i + 1:]):
                    del self.items[i]
                break
        return self._add({"kind": "home"})

    def add_user(self, text):
        self._text_item = None
        self._captured_user = False
        return self._add({"kind": "user", "text": text, "gap": True})

    def add_line(self, text, style="dim"):
        self._text_item = None
        self._captured_user = False
        return self._add({"kind": "line", "text": text, "style": style})

    def add_captured(self, text):
        """One line of print() output captured from classic code paths.
        print_user_turn's '● ...' block (used by /multi and /redo, whose
        text the editor never showed) becomes a real user panel."""
        if text.startswith("● "):
            item = self.add_user(text[2:])
            self._captured_user = True
            return item
        if "│" in text and "ctx " in text:
            # the classic post-turn status bar: re-chip it with dots
            parts = [p.strip() for p in text.split("│") if p.strip()]
            if parts:
                return self.add_line(" · ".join(parts), "dim")
        if self._captured_user and text.startswith("  ") and text.strip():
            self.items[-1]["text"] += "\n" + text[2:]
            self._version += 1
            return self.items[-1]
        self._captured_user = False
        return self.add_line(text, "dim")

    def start_text(self):
        if self._text_item is None:
            self._text_item = self._add(
                {"kind": "text", "text": "", "gap": True})
        return self._text_item

    def feed_text(self, chunk):
        """Stream one reply chunk (XML think/tool blocks hidden, exactly
        like the classic AgentWriter does)."""
        self._xml_pending += chunk
        clean, self._xml_pending = _strip_xml_blocks(self._xml_pending)
        if not clean:
            return
        item = self.start_text()
        item["text"] += clean
        self._version += 1

    def end_text(self):
        self._text_item = None
        self._xml_pending = ""

    def tool_start(self, name, args):
        self.end_text()
        self._captured_user = False
        a = fmt_args(args)
        label = "▸ " + name + ((" (" + a + ")") if a else "")
        gap = bool(self.items and self.items[-1]["kind"] == "text"
                   and self.items[-1]["text"].strip())
        self._tool_item = self._add(
            {"kind": "tool", "text": label, "style": "tool", "gap": gap})
        return self._tool_item

    def tool_end(self, name, status, result):
        label = ("✓ " if status == "done" else "✗ ") + name
        if result is not None:
            s = tool_summary(result).replace("\n", " ").replace("\r", " ")
            s = " ".join(s.split())
            if s:
                label += " → " + s
        item = self._tool_item
        if item is None:
            item = self._add({"kind": "tool", "text": "", "style": "tool",
                              "gap": False})
        item["text"] = label
        item["style"] = "tool" if status == "done" else "err"
        self._tool_item = None
        self._version += 1

    # -- rendering -----------------------------------------------------
    def rows(self, width, home_lines=None):
        """All visual rows at `width`. home_lines(width) supplies the
        composition rows for "home" items (kept outside so the model
        stays free of runtime access)."""
        key = (width, self._version, home_lines is not None)
        if key in self._cache:
            return self._cache[key]
        rows = []
        for item in self.items:
            if item.get("gap") and rows:
                rows.append(([], None))
            kind = item["kind"]
            if kind == "home":
                rows.extend(home_lines(width) if home_lines else [])
            elif kind == "user":
                for ln in _wrap_text(item["text"], max(width - 2, 1)):
                    rows.append(([("▌", "user_edge"), (" " + ln, "user")],
                                 "user"))
            elif kind == "tool":
                for ln in _wrap_text(item["text"], max(width - 2, 1)):
                    rows.append(([("  " + ln, item["style"])], None))
            elif kind == "text":
                for line_spans in _md_spans(item["text"]):
                    for wrapped in _wrap_spans(line_spans, width):
                        rows.append((wrapped, None))
            else:  # line
                for ln in _wrap_text(item["text"], width):
                    rows.append(([(ln, item["style"])], None))
        self._cache = {key: rows}
        return rows


class Editor:
    """The input line: buffer, cursor, history and the slash-command
    popover state. Pure key-fed state machine (the curses loop translates
    get_wch results into the key tokens used here).

    Suggestion behaviour mirrors the classic LineReader: active while the
    buffer is a slash prefix with no space yet; Tab completes the
    highlighted row; Up/Down move the highlight (history otherwise);
    Enter adopts the highlighted command only when it is the single
    match or the user moved the highlight, else submits what was typed.
    """

    def __init__(self, history):
        self.buf = ""
        self.pos = 0
        self.history = list(history)
        self._hist_idx = None
        self._draft = ""
        self.sugg = []          # [(name, desc)] matching the buffer
        self.sugg_total = 0
        self.sugg_sel = 0
        self._sugg_moved = False

    # -- suggestions ---------------------------------------------------
    def _refresh_sugg(self):
        shown, total = [], 0
        if self.buf.startswith("/") and " " not in self.buf:
            shown = slash_suggestions(self.buf)
            total = len(shown)
        self.sugg = shown
        self.sugg_total = total
        if self.sugg_sel >= len(shown):
            self.sugg_sel = 0
        self._sugg_moved = False

    def sugg_visible(self):
        return bool(self.sugg)

    def popover_rows(self):
        """(rows, total): at most _POP_MAX (name, desc) rows to draw."""
        return self.sugg[:_POP_MAX], self.sugg_total

    # -- editing -------------------------------------------------------
    def _after_edit(self):
        self._hist_idx = None
        self._refresh_sugg()

    def feed(self, key):
        """Consume one key token. Returns ("submit", text),
        ("ctrl_c", None), ("ctrl_d", None), ("esc", None) or None."""
        if key == "enter":
            if self.sugg and (self.sugg_total == 1 or self._sugg_moved):
                self.buf = self.sugg[self.sugg_sel][0]
                self.pos = len(self.buf)
            text = self.buf
            self.buf = ""
            self.pos = 0
            self.sugg = []
            self.sugg_total = 0
            self.sugg_sel = 0
            self._hist_idx = None
            return ("submit", text)
        if key == "tab":
            if self.sugg:
                self.buf = self.sugg[self.sugg_sel][0]
                self.pos = len(self.buf)
                self._refresh_sugg()
            return None
        if key in ("up", "down"):
            if self.sugg:
                d = -1 if key == "up" else 1
                self.sugg_sel = min(max(self.sugg_sel + d, 0),
                                    len(self.sugg) - 1)
                self._sugg_moved = True
                return None
            self._history(key == "up")
            return None
        if key == "ctrl_c":
            return ("ctrl_c", None)
        if key == "ctrl_d":
            return ("ctrl_d", None)
        if key == "esc":
            return ("esc", None)
        if key == "backspace":
            if self.pos > 0:
                self.buf = self.buf[:self.pos - 1] + self.buf[self.pos:]
                self.pos -= 1
                self._after_edit()
            return None
        if key == "delete":
            if self.pos < len(self.buf):
                self.buf = self.buf[:self.pos] + self.buf[self.pos + 1:]
                self._after_edit()
            return None
        if key == "left":
            self.pos = max(0, self.pos - 1)
            return None
        if key == "right":
            self.pos = min(len(self.buf), self.pos + 1)
            return None
        if key in ("home", "ctrl_a"):
            self.pos = 0
            return None
        if key in ("end", "ctrl_e"):
            self.pos = len(self.buf)
            return None
        if key == "ctrl_u":
            self.buf = ""
            self.pos = 0
            self._after_edit()
            return None
        if key == "ctrl_k":
            self.buf = self.buf[:self.pos]
            self._after_edit()
            return None
        if len(key) == 1 and key.isprintable():
            self.buf = self.buf[:self.pos] + key + self.buf[self.pos:]
            self.pos += 1
            self._after_edit()
        return None

    def _history(self, older):
        if not self.history:
            return
        if self._hist_idx is None:
            if not older:
                return
            self._draft = self.buf
            self._hist_idx = len(self.history) - 1
        elif older:
            self._hist_idx = max(0, self._hist_idx - 1)
        else:
            self._hist_idx += 1
            if self._hist_idx >= len(self.history):
                self._hist_idx = None
                self.buf = self._draft
                self.pos = len(self.buf)
                self._refresh_sugg()
                return
        self.buf = self.history[self._hist_idx]
        self.pos = len(self.buf)
        self._refresh_sugg()

    def note_submitted(self, text):
        """Record a submitted line in history (deduplicated, consecutive)."""
        if text and (not self.history or self.history[-1] != text):
            self.history.append(text)


class _Sink:
    """stderr stand-in for job threads (spinner frames are discarded;
    the fullscreen status line shows the busy state instead)."""

    def write(self, s):
        return len(s or "")

    def flush(self):
        pass


class _CaptureWriter:
    """sys.stdout stand-in for job threads: line-buffered, ANSI-stripped,
    posted to the UI queue as transcript lines."""

    def __init__(self, app):
        self._app = app
        self._buf = ""

    def write(self, s):
        if not s:
            return 0
        self._buf += s
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            self._post(line)
        return len(s)

    def _post(self, line):
        line = _ANSI_RE.sub("", line).rstrip()
        if line.startswith("▍ "):
            line = line[2:]
        self._app.post(("line", line))

    def flush(self):
        pass

    def flush_lines(self):
        if self._buf:
            self._post(self._buf)
            self._buf = ""


def _init_palette():
    """Allocate a curses color pair per style key; returns
    {style_key: attribute}. Colors are fixed xterm-256 palette indices
    (the nearest matches to the theme hexes) - never init_color
    redefinitions, which many terminal emulators silently ignore and
    then render as raw palette garbage."""
    curses.start_color()
    try:
        curses.use_default_colors()
        default_bg = -1
    except Exception:
        default_bg = curses.COLOR_BLACK

    def color_of(hexv):
        if hexv is None:
            return default_bg
        return _FALLBACK_256.get(hexv, 255)

    attrs = {}
    for pair_no, (key, (fg, bg, bold)) in enumerate(_STYLES.items(), 1):
        curses.init_pair(pair_no, color_of(fg), color_of(bg))
        attr = curses.color_pair(pair_no)
        if bold:
            attr |= curses.A_BOLD
        attrs[key] = attr
    return attrs


class _App:
    def __init__(self, rt):
        self.rt = rt
        self.q = queue.Queue()
        self.transcript = Transcript()
        self.editor = Editor(_history_file_lines())
        self.st = None
        self.busy = False
        self.quit = False
        self.dirty = True
        self.scroll = 0               # rows above the bottom (0 = follow)
        self.attrs = {}
        self.perm = None              # {"desc", "key", "sel"} while modal
        self._perm_keys = queue.Queue()
        self._perm_options = ["y", "a", "n"]
        self._endwin_line = None
        self._spin = 0

    # -- hooks installed on the Runtime --------------------------------
    def post(self, msg):
        self.q.put(msg)

    def show_home(self):
        self.post(("home", None))

    def on_permission(self, desc):
        """rt.on_permission for fullscreen: a modal on the UI thread,
        answered through commands._perm_select running here in the job
        thread (its read_key blocks on the modal key queue). Same
        options and session bookkeeping as commands.ask_permission."""
        key = permission_key(desc)
        self.post(("perm_open", (desc, key)))

        def read_key():
            return self._perm_keys.get()

        def redraw(sel):
            self.post(("perm_sel", sel))

        try:
            choice = _perm_select(list(self._perm_options), read_key, redraw)
        except Exception:
            choice = None
        self.post(("perm_close", None))
        if choice == "a":
            self.rt.approved_keys.add(key)
            self.rt.approved.add(desc)
            self.post(("line", "(always for '%s' this session)" % key))
            return True
        if choice == "y":
            self.rt.approved.add(desc)
            self.post(("line", "(remembered for this session)"))
            return True
        self.post(("line", "(denied)"))
        return False

    def run_turn(self, rt, history):
        """rt.ui_run_turn: consume run_agent_stream in the job thread and
        post render events; returns the same res dict run_agent_tui does."""
        content = []
        tools = 0
        streamed = False
        t0 = time.monotonic()
        for et, ed in run_agent_stream(rt, history):
            if et == "text":
                content.append(ed)
                streamed = True
                self.post(("ev_text", ed))
            elif et == "tool_start":
                tools += 1
                self.post(("ev_tool_start", ed))
            elif et == "tool_end":
                self.post(("ev_tool_end", ed))
            elif et == "notice":
                self.post(("ev_notice", ed))
            elif et == "done":
                self.post(("ev_done", None))
                res = dict(ed)
                res["tools"] = tools
                res["elapsed"] = time.monotonic() - t0
                res["streamed"] = streamed
                return res
        self.post(("ev_done", None))
        return {"content": "".join(content), "history": history,
                "cancelled": False, "tools": tools,
                "elapsed": time.monotonic() - t0, "streamed": streamed}

    # -- startup ---------------------------------------------------------
    def _startup_state(self):
        rt = self.rt
        sync_tool_mode(rt)
        set_active_skin(rt)
        session = store_get(rt, ACTIVE_SESSION_KEY) or "default"
        history = load_session(rt, session)
        rt.history = history
        rt.session = session
        rt.last_turn = {"session": None, "text": None, "pre": None}
        self.st = ReplState(session, history)
        self.transcript.add_home()

    # -- job management --------------------------------------------------
    def _submit(self, line):
        text = line.strip()
        if not text:
            return
        self.editor.note_submitted(text)
        cmd = text.split(" ", 1)[0].lower() if text.startswith("/") else ""
        if cmd in ("/exit", "/quit", "/q"):
            self.quit = True
            return
        if self.busy:
            self.transcript.add_line("(busy - esc stops the current turn)",
                                     "dim")
            self.dirty = True
            return
        if cmd == "/scroll":
            self.transcript.add_line(
                "(the transcript scrolls with PgUp/PgDn or the mouse wheel)",
                "dim")
            self.dirty = True
            return
        if cmd in _INTERACTIVE_COMMANDS or (
                cmd == "/clear" and self.st.history):
            self._endwin_line = text
            self.busy = True
            self.dirty = True
            return
        if not text.startswith("/") and self.st.in_chat:
            self.transcript.add_user(text)
            self.st.echo_user = False
        else:
            self.st.echo_user = True
        self.busy = True
        self.dirty = True
        threading.Thread(target=self._job, args=(text,), daemon=True).start()

    def _job(self, line):
        writer = _CaptureWriter(self)
        old_out, old_err = sys.stdout, sys.stderr
        sys.stdout, sys.stderr = writer, _Sink()
        keep = True
        try:
            keep = handle_line(self.rt, self.st, line)
        except Exception as e:  # a dispatch bug must not kill the app
            self.post(("line", "error  dispatch failed: %s" % e))
        finally:
            sys.stdout, sys.stderr = old_out, old_err
            writer.flush_lines()
        self.post(("job_done", keep))

    def _do_endwin(self, win, line):
        """Hand the terminal to a classic interactive command, then take
        it back. Runs on the UI thread with no job active."""
        cmd = line.split(" ", 1)[0].lower()
        curses.def_prog_mode()
        curses.endwin()
        saved_perm = self.rt.on_permission
        self.rt.on_permission = lambda desc: ask_permission(self.rt, desc)
        _tui.COLOR = True
        try:
            handle_line(self.rt, self.st, line)
        except Exception as e:
            print("error  command failed: %s" % e)
        finally:
            self.rt.on_permission = saved_perm
            _tui.COLOR = False
            curses.reset_prog_mode()
            win.refresh()
        self.transcript.add_line("(%s ran in the classic view)" % cmd, "dim")
        self.transcript.touch()
        self.busy = False
        self.dirty = True

    # -- queue draining --------------------------------------------------
    def _drain(self):
        while True:
            try:
                kind, payload = self.q.get_nowait()
            except queue.Empty:
                return
            self.dirty = True
            t = self.transcript
            if kind == "line":
                t.add_captured(payload)
            elif kind == "home":
                t.add_home()
            elif kind == "ev_text":
                t.feed_text(payload)
            elif kind == "ev_tool_start":
                t.tool_start(payload["name"], payload["args"])
            elif kind == "ev_tool_end":
                t.tool_end(payload["name"], payload["status"],
                           payload["result"])
            elif kind == "ev_notice":
                t.end_text()
                t.add_line(payload, "dim")
            elif kind == "ev_done":
                t.end_text()
            elif kind == "perm_open":
                desc, key = payload
                self.perm = {"desc": desc, "key": key, "sel": 2}
            elif kind == "perm_sel":
                if self.perm is not None:
                    self.perm["sel"] = payload
            elif kind == "perm_close":
                self.perm = None
            elif kind == "job_done":
                self.busy = False
                self.transcript.touch()
                if payload is False:
                    self.quit = True

    # -- input -----------------------------------------------------------
    def _key_token(self, win, ch):
        """Translate a get_wch result into an Editor token (or a control
        token for the app: pgup/pgdn/wheel/resize)."""
        if isinstance(ch, str):
            if ch in ("\n", "\r"):
                return "enter"
            if ch == "\t":
                return "tab"
            if ch in ("\x7f", "\x08"):
                return "backspace"
            if ch == "\x01":
                return "ctrl_a"
            if ch == "\x05":
                return "ctrl_e"
            if ch == "\x15":
                return "ctrl_u"
            if ch == "\x0b":
                return "ctrl_k"
            if ch == "\x03":
                return "ctrl_c"
            if ch == "\x04":
                return "ctrl_d"
            if ch == "\x1b":
                return "esc"
            return ch
        if ch == curses.KEY_UP:
            return "up"
        if ch == curses.KEY_DOWN:
            return "down"
        if ch == curses.KEY_LEFT:
            return "left"
        if ch == curses.KEY_RIGHT:
            return "right"
        if ch == curses.KEY_HOME:
            return "home"
        if ch == curses.KEY_END:
            return "end"
        if ch == curses.KEY_BACKSPACE:
            return "backspace"
        if ch == curses.KEY_DC:
            return "delete"
        if ch == curses.KEY_PPAGE:
            return "pgup"
        if ch == curses.KEY_NPAGE:
            return "pgdn"
        if ch == curses.KEY_RESIZE:
            return "resize"
        if ch == curses.KEY_MOUSE:
            try:
                _id, _x, _y, _z, bstate = curses.getmouse()
            except Exception:
                return None
            if bstate & getattr(curses, "BUTTON4_PRESSED", 0):
                return "wheel_up"
            if bstate & getattr(curses, "BUTTON5_PRESSED", 0):
                return "wheel_down"
            return None
        return None

    def _apply_resize(self, win):
        """Adopt the terminal's real size after a resize. Reading
        getmaxyx alone is not enough: it can keep reporting the
        pre-resize size (notably on Termux, where showing/hiding the
        keyboard resizes the terminal), leaving the app drawing its
        box and footer at the old position — or off-screen entirely.
        resizeterm + a full clear forces curses onto the real grid.

        The resizeterm call must be guarded: on some terminals (tmux)
        resizeterm queues a fresh KEY_RESIZE, so answering every
        KEY_RESIZE with resizeterm loops forever and starves input.
        When the window already matches the terminal, a plain redraw
        is all a resize event needs."""
        try:
            size = os.get_terminal_size(1)
        except Exception:
            size = None
        if size is not None:
            if (size.lines, size.columns) == win.getmaxyx():
                self.dirty = True
                return
            try:
                curses.resizeterm(size.lines, size.columns)
            except Exception:
                pass
        try:
            win.clear()
        except curses.error:
            pass
        self.dirty = True

    def _on_key(self, win, ch):
        token = self._key_token(win, ch)
        if token is None:
            return
        if token == "resize":
            self._apply_resize(win)
            return
        if self.perm is not None:
            mapping = {"up": "up", "down": "down", "enter": "enter",
                       "esc": "esc", "ctrl_c": "esc",
                       "k": "up", "j": "down"}
            if token in mapping:
                self._perm_keys.put(mapping[token])
            elif token in ("y", "a", "n"):
                self._perm_keys.put(token)
            return
        if token in ("pgup", "pgdn", "wheel_up", "wheel_down"):
            step = {"pgup": -1, "pgdn": 1, "wheel_up": -3, "wheel_down": 3}
            h, _w = win.getmaxyx()
            page = max(h - 6, 1)
            self.scroll = max(0, self.scroll + step[token] * (page if abs(step[token]) == 1 else 1))
            self.dirty = True
            return
        if self.busy and token in ("esc", "ctrl_c"):
            cancel_agent(self.rt)
            self.transcript.add_line("(stopping...)", "dim")
            self.dirty = True
            return
        if self.busy and token == "enter":
            return  # don't submit mid-turn; the text stays in the editor
        action = self.editor.feed(token)
        self.dirty = True
        if action is None:
            return
        kind, value = action
        if kind == "submit":
            self.scroll = 0
            self._submit(value)
        elif kind == "ctrl_c":
            if self.editor.buf:
                self.editor.buf = ""
                self.editor.pos = 0
                self.editor._refresh_sugg()
            else:
                self.quit = True
        elif kind == "ctrl_d":
            if not self.editor.buf:
                self.quit = True
        elif kind == "esc":
            if self.editor.buf:
                self.editor.buf = ""
                self.editor.pos = 0
                self.editor._refresh_sugg()

    # -- home composition --------------------------------------------------
    def _home_rows(self, width):
        rt = self.rt
        rows = []

        def centered(spans):
            plain = "".join(t for t, _s in spans)
            pad = max((width - len(plain)) // 2, 0)
            return ([(" " * pad, "text")] + spans, None)

        for plain, _styled in _logo_rows(width):
            rows.append(centered([(plain, "logo")]))
        rows.append(centered([("ALVAAGENT", "logo_b"),
                              ("  v" + ALVA_VERSION, "dim")]))
        task = _home_task_lines(rt)
        if task:
            first = task[0]
            tone = ("ok" if first.startswith("Ready")
                    else "err" if ("unknown" in first or "unavailable" in first)
                    else "warn")
            rows.append(([], None))
            rows.append(centered([("●", tone), (" " + first, "text")]))
            for ln in task[1:]:
                rows.append(centered([(ln, "dim")]))
        rows.append(([], None))
        rows.append(centered([("Choose /notes or /chat", "dim")]))
        menu = ("/notes  Summarize selected notes",
                "/chat   Open a conversation",
                "/help   More commands")
        margin = " " * max((width - max(len(m) for m in menu)) // 2, 0)
        for entry in menu:
            rows.append(([(margin + entry, "bold")], None))
        return rows

    # -- drawing -----------------------------------------------------------
    def _draw_spans(self, win, y, x, spans, width, bg_style=None):
        """Draw one row of (text, style) spans, clipped to width; returns
        nothing. bg_style fills the remainder of the row."""
        cx = x
        for text, style in spans:
            if cx >= x + width:
                break
            piece = text[:x + width - cx]
            if piece:
                try:
                    win.addstr(y, cx, piece, self.attrs[style])
                except curses.error:
                    pass
                cx += len(piece)
        if bg_style is not None and cx < x + width:
            try:
                win.addstr(y, cx, " " * (x + width - cx), self.attrs[bg_style])
            except curses.error:
                pass

    def _draw(self, win):
        h, w = win.getmaxyx()
        win.erase()
        if h < 10 or w < 24:
            try:
                win.addstr(0, 0, "terminal too small", self.attrs["dim"])
            except curses.error:
                pass
            return
        rt = self.rt
        # header
        if self.st is not None and self.st.in_chat:
            title = "Conversation · " + self.st.session
        else:
            title = "Task home"
        try:
            cfg = active_cfg(rt)
            who = "%s · %s" % (rt.cfg.get("active", "local"),
                               cfg.get("model") or "?")
        except Exception:
            who = ""
        right = who
        if self.st is not None and self.st.in_chat:
            try:
                tokens, window = context_usage(rt, self.st.history)
                if window:
                    right += " · ctx %d%%" % (tokens * 100 // window)
            except Exception:
                pass
        self._draw_spans(win, 0, 0,
                         [(" ▣ ", "header_accent"), (title, "header")], w,
                         bg_style="header_dim")
        if len(title) + 5 + len(right) <= w:
            self._draw_spans(win, 0, w - len(right) - 1,
                             [(right, "header_dim")], len(right) + 1,
                             bg_style="header_dim")
        # transcript
        area_top, area_h = 1, h - 5
        rows = self.transcript.rows(w, home_lines=self._home_rows)
        total = len(rows)
        max_scroll = max(0, total - area_h)
        self.scroll = min(self.scroll, max_scroll)
        start = max(0, total - area_h - self.scroll)
        for i in range(area_h):
            idx = start + i
            if idx >= total:
                break
            spans, bg = rows[idx]
            self._draw_spans(win, area_top + i, 0, spans, w, bg_style=bg)
        if self.scroll > 0:
            note = "↑ %d more - PgDn returns" % self.scroll
            self._draw_spans(win, area_top, max(w - len(note) - 1, 0),
                             [(note, "warn")], len(note))
        # popover (over the transcript's bottom rows)
        if self.editor.sugg_visible() and self.perm is None:
            shown, total_sugg = self.editor.popover_rows()
            pop = list(shown)
            extra = total_sugg - len(pop)
            pop_h = len(pop) + (1 if extra > 0 else 0)
            if pop_h > area_h:
                pop = pop[:area_h]
                pop_h = area_h
                extra = 0
            top = area_top + area_h - pop_h
            for i, (name, desc) in enumerate(pop):
                sel = i == self.editor.sugg_sel
                label = ("› " if sel else "  ") + "%-15s %s" % (name, desc)
                self._draw_spans(
                    win, top + i, 0,
                    [(label[:w], "sel" if sel else "panel_dim")], w,
                    bg_style=None if sel else "panel_dim")
            if extra > 0:
                label = "  … %d more - keep typing" % extra
                self._draw_spans(win, top + len(pop), 0,
                                 [(label[:w], "panel_dim")], w,
                                 bg_style="panel_dim")
        # permission modal
        if self.perm is not None:
            self._draw_perm(win, h, w)
        # input box (3 rows)
        box_y = h - 4
        mode = "CHAT" if (self.st is not None and self.st.in_chat) else "HOME"
        try:
            cfg = active_cfg(rt)
            modeline = "%s · %s" % (cfg.get("model") or "?",
                                    rt.cfg.get("active", "local"))
        except Exception:
            modeline = ""
        buf = self.editor.buf
        pos = self.editor.pos
        avail = max(w - 3, 1)
        start_ch = max(0, pos - avail + 1)
        visible = buf[start_ch:start_ch + avail]
        for r in range(3):
            self._draw_spans(win, box_y + r, 0, [], w, bg_style="panel_dim")
            self._draw_spans(win, box_y + r, 0, [("▌", "user_edge")], 1,
                             bg_style="panel_dim")
        self._draw_spans(win, box_y, 0,
                         [("▌", "user_edge"), (" " + visible, "panel")], w,
                         bg_style="panel_dim")
        busy_note = ""
        if self.busy:
            busy_note = " · working" + "." * (self._spin % 4)
        self._draw_spans(win, box_y + 1, 2,
                         [(mode, "accent_b"),
                          ("  " + modeline + busy_note, "panel_dim")],
                         max(w - 2, 0), bg_style="panel_dim")
        # footer hints
        if self.perm is not None:
            hints = [("↑↓", "text"), (" choose  ", "dim"),
                     ("enter", "text"), (" confirm  ", "dim"),
                     ("esc", "text"), (" deny", "dim")]
        elif self.busy:
            hints = [("esc", "text"), (" interrupt  ", "dim"),
                     ("pgup/pgdn", "text"), (" scroll", "dim")]
        else:
            hints = [("esc", "text"), (" clear  ", "dim"),
                     ("ctrl+c", "text"), (" quit  ", "dim"),
                     ("pgup/pgdn", "text"), (" scroll  ", "dim"),
                     ("/", "text"), (" commands", "dim")]
        self._draw_spans(win, h - 1, 1, hints, w - 1)
        # cursor into the input box (hidden while the modal is up)
        if self.perm is None:
            try:
                curses.curs_set(1)
                win.move(box_y, 2 + (pos - start_ch))
            except curses.error:
                pass
        else:
            try:
                curses.curs_set(0)
            except curses.error:
                pass

    def _draw_perm(self, win, h, w):
        desc = self.perm["desc"]
        key = self.perm["key"]
        box_w = max(30, min(w - 4, 72))
        desc_lines = _wrap_text("Allow: " + desc, box_w - 4)
        a_label = ("Always - '%s', this session" % key) if key != desc \
            else "Always - this exact action, this session"
        options = [("y", "Yes - this once"), ("a", a_label), ("n", "No")]
        box_h = len(desc_lines) + len(options) + 3
        top = max((h - box_h) // 2, 1)
        left = max((w - box_w) // 2, 0)
        for r in range(box_h):
            self._draw_spans(win, top + r, left, [], box_w,
                             bg_style="panel_dim")
            self._draw_spans(win, top + r, left, [("▌", "user_edge")], 1,
                             bg_style="panel_dim")
        self._draw_spans(win, top, left + 2,
                         [("Permission", "accent_b")], box_w - 2,
                         bg_style="panel_dim")
        for i, ln in enumerate(desc_lines):
            self._draw_spans(win, top + 1 + i, left + 2, [(ln, "panel")],
                             box_w - 2, bg_style="panel_dim")
        for i, (k, label) in enumerate(options):
            y = top + 1 + len(desc_lines) + i
            sel = self.perm["sel"] == i
            marker = "› " if sel else "  "
            self._draw_spans(
                win, y, left + 2,
                [(marker + label, "sel" if sel else "panel")],
                box_w - 4, bg_style=None if sel else "panel_dim")

    # -- main loop ---------------------------------------------------------
    def main(self, win):
        self._startup_state()
        try:
            curses.curs_set(1)
        except curses.error:
            pass
        win.keypad(True)
        try:
            curses.mousemask(curses.ALL_MOUSE_EVENTS
                             | getattr(curses, "REPORT_MOUSE_POSITION", 0))
        except Exception:
            pass
        self.attrs = _init_palette()
        win.timeout(40)
        last_busy_tick = time.monotonic()
        last_size_check = time.monotonic()
        while not self.quit:
            if self._endwin_line is not None:
                line, self._endwin_line = self._endwin_line, None
                self._do_endwin(win, line)
            self._drain()
            if time.monotonic() - last_size_check > 0.4:
                # a resize can be missed while a turn or an endwin
                # command holds the terminal — self-heal when the
                # window size and the terminal size disagree
                last_size_check = time.monotonic()
                try:
                    size = os.get_terminal_size(1)
                    if (size.lines, size.columns) != win.getmaxyx():
                        self._apply_resize(win)
                except Exception:
                    pass
            try:
                ch = win.get_wch()
            except curses.error:
                ch = None
            except KeyboardInterrupt:
                if self.busy:
                    cancel_agent(self.rt)
                else:
                    self.quit = True
                ch = None
            if ch is not None:
                self._on_key(win, ch)
            if self.busy and time.monotonic() - last_busy_tick > 0.25:
                self._spin += 1
                last_busy_tick = time.monotonic()
                self.dirty = True
            if self.dirty:
                self._draw(win)
                win.refresh()
                self.dirty = False
        save_session(self.rt, self.st.session, self.st.history)
        # Persist the editor's history (the classic save_completion_history
        # calls inside dispatch hold readline's stale copy in this UI).
        try:
            with open(HISTORY_PATH, "w", encoding="utf-8") as f:
                for ln in self.editor.history[-2000:]:
                    f.write(ln + "\n")
        except Exception:
            pass


def _curses_available():
    if curses is None:
        return False
    try:
        if not (sys.stdout.isatty() and sys.stdin.isatty()):
            return False
    except Exception:
        return False
    return os.environ.get("TERM", "") not in ("", "dumb")


def run_app(rt):
    """Run the fullscreen UI. Returns True when it ran (the user quit
    normally); False when it cannot start, so the caller falls back to
    the classic REPL. Hooks and the COLOR flag are restored on exit."""
    if not _curses_available():
        return False
    app = _App(rt)
    saved = (rt.on_permission, rt.on_tool, rt.ui_home, rt.ui_run_turn)
    saved_color = _tui.COLOR
    rt.on_permission = app.on_permission
    rt.ui_home = app.show_home
    rt.ui_run_turn = app.run_turn
    _tui.COLOR = False
    try:
        curses.wrapper(app.main)
        return True
    except Exception as e:
        try:
            curses.endwin()
        except Exception:
            pass
        print("(fullscreen UI failed: %s - classic UI instead)" % e)
        return False
    finally:
        rt.on_permission, rt.on_tool, rt.ui_home, rt.ui_run_turn = saved
        _tui.COLOR = saved_color
