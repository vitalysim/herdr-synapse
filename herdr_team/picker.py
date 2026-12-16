"""The team-up popup (curses), plan 5.5 and 11.

``agent list`` rows grouped by the names from ``tab.list`` and sorted by
workspace, tab, then pane, greyed when ``launch_pending``; Space toggles, ``w`` scopes to the current workspace,
``a`` selects all, ``g`` focuses the highlighted agent's pane, ``o`` watches or unwatches it (0.21, through
``herdr-synapse watch``/``unwatch``); then team name, charter (multi-line, ``Ctrl-O`` loads a
file), per member role, name, and brief; confirm screen; the popup exits
and the action performs create, rename, label, tokens, briefing jobs, view.
When teams exist, a target stage follows the selection: a numbered list of
"add to team X" rows and "create a new team". Adding skips the charter stage
and joins the selected agents through one ``herdr-synapse add`` each.
Esc and Ctrl-C exit; 10 min idle watchdog; refreshes on ``who.json``.

The state machine lives in ``tui_model`` (``PickerModel``,
``picker_apply_key``); this module reads ``agent.list`` and ``tab.list`` once through
``api`` (plus on ``r``), marks agents already in a roster from the session's
``team.json`` files, runs the curses loop, and finally executes the
``create`` spec through the ``herdr-synapse`` CLI so the join routine runs in
exactly one code path.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from herdr_team import paths as _paths
from herdr_team import store
from herdr_team import tui_model
from herdr_team.errors import EXIT_OK, EXIT_REFUSED, HerdrTeamError, emit_error
from herdr_team.paths import Layout
from herdr_team.tui_model import Intent, PickerModel

IDLE_WATCHDOG_S = 600.0
TICK_S = 0.5
ENTRYPOINT = "picker"


def load_context(env: Dict[str, str]) -> Dict[str, Any]:
    raw = env.get("HERDR_PLUGIN_CONTEXT_JSON") or ""
    try:
        doc = json.loads(raw) if raw else {}
    except ValueError:
        doc = {}
    doc = doc if isinstance(doc, dict) else {}
    if not doc.get("workspace_id") and env.get("HERDR_WORKSPACE_ID"):
        doc["workspace_id"] = env["HERDR_WORKSPACE_ID"]
    if not doc.get("focused_pane_id") and env.get("HERDR_PANE_ID"):
        doc["focused_pane_id"] = env["HERDR_PANE_ID"]
    return doc


def session_teams(layout: Optional[Layout]) -> Dict[str, Dict[str, Any]]:
    """``{team: team.json}`` for every team in the session (read-only, no locks)."""
    out: Dict[str, Dict[str, Any]] = {}
    if layout is None:
        return out
    for name in layout.session.list_teams():
        doc = store.read_json(layout.team(name).team_json, None)
        if isinstance(doc, dict) and isinstance(doc.get("members"), list):
            out[name] = doc
    return out


def session_rosters(layout: Optional[Layout]) -> Dict[str, List[Dict[str, Any]]]:
    """``{team: members}`` for every team in the session (read-only, no locks)."""
    return {name: [m for m in doc["members"] if isinstance(m, dict)] for name, doc in session_teams(layout).items()}


def fetch_agents(api: Any) -> List[Dict[str, Any]]:
    result = api.request("agent.list", {})
    agents = result.get("agents") if isinstance(result, dict) else None
    return [a for a in (agents or []) if isinstance(a, dict)]


def fetch_tabs(api: Any) -> List[Dict[str, Any]]:
    """All Herdr tabs for picker labels; an older/unavailable method degrades to stable tab ids."""
    try:
        result = api.request("tab.list", {})
    except HerdrTeamError:
        return []
    tabs = result.get("tabs") if isinstance(result, dict) else None
    return [tab for tab in (tabs or []) if isinstance(tab, dict)]


def _folder_status(layout: Optional[Layout], teams: List[str]) -> Dict[str, Dict[str, Any]]:
    """``workdir.status`` per team, for the tree. A broken team is skipped, never fatal."""
    from herdr_team import workdir as _workdir

    out: Dict[str, Dict[str, Any]] = {}
    if layout is None:
        return out
    for name in teams:
        try:
            out[name] = _workdir.status(layout, name)
        except Exception:  # noqa: BLE001 - the picker must open even when one team is unreadable
            continue
    return out


def build_model(api: Any, context: Dict[str, Any], layout: Optional[Layout] = None) -> PickerModel:
    """Rows from ``agent.list``, claimed rows from the session rosters, scope from the context."""
    agents = fetch_agents(api)
    focused = context.get("workspace_id") or (context.get("focused_pane_id") or "").split(":")[0] or None
    rows = tui_model.picker_rows_from_agent_list(agents, focused, fetch_tabs(api) if agents else [])
    teams = session_teams(layout)
    rosters = {name: [m for m in doc["members"] if isinstance(m, dict)] for name, doc in teams.items()}
    tui_model.mark_claimed(rows, rosters)
    model = PickerModel(rows=rows, focused_workspace=focused)
    model.rosters = rosters
    model.charters = {name: doc["charter"] for name, doc in teams.items() if isinstance(doc.get("charter"), dict)}
    model.folders = _folder_status(layout, sorted(teams))
    model.live_names = {str(a.get("name")) for a in agents if a.get("name")}
    model.existing_teams = sorted(rosters)
    model.managers = {team: next((str(m.get("name")) for m in members if m.get("manager") and m.get("status") != "left"), None) for team, members in rosters.items()}
    model.links = _team_links(layout, sorted(rosters))
    model.existing_team_sizes = {team: len([m for m in members if m.get("kind") != "human" and m.get("status") != "left"]) for team, members in rosters.items()}
    model.trusted_kinds = trusted_kinds(layout)
    model.scope_workspace = focused if focused and any(r.workspace_id == focused for r in rows) else None
    model.watched, model.watch_layer = watch_state(layout)
    model.wb_teams, model.wb_page = whiteboard_state(layout, teams)
    return model


def whiteboard_state(layout: Optional[Layout], teams: Dict[str, Dict[str, Any]]) -> Tuple[Dict[str, Dict[str, bool]], bool]:
    """``({team: {"canvas", "viz"}}, page server running)`` for the ``d`` menu and the team rows."""
    if layout is None:
        return {}, False
    switches: Dict[str, Dict[str, bool]] = {}
    try:
        from herdr_team import features as _features

        for name, doc in teams.items():
            switch = _features.team_switch(layout.session, layout.team(name), doc)
            switches[name] = {"canvas": bool(switch.enabled), "viz": bool(switch.viz_enabled)}
    except (HerdrTeamError, OSError, ValueError):
        pass
    try:
        from herdr_team import whiteboard_server as _server

        page = _server.status(layout) is not None
    except (HerdrTeamError, OSError, ValueError):
        page = False
    return switches, page


def watch_state(layout: Optional[Layout]) -> Tuple[Set[str], Optional[bool]]:
    """``(watched terminal ids, whiteboard layer on)`` for the ``o`` key; unknown (None) without a session."""
    if layout is None:
        return set(), None
    try:
        from herdr_team import activity as _activity
        from herdr_team import features as _features

        return {entry["terminal_id"] for entry in _activity.watched(layout.session)}, _features.layer_enabled(layout.session)
    except (HerdrTeamError, OSError, ValueError):
        return set(), None


def _team_links(layout: Optional[Layout], teams: List[str]) -> Dict[str, List[Dict[str, Any]]]:
    """Active links per team from the session registry; empty without a layout."""
    if layout is None:
        return {}
    from herdr_team import links as _links

    out: Dict[str, List[Dict[str, Any]]] = {}
    for team in teams:
        try:
            out[team] = _links.summary(layout.session, team)
        except (HerdrTeamError, OSError):
            out[team] = []
    return out


def picker_attrs(styles: List[str]) -> List[int]:
    """curses attributes for ``tui_model.picker_styles``: bold for the manager's row, plain otherwise."""
    import curses

    return [curses.A_BOLD if style == tui_model.STYLE_MANAGER else 0 for style in styles]


def trusted_kinds(layout: Optional[Layout]) -> Optional[Set[str]]:
    """Kinds ``kinds.json`` lets the daemon type into; None without a session (the confirm screen then says nothing)."""
    if layout is None:
        return None
    from herdr_team import roster as _roster

    doc = store.read_json(layout.session.kinds_json, default=None)
    if not isinstance(doc, dict):
        return set()
    return {str(kind) for kind in doc if _roster.kind_trusted(doc, str(kind))}


def refresh_rows(model: PickerModel, api: Any, layout: Optional[Layout]) -> None:
    """Re-read ``agent.list`` (on ``r`` and after every action), keeping selections and the cursor."""
    # Herdr recycles pane numbers, so a typed role or name must follow the terminal, not the pane.
    by_terminal = {r.terminal_id: r for r in model.rows if r.terminal_id}
    by_pane = {r.pane_id: r for r in model.rows if r.pane_id}
    node = tui_model.node_at(model)
    keep_key = node.key if node is not None else ""
    fresh = build_model(api, {"workspace_id": model.focused_workspace}, layout)
    for row in fresh.rows:
        old = by_terminal.get(row.terminal_id) if row.terminal_id else None
        if old is None and not row.terminal_id:
            old = by_pane.get(row.pane_id)
        if old is not None and row.terminal_id == old.terminal_id:
            row.selected = old.selected and tui_model.selectable(row)
            row.role, row.member_name, row.brief = old.role, old.member_name, old.brief
            row.setting = old.setting
    model.rows = fresh.rows
    model.leader_index = min(model.leader_index, max(0, len(tui_model.selected_rows(model)) - 1))
    model.live_names = fresh.live_names
    model.existing_teams = fresh.existing_teams
    model.existing_team_sizes = fresh.existing_team_sizes
    model.rosters = fresh.rosters
    model.charters = fresh.charters
    model.folders = fresh.folders
    model.links = fresh.links
    model.managers = fresh.managers
    model.watched, model.watch_layer = fresh.watched, fresh.watch_layer
    model.wb_teams, model.wb_page = fresh.wb_teams, fresh.wb_page
    model.trusted_kinds = fresh.trusted_kinds
    model.collapsed &= set(model.rosters)
    model.collapsed_tabs &= {row.tab_id or "{}:tab?".format(row.workspace_id or "unknown") for row in model.rows}
    if not tui_model.focus_node(model, keep_key):
        model.cursor = min(model.cursor, max(0, len(tui_model.picker_tree(model)) - 1))


def load_catalog(model: PickerModel, cwd: str, env: Dict[str, str]) -> None:
    """What this machine can start, read once per popup; ``n`` opens the harness list afterwards."""
    from herdr_team import harnesses

    where = cwd if cwd and os.path.isdir(cwd) else os.getcwd()
    model.status = "looking at the harnesses on this machine…"
    try:
        model.catalog = harnesses.catalog(cwd=where, env=env, with_version=False)
    except Exception as err:  # noqa: BLE001 - a probe that breaks must not take the popup down
        model.catalog = []
        model.error = "could not list the harnesses: {}".format(err)
        model.status = None
        return
    model.catalog_cwd = where
    model.status = None
    tui_model.open_new_harness(model)


def refresh_status_from_who(model: PickerModel, layout: Optional[Layout]) -> None:
    """Cheap tick refresh: agent status of listed rows from ``who.json`` (no socket)."""
    if layout is None:
        return
    who = store.read_json(layout.session.who_json, None)
    if not isinstance(who, dict):
        return
    by_pane: Dict[str, str] = {}
    who_members: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for team_name, team_doc in (who.get("teams") or {}).items():
        for m in (team_doc or {}).get("members") or []:
            if not isinstance(m, dict):
                continue
            if m.get("pane_id") and m.get("agent_status"):
                by_pane[str(m["pane_id"])] = str(m["agent_status"])
            if m.get("name"):
                who_members.setdefault(str(team_name), {})[str(m["name"])] = m
    model.who_members = who_members
    for row in model.rows:
        if row.pane_id in by_pane:
            row.agent_status = by_pane[row.pane_id]


def load_charter_file(model: PickerModel, path: str) -> None:
    try:
        with open(os.path.expanduser(path), "r", encoding="utf-8") as handle:
            text = handle.read(tui_model.MAX_CHARTER_CHARS + 1)
    except OSError as err:
        model.error = "cannot read {}: {}".format(path, err)
        return
    if len(text) > tui_model.MAX_CHARTER_CHARS:
        model.error = "file is over {} chars; use create --charter-file".format(tui_model.MAX_CHARTER_CHARS)
        return
    model.charter_lines = text.rstrip("\n").split("\n") if text.strip() else []
    model.error = None
    model.status = "loaded {} ({} lines)".format(path, len(model.charter_lines))


def load_rules_file(model: PickerModel, path: str) -> None:
    try:
        with open(os.path.expanduser(path), "r", encoding="utf-8") as handle:
            text = handle.read(tui_model.MAX_RULES_CHARS + 1)
    except OSError as err:
        model.error = "cannot read {}: {}".format(path, err)
        return
    if len(text) > tui_model.MAX_RULES_CHARS:
        model.error = "rules file exceeds {} chars".format(tui_model.MAX_RULES_CHARS)
        return
    model.rules_lines = text.rstrip("\n").split("\n") if text.strip() else []
    model.error = None
    model.status = "loaded {} ({} lines)".format(path, len(model.rules_lines))


def live_members(spec: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [m for m in spec.get("members") or [] if not m.get("spawn")]


def new_members(spec: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [m for m in spec.get("members") or [] if m.get("spawn")]


def _team_setup_args(spec: Dict[str, Any]) -> List[str]:
    args: List[str] = []
    if spec.get("charter"):
        args += ["--charter", str(spec["charter"])]
    if spec.get("rules"):
        args += ["--rules", str(spec["rules"])]
    if spec.get("project"):
        args += ["--project", str(spec["project"])]
    staffing = spec.get("staffing")
    if isinstance(staffing, dict):
        args += ["--autonomous", "--max-workers", str(staffing["max_workers"]), "--acceptance", str(staffing["acceptance"])]
        for provider in staffing["providers"]:
            args += ["--allow-provider", str(provider)]
    return args


def spawn_args(spec: Dict[str, Any], first: bool) -> List[str]:
    """``create --new`` for the picker's new members: with the charter when it creates the team, ``--reuse`` after live members did."""
    args: List[str] = ["create", str(spec["team"])] + (_team_setup_args(spec) if first else ["--reuse"]) + ["--new"]
    if spec.get("workspace"):
        args += ["--workspace", str(spec["workspace"])]
    for member in new_members(spec):
        where = spec.get("project") or member.get("cwd")
        args += ["--spawn", "{}:{}{}{}".format(member["role"], member["kind"], "/" + member["profile"] if member.get("profile") else "",
                                               ":" + str(where) if where else "")]
        args += ["--spawn-name", "{}={}".format(member["role"], member["name"])]
        # keyed by role: the wizard keeps the new members' roles distinct, and create names them <team>-<role>
        if member.get("brief"):
            args += ["--brief", "{}={}".format(member["role"], member["brief"])]
        if member.get("setting"):
            args += ["--model", "{}={}".format(member["role"], member["setting"])]
        if first and member.get("leader"):
            args += ["--leader", "role:" + str(member["role"])]
    return args


def create_args(spec: Dict[str, Any]) -> List[str]:
    """Create the chosen leader's batch first, without a provisional election."""
    if not live_members(spec) or any(m.get("leader") for m in new_members(spec)):
        return spawn_args(spec, first=True)
    return _live_create_args(spec, first=True)


def _live_create_args(spec: Dict[str, Any], first: bool) -> List[str]:
    """Mixed creation joins the remaining live members without replacing the selected leader."""
    args: List[str] = ["create", str(spec["team"])] + (_team_setup_args(spec) if first else ["--reuse"])
    for member in live_members(spec):
        target = "{}:{}:{}".format(member["target"], member["role"], member["name"])
        args += ["--member", target]
        if member.get("terminal_id"):
            args += ["--expect-terminal", "{}={}".format(member["name"], member["terminal_id"])]
        if member.get("brief"):
            args += ["--brief", "{}={}".format(member["name"], member["brief"])]
        if member.get("setting"):
            args += ["--model", "{}={}".format(member["name"], member["setting"])]
        if first and member.get("leader"):
            args += ["--leader", str(member["name"])]
    return args


def add_args(spec: Dict[str, Any], member: Dict[str, Any]) -> List[str]:
    """``herdr-synapse add`` argv for one member of a picker spec in ``add`` mode (an existing team)."""
    args: List[str] = ["add", str(spec["team"]), str(member["target"]), "--role", str(member["role"]), "--as", str(member["name"])]
    if member.get("brief"):
        args += ["--brief", str(member["brief"])]
    if member.get("setting"):
        args += ["--model", str(member["setting"])]
    return args


def drawable_size(stdscr: Any) -> Tuple[int, int]:
    """The popup's rows and the columns ``console.draw_lines`` writes: one less than the window, which
    curses cannot fill in its bottom-right cell. Laid out for the full width, every line that filled
    it lost its last character ("n creates it withou", seen live on 2026-09-27)."""
    height, width = stdscr.getmaxyx()
    return height, max(1, width - 1)


def _loop(stdscr: Any, model: PickerModel, api: Any, layout: Optional[Layout], env: Optional[Dict[str, str]] = None, actions: bool = True) -> Optional[Dict[str, Any]]:
    import curses

    from herdr_team.console import draw_lines, enable_bracketed_paste, disable_bracketed_paste, read_key

    curses.raw()
    curses.noecho()
    stdscr.keypad(True)
    enable_bracketed_paste()
    last_key = time.monotonic()
    pending_path: Optional[str] = None
    restore = None
    replacement = None
    try:
        while True:
            if replacement is not None:
                result = replacement.result()
                if result is None:
                    model.status = replacement.progress()
                else:
                    from herdr_team.swap_ui import result_text
                    replacement.close()
                    replacement = None
                    model.stage = "select"
                    model.status = result_text(result)
                    try:
                        refresh_rows(model, api, layout)
                    except HerdrTeamError as err:
                        model.error = err.message
            if restore is not None:
                result = restore.result()
                if result is None:
                    model.status = restore.progress()
                else:
                    restore.close()
                    restore = None
                    if finish_restore(model, api, layout, result):
                        return None
            height, width = drawable_size(stdscr)
            lines = tui_model.picker_lines(model, width, height)
            cursor = tui_model.picker_cursor(model, lines, width)
            if pending_path is not None:
                lines = lines[: max(0, height - 1)] + ["file path: " + pending_path]
                cursor = (len(lines) - 1, min(width - 1, tui_model.display_width(lines[-1])))
            try:
                curses.curs_set(1 if cursor is not None else 0)  # no stray cursor on the list stages
            except curses.error:
                pass
            draw_lines(stdscr, lines, cursor, picker_attrs(tui_model.picker_styles(model, lines)))
            # Re-armed every pass: ``_read_escape`` used to clear this, which left
            # the loop blocking for ever with no tick and no idle watchdog.
            stdscr.timeout(int(TICK_S * 1000))
            key = read_key(stdscr, int(TICK_S * 1000))
            if key is None:
                if restore is None and replacement is None and time.monotonic() - last_key > IDLE_WATCHDOG_S:
                    return None
                refresh_status_from_who(model, layout)
                continue
            last_key = time.monotonic()
            if (restore is not None or replacement is not None) and key not in ("UP", "DOWN", "PGUP", "PGDN", "HOME", "END"):
                model.error = "agents are starting; you can scroll while this runs"
                continue
            if pending_path is not None:
                if key == "ENTER":
                    if model.stage == "rules":
                        load_rules_file(model, pending_path)
                    else:
                        load_charter_file(model, pending_path)
                    pending_path = None
                elif key in ("ESC", "CTRL_C"):
                    pending_path = None
                elif key == "BACKSPACE":
                    pending_path = pending_path[:-1]
                elif len(key) == 1 and key.isprintable():
                    pending_path += key
                continue
            if key == "T" and model.stage == "select" and not model.pending_action and layout:
                from herdr_team.template_popup import choose
                spec = choose(stdscr, layout.config_dir, model.focused_workspace)
                if spec:
                    return spec
                continue
            intent = tui_model.picker_apply_key(model, key)
            if intent is None:
                continue
            if intent.kind == "quit":
                return None
            if intent.kind == "refresh":
                try:
                    refresh_rows(model, api, layout)
                    model.status = "refreshed"
                except HerdrTeamError as err:
                    model.error = "refresh failed: {}".format(err.message)
                continue
            if intent.kind == "load_file":
                pending_path = ""
                continue
            if intent.kind == "load_catalog":
                # the probes block for a few seconds with no redraw, so say so first
                model.status = "looking at the harnesses on this machine…"
                model.error = None
                height, width = drawable_size(stdscr)
                draw_lines(stdscr, tui_model.picker_lines(model, width, height), None)
                load_catalog(model, str(intent.args.get("cwd") or ""), dict(env or os.environ))
                height, width = drawable_size(stdscr)
                draw_lines(stdscr, tui_model.picker_lines(model, width, height), None)
                try:
                    curses.flushinp()
                except curses.error:
                    pass
                continue
            if intent.kind == "team_restore":
                if not actions:
                    model.error = "--dry-run: picker actions are disabled"
                    continue
                from herdr_team.restore_ui import RestoreProcess
                try:
                    restore = RestoreProcess(str(intent.args["team"]), intent.args.get("workspace"), dict(env or {}))
                    model.error = None
                    model.restore_pane = None
                except OSError as err:
                    model.error = "cannot start restore: {}".format(err)
                continue
            if intent.kind == "member_swap":
                if not actions:
                    model.error = "--dry-run: picker actions are disabled"
                    continue
                from herdr_team.swap_ui import SwapProcess
                try:
                    replacement = SwapProcess(intent.args, dict(env or {}))
                    model.stage = "select"
                    model.error = None
                except OSError as err:
                    model.error = "cannot start swap: {}".format(err)
                continue
            if intent.kind == "restore_focus":
                if actions and focus_restored_pane(model, api):
                    return None
                continue
            if intent.kind in ACTION_INTENTS:
                if not actions:
                    model.error = "--dry-run: picker actions are disabled"
                    continue
                # ``run_cli`` blocks for up to ACTION_TIMEOUT_S with no redraw, so say what is happening
                # before it starts, and drop whatever was typed into the frozen popup afterwards.
                model.status = ACTION_LABELS.get(intent.kind, "working").format(**{k: intent.args.get(k) for k in ("member", "team")}) + "…"
                model.error = None
                height, width = drawable_size(stdscr)
                draw_lines(stdscr, tui_model.picker_lines(model, width, height), None)
                keep_open = execute_action(intent, model, api, layout, dict(env or {}))
                try:
                    curses.flushinp()
                except curses.error:
                    pass
                last_key = time.monotonic()
                if not keep_open:
                    return None
                continue
            if intent.kind == "create":
                return intent.args
    finally:
        if replacement is not None:
            replacement.close()
        if restore is not None:
            restore.close()
        disable_bracketed_paste()


def run(layout: Layout, api: Any, env: Dict[str, str], actions: bool = True) -> Optional[Dict[str, Any]]:
    """Returns the create request the action executes, or None when cancelled or when an action ran."""
    import curses

    model = build_model(api, load_context(env), layout)
    model.ascii_only = bool(env.get("HERDR_TEAM_ASCII"))
    return curses.wrapper(_loop, model, api, layout, env, actions)


#: Member actions the tree can run while the popup stays open.
ACTION_INTENTS = ("agent_focus", "agent_watch", "whiteboard_steps", "member_rename", "member_goal", "member_send_goal", "member_remove", "member_focus", "member_resume", "member_manager", "member_model", "member_model_check", "team_folder_set", "team_board_open", "team_dissolve", "team_link")
#: ``remove`` and ``rename`` do several socket round trips plus a lock wait; the console's 20 s is too
#: tight for them, and a timeout kills the CLI mid-change (M8 review).
ACTION_TIMEOUT_S = 45.0

ACTION_LABELS = {
    "agent_focus": "going to {member}",
    "agent_watch": "updating the watch on {member}",
    "whiteboard_steps": "working on the whiteboard",
    "member_rename": "renaming {member}",
    "member_goal": "saving the goal for {member}",
    "member_send_goal": "sending the goal to {member}",
    "member_remove": "removing {member} from {team}",
    "member_focus": "going to {member}",
    "member_resume": "looking up the session of {member}",
    "member_manager": "making {member} the team manager",
    "member_model": "setting the model for {member}",
    "member_model_check": "checking one model for {member} (may consume quota)",
    "team_folder_set": "setting the folder for {team}",
    "team_dissolve": "dissolving {team}",
    "team_link": "connecting {team}",
    "team_board_open": "opening the {team} board",
}


def action_args(intent: Any) -> List[str]:
    """The CLI argv for one member action (``remove`` takes the team twice: global flag and positional)."""
    args = intent.args
    team = str(args["team"])
    member = str(args.get("member") or "")
    if intent.kind == "member_remove":
        argv = ["--team", team, "remove", team, member]
        if args.get("keep_name"):
            argv.append("--keep-name")
        return argv
    if intent.kind == "member_rename":
        return ["--team", team, "rename", member, str(args["new"])]
    if intent.kind == "team_board_open":
        return ["ui", "console", "--team", team]
    if intent.kind == "team_folder_set":
        return ["--team", team, "project", "set", str(args.get("path") or "")]
    if intent.kind == "team_dissolve":
        # The tree asked already, so ``--yes`` here is the answer, not a bypass.
        return ["--team", team, "dissolve", team, "--yes"]
    if intent.kind == "team_link":
        return ["--team", team, str(args.get("action") or "link"), team, str(args.get("other") or "")]
    if intent.kind == "member_goal":
        return ["--team", team, "brief", member, "--set", str(args.get("text") or "")]
    if intent.kind == "member_send_goal":
        return ["--team", team, "brief", member]
    if intent.kind == "member_resume":
        return ["--team", team, "resume", member, "--print"]
    if intent.kind == "member_manager":
        return ["--team", team, "manager", "--clear"] if args.get("clear") else ["--team", team, "manager", member]
    if intent.kind == "member_model":
        return ["--team", team, "model", member, str(args.get("setting") or "")]
    if intent.kind == "member_model_check":
        argv = ["--team", team, "model-check", str(args["kind"]), "--model", str(args["model"]), "--cwd", str(args["cwd"]), "--yes"]
        for field in ("profile", "effort"):
            if args.get(field):
                argv += ["--" + field, str(args[field])]
        return argv
    return ["--team", team, "focus", member]


def action_failure_status(intent: Any, err: Dict[str, Any]) -> str:
    """One line naming what failed and what to do about it."""
    code = str(err.get("code") or "error")
    message = str(err.get("message") or code)
    member = str(intent.args.get("member") or "")
    if intent.kind == "team_folder_set":
        if code in ("path_invalid", "workdir_foreign_file"):
            return message
        if code == "author_mismatch":
            return "setting a team folder is human only"
    if code == "daemon_down":
        tail = "the goal is saved; only sending it needs the notifier" if intent.kind == "member_send_goal" else "start it with: herdr-synapse daemon start"
        return "the team notifier is not running ({})".format(tail)
    if code == "agent_name_taken":
        candidates = err.get("candidates")
        hint = "; try {}".format(", ".join(str(c) for c in candidates[:3])) if isinstance(candidates, list) and candidates else ""
        return "Herdr already has an agent called {}{}".format(intent.args.get("new"), hint)
    if code in ("name_taken", "name_invalid", "name_reserved", "text_too_long"):
        return message
    if code == "member_not_found":
        return "{} is not in {} any more; press r to refresh".format(member, intent.args.get("team"))
    if code in ("session_unknown", "session_unsupported"):
        return "{}: {}".format(member, message)
    if code in ("team_not_found", "team_session_mismatch"):
        return "team {} is not in this session; press r".format(intent.args.get("team"))
    if code in ("lock_timeout", "board_locked"):
        return "the roster is busy; try again"
    if code == "author_mismatch":
        return "changing a goal is human only"
    if code == "cli_timeout":
        return "{} took too long; press r to see what happened".format(intent.kind.replace("member_", ""))
    return "{}: {}".format(code, message)


def action_success_status(intent: Any, out: Any) -> str:
    args = intent.args
    member = str(args.get("member") or "")
    if intent.kind == "team_board_open":
        if isinstance(out, dict) and out.get("opened") is False:
            return "the {} board is already open in {}; focused it".format(args.get("team"), out.get("pane_id"))
        return "opened the {} board".format(args.get("team"))
    if intent.kind == "team_dissolve":
        archived = (out or {}).get("archived_to") if isinstance(out, dict) else None
        return "{} dissolved; its board was archived to {}".format(args.get("team"), archived or "the session archive")
    if intent.kind == "team_folder_set":
        written = len((out or {}).get("written") or []) if isinstance(out, dict) else 0
        return "{} now has a folder at {} ({} file{} written)".format(
            args.get("team"), args.get("path"), written, "" if written == 1 else "s")
    if intent.kind == "member_rename":
        return "{} is now {} (the old name still resolves for 10 min)".format(member, args.get("new"))
    if intent.kind == "member_goal":
        saved = (out or {}).get("brief") if isinstance(out, dict) else None
        if not saved:
            return "goal cleared for {}; it keeps the old one until you send a new briefing".format(member)
        return "goal saved for {}; it does not reach the agent until you send it (action 3)".format(member)
    if intent.kind == "member_send_goal":
        return "briefing queued for {}; it lands once the agent is idle".format(member)
    if intent.kind == "member_resume":
        command = (out or {}).get("command") if isinstance(out, dict) else None
        return "in a shell pane run: herdr-synapse resume {}  ({})".format(member, command or "no command")
    if intent.kind == "team_link":
        other = args.get("other")
        if args.get("action") == "unlink":
            return "{} <-> {} unlinked; both managers were told".format(args.get("team"), other)
        managers = (out or {}).get("managers") or {} if isinstance(out, dict) else {}
        return "{} <-> {} linked through {} and {}; both were told how to post to each other".format(args.get("team"), other, managers.get(str(args.get("team"))) or "its manager", managers.get(str(other)) or args.get("other_manager") or "its manager")
    if intent.kind == "member_model":
        setting = (out or {}).get("setting") if isinstance(out, dict) else args.get("setting")
        apply = (out or {}).get("apply") if isinstance(out, dict) else None
        return "{} runs {} {}".format(member, setting, {"live": "once the notifier types it (it is idle first)", "restart": "after the notifier restarts it", "next": "from its next resume"}.get(str(apply), "(recorded)"))
    if intent.kind == "member_model_check":
        return "model check: {} (requested {}; observed {})".format((out or {}).get("status", "unknown"), args.get("model"), (out or {}).get("observed_model") or "unconfirmed")
    if intent.kind == "member_manager":
        if args.get("clear"):
            return "{} is no longer the team manager; the team was told".format(member)
        previous = (out or {}).get("previous") if isinstance(out, dict) else None
        return "{} is the team manager{}; every member was told".format(member, " (was {})".format(previous) if previous else "")
    if intent.kind == "member_remove":
        kept = " (its Herdr agent name was kept)" if args.get("keep_name") else ""
        return "{} removed from {}{}".format(member, args.get("team"), kept)
    return "focusing {}".format(member)


def focus_restored_pane(model: PickerModel, api: Any) -> bool:
    try:
        if model.restore_pane:
            pane = api.request("pane.get", {"pane_id": model.restore_pane}).get("pane")
            if not pane or pane.get("terminal_id") != model.restore_terminal:
                model.error = "restored pane changed; press r to refresh"
                return False
            api.request("pane.focus", {"pane_id": model.restore_pane})
            return True
    except HerdrTeamError as err:
        model.error = "cannot focus restored pane: {}".format(err.message)
    return False


def finish_restore(model: PickerModel, api: Any, layout: Optional[Layout], result: Dict[str, Any]) -> bool:
    model.restore_team = result.get("team")
    counts = result.get("counts") or {}
    model.status = "restore: " + ", ".join("{} {}".format(counts.get(k, 0), k) for k in ("resumed", "fresh", "skipped", "failed"))
    targets = [m for m in result.get("members", []) if m.get("terminal_id") and m.get("pane_id") and m.get("status") in ("resumed", "fresh", "failed")]
    if targets:
        model.restore_team = result.get("team")
        model.restore_pane = targets[0]["pane_id"]
        model.restore_terminal = targets[0]["terminal_id"]
    try:
        refresh_rows(model, api, layout)
    except HerdrTeamError as err:
        model.error = "restore finished; refresh failed: {}".format(err.message)
        return False
    failures = ["{}: {}".format(m["name"], m.get("reason", "failed")) for m in result.get("members", []) if m.get("status") == "failed"]
    if result.get("exit_code") or failures:
        model.restore_results = ["{}: {}{}".format(m["name"], m["status"], " — " + m["reason"] if m.get("reason") else "") for m in result.get("members", [])]
        if result.get("error"):
            model.restore_results.append(str(result["error"]))
        model.restore_top = 0
        model.stage = "restore_results"
        model.error = None
        return False
    model.error = None
    if targets:
        return focus_restored_pane(model, api)
    model.status = "team is already running" if counts.get("skipped") else "no agent members to restore"
    return False


def member_still_matches(layout: Optional[Layout], intent: Any) -> bool:
    """Guard against a roster that changed while the tree sat on screen or a call blocked."""
    if layout is None:
        return True
    if not intent.args.get("member"):
        return True  # a team-level action (the folder) is not about one member
    doc = store.read_json(layout.team(str(intent.args["team"])).team_json, None)
    if not isinstance(doc, dict):
        return False
    expected = intent.args.get("terminal_id")
    for member in doc.get("members") or []:
        if not isinstance(member, dict) or member.get("name") != intent.args.get("member"):
            continue
        if member.get("status") == "left":
            return False
        return expected is None or member.get("terminal_id") == expected
    return False


def execute_action(intent: Any, model: PickerModel, api: Any, layout: Optional[Layout], env: Dict[str, str]) -> bool:
    """Run one member action through the CLI. Returns False when the popup should close."""
    from herdr_team.console import run_cli

    if intent.kind == "agent_focus":
        pane_id = str(intent.args.get("pane_id") or "")
        expected_terminal = str(intent.args.get("terminal_id") or "")
        try:
            found = api.request("agent.get", {"target": pane_id})
            agent = found.get("agent") if isinstance(found, dict) else None
            if not isinstance(agent, dict) or (expected_terminal and str(agent.get("terminal_id") or "") != expected_terminal):
                model.error = "{} changed while this was open; press r to refresh".format(pane_id)
                return True
            api.request("agent.focus", {"target": pane_id})
        except HerdrTeamError as err_obj:
            model.error = "cannot focus {}: {}".format(pane_id, err_obj.message)
            return True
        model.error = None
        model.status = "focused {}".format(pane_id)
        return False

    if intent.kind == "agent_watch":
        return execute_watch(intent, model, api, layout, env)
    if intent.kind == "whiteboard_steps":
        return execute_whiteboard(intent, model, api, layout, env)

    if not member_still_matches(layout, intent):
        model.error = "{} changed while this was open; press r to refresh".format(intent.args.get("member"))
        model.stage = "select"
        return True
    rc, out, err = run_cli(action_args(intent), env, timeout=95.0 if intent.kind == "member_model_check" else ACTION_TIMEOUT_S)
    if err:
        model.error = action_failure_status(intent, err)
        if intent.kind not in ("member_rename", "member_goal", "team_folder_set"):
            model.stage = "select"  # a text stage keeps what was typed so it can be corrected
        return True
    model.error = None
    model.status = action_success_status(intent, out)
    if intent.kind == "member_focus":
        return False
    try:
        refresh_rows(model, api, layout)
    except HerdrTeamError as err_obj:
        model.status = "{} (refresh failed: {})".format(model.status, err_obj.message)
    model.stage = "select"
    if intent.kind == "member_rename":
        tui_model.focus_node(model, "member:{}/{}".format(intent.args["team"], intent.args["new"]))
    elif intent.kind in ("member_remove", "team_folder_set"):
        tui_model.focus_node(model, "team:{}".format(intent.args["team"]))
    else:
        tui_model.focus_node(model, "member:{}/{}".format(intent.args["team"], intent.args["member"]))
    return True


def watch_args(intent: Any) -> List[str]:
    """``watch <pane>`` for an agent that runs now; ``unwatch <terminal>``, which finds the flag even after a pane move."""
    args = intent.args
    if args.get("watch"):
        return ["watch", str(args.get("pane_id") or args.get("terminal_id") or "")]
    return ["unwatch", str(args.get("terminal_id") or args.get("pane_id") or "")]


def watch_failure_status(intent: Any, err: Dict[str, Any]) -> str:
    code = str(err.get("code") or "error")
    member = str(intent.args.get("member") or "")
    if code == "whiteboard_off":
        return tui_model.WATCH_OFF_HINT
    if code == "watch_limit":
        return "at most {} agents can be watched; stop watching one first (o on a watched row)".format(err.get("max") or 20)
    if code == "agent_not_found":
        return "{} is not running any more; press r to refresh".format(member)
    if code == "author_mismatch":
        return "watching agents is for the operator in person"
    if code == "cli_timeout":
        return "watch took too long; press r to see what happened"
    return "{}: {}".format(code, err.get("message") or code)


def execute_watch(intent: Any, model: PickerModel, api: Any, layout: Optional[Layout], env: Dict[str, str]) -> bool:
    """``o``: watch or unwatch through the CLI, after checking the pane still hosts the same agent; the popup stays open."""
    from herdr_team.console import run_cli

    pane_id = str(intent.args.get("pane_id") or "")
    expected = str(intent.args.get("terminal_id") or "")
    member = str(intent.args.get("member") or pane_id)
    if intent.args.get("watch") and pane_id:
        try:
            found = api.request("agent.get", {"target": pane_id})
            agent = found.get("agent") if isinstance(found, dict) else None
        except HerdrTeamError as err_obj:
            model.error = "cannot watch {}: {}".format(member, err_obj.message)
            return True
        if not isinstance(agent, dict) or (expected and str(agent.get("terminal_id") or "") != expected):
            model.error = "{} changed while this was open; press r to refresh".format(pane_id)
            return True
    rc, out, err = run_cli(watch_args(intent), env, timeout=ACTION_TIMEOUT_S)
    if err:
        model.error = watch_failure_status(intent, err)
        return True
    model.error = None
    if intent.args.get("watch"):
        model.watched.add(expected)
        doing = ((out or {}).get("card") or {}).get("doing") if isinstance(out, dict) else None
        model.status = "watching {}{}".format(member, "; its sidebar row shows: {}".format(doing) if doing else "; its sidebar row shows what it is doing")
    else:
        model.watched.discard(expected)
        model.status = "stopped watching {}".format(member)
    return True


def whiteboard_failure_status(argv: Sequence[str], err: Dict[str, Any]) -> str:
    """One line for a whiteboard step the CLI refused."""
    code = str(err.get("code") or "error")
    message = str(err.get("message") or code)
    if code == "author_mismatch":
        return "the whiteboard switches are the operator's in person, and this popup could not be verified as you: {}".format(message)
    if code == "watch_limit":
        return "at most {} agents can be watched; stop watching one first".format(err.get("max") or 20)
    if code == "cli_timeout":
        return "{} took too long; press r to see what happened".format(" ".join(argv[:2]))
    return "{}: {}".format(code, message)


def _opened_status(out: Any) -> str:
    """What ``whiteboard open`` did, for the status line."""
    if not isinstance(out, dict):
        return "opened the whiteboard page"
    browser = out.get("browser")
    if browser == "opened":
        return "opened the whiteboard page in your browser"
    hint = out.get("ssh_hint")
    tail = "; on the machine with your browser run {}".format(hint) if hint else ""
    return "the page is at {} (the link works once){}".format(out.get("url") or "?", tail)


def execute_whiteboard(intent: Any, model: PickerModel, api: Any, layout: Optional[Layout], env: Dict[str, str]) -> bool:
    """``d`` (and ``o`` while the whiteboard is off): run the steps in order, stop at the first refusal, keep the popup open."""
    from herdr_team.console import run_cli

    args = intent.args
    pane_id = str(args.get("check_pane") or "")
    expected = str(args.get("terminal_id") or "")
    if pane_id:
        # The same guard as ``o``: the pane must still host the agent the menu was opened on.
        try:
            found = api.request("agent.get", {"target": pane_id})
            agent = found.get("agent") if isinstance(found, dict) else None
        except HerdrTeamError as err_obj:
            model.error = "cannot reach {}: {}".format(pane_id, err_obj.message)
            model.stage = "select"
            return True
        if not isinstance(agent, dict) or (expected and str(agent.get("terminal_id") or "") != expected):
            model.error = "{} changed while this was open; press r to refresh".format(pane_id)
            model.stage = "select"
            return True
    status = str(args.get("done") or "done")
    done: List[str] = []
    for argv in args.get("steps") or []:
        rc, out, err = run_cli([str(a) for a in argv], env, timeout=ACTION_TIMEOUT_S)
        if err:
            model.error = whiteboard_failure_status(argv, err)
            if done:
                model.error += " (already done: {})".format(", ".join(done))
            break
        done.append(" ".join(str(a) for a in argv))
        if list(argv) == ["whiteboard", "open"]:
            status = _opened_status(out)
    else:
        model.error = None
        model.status = status
    model.stage = "select"
    try:
        refresh_rows(model, api, layout)
    except HerdrTeamError as err_obj:
        model.status = "{} (refresh failed: {})".format(model.status or "", err_obj.message)
    if args.get("focus"):
        tui_model.focus_node(model, str(args["focus"]))
    return True


def execute_add(spec: Dict[str, Any], env: Dict[str, str]) -> int:
    """One ``herdr-synapse add`` per selected agent (the join routine briefs each); stops at the first refusal."""
    from herdr_team.console import run_cli

    added: List[Dict[str, Any]] = []
    for member in live_members(spec):
        rc, out, err = run_cli(add_args(spec, member), env)
        if err:
            err = dict(err)
            err["added_before_failure"] = [m.get("member", {}).get("name") if isinstance(m.get("member"), dict) else m.get("name") for m in added]
            sys.stderr.write(json.dumps(err, ensure_ascii=False) + "\n")
            return rc or EXIT_REFUSED
        added.append(out if isinstance(out, dict) else {"name": member.get("name")})
    started = None
    if new_members(spec):
        rc, started, err = run_cli(spawn_args(spec, first=False), env)
        if err:
            err = dict(err)
            err["added_before_failure"] = [m.get("member", {}).get("name") if isinstance(m.get("member"), dict) else m.get("name") for m in added]
            sys.stderr.write(json.dumps(err, ensure_ascii=False) + "\n")
            return rc or EXIT_REFUSED
    sys.stdout.write(json.dumps({"team": spec.get("team"), "mode": "add", "added": added, "started": started}, ensure_ascii=False) + "\n")
    return EXIT_OK


def execute_create(spec: Dict[str, Any], env: Dict[str, str]) -> int:
    """Run the picker's result: ``create`` for a new team, ``add`` per member for an existing one."""
    if spec.get("mode") == "add":
        return execute_add(spec, env)
    from herdr_team.console import run_cli

    if spec.get("template"):
        from herdr_team.template_popup import command
        rc, out, err = run_cli(command(spec), env, timeout=900)
        if err:
            sys.stderr.write(json.dumps(err, ensure_ascii=False) + "\n")
            return rc or EXIT_REFUSED
        sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
        return rc
    if len([m for m in spec.get("members") or [] if m.get("leader")]) != 1:
        sys.stderr.write(json.dumps({"code": "leader_required", "message": "choose exactly one leader before creating the team"}) + "\n")
        return EXIT_REFUSED
    if any(not m.get("terminal_id") for m in live_members(spec)):
        sys.stderr.write(json.dumps({"code": "pane_mismatch", "message": "a selected live member has no stable terminal identity; refresh before creating"}) + "\n")
        return EXIT_REFUSED
    rc, out, err = run_cli(create_args(spec), env)
    if err:
        sys.stderr.write(json.dumps(err, ensure_ascii=False) + "\n")
        return rc or EXIT_REFUSED
    if live_members(spec) and new_members(spec):
        remaining = _live_create_args(spec, first=False) if any(m.get("leader") for m in new_members(spec)) else spawn_args(spec, first=False)
        rc2, started, err = run_cli(remaining, env)
        if err:
            err = dict(err)
            # The failed reuse phase may already have joined members; its saved-roster report is authoritative.
            err.setdefault("team_created_with", [m.get("name") for m in (out.get("members") or [])] if isinstance(out, dict) else [])
            err.setdefault("manager", out.get("manager") if isinstance(out, dict) else None)
            sys.stderr.write(json.dumps(err, ensure_ascii=False) + "\n")
            return rc2 or EXIT_REFUSED
        out = {"created": out, "started": started}
    sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
    return rc


# --------------------------------------------------------------------------
# entrypoint (registered by cmd_misc as ``picker``)


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--force", action="store_true", help="run from a plain shell instead of the popup")
    parser.add_argument("--dry-run", action="store_true", help="print the create spec instead of running create")


def run_args(args: argparse.Namespace) -> int:
    from herdr_team import cli as _cli

    env = dict(args.env)
    layout = _cli.layout_for(args)
    if env.get("HERDR_PLUGIN_ENTRYPOINT_ID") != ENTRYPOINT and not getattr(args, "force", False):
        raise HerdrTeamError("not_a_plugin_pane", "picker runs in the team-up popup; use `herdr-synapse ui picker` or pass --force", EXIT_REFUSED)
    if not _paths.socket_allowed(layout.config_dir, layout.socket):
        # Plan 4.1 / PK-07: an unlisted socket makes the pane a no-op before any socket call.
        sys.stderr.write("herdr-synapse picker skipped: socket not allowed\n")
        return EXIT_OK
    if not sys.stdout.isatty():
        raise HerdrTeamError("no_tty", "picker needs a terminal", EXIT_REFUSED)
    api = _cli.api_for(args, layout)
    spec = run(layout, api, env, actions=not getattr(args, "dry_run", False))
    if spec is None:
        return EXIT_OK
    if getattr(args, "dry_run", False):
        sys.stdout.write(json.dumps(spec, ensure_ascii=False) + "\n")
        return EXIT_OK
    return execute_create(spec, env)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="herdr-synapse picker", allow_abbrev=False)
    parser.add_argument("--team")
    parser.add_argument("--session")
    parser.add_argument("--socket")
    parser.add_argument("--json", action="store_true")
    add_arguments(parser)
    args = parser.parse_args(list(sys.argv[1:] if argv is None else argv))
    args.env = dict(os.environ)
    try:
        return run_args(args)
    except HerdrTeamError as err:
        return emit_error(err)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
