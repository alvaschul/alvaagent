import builtins
import datetime
import getpass
import json
import os
import select
import shutil
import subprocess
import sys
import textwrap
import urllib.error
import urllib.request
import warnings

from alvaagent.config import (
    PROVIDERS, DEFAULT_CFG, FIRST_RUN_CFG, DEFAULT_SKIN,
    active_cfg, save_state,
)
from alvaagent.store import (
    get as store_get, set as store_set, TODO_KEY, MEM_PREFIX, FEEDBACK_KEY,
    IMPROVEMENT_KEY, HISTORY_KEY, ACTIVE_SESSION_KEY,
)
from alvaagent.permissions import (
    classify_command, PROJECT_DIR, permission_key,
)
from alvaagent.skills import (
    skill_list, skill_read, skill_install, skill_sync_repo,
)
from alvaagent.tools import (
    _ADVANCED_TOOL_NAMES, visible, TOOLS,
    tool_file_read, tool_file_write, tool_file_edit, tool_todo_list,
    tool_todo_add, tool_todo_toggle, tool_todo_remove, tool_memory_save,
    tool_memory_recall, tool_feedback, tool_improvement_set,
    tool_improvement_done, tool_reflect, tool_calculator,
)
from alvaagent.client import (
    SYSTEM_PROMPT, _readable_error, fetch_models, provider_url_error,
    _open_provider_request,
)
from alvaagent.sessions import (
    estimate_tokens, context_usage, sessions_map, save_session,
)
from alvaagent.trace import read_trace
from alvaagent.tui import (
    compress_now, SKINS, C, col, p_info, p_err, p_ok, p_warn,
    set_active_skin,
)
from alvaagent.util import mask_key, _fmt_k
import alvaagent.tui as _tui


def ask(label, current):
    try:
        v = input("    %s [%s]: " % (label, current)).strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return current
    return v if v else current


def parse_key(v, current):
    """Resolve a key-prompt answer: '' keeps, 'none'/'clear'/'-' clears, else replaces."""
    if v == "":
        return current
    if v.lower() in ("none", "clear", "-"):
        return ""
    return v


def ask_key(current):
    """Compatibility wrapper for hidden API-key input; Enter keeps the key."""
    return _ask_hidden_api_key(current, keep_current=True)


_REAL_INPUT = builtins.input


def _panel_row(segments, inner, border):
    """One row of a bordered panel. `segments` are (text, color) pairs
    (color None = plain text); the row is padded to `inner` visible cells
    and closed with the right border."""
    vis = sum(len(t) for t, _ in segments)
    body = "".join(col(c, t) if c else t for t, c in segments)
    return (col(border, "│") + " " + body
            + " " * max(0, inner - vis) + " " + col(border, "│"))


def _fill_row(segments, width, bg):
    """One row of the filled permission panel (OpenCode style): segment
    texts laid out on a solid background, padded to the full panel width.
    Colors are emitted without resets between segments (a reset would
    clear the background fill); a single reset closes the row."""
    vis = sum(len(t) for t, _ in segments)
    if not _tui.COLOR:
        return "".join(t for t, _ in segments) + " " * max(0, width - vis)
    out = [bg]
    for t, fg in segments:
        if fg:
            out.append(fg)
        out.append(t)
    out.append(" " * max(0, width - vis))
    out.append(_tui.C.RESET)
    return "".join(out)


def _perm_read_key():
    """Read one keypress from the raw terminal: 'up', 'down', 'enter',
    'esc', a single (lowercased) character, or '' for EOF/unknown keys."""
    b = os.read(0, 1)
    if not b:
        return ""
    if b in (b"\r", b"\n"):
        return "enter"
    if b in (b"\x03", b"\x04"):  # Ctrl+C / Ctrl+D deny, like Esc
        return "esc"
    if b != b"\x1b":
        return b.decode("utf-8", "ignore").lower()
    # An arrow key's tail is already buffered; a bare Esc is not.
    if not select.select([0], [], [], 0.05)[0]:
        return "esc"
    b2 = os.read(0, 1)
    if b2 == b"O":  # SS3 (application cursor keys)
        b3 = os.read(0, 1)
        return {b"A": "up", b"B": "down"}.get(b3, "")
    if b2 != b"[":
        return ""
    b3 = os.read(0, 1)
    if b3 == b"A":
        return "up"
    if b3 == b"B":
        return "down"
    while b3 and not (0x40 <= b3[0] <= 0x7E):  # swallow rest of the CSI
        b3 = os.read(0, 1)
    return ""


def _perm_select(options, read_key, redraw):
    """Selection loop for the permission panel (pure logic; the terminal
    wiring lives in _ask_permission_panel). Starts on the last row (the
    safe default), clamps at both ends, returns the chosen option value,
    or None for Esc/EOF."""
    sel = len(options) - 1
    redraw(sel)
    while True:
        k = read_key()
        if k == "" or k == "esc":
            return None
        if k in ("up", "k"):
            sel = max(0, sel - 1)
        elif k in ("down", "j"):
            sel = min(len(options) - 1, sel + 1)
        elif k == "enter":
            return options[sel]
        elif k in options:
            return k
        else:
            continue
        redraw(sel)


def _ask_permission_panel(desc, key):
    """OpenCode-style filled modal: a solid panel with the action and a
    selectable option list (arrows/j/k + Enter, or the y/a/n keys
    directly; Esc denies). Returns 'y', 'a' or 'n'."""
    import termios
    import tty
    skin = _tui.CUR_SKIN
    term = _tui._term_width()
    width = max(30, min(term - 2, 72))
    margin = " " * max(0, (term - width) // 2)
    bg = _tui.C.BG % 238
    accent_bg = skin["accent"].replace("38;5;", "48;5;", 1)
    fg_dim = _tui.C.FG % 244
    black = _tui.C.BOLD + (_tui.C.FG % 16)
    a_label = ("Always - '%s', this session" % key) if key != desc \
        else "Always - this exact action, this session"
    options = [("y", "Yes - this once"), ("a", a_label), ("n", "No")]

    def row(segments, row_bg=None):
        return margin + _fill_row(segments, width, row_bg or bg)

    def option_rows(sel):
        rows = []
        for i, (k, label) in enumerate(options):
            chunks = textwrap.wrap(label, width - 7,
                                   break_long_words=False,
                                   break_on_hyphens=False) or [""]
            for j, chunk in enumerate(chunks):
                if i == sel:
                    body = ("  ● " if j == 0 else "    ") \
                        + ((k + "  ") if j == 0 else "   ") + chunk
                    rows.append(row([(body, black)], accent_bg))
                elif j == 0:
                    rows.append(row(
                        [("    ", None), (k + "  ", skin["accent"]),
                         (chunk, skin["code"])]))
                else:
                    rows.append(row([("       " + chunk, skin["code"])]))
        return rows

    out = sys.stdout
    opt_lines = len(option_rows(0))
    print()
    print()
    title = "Permission required"
    blank = row([])
    out.write(blank + "\n")
    out.write(row(
        [("  " + title, _tui.C.BOLD + (_tui.C.FG % 255)),
         (" " * (width - len(title) - 7), None), ("esc", fg_dim)]) + "\n")
    out.write(blank + "\n")
    for chunk in textwrap.wrap(desc, width - 4, break_long_words=True,
                               break_on_hyphens=False) or [""]:
        out.write(row([("  " + chunk, skin["code"])]) + "\n")
    out.write(blank + "\n")
    for r in option_rows(len(options) - 1):
        out.write(r + "\n")
    out.write(blank + "\n")
    footer = "  ↑/↓ select · Enter confirm · Esc no" if width >= 44 \
        else "  ↑/↓ select · Enter ok"
    out.write(row([(footer, fg_dim)]) + "\n")
    out.write(blank + "\n")
    out.flush()

    def redraw(sel):
        buf = ["\x1b[%dA" % (opt_lines + 3)]
        for r in option_rows(sel):
            buf.append("\r" + r + "\n")
        buf.append("\x1b[%dB" % 3)
        out.write("".join(buf))
        out.flush()

    fd = sys.stdin.fileno()
    attrs = termios.tcgetattr(fd)
    tty.setraw(fd)
    try:
        out.write("\x1b[?25l")  # hide the cursor while selecting
        out.flush()
        choice = _perm_select([k for k, _ in options],
                              _perm_read_key, redraw)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, attrs)
        out.write("\x1b[?25h")
        out.flush()
    return choice or "n"


def _perm_interactive():
    """True when the selectable modal can run: a real terminal on both
    ends and the genuine input() still in place. Tests and embedders
    replace builtins.input, and they get the text prompt instead."""
    try:
        return (bool(sys.stdin.isatty()) and bool(sys.stdout.isatty())
                and builtins.input is _REAL_INPUT)
    except Exception:
        return False


def _ask_permission_text(desc, key):
    """Bordered text prompt (the fallback for pipes, tests and
    embedders): prints the panel, reads one line, returns the raw
    answer ('' on EOF/interrupt)."""
    skin = _tui.CUR_SKIN
    border = skin["border"]
    width = _tui._term_width()
    inner = width - 4
    print()
    print(col(border, "╭" + "─" * (width - 2) + "╮"))
    print(_panel_row([("Permission required", skin["err"])], inner, border))
    for chunk in textwrap.wrap(desc, inner, break_long_words=True,
                               break_on_hyphens=False) or [""]:
        print(_panel_row([(chunk, None)], inner, border))
    print(_panel_row([], inner, border))
    a_label = ("Always - '%s', this session" % key) if key != desc \
        else "Always - this exact action, this session"
    for k, label in (("y", "Yes - this once"), ("a", a_label), ("n", "No")):
        chunks = textwrap.wrap(label, inner - 3, break_long_words=False,
                               break_on_hyphens=False) or [""]
        print(_panel_row([(k + "  ", skin["accent"]), (chunks[0], None)],
                         inner, border))
        for chunk in chunks[1:]:
            print(_panel_row([("   ", None), (chunk, None)], inner, border))
    print(col(border, "╰" + "─" * (width - 2) + "╯"))
    try:
        return input("    allow? [y/N/a]: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return ""


def ask_permission(rt, desc):
    """Interactive permission prompt used as rt.on_permission in the REPL.

    On a real terminal this is a selectable filled modal (OpenCode
    style); anywhere else it is the bordered text panel above. Either
    way: y approves this exact action (remembered exactly for this
    session); a approves this *kind* of action for the rest of the
    session (see permissions.permission_key — e.g. every `git commit`,
    or writes inside one folder); anything else denies.
    """
    sp = rt.spinner
    was_running = sp is not None
    if sp:
        sp.stop()
    key = permission_key(desc)
    v = None
    from_panel = False
    if _perm_interactive():
        try:
            v = _ask_permission_panel(desc, key)
            from_panel = True
        except Exception:
            v = None
    if v is None:
        v = _ask_permission_text(desc, key)
    if was_running and sp:
        sp.start()
    if v in ("a", "allow", "always", "2"):
        rt.approved_keys.add(key)
        rt.approved.add(desc)
        print(textwrap.fill(
            "(always for '%s' this session - restart to reset)" % key,
            width=_tui._term_width(), initial_indent="    ",
            subsequent_indent="    "))
        return True
    if v in ("y", "yes", "1"):
        print(textwrap.fill(
            "(remembered for this session - restart to reset)",
            width=_tui._term_width(), initial_indent="    ",
            subsequent_indent="    "))
        rt.approved.add(desc)
        return True
    if from_panel:
        print("    (denied)")
    return False


# ---------------- slash commands ----------------
def pick_model(rt, base_url, api_key, current, fetch=True):
    """Fetch the models for an endpoint+key and let the user pick one.

    With fetch=False (endpoint unchanged), just ask for the model id directly.
    """
    if fetch:
        try:
            models = fetch_models(rt, base_url, api_key)
        except Exception as e:
            p_info("  (couldn't fetch models: %s)" % e)
            return ask("model", current)
        if not models:
            p_info("  (endpoint reported no models)")
            return ask("model", current)
        print("  available models:")
        for i, m in enumerate(models):
            mark = "   <- current" if m == current else ""
            print("    %2d) %s%s" % (i, m, mark))
        keep = current or "(none)"
        try:
            choice = input("    pick a model [0-%d, Enter=keep %s]: " % (len(models) - 1, keep)).strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return current
        if choice == "":
            return current
        if choice in models:
            return choice
        try:
            idx = int(choice)
            if 0 <= idx < len(models):
                return models[idx]
        except ValueError:
            pass
        p_info("  invalid choice - keeping %s" % keep)
        return current
    return ask("model", current)


def cmd_models(rt):
    cfg = active_cfg(rt)
    if not (cfg.get("base_url") or "").rstrip("/"):
        p_err("no base url configured for '%s' - run /provider %s" % (rt.cfg["active"], rt.cfg["active"]))
        return
    cfg["model"] = pick_model(rt, cfg.get("base_url", ""), cfg.get("api_key", ""), cfg.get("model", ""))
    save_state(rt)
    p_ok("saved [OK]")


# (name, one-line description) for every slash command. _SLASH_COMMANDS is
# derived from this table so the readline completer, the LineReader's live
# suggestion list, and /help can never drift apart on the command set.
SLASH_COMMAND_INFO = [
    ("/help", "show help"),
    ("/chat", "open the current conversation"),
    ("/home", "return to task home"),
    ("/config", "edit the active provider"),
    ("/provider", "list profiles or switch provider"),
    ("/models", "fetch + pick a model"),
    ("/test", "test the provider connection"),
    ("/skin", "list / switch the UI skin"),
    ("/sessions", "list saved sessions"),
    ("/session", "switch to (or create) a session"),
    ("/new", "start a fresh session"),
    ("/clear", "wipe the current conversation"),
    ("/context", "context meter + settings"),
    ("/compress", "summarize older messages to free context"),
    ("/tools", "list the agent's tools / switch tool mode"),
    ("/trace", "show the last agent-trace lines"),
    ("/todos", "show the to-do list"),
    ("/todo", "add a task"),
    ("/memory", "show saved memory facts"),
    ("/skills", "list saved skills"),
    ("/skill", "delete a skill / list categories"),
    ("/install_skill", "install a skill from a URL or .md file"),
    ("/feedback", "record feedback on the last response"),
    ("/reflect", "review feedback + improvements"),
    ("/self-test", "run the harness self-test suite"),
    ("/improve", "manage self-improvement areas"),
    ("/multi", "multi-line input"),
    ("/export", "save the conversation as a text file"),
    ("/scroll", "browse the conversation with a pager"),
    ("/redo", "re-run the last request"),
    ("/notes", "summarize selected notes files"),
    ("/stop", "cancel the running request"),
    ("/exit", "leave the agent"),
    ("/quit", "leave the agent"),
]

_SLASH_COMMANDS = [name for name, _desc in SLASH_COMMAND_INFO]


def slash_suggestions(prefix):
    """All (name, description) pairs whose name starts with prefix.

    Powers the LineReader's live suggestion list while a slash command is
    being typed. An exact single match is NOT a suggestion (the command is
    already fully typed), so it returns an empty list for it.
    """
    p = (prefix or "").lower()
    out = [(n, d) for n, d in SLASH_COMMAND_INFO if n.startswith(p)]
    if len(out) == 1 and out[0][0] == p:
        return []
    return out


def cmd_skin(rt, rest):
    """List or switch the UI skin (persisted in config.json)."""
    arg = rest.strip().lower()
    if not arg or arg in ("ls", "list"):
        print("  skins:")
        for name, sk in SKINS.items():
            mark = "   <- active" if (rt.cfg.get("skin") or DEFAULT_SKIN) == name else ""
            print("    %-10s %s%s" % (name, sk["desc"], mark))
        print("  usage: /skin <name>")
        return
    if arg not in SKINS:
        p_err("unknown skin '%s' - see /skin" % arg)
        return
    rt.cfg["skin"] = arg
    rt.skin = arg
    save_state(rt)
    set_active_skin(rt)
    p_ok("skin set to '%s' [OK]" % arg)


def cmd_sessions(rt):
    """List saved sessions (name, message count, last updated)."""
    sess = sessions_map(rt)
    if not sess:
        print("  (no sessions yet - /session <name> starts one)")
        return
    active = store_get(rt, ACTIVE_SESSION_KEY, "default")
    print("  sessions (%d):" % len(sess))
    for name in sorted(sess, key=lambda n: (sess[n].get("updated") or ""), reverse=True):
        rec = sess[name]
        n = len(rec.get("messages") or [])
        upd = (rec.get("updated") or "")[11:16] or "?"
        mark = ">" if name == active else " "
        print("   %s %-22s %3d msgs | %s" % (mark, name[:22], n, upd))
    print("  usage: /session <name> | /session rm <name> | /session rename <old> <new>")


def cmd_context(rt, rest, history):
    """Context usage for the active provider + its settings."""
    cfg = active_cfg(rt)
    parts = rest.strip().split(None, 1)
    sub = parts[0].lower() if parts else ""
    val = parts[1].strip() if len(parts) > 1 else ""
    if sub == "window":
        if not val:
            p_err("usage: /context window <tokens>  (0 = auto-detect from the model)")
            return
        try:
            w = int(float(val))
        except (ValueError, OverflowError):
            p_err("usage: /context window <tokens>  (0 = auto-detect from the model)")
            return
        cfg["context_window"] = w
        save_state(rt)
        p_ok("context window set to %s [OK]" % (_fmt_k(w) if w else "auto"))
        return
    if sub in ("auto", "autocompress", "auto-compress"):
        cfg["auto_compress"] = not cfg.get("auto_compress", True)
        save_state(rt)
        p_ok("auto-compress %s [OK]" % ("on" if cfg["auto_compress"] else "off"))
        return
    tokens, window = context_usage(rt, history)
    pct = tokens * 100 // window if window else 0
    print("  context usage:")
    print("    system prompt : ~%s tokens" % _fmt_k(estimate_tokens(SYSTEM_PROMPT)))
    print("    conversation  : %s tokens (%d messages)"
          % (_fmt_k(tokens - estimate_tokens(SYSTEM_PROMPT)), len(history)))
    print("    total         : %s / %s  (%d%%)" % (_fmt_k(tokens), _fmt_k(window), pct))
    print("  settings ('%s'):" % rt.cfg["active"])
    print("    context window: %s   (/context window <n> to override)" % _fmt_k(window))
    print("    auto-compress : %s  at 75%% of the window   (/context autocompress toggles)"
          % ("on" if cfg.get("auto_compress", True) else "off"))
    if pct >= 85:
        p_warn("context is %d%% full - /new starts a fresh session | /compress summarizes now" % pct)


def cmd_compress(rt, history, session):
    """Manually summarize older messages to free context (persists immediately)."""
    if len(history) < 8:
        p_info("(conversation is short - nothing to compress)")
        return
    if compress_now(rt, history, force=True):
        save_session(rt, session, history)


def cmd_self_test(rt):
    """Run the harness self-test suite and show results.

    Tests calculator, sandbox, todo, memory, skills, command classification,
    file tools, and the feedback/improvement/reflect tools.
    """
    tests = [
        ("calculator basic", lambda: _check(tool_calculator("2+2")["ok"])),
        ("calculator sqrt", lambda: _check(tool_calculator("sqrt(144)")["ok"])),
        ("sandbox rejects div0", lambda: _check(_raises(lambda: tool_calculator("1/0")))),
        ("sandbox rejects complex", lambda: _check(_raises(lambda: tool_calculator("(-8)**0.5")))),
        ("todo add+list+remove", lambda: _check(_todo_check(rt))),
        ("memory save+recall", lambda: _check(_mem_check(rt))),
        ("skills list+read", lambda: _check(_skill_check(rt))),
        ("classify allow: ls", lambda: _check(classify_command("ls -la") == "allow")),
        ("classify ask: rm -rf", lambda: _check(classify_command("rm -rf /") == "ask")),
        ("classify ask: subshell", lambda: _check(classify_command("echo $(whoami)") == "ask")),
        ("file_read in project", lambda: _check(tool_file_read(rt, __file__)["ok"])),
        ("file_write temp", lambda: _check(_file_write_check(rt))),
        ("file_edit temp", lambda: _check(_file_edit_check(rt))),
        ("feedback+improvement+reflect", lambda: _check(_feedback_check(rt))),
    ]
    total = len(tests)
    passed = 0
    for name, fn in tests:
        try:
            ok = fn()
        except Exception as e:
            ok = False
            print("  [FAIL] %-35s -> %s" % (name, e))
            continue
        if ok:
            passed += 1
            print("  [PASS] %-35s" % name)
        else:
            print("  [FAIL] %-35s" % name)
    print("\n  %d/%d tests passed" % (passed, total))
    if passed == total:
        print("  self-test: ALL PASSED")
    else:
        print("  self-test: %d FAILED" % (total - passed))
    return {"passed": passed, "total": total}


def _check(cond):
    return bool(cond)


def _raises(fn):
    """True when calling fn() raises an exception (used by self-test entries
    that assert a tool rejects bad input)."""
    try:
        fn()
    except Exception:
        return True
    return False


def _todo_check(rt):
    r = tool_todo_add(rt, "self-test-todo")
    if not r.get("ok"):
        return False
    items = tool_todo_list(rt).get("todos", [])
    found = any(t.get("text") == "self-test-todo" and not t.get("done") for t in items)
    tool_todo_remove(rt, len(items) - 1)
    return found


def _mem_check(rt):
    r = tool_memory_save(rt, "self-test-mem", "hello")
    if not r.get("ok"):
        return False
    v = tool_memory_recall(rt, "self-test-mem").get("value")
    tool_memory_save(rt, "self-test-mem", "")
    return v == "hello"


def _skill_check(rt):
    skills = skill_list(rt).get("skills", [])
    if not skills:
        return True
    name = skills[0]["name"]
    r = skill_read(rt, name)
    return r.get("ok") and r.get("content")


def _file_write_check(rt):
    # stay inside PROJECT_DIR: /tmp is out-of-project and would trigger a
    # permission prompt (or a headless deny), which a self-test shouldn't do
    tmp = os.path.join(PROJECT_DIR, ".alva_sst_write.txt")
    r = tool_file_write(rt, tmp, "test")
    if not r.get("ok"):
        return False
    content = tool_file_read(rt, tmp).get("content", "")
    try:
        os.remove(tmp)
    except OSError:
        pass
    return content == "test"


def _file_edit_check(rt):
    tmp = os.path.join(PROJECT_DIR, ".alva_sst_edit.txt")
    tool_file_write(rt, tmp, "hello world")
    r = tool_file_edit(rt, tmp, "hello", "goodbye")
    if not r.get("ok"):
        try:
            os.remove(tmp)
        except OSError:
            pass
        return False
    content = tool_file_read(rt, tmp).get("content", "")
    try:
        os.remove(tmp)
    except OSError:
        pass
    return content == "goodbye world"


def _feedback_check(rt):
    r1 = tool_feedback(rt, "good", "self-test check")
    if not r1.get("ok"):
        return False
    fb = store_get(rt, FEEDBACK_KEY, [])
    if not fb or fb[-1].get("rating") != "good":
        return False
    r2 = tool_improvement_set(rt, "self-test-area", "fix something")
    if not r2.get("ok"):
        return False
    imps = store_get(rt, IMPROVEMENT_KEY, [])
    if not imps or imps[-1].get("area") != "self-test-area":
        return False
    r3 = tool_reflect(rt)
    if not r3.get("ok"):
        return False
    tool_improvement_done(rt, "self-test-area")
    return True


def _help_print(line=""):
    """Print one help line, word-wrapped to the terminal width.

    Help lines are laid out on a 27-column command field. On a narrow
    (Termux) screen the raw line is longer than the terminal, which then
    hard-wraps it mid-word with the overflow dumped at column 0. Wrap the
    description on word boundaries instead, with a hanging indent aligned
    to the description column (or the line's own indent for prose lines).
    """
    width = max(40, shutil.get_terminal_size((80, 24)).columns)
    if len(line) <= width:
        print(line)
        return
    if line[26:27] == " " and line[27:28] not in ("", " "):
        chunks = textwrap.wrap(line[27:], width - 27,
                               break_long_words=False,
                               break_on_hyphens=False) or [""]
        print(line[:27] + chunks[0])
        for chunk in chunks[1:]:
            print(" " * 27 + chunk)
        return
    indent = line[:len(line) - len(line.lstrip())]
    chunks = textwrap.wrap(line.strip(), width - len(indent),
                           break_long_words=False,
                           break_on_hyphens=False) or [""]
    for chunk in chunks:
        print(indent + chunk)


def cmd_help():
    _help_print("  commands:")
    _help_print("    /help /?               this help")
    _help_print("    /chat                  open the current conversation")
    _help_print("    /home                  return to task home")
    _help_print("    /sessions              list saved sessions (name | messages | updated)")
    _help_print("    /session <name>        switch to (or create) a session")
    _help_print("    /session rm <name>     delete a session      /session rename <old> <new>")
    _help_print("    /new                   start a fresh session (the current one is saved)")
    _help_print("    /clear                 wipe the current conversation")
    _help_print("    /context               context meter + settings (window, auto-compress)")
    _help_print("    /compress              summarize older messages to free context now")
    _help_print("    /multi                 multi-line input ('.' on its own line submits)")
    _help_print("    /export                save the conversation as a text file")
    _help_print("    /scroll                browse the conversation with a pager (q to exit)")
    _help_print("    /notes                 summarize selected files from ./notes to ./summary.md")
    _help_print("    /notes resume          resume a checkpointed notes task")
    _help_print("    /notes stop|status     stop or inspect a saved notes task")
    _help_print("    /redo                  re-run the last request (regenerates the answer)")
    _help_print("    /provider add          guided setup for a provider profile")
    _help_print("    /provider [name]       list profiles or switch to one")
    _help_print("    /provider rm <name>    delete a provider")
    _help_print("    /config                edit the ACTIVE provider (base url, key, model, temp)")
    _help_print("    /models                fetch + pick a model for the active provider")
    _help_print("    /test                  test the active provider's connection")
    _help_print("    /skin [name]           list / switch the UI skin (midnight, ember, ocean, daylight)")
    _help_print("    (at the api key prompt, type 'none' to clear the key)")
    _help_print("    /tools                 list the agent's tools (and switch mode: /tools full|core)")
    _help_print("    /trace [n]             show the last n agent-trace lines (default 15)")
    _help_print("    /todos                 show the to-do list")
    _help_print("    /todo <text>           add a task")
    _help_print("    /todo done <i>         toggle task i      /todo rm <i>   remove task i")
    _help_print("    /todo clear            empty the list")
    _help_print("    /memory                show saved memory facts")
    _help_print("    /skills                list saved skills (grouped by category)")
    _help_print("    /skills install <u>    install a skill from a URL or local .md [category]")
    _help_print("    /skills sync <repo>    bulk-import a whole skills git repo [subdir]")
    _help_print("    /skill rm <name>       delete a skill (name or category/name)")
    _help_print("    /skill category [n]    list categories / show skills in category n")
    _help_print("    /install_skill <u>     install a skill from a URL or local .md file")
    _help_print("    /feedback <good|bad>   record feedback on the last response")
    _help_print("    /reflect               review feedback + improvements, propose actions")
    _help_print("    /improve               manage self-improvement areas (list/add/done)")
    _help_print("    /self-test             run harness self-test suite (validate after edits)")
    _help_print("    /stop                  cancel the running request")
    _help_print("    /exit  /quit           leave the agent")
    _help_print("    Tab                    completes slash commands")
    _help_print("    Ctrl+C                 while a request runs: cancel it (same as /stop)")


def cmd_config(rt):
    cfg = active_cfg(rt)
    print("  provider '%s' settings:" % rt.cfg["active"])
    print("    base url    : " + cfg.get("base_url", ""))
    print("    api key     : " + mask_key(cfg.get("api_key", "")))
    print("    model       : " + cfg.get("model", ""))
    print("    temperature : " + str(cfg.get("temperature", 0.7)))
    print("    context     : " + (_fmt_k(cfg.get("context_window", 0)) if cfg.get("context_window") else "auto"))
    print("    auto-compress: " + ("on" if cfg.get("auto_compress", True) else "off"))
    print("  (Enter keeps the current value; at the api key prompt type 'none' to clear it)")
    base = ask("base url", cfg.get("base_url", ""))
    problem = provider_url_error(base)
    if problem:
        p_err(problem + "; settings were not changed")
        return
    key = _ask_hidden_api_key(cfg.get("api_key", ""), keep_current=True)
    if key is None:
        p_info("  configuration edit cancelled; settings were not changed")
        return
    unchanged = (base == (cfg.get("base_url") or "") and key == (cfg.get("api_key") or "") and bool(cfg.get("model")))
    cfg["base_url"], cfg["api_key"] = base, key
    cfg["model"] = pick_model(rt, base, key, cfg.get("model", ""), fetch=not unchanged)
    try:
        cfg["temperature"] = float(ask("temperature", str(cfg.get("temperature", 0.7))))
    except ValueError:
        pass
    try:
        cfg["context_window"] = int(float(ask("context window (tokens, 0=auto)", str(cfg.get("context_window") or 0))))
    except (ValueError, OverflowError):
        pass
    ac = ask("auto-compress near the context limit (y/n)",
             "y" if cfg.get("auto_compress", True) else "n").strip().lower()
    cfg["auto_compress"] = ac in ("y", "yes", "on", "1", "true")
    save_state(rt)
    p_ok("saved [OK]")


def _list_providers(rt):
    profiles = rt.cfg["profiles"]
    if not profiles:
        print("  (no providers configured)")
        return
    print("  providers:")
    for name, p in profiles.items():
        mark = "   <- active" if name == rt.cfg["active"] else ""
        print("    %-12s %s | model %s | key %s%s"
              % (name, p.get("base_url") or "(no base)",
                 p.get("model") or "-", mask_key(p.get("api_key", "")), mark))
    print("  usage: /provider add | /provider <name> (switch) | /provider rm <name>")
    print("  presets: openai | groq | openrouter | gemini | custom")


def _prompt_value(prompt):
    try:
        return input(prompt).strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return None


def _choose_provider_kind():
    choices = list(PROVIDERS)
    print("  choose a built-in provider or custom endpoint:")
    print("  at any setup prompt, type 'cancel' or press Ctrl+C to leave settings unchanged")
    for i, name in enumerate(choices, 1):
        label = PROVIDERS[name]["label"]
        print("    %d) %s (%s)" % (i, label, name))
    while True:
        value = _prompt_value("    provider [1-%d, name, or cancel]: " % len(choices))
        if value is None or value.lower() == "cancel":
            return None
        key = value.lower()
        if key in choices:
            return key
        if key.isdigit() and 1 <= int(key) <= len(choices):
            return choices[int(key) - 1]
        p_info("  choose one of the listed providers, or type its name")


def _provider_profile_name(rt, default):
    while True:
        value = _prompt_value("    profile name [%s, or cancel]: " % default)
        if value is None or value.lower() == "cancel":
            return None
        name = (value or default).strip().lower()
        if not name or any(ch.isspace() for ch in name):
            p_info("  use a non-empty name without spaces")
            continue
        if name in rt.cfg["profiles"]:
            p_info("  a profile named '%s' already exists; choose another name" % name)
            continue
        return name


def _ask_hidden_api_key(current="", keep_current=False, allow_cancel=False):
    # getpass falls back to echoed input when no controlling terminal exists;
    # refuse that fallback rather than risk printing a credential.
    if not getattr(sys.stdin, "isatty", lambda: False)():
        p_err("hidden API-key input requires an interactive terminal; no key was read")
        return None
    prompt = "    API key (input hidden; blank if not required): "
    if keep_current:
        prompt = "    API key (input hidden; Enter keeps, 'none' clears): "
    if allow_cancel:
        prompt = "    API key (input hidden; blank if not required, 'cancel' stops setup): "
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            value = getpass.getpass(prompt).strip()
        if allow_cancel and value.lower() == "cancel":
            return None
        return parse_key(value, current) if keep_current else value
    except getpass.GetPassWarning:
        p_err("terminal cannot disable input echo; no key was read")
        return None
    except (EOFError, KeyboardInterrupt):
        print()
        return None


def _ask_manual_model():
    while True:
        model = _prompt_value("    model id (or 'cancel'): ")
        if model is None or model.lower() == "cancel":
            return None
        if model:
            return model
        p_info("  enter a model id or type 'cancel'")


def _choose_new_provider_model(rt, base_url, api_key, default_model):
    while True:
        try:
            models = fetch_models(rt, base_url, api_key)
            discovery_failed = not models
        except Exception:
            models = []
            discovery_failed = True

        if discovery_failed:
            p_warn("model discovery failed or returned no models; the connection is not verified")
            choice = _prompt_value("    [r]etry discovery, [m]anual model id, [c]ancel: ")
            if choice is None or choice.lower() in ("c", "cancel", "q"):
                return None
            if choice.lower() in ("m", "manual"):
                return _ask_manual_model()
            if choice.lower() in ("r", "retry", ""):
                continue
            p_info("  choose retry, manual model id, or cancel")
            continue

        print("  available models:")
        for i, model in enumerate(models):
            display = str(model)
            if api_key:
                display = display.replace(api_key, "[redacted]")
            mark = "   <- suggested" if model == default_model else ""
            print("    %2d) %s%s" % (i, display, mark))
        choice = _prompt_value("    select a model [number/id, m=manual, r=retry, c=cancel]: ")
        if choice is None or choice.lower() in ("c", "cancel", "q"):
            return None
        if choice.lower() in ("m", "manual"):
            return _ask_manual_model()
        if choice.lower() in ("r", "retry"):
            continue
        if choice == "" and default_model in models:
            return default_model
        if choice in models:
            return choice
        try:
            index = int(choice)
            if 0 <= index < len(models):
                return models[index]
        except ValueError:
            pass
        p_info("  invalid model choice; select a listed model, manual entry, retry, or cancel")


def _test_provider_model(base_url, api_key, model, timeout=20):
    """Make a minimal chat completion; return a safe status, never response text."""
    base = (base_url or "").rstrip("/")
    if not base:
        return False, "no endpoint URL is configured"
    problem = provider_url_error(base)
    if problem:
        return False, problem
    if not model:
        return False, "no model is selected"
    body = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": "Reply with OK."}],
        "max_tokens": 1,
        "stream": False,
    }).encode("utf-8")
    req = urllib.request.Request(
        base + "/chat/completions", data=body,
        headers={"Authorization": "Bearer " + (api_key or ""),
                 "Content-Type": "application/json", "Accept-Encoding": "identity"},
        method="POST")
    try:
        with _open_provider_request(req, timeout=timeout) as response:
            data = json.loads(response.read().decode("utf-8", errors="replace"))
        if not isinstance(data, dict) or not isinstance(data.get("choices"), list) or not data["choices"]:
            return False, "endpoint returned an unexpected response"
        return True, "ok"
    except urllib.error.HTTPError as exc:
        return False, "HTTP %d" % exc.code
    except Exception as exc:
        return False, "network/response error (%s)" % type(exc).__name__


def _confirm_provider_test():
    p_warn("The one-token completion test will contact the provider and may incur a usage charge.")
    while True:
        choice = _prompt_value("    send the test request? [yes/no]: ")
        if choice is None or choice.lower() in ("no", "cancel"):
            return False
        if choice.lower() == "yes":
            return True
        p_info("  answer yes to send the request or no to leave settings unchanged")


def _guided_provider_add(rt):
    kind = _choose_provider_kind()
    if kind is None:
        p_info("  provider setup cancelled; settings and active provider were not changed")
        return
    preset = PROVIDERS[kind]
    name = _provider_profile_name(rt, kind)
    if name is None:
        p_info("  provider setup cancelled; settings and active provider were not changed")
        return

    base_url = preset["base"]
    if kind == "custom":
        base_url = _prompt_value("    OpenAI-compatible base URL (or 'cancel'): ")
        if base_url is None or base_url.lower() == "cancel":
            p_info("  provider setup cancelled; settings and active provider were not changed")
            return
        base_url = base_url.rstrip("/")
        if not base_url:
            p_err("base URL is required; nothing was saved")
            return

    problem = provider_url_error(base_url)
    if problem:
        p_err(problem + "; nothing was saved")
        return

    api_key = _ask_hidden_api_key(allow_cancel=True)
    if api_key is None:
        p_info("  provider setup cancelled; settings and active provider were not changed")
        return

    model = _choose_new_provider_model(rt, base_url, api_key, preset.get("model", ""))
    if model is None:
        p_info("  provider setup cancelled; settings and active provider were not changed")
        return

    while True:
        if not _confirm_provider_test():
            p_info("  provider setup cancelled; settings and active provider were not changed")
            return
        passed, reason = _test_provider_model(base_url, api_key, model)
        if passed:
            profile = dict(FIRST_RUN_CFG)
            profile.update(base_url=base_url, api_key=api_key, model=model)
            previous_active = rt.cfg["active"]
            rt.cfg["profiles"][name] = profile
            rt.cfg["active"] = name
            save_state(rt)
            try:
                with open(os.path.join(rt.data_dir, "config.json"), encoding="utf-8") as saved_file:
                    saved = json.load(saved_file)
                if saved.get("active") != name or saved.get("profiles", {}).get(name) != profile:
                    raise ValueError("saved provider profile did not match")
            except Exception:
                rt.cfg["profiles"].pop(name, None)
                rt.cfg["active"] = previous_active
                p_err("connection test passed, but the profile could not be saved; nothing changed")
                return
            p_ok("provider profile '%s' saved and now active [OK]" % name)
            return

        p_err("connection test failed (%s); profile was not saved" % reason)
        choice = _prompt_value("    [r]etry test, [m]anual model id, [c]ancel: ")
        if choice is None or choice.lower() in ("c", "cancel", "q"):
            p_info("  provider setup cancelled; settings and active provider were not changed")
            return
        if choice.lower() in ("m", "manual"):
            model = _ask_manual_model()
            if model is None:
                p_info("  provider setup cancelled; settings and active provider were not changed")
                return
            continue
        if choice.lower() in ("r", "retry", ""):
            continue
        p_info("  choose retry test, manual model id, or cancel")


def cmd_provider(rt, rest):
    profiles = rt.cfg["profiles"]
    arg, _, sub = rest.strip().partition(" ")
    arg = arg.strip().lower()
    sub = sub.strip()

    if arg in ("ls", "list"):
        _list_providers(rt)
        return
    if arg == "add":
        _guided_provider_add(rt)
        return
    if arg in ("rm", "remove", "del", "delete"):
        sub = sub.lower()
        if not sub:
            p_err("usage: /provider rm <name>")
            return
        if sub not in profiles:
            p_err("no provider named '%s'" % sub)
            return
        del profiles[sub]
        if rt.cfg["active"] == sub:
            rt.cfg["active"] = next(iter(profiles)) if profiles else "openai"
            if rt.cfg["active"] not in profiles:
                profiles[rt.cfg["active"]] = dict(DEFAULT_CFG)
        save_state(rt)
        p_ok("removed '%s' [OK]" % sub)
        return
    if not arg:
        _list_providers(rt)
        return

    # switch to an existing provider
    if arg in profiles:
        rt.cfg["active"] = arg
        save_state(rt)
        p_ok("switched to '%s' [OK]" % arg)
        return

    p_err("no provider named '%s' - run /provider add to create one" % arg)


def cmd_test(rt):
    cfg = active_cfg(rt)
    base = (cfg.get("base_url") or "").rstrip("/")
    if not base:
        p_err("no base url configured for '%s' - run /provider %s" % (rt.cfg["active"], rt.cfg["active"]))
        return
    req = urllib.request.Request(
        base + "/models",
        headers={"Authorization": "Bearer " + (cfg.get("api_key") or ""),
                 "Accept-Encoding": "identity"})
    try:
        with _open_provider_request(req, timeout=20) as r:
            data = json.loads(r.read().decode("utf-8", errors="replace"))
        n = len(data.get("data") or [])
        p_ok("Connected [OK] | %d model%s available" % (n, "" if n == 1 else "s"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        p_err("HTTP %d - %s" % (e.code, _readable_error(e.code, body)))
    except Exception as e:
        p_err("cannot reach API: %s" % e)


def cmd_tools(rt):
    """List the active tool set (only what the model can currently see)."""
    active = visible(rt)
    print("  tool mode: %s - %d/%d tools advertised to the model"
          % (rt.tool_mode, len(active), len(TOOLS)))
    for t in active:
        fn = t["function"]
        print("  %-14s %s" % (fn["name"], fn.get("description", "")))
    hidden = len(TOOLS) - len(active)
    if hidden:
        print("  hidden (%d advanced; /tools full to advertise, /tools core to revert): %s"
              % (hidden, ", ".join(sorted(_ADVANCED_TOOL_NAMES))))


def cmd_trace(rt, rest):
    """Print the last n lines of trace.log, oldest first (default 15)."""
    try:
        n = max(1, min(200, int(str(rest or "15").strip())))
    except ValueError:
        n = 15
    lines = read_trace(rt, n)
    if not lines:
        print("  (trace.log is empty - run some turns first)")
        return
    for ln in lines:
        try:
            rec = json.loads(ln)
        except Exception:
            print("  " + ln[:200])
            continue
        ev = rec.get("event", "?")
        rest_rec = {k: v for k, v in rec.items() if k not in ("event", "ts")}
        print("  %s %s" % (ev, json.dumps(rest_rec, ensure_ascii=False)[:220]))


def cmd_todos(rt):
    lst = tool_todo_list(rt).get("todos", [])
    if not lst:
        print("  (empty)")
        return
    for i, t in enumerate(lst):
        mark = "[x]" if t.get("done") else "[ ]"
        print("  %d %s %s" % (i, mark, t.get("text", "")))


def cmd_todo(rt, rest):
    parts = rest.split(None, 1)
    op = parts[0].lower() if parts else ""
    arg = parts[1].strip() if len(parts) > 1 else ""
    if not op or op in ("list", "ls", "show"):
        cmd_todos(rt)
        return
    if op in ("add", "a"):
        r = tool_todo_add(rt, arg)
        if r.get("ok"):
            p_ok("  added #%d: %s" % (r["index"], r["text"]))
        else:
            p_err("  " + r.get("error", "?"))
        return
    if op in ("done", "toggle", "t", "d"):
        try:
            r = tool_todo_toggle(rt, int(arg))
        except ValueError:
            p_err("  need an index, e.g. /todo done 0")
            return
        if r.get("ok"):
            p_ok("  #%d %s: %s" % (r["index"], "done" if r.get("done") else "undone", r.get("text", "")))
        else:
            p_err("  " + r.get("error", "?"))
        return
    if op in ("rm", "remove", "del", "delete"):
        try:
            r = tool_todo_remove(rt, int(arg))
        except ValueError:
            p_err("  need an index, e.g. /todo rm 0")
            return
        if r.get("ok"):
            p_ok("  removed #%d: %s" % (r.get("index", "?"), r.get("removed", {}).get("text", "")))
        else:
            p_err("  " + r.get("error", "?"))
        return
    if op == "clear":
        store_set(rt, TODO_KEY, [])
        p_ok("  list cleared")
        return
    p_err("  usage: /todo <text> | /todo done <i> | /todo rm <i> | /todo clear")


def cmd_memory(rt):
    facts = [(k[len(MEM_PREFIX):], v) for k, v in rt.store.items() if k.startswith(MEM_PREFIX)]
    if not facts:
        print("  (no saved facts)")
        return
    print("  %-16s %-20s %s" % ("Key", "Tags", "Value"))
    print("  " + "-"*50)
    for k, v in facts:
        val = v.get("value", v) if isinstance(v, dict) else v
        tags = ", ".join(v.get("tags", [])) if isinstance(v, dict) else ""
        print("  %-16s %-20s %s" % (k, tags, val))


def cmd_feedback(rt, rest):
    """Record feedback on the agent's last response.

    Usage: /feedback good | /feedback bad <notes> | /feedback neutral
    """
    parts = rest.strip().split(None, 1)
    if not parts:
        p_err("usage: /feedback <good|bad|neutral> [notes]")
        return
    rating = parts[0].lower()
    if rating not in ("good", "bad", "neutral"):
        p_err("rating must be good, bad, or neutral")
        return
    notes = parts[1] if len(parts) > 1 else ""
    r = tool_feedback(rt, rating, notes or None)
    if r.get("ok"):
        p_ok("feedback recorded: %s%s" % (rating, " - " + notes if notes else ""))
    else:
        p_err("  " + r.get("error", "?"))


def cmd_skills(rt, rest=""):
    arg = (rest or "").strip()
    if arg.startswith("install "):
        target = arg[len("install "):].strip()
        if not target:
            p_err("usage: /skills install <url|path> [category]")
            return
        parts = target.split(None, 1)
        r = skill_install(rt, parts[0], parts[1].strip() if len(parts) > 1 else None)
        if r.get("ok"):
            p_ok("installed skill '%s' [OK]" % r.get("name"))
            if r.get("category"):
                print("    category: %s" % r["category"])
        else:
            p_err("  " + r.get("error", "?"))
        return
    if arg.startswith("sync "):
        parts = arg[len("sync "):].strip().split(None, 1)
        if not parts:
            p_err("usage: /skills sync <repo-url> [subdir]")
            return
        r = skill_sync_repo(rt, parts[0], parts[1].strip() if len(parts) > 1 else None)
        if r.get("ok"):
            p_ok("synced %d skills from repo [OK]" % r.get("count"))
            for s in r.get("installed", []):
                print("    - %s%s" % (s["name"], (" (" + s["category"] + ")") if s.get("category") else ""))
            if r.get("errors"):
                for name, err in r.get("errors", []):
                    p_err("    %s: %s" % (name, err))
        else:
            p_err("  " + r.get("error", "?"))
        return
    if arg:
        cmd_skill_category(rt, arg)
        return
    skills = skill_list(rt).get("skills") or []
    if not skills:
        print("  (no skills yet - ask the agent to save one)")
        return
    # group by category
    by_cat = {}
    for s in skills:
        cat = s.get("category") or "(flat)"
        by_cat.setdefault(cat, []).append(s)
    print("  skills (%d):" % len(skills))
    for cat in sorted(by_cat):
        entries = by_cat[cat]
        print("    [%s] %d" % (cat, len(entries)))
        for s in entries:
            desc = s.get("description") or ""
            if desc:
                desc = "  " + desc[:55]
            tags = s.get("tags") or []
            tagstr = ("  " + ", ".join(str(t) for t in tags)) if tags else ""
            print("      - %s%s%s" % (col(C.BOLD, s["name"]),
                                      col(C.DIM, desc),
                                      col(C.DIM, tagstr)))


def cmd_skill_category(rt, rest):
    """List skills in a category, or list all categories."""
    arg = (rest or "").strip().lower()
    skills = skill_list(rt).get("skills") or []
    if arg in ("ls", "list", "show"):
        # list categories
        cats = {}
        for s in skills:
            c = s.get("category") or "(flat)"
            cats.setdefault(c, 0)
            cats[c] += 1
        if not cats:
            print("  (no skills yet)")
            return
        print("  categories (%d):" % len(cats))
        for c in sorted(cats):
            print("    %s  (%d skill%s)" % (col(C.BOLD, c if c != "(flat)" else "flat"),
                                             cats[c], "" if cats[c] == 1 else "s"))
        return
    if not arg:
        # no arg: list all categories
        cmd_skill_category(rt, "ls")
        return
    # show skills in one category
    cat_skills = [s for s in skills if (s.get("category") or "(flat)") == arg]
    if not cat_skills:
        p_err("no skills in category '%s'" % arg)
        return
    print("  category '%s' (%d skill%s):" % (arg, len(cat_skills),
                                              "" if len(cat_skills) == 1 else "s"))
    for s in cat_skills:
        desc = s.get("description") or ""
        if desc:
            desc = "  " + desc[:50]
        tags = s.get("tags") or []
        tagstr = ("  " + ", ".join(str(t) for t in tags)) if tags else ""
        print("      - %s%s%s" % (col(C.BOLD, s["name"]),
                                  col(C.DIM, desc),
                                  col(C.DIM, tagstr)))


def cmd_reflect(rt):
    """Review all feedback + improvement areas and propose actions."""
    fb = store_get(rt, FEEDBACK_KEY, [])
    imps = store_get(rt, IMPROVEMENT_KEY, [])
    if not fb and not imps:
        p_info("(no feedback or improvements yet)")
        return
    if fb:
        print("  --- recent feedback (%d entries) ---" % len(fb))
        for e in fb[-10:]:
            tag = {"good": "+", "bad": "-", "neutral": "~"}.get(e["rating"], "?")
            note = " - " + e["notes"] if e.get("notes") else ""
            print("    %s [%s]%s" % (tag, e["rating"], note))
    if imps:
        print("  --- improvement areas (%d) ---" % len(imps))
        for it in imps:
            mark = "[x]" if it.get("done") else "[ ]"
            print("    %s %s" % (mark, it["area"]))
            print("        -> %s" % it["action"])
    print("  --- suggested actions ---")
    bad = [e for e in fb if e["rating"] == "bad"]
    if bad:
        print("    - review %d negative feedback entries above" % len(bad))
    open_imgs = [it for it in imps if not it.get("done")]
    if open_imgs:
        print("    - %d improvement area(s) still open - act on them" % len(open_imgs))
    if not bad and not open_imgs:
        print("    - no open issues - keep doing what works")
    print("  (re-run /reflect after making changes to mark them done)")


def cmd_improve(rt, rest):
    """Manage self-improvement areas.

    Usage:
      /improve list          - show all pending + done improvements
      /improve add <area> <action>  - record a new area to improve
      /improve done <area>   - mark an area as resolved
    """
    parts = rest.strip().split(None, 2)
    if not parts:
        print("  Usage:")
        print("    /improve list")
        print("    /improve add <area> <action>")
        print("    /improve done <area>")
        return
    sub = parts[0].lower()
    if sub in ("list", "ls", "show"):
        items = store_get(rt, IMPROVEMENT_KEY, [])
        if not items:
            p_info("(no improvement areas yet)")
            return
        pending = [it for it in items if not it.get("done")]
        done = [it for it in items if it.get("done")]
        if pending:
            print("  --- pending (%d) ---" % len(pending))
            for it in pending:
                print("    [ ] %s" % it["area"])
                print("        -> %s" % it["action"])
        if done:
            print("  --- done (%d) ---" % len(done))
            for it in done:
                print("    [x] %s" % it["area"])
        print("  (use /improve done <area> to mark resolved)")
    elif sub in ("add", "set"):
        if len(parts) < 3:
            p_err("usage: /improve add <area> <action>")
            return
        area = parts[1]
        action = parts[2]
        r = tool_improvement_set(rt, area, action)
        if r.get("ok"):
            p_ok("improvement recorded: %s" % area)
        else:
            p_err("  " + r.get("error", "?"))
    elif sub in ("done", "mark", "resolve"):
        if len(parts) < 2:
            p_err("usage: /improve done <area>")
            return
        r = tool_improvement_done(rt, parts[1])
        if r.get("ok"):
            p_ok("marked done: %s" % r.get("area", parts[1]))
        else:
            p_err("  " + r.get("error", "?"))
    else:
        p_err("unknown subcommand: %s (list/add/done)" % sub)


def cmd_install_skill(rt, rest):
    # Install a skill from a local .md file or a URL (delegates to
    # skill_install so GitHub/blob URLs are auto-rewritten to raw).
    r = skill_install(rt, rest.strip())
    if r.get("ok"):
        p_ok("installed skill '%s' [OK]" % r.get("name"))
        if r.get("category"):
            print("    category: %s" % r["category"])
    else:
        p_err("failed to install skill: %s" % r.get("error", "unknown error"))
def cmd_clear(rt, history):
    if not history:
        p_info("(conversation is already empty)")
        return
    try:
        v = input("  clear %d messages? [y/N]: " % len(history)).strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return
    if v not in ("y", "yes"):
        p_info("(cleared skipped)")
        return
    history.clear()
    store_set(rt, HISTORY_KEY, [])
    p_ok("conversation cleared")


def render_conversation(history):
    """Render the conversation as readable plain text (shared by /export and /scroll)."""
    lines = []
    for m in history:
        role = m.get("role", "?")
        content = m.get("content", "")
        if role == "user" and content.startswith("[summary of earlier conversation]"):
            lines.append("## summary (compressed)")
            lines.extend(content.splitlines())
        elif role == "user":
            lines.append("## you")
            lines.extend(content.splitlines())
        elif role == "assistant":
            lines.append("## agent")
            lines.extend(content.splitlines())
        elif role == "tool":
            lines.append("## tool (%s)" % m.get("tool_call_id", "?"))
            lines.extend(content[:500].splitlines())
        lines.append("")
    return "\n".join(lines)


def _page(text):
    """Show text in a pager: less -R when available, built-in paging fallback."""
    if shutil.which("less"):
        try:
            subprocess.Popen(["less", "-R"], stdin=subprocess.PIPE).communicate(
                text.encode("utf-8", "replace"))
            return
        except Exception:
            pass
    rows = shutil.get_terminal_size().lines
    buf = text.splitlines() or [""]
    i = 0
    while i < len(buf):
        for line in buf[i:i + max(1, rows - 1)]:
            print(line)
        i += max(1, rows - 1)
        if i >= len(buf):
            break
        try:
            v = input("  (q to quit, Enter to continue) ")
        except (EOFError, KeyboardInterrupt):
            print()
            return
        if v.strip().lower() in ("q", "quit"):
            return


def cmd_scroll(rt, history):
    """Browse the current conversation with a pager (q to exit)."""
    if not history:
        p_info("(no conversation to browse)")
        return
    _page(render_conversation(history))


def cmd_export(rt, history):
    """Export the conversation as plain text."""
    if not history:
        p_info("(no conversation to export)")
        return
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    fname = os.path.join(rt.data_dir, "conversation_%s.txt" % ts)
    try:
        with open(fname, "w", encoding="utf-8") as f:
            f.write(render_conversation(history))
        p_ok("exported to %s (%d messages)" % (fname, len(history)))
    except Exception as e:
        p_err("export failed: %s" % e)


def cmd_multi():
    """Collect multi-line input until '.' on its own line or Ctrl+D."""
    print(col(C.DIM, "  (multi-line mode - type '.' alone to submit, Ctrl+C to cancel)"))
    lines = []
    try:
        while True:
            line = input("  > ")
            if line.strip() == ".":
                break
            lines.append(line)
    except (EOFError, KeyboardInterrupt):
        print()
        return None
    if not lines:
        return None
    return "\n".join(lines)
