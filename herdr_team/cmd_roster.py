"""Command group: create add remove leave bind dissolve use teams rename me who audit charter brief.

Roster writes go through ``herdr_team.roster`` (``Roster``, ``resolve_target``,
``claim_check``, token projection, briefing jobs); charter and brief writes
through ``herdr_team.charter``; author resolution and the shared board
helpers come from ``herdr_team.cmd_board``'s support layer. Every command's
``--json`` shape follows ``docs/cli.md`` sections 4 to 6.

``create`` validates every role and name (grammar, reserved words, kind
labels, live-name collisions, duplicates within the call) before anything
touches Herdr, so a refusal leaves no half-named team (plan 5.2, 5.5).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time as _time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from herdr_team import SKILL_VERSION, VERSION
from herdr_team import api as _api
from herdr_team import store as _store
from herdr_team import permissions as _permissions
from herdr_team import models as _models
from herdr_team import harnesses as _harnesses
from herdr_team import links as _links
from herdr_team import charter as _charter
from herdr_team import cli as _cli
from herdr_team import daemon as _daemon
from herdr_team import identity as _identity
from herdr_team import instructions_doc as _instructions_doc
from herdr_team import operator as _operator
from herdr_team import paths as _paths
from herdr_team import render as _render
from herdr_team import roster as _roster
from herdr_team import store
from herdr_team import workdir as _workdir
from herdr_team.cli import api_for, emit, layout_for
from herdr_team.cmd_board import (
    AUTHOR_HUMAN,
    addressed_to,
    agent_members,
    audit,
    board_read_all,
    board_read_from,
    charter_headline,
    charter_of,
    charter_summary,
    cli_path,
    cursor_get,
    check_write_session,
    cursors_all,
    daemon_status,
    default_team_of,
    enqueue_job,
    env_of,
    load_doc,
    members_of,
    mute_state,
    notifier_state,
    nudges_state,
    read_console_json,
    read_task,
    render_charter,
    resolve_author,
    resolve_team,
    toast_delivery,
    unread_for,
    view_state,
    warn,
    write_console_json,
)
from herdr_team.errors import EXIT_REFUSED, EXIT_UNREACHABLE, HerdrTeamError, UsageError
from herdr_team.identity import Author
from herdr_team.paths import Layout, TeamPaths


from herdr_team.cli import Command

MAX_LAYOUT_LEAVES = 24
from herdr_team.launch import (  # noqa: E402 - re-exported: tests and callers reach these here
    AGENT_START_RETRY_S, AGENT_START_RETRY_WINDOW_S, AGENT_START_TIMEOUT_MS, _pane_terminal, _start_agent, _started_agent, agent_start_argv,
)
#: ``create --new``: ``starting`` members are polled by pane id this often up to the start timeout (plan 5.2).
STARTING_POLL_S = 5.0
#: ``--from-workspace`` waits this long for ``launch_pending`` agents to settle (RS-11: bounded by the start timeout).
FROM_WORKSPACE_SETTLE_S = AGENT_START_TIMEOUT_MS / 1000.0
FROM_WORKSPACE_POLL_S = 0.5
DEFAULT_ROLE_FALLBACK = "agent"
#: Injectable clocks for the settle and starting loops (tests patch these).
_sleep = _time.sleep
_monotonic = _time.monotonic
NO_DAEMON_ENV = "HERDR_TEAM_NO_DAEMON"
SKILL_MARKER_RE = re.compile(r"<!--\s*herdr-synapse skill v(\d+)")
SKILL_INSTALL_PATHS = (".agents/skills/herdr-synapse/SKILL.md", ".claude/skills/herdr-synapse/SKILL.md")


# --------------------------------------------------------------------------
# helpers


def _human_only(layout: Layout, team: Optional[str], author: Author, action: str) -> None:
    """The operator from a trusted origin, or a member the operator delegated to; see ``charter.require_human``."""
    if author.trusted_human:
        return
    if getattr(author, "operator", False):
        audit(layout, team, "operator_action", author, {"action": action, "resolved": author.name, "via": author.via})
        return
    audit(layout, team, "author_mismatch", author, {"action": action, "resolved": author.name, "via": author.via})
    raise HerdrTeamError("author_mismatch", _identity.authority_refusal(action, author), EXIT_REFUSED, {"action": action, "author": author.name, "via": author.via})


def _author(args: argparse.Namespace, layout: Layout, api: Any, team: Optional[str] = None, require_server: bool = True, as_human: bool = False) -> Author:
    hint = team if team is not None else resolve_team(args, layout, None, required=False)
    return resolve_author(args, layout, api, team=hint, require_server=require_server, as_human=as_human)


def _create_author(args: argparse.Namespace, layout: Layout, api: Any, team_name: str) -> Author:
    """Author for ``create``: existing teams are the hint for member panes; outside Herdr the new team is enough."""
    try:
        hint = resolve_team(args, layout, None, required=False)
    except HerdrTeamError as err:
        if err.code != "team_ambiguous":
            raise
        hint = None
    try:
        return resolve_author(args, layout, api, team=hint, require_server=True)
    except HerdrTeamError as err:
        if err.code != "team_required":
            raise
    return resolve_author(args, layout, api, team=team_name, require_server=True)


def _requested_by(author: Author) -> Dict[str, Any]:
    return {"name": author.name, "via": author.via, "verified": bool(author.verified)}


def _ensure_daemon(layout: Layout, env: Dict[str, str]) -> None:
    if env.get(NO_DAEMON_ENV) == "1":
        return
    try:
        _daemon.ensure_daemon(layout, env)
    except (HerdrTeamError, OSError):
        return


def _set_default_team(layout: Layout, name: str) -> None:
    doc = read_console_json(layout.session)
    doc["default_team"] = name
    write_console_json(layout.session, doc)


def _team_arg(args: argparse.Namespace, layout: Layout, positional: Optional[str]) -> str:
    """The team name for roster commands: positional first, then the usual inference."""
    if positional:
        return _paths.validate_team_name(positional)
    name = resolve_team(args, layout, None, required=True)
    assert name is not None
    return name


def _default_role_for(kind: Optional[str], used: Sequence[str], names_plain: bool = False) -> str:
    """Plan 5.5: the role defaults to the kind label (``claude``, ``codex``); several members may share it.

    Under prefixed naming the member name is ``<team>-<kind>`` (``-2`` for a
    second one), so the name can never be mistaken for a kind. With
    ``--names plain`` the name would *be* the kind label, so the fallback
    ``agent``/``agent2``... applies there.
    """
    candidates: List[str] = []
    if kind and not names_plain:
        candidates.append(str(kind))
    candidates.append(DEFAULT_ROLE_FALLBACK)
    for candidate in candidates:
        try:
            _roster.validate_role(candidate, allow_kind_label=not names_plain)
        except HerdrTeamError:
            continue
        if candidate == kind:
            return candidate  # roles may repeat: two Claudes are both ``claude``, named ``t-claude`` and ``t-claude-2``
        if candidate not in used:
            return candidate
        for ordinal in range(2, 100):
            suffixed = "{}{}".format(candidate, ordinal)
            try:
                _roster.validate_role(suffixed)
            except HerdrTeamError:
                break
            if suffixed not in used:
                return suffixed
    raise HerdrTeamError("role_invalid", "cannot derive a role for kind {!r}; pass :<role>".format(kind), EXIT_REFUSED, {"kind": kind})


def settle_workspace_agents(api: Any, workspace_id: str, timeout_s: Optional[float] = None) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """``agent.list`` rows of ``workspace_id`` once no row is ``launch_pending`` or the start timeout elapsed.

    Returns ``(settled, still_pending)``. Plan 12 (Selection): the CLI waits
    for a starting agent to settle, bounded by the start timeout, instead of
    dropping it.
    """
    limit = FROM_WORKSPACE_SETTLE_S if timeout_s is None else timeout_s
    deadline = _monotonic() + max(0.0, limit)
    while True:
        listing = api.request("agent.list", {})
        rows = [r for r in (listing.get("agents") or []) if isinstance(r, dict) and r.get("workspace_id") == workspace_id]
        pending = [r for r in rows if r.get("launch_pending")]
        settled = [r for r in rows if not r.get("launch_pending")]
        if not pending or _monotonic() >= deadline:
            return settled, pending
        _sleep(FROM_WORKSPACE_POLL_S)


def _parse_brief_args(values: Optional[List[str]], flag: str = "--brief") -> Dict[str, str]:
    out: Dict[str, str] = {}
    for value in values or []:
        name, sep, text = value.partition("=")
        if not sep or not name.strip() or not text.strip():
            raise UsageError("{} expects <name>=\"<text>\"".format(flag))
        out[name.strip()] = text
    return out


def _initial_member_documents(planned: Sequence[Tuple[str, str]], briefs: Dict[str, str], instructions: Dict[str, str]) -> Dict[str, str]:
    """Validate every planned member's Mission and build its canonical document.

    ``briefs`` is updated when explicit long-form instructions provide the
    Mission: the first Mission paragraph becomes the short roster brief. This
    runs during create's validation phase, before a team, pane, or member is
    mutated.
    """
    for key, value in list(briefs.items()):
        briefs[key] = _roster._sanitize_brief(value)
    for key, value in list(instructions.items()):
        instructions[key] = _charter.sanitize(value, _charter.MAX_INSTRUCTIONS_CHARS, code="instructions_too_long")

    missing: List[str] = []
    documents: Dict[str, str] = {}
    for name, role in planned:
        explicit = instructions.get(name) or instructions.get(role)  # by final name, or by role like --brief
        sections = _instructions_doc.parse(explicit)
        mission = _instructions_doc.mission_paragraph(sections)
        brief = (briefs.get(name) or briefs.get(role) or "").strip()
        if not brief and mission:
            brief = _charter.brief_line(mission) or ""
            briefs[name] = brief
        if not brief and not mission:
            missing.append(name)
            continue
        completed = _instructions_doc.complete(sections, mission=brief)
        stored = _instructions_doc.to_text(completed)
        documents[name] = _charter.sanitize(stored, _charter.MAX_INSTRUCTIONS_CHARS, code="instructions_too_long")
    if missing:
        raise HerdrTeamError(
            "mission_required",
            "Mission required for {} before they can join; pass --brief NAME=\"...\" or provide a non-empty ## Mission with --instructions".format(", ".join(missing)),
            EXIT_REFUSED,
            {"members": missing},
        )
    return documents


# --------------------------------------------------------------------------
# the batch join routine (create, add, --from-workspace, --new)


class _JoinSpec:
    def __init__(self, target: str, role: Optional[str], name: Optional[str], brief: Optional[str] = None) -> None:
        self.target = target
        self.role = role
        self.name = name
        self.brief = brief
        #: Canonical six-section document prepared before any roster mutation.
        self.initial_instructions: Optional[str] = None
        #: ``(model, effort)`` from ``create --model <name|role>=…``, recorded after the join.
        self.setting: Optional[Tuple[Optional[str], Optional[str]]] = None
        self.permissions: Optional[str] = None
        self.leader = False
        self.defer_briefing = False
        self.resolved: Optional[_roster.ResolvedTarget] = None
        self.final_role: str = ""
        self.final_name: str = ""
        self.renamed = False


def parse_member_spec(spec: str) -> _JoinSpec:
    """``<target>[:<role>[:<name>]]``; pane ids carry one colon (``w2:p1``).

    Herdr numbers panes and workspaces in base 36 (``w1:p9`` is followed by
    ``w1:pA``), so the pane part is alphanumeric, not decimal (M5 rig finding).
    """
    parts = spec.split(":")
    if len(parts) >= 2 and re.match(r"^p[A-Za-z0-9]+$", parts[1]) and re.match(r"^w[A-Za-z0-9]+$", parts[0]):
        target = parts[0] + ":" + parts[1]
        rest = parts[2:]
    else:
        target = parts[0]
        rest = parts[1:]
    if not target:
        raise UsageError("--member needs a pane id or agent name")
    role = rest[0] if len(rest) >= 1 and rest[0] else None
    name = rest[1] if len(rest) >= 2 and rest[1] else None
    if len(rest) > 2:
        raise UsageError("--member takes at most <target>:<role>:<name>")
    return _JoinSpec(target, role, name)


def validate_join_batch(team: _roster.Team, api: Any, specs: List[_JoinSpec], names_plain: bool, layout: Optional[Layout] = None, steal: bool = False) -> None:
    """Phase 1 of the join: resolve targets, validate every role and name, pre-check claims, before any write."""
    used_roles: List[str] = []
    live = _roster.live_names(api)
    existing = [m.name for m in team.members if m.status != "left"]
    pending_names: List[str] = []
    for spec in specs:
        spec.resolved = _roster.resolve_target(api, spec.target)
        if spec.resolved.kind is None:
            raise HerdrTeamError("not_an_agent", "pane {} hosts no detected agent".format(spec.resolved.pane_id), EXIT_REFUSED, {"target": spec.target})
    # Live names held by the targets of this very call are vacated by their renames (RS-11: a
    # second codex already named ``<team>-codex-2`` must not block the batch), so they are not
    # "taken" for the other specs; ``order_join_specs`` renames the holder first.
    vacating = {s.resolved.name for s in specs if s.resolved is not None and s.resolved.name}
    for spec in specs:
        assert spec.resolved is not None
        if spec.role is not None:
            spec.final_role = _roster.validate_role(spec.role, allow_kind_label=not names_plain)
        else:
            spec.final_role = _default_role_for(spec.resolved.kind, used_roles, names_plain)
        if names_plain and spec.final_role in used_roles and spec.name is None:
            raise HerdrTeamError("name_invalid", "--names plain needs distinct roles; role {!r} repeats".format(spec.final_role), EXIT_REFUSED, {"role": spec.final_role})
        used_roles.append(spec.final_role)
        if spec.name is not None:
            wanted = _roster.validate_member_name(spec.name)
        else:
            wanted = _roster.derive_name(team.team, spec.final_role, "plain" if names_plain else team.naming)
        taken = set(existing) | set(pending_names) | {n for n in live if n not in vacating}
        if wanted in taken:
            if spec.name is not None:
                code = "name_taken" if wanted in existing or wanted in pending_names else "agent_name_taken"
                raise HerdrTeamError(code, "name {!r} is already in use".format(wanted), EXIT_REFUSED, {"name": wanted, "roster": existing, "candidates": sorted(taken)})
            wanted = _roster.unique_name(wanted, taken)
        spec.final_name = wanted
        pending_names.append(wanted)
    order_join_specs(specs)
    seen_terminals: Dict[str, str] = {}
    for spec in specs:
        assert spec.resolved is not None
        if spec.resolved.terminal_id in seen_terminals:
            raise HerdrTeamError("member_claimed", "target {} appears twice in this call".format(spec.target), EXIT_REFUSED, {"terminal_id": spec.resolved.terminal_id})
        seen_terminals[spec.resolved.terminal_id] = spec.final_name
        if not steal and layout is not None:
            owner = _roster.claim_owner(layout, spec.resolved.terminal_id, exclude_team=team.team)
            if owner is not None:
                raise HerdrTeamError(
                    "member_claimed",
                    "terminal {} is already {!r} in team {!r} (use --steal to move it)".format(spec.resolved.terminal_id, owner[1].name, owner[0]),
                    EXIT_REFUSED,
                    {"owner_team": owner[0], "member": owner[1].name, "terminal_id": spec.resolved.terminal_id},
                )


def order_join_specs(specs: List[_JoinSpec]) -> List[_JoinSpec]:
    """Validated specs in an order Herdr's ``agent.rename`` accepts.

    A spec whose ``final_name`` is another target's *current* live name must
    rename after that target has moved to its own final name (Herdr refuses a
    duplicate live name, and a mid-batch refusal would leave a half-named
    team). Two targets swapping names cannot be ordered; that is ``name_taken``
    with the advice to choose names explicitly.
    """
    by_live: Dict[str, _JoinSpec] = {}
    for spec in specs:
        if spec.resolved is not None and spec.resolved.name:
            by_live[spec.resolved.name] = spec
    ordered: List[_JoinSpec] = []
    done: set = set()
    visiting: set = set()

    def visit(spec: _JoinSpec) -> None:
        key = id(spec)
        if key in done:
            return
        holder = by_live.get(spec.final_name)
        if key in visiting:
            raise HerdrTeamError("name_taken", "the names of {} and {} would swap; choose names explicitly".format(spec.target, holder.target if holder is not None else "?"), EXIT_REFUSED, {"name": spec.final_name})
        visiting.add(key)
        if holder is not None and holder is not spec and holder.resolved is not None and holder.resolved.name != holder.final_name:
            visit(holder)
        visiting.discard(key)
        done.add(key)
        ordered.append(spec)

    for spec in specs:
        visit(spec)
    specs[:] = ordered
    return specs


def perform_join(layout: Layout, api: Any, team: _roster.Team, spec: _JoinSpec, steal: bool, force_rename: bool, env: Dict[str, str], author: Author) -> Tuple[_roster.Member, Optional[str]]:
    """Phase 2 for one validated spec: claim check, rename, label, roster append, tokens, briefing job."""
    resolved = spec.resolved
    assert resolved is not None
    previous_owner = _roster.claim_check(layout, resolved.terminal_id, team.team, steal=steal)
    label = _roster.label_for(team.team, spec.final_role)
    if resolved.name != spec.final_name or force_rename:
        _roster.rename_agent(api, resolved.pane_id, spec.final_name)
        spec.renamed = True
    _roster.label_pane(api, resolved.pane_id, label)
    member = _roster.Member(
        name=spec.final_name, role=spec.final_role, kind=str(resolved.kind), terminal_id=resolved.terminal_id,
        pane_id=resolved.pane_id, workspace_id=resolved.workspace_id, tab_id=resolved.tab_id, label=label,
        cwd=resolved.cwd, brief=spec.brief, managed=False, status="active", generation=1, delivery="nudge",
        verified_kind=_roster._kind_verified(layout, str(resolved.kind)), joined_at=_roster.now_iso(), last_seen_at=_roster.now_iso(),
    )
    roster = _roster.Roster(layout, team.team)
    saved, _prev = roster.add_member(member, steal=steal or previous_owner is not None, socket=os.fspath(layout.socket))
    team.members = saved.members
    team.revision = saved.revision
    if spec.leader:
        set_manager(layout, team.team, author, member.name)
        member = _roster.load_team(roster.paths).find(member.name)
    if spec.initial_instructions is not None:
        _charter.initialize_instructions(layout, team.team, author, member.name, spec.initial_instructions)
    _roster.execute_token_commands(api, _roster.token_commands(member, team.team, color_slot=team.color_slot))
    # Join sets the member's cursor at the current max (plan 6.2); catch-up is board --last 30.
    try:
        from herdr_team.cmd_board import board_max_seq, cursor_advance

        cursor_advance(layout.team(team.team), member.name, board_max_seq(layout.team(team.team)), member.terminal_id, "cli")
    except HerdrTeamError:
        pass
    job = None if spec.defer_briefing else _roster.write_briefing_job(roster.paths, member.name, requested_by=_requested_by(author)).stem
    return member, job


def _member_json(member: _roster.Member, renamed: bool = False) -> Dict[str, Any]:
    obj = member.to_json()
    obj.pop("brief", None)
    obj["renamed"] = renamed
    return obj


# --------------------------------------------------------------------------
# create --new: layout and agent start (pure builders, live calls through api)


def parse_spawn_spec(spec: str) -> Tuple[str, str, Optional[str], Optional[str]]:
    """``<role>:<harness>[/<profile>][:<cwd>]`` -> (role, kind, profile, cwd); the cwd may contain colons."""
    parts = spec.split(":", 2)
    if len(parts) < 2 or not parts[0] or not parts[1]:
        raise UsageError("--spawn expects <role>:<harness>[/<profile>][:<cwd>]")
    role = _roster.validate_role(parts[0])
    kind, _sep, profile = parts[1].partition("/")
    if kind not in _roster.KIND_LABELS:
        raise HerdrTeamError("kind_unknown", "{!r} is not an agent kind the installed Herdr can start".format(kind), EXIT_REFUSED, {"kind": kind, "kinds": sorted(_roster.KIND_LABELS)})
    if _sep and not profile:
        raise UsageError("--spawn {}: name the profile after the slash, or drop the slash for the harness default".format(spec))
    profile_name = _models.validate_profile(kind, profile) if profile else None
    cwd = parts[2] if len(parts) == 3 and parts[2] else None
    return role, kind, profile_name, cwd


def build_layout_request(team: str, leaves: List[Dict[str, Any]], team_dir: str, workspace_id: Optional[str] = None) -> Dict[str, Any]:
    """One ``layout.apply`` request: balanced split tree, ``tab_label``, ``focus:false``, per-leaf env (plan 5.2)."""
    if not leaves:
        raise UsageError("--new needs at least one --spawn")
    if len(leaves) > MAX_LAYOUT_LEAVES:
        raise HerdrTeamError("too_many_members", "at most {} panes per layout".format(MAX_LAYOUT_LEAVES), EXIT_REFUSED, {"count": len(leaves)})

    def node(items: List[Dict[str, Any]], depth: int) -> Dict[str, Any]:
        if len(items) == 1:
            leaf = items[0]
            env = {
                "HERDR_TEAM": team, "HERDR_TEAM_ROLE": leaf["role"], "HERDR_TEAM_MEMBER": leaf["name"], "HERDR_TEAM_DIR": team_dir,
            }
            out: Dict[str, Any] = {"type": "pane", "label": _roster.label_for(team, leaf["role"]), "env": env}
            if leaf.get("claude_config_dir"):
                env["CLAUDE_CONFIG_DIR"] = leaf["claude_config_dir"]
            if leaf.get("cwd"):
                out["cwd"] = leaf["cwd"]
            return out
        half = (len(items) + 1) // 2
        return {
            "type": "split", "direction": "right" if depth % 2 == 0 else "down", "ratio": round(half / len(items), 4),
            "first": node(items[:half], depth + 1), "second": node(items[half:], depth + 1),
        }

    request: Dict[str, Any] = {"root": node(leaves, 0), "tab_label": "team:{}".format(team), "focus": False}
    if workspace_id:
        request["workspace_id"] = workspace_id
    return request


def layout_pane_ids(root: Any) -> List[str]:
    """Leaf pane ids of a returned layout, first-to-second order (the order leaves were given)."""
    if not isinstance(root, dict):
        return []
    if root.get("type") == "pane":
        return [str(root.get("pane_id"))] if root.get("pane_id") else []
    return layout_pane_ids(root.get("first")) + layout_pane_ids(root.get("second"))


def _toast_job(team_paths: TeamPaths, author: Author, title: str, body: str) -> Optional[str]:
    """The CLI never calls ``notification.show``; it asks the daemon through a ``toast`` job."""
    try:
        return enqueue_job(team_paths, "toast", None, author, extra={"title": title, "body": body, "toast_kind": "roster"})
    except HerdrTeamError:
        return None


def _wait_for_agent(api: Any, pane_id: str, kind: str, timeout_s: float) -> Optional[_roster.ResolvedTarget]:
    """Poll ``agent.get`` by pane id every ``STARTING_POLL_S`` until the agent settled or the deadline passed."""
    deadline = _monotonic() + max(0.0, timeout_s)
    while True:
        try:
            resolved = _roster.resolve_target(api, pane_id)
            if resolved.kind == kind or (resolved.kind and kind not in _roster.KIND_LABELS):
                return resolved
        except HerdrTeamError as err:
            if err.code not in ("agent_not_found", "not_an_agent", "launch_pending", "agent_not_ready"):
                raise
        if _monotonic() >= deadline:
            return None
        _sleep(STARTING_POLL_S)


def _spawn_member(layout: Layout, api: Any, team: _roster.Team, team_paths: TeamPaths, leaf: Dict[str, Any], pane_id: str, briefs: Dict[str, str], env: Dict[str, str], author: Author, args: argparse.Namespace) -> Dict[str, Any]:
    """One ``--spawn`` leaf (plan 5.2, 12): record ``starting``, start, poll by pane id, then ``active`` or ``failed``.

    Nothing here raises for a single leaf: a trust or login dialog that never
    settles leaves the member ``failed`` with a toast, and the other leaves
    still join.
    """
    name = str(leaf["name"])
    role = str(leaf["role"])
    kind = str(leaf["kind"])
    brief = briefs.get(name) or briefs.get(role)
    roster = _roster.Roster(layout, team.team)
    label = _roster.label_for(team.team, role)
    member = _roster.Member(
        name=name, role=role, kind=kind, terminal_id=_pane_terminal(api, pane_id), pane_id=pane_id,
        workspace_id=pane_id.split(":")[0] if ":" in pane_id else None, tab_id=None, label=label, cwd=leaf.get("cwd"),
        brief=_roster._sanitize_brief(brief) if brief else None, managed=True, status="starting", generation=1, delivery="nudge",
        verified_kind=_roster._kind_verified(layout, kind), joined_at=_roster.now_iso(), last_seen_at=None,
        model=leaf.get("model"), effort=leaf.get("effort"), permissions=leaf.get("permissions"), profile=leaf.get("profile"),
        staffing=leaf.get("staffing"),
    )
    saved, _prev = roster.add_member(member, steal=args.steal, socket=os.fspath(layout.socket))
    team.members = saved.members
    team.revision = saved.revision
    if leaf.get("leader"):
        set_manager(layout, team.team, author, member.name)
        member = _roster.load_team(team_paths).find(member.name)
    initial_instructions = leaf.get("initial_instructions")
    if isinstance(initial_instructions, str):
        _charter.initialize_instructions(layout, team.team, author, member.name, initial_instructions)
    out: Dict[str, Any] = {"member": _member_json(member, False), "job": None}
    from . import session_names
    from herdr_team import features as _features

    # The canvas MCP server, only while this team's canvas is on (0.21); the
    # same spec every other launch path uses, so a restart's re-check matches.
    launch_args = _models.launch_args(kind, leaf.get("launch_model"), leaf.get("launch_effort"), _permissions.effective(team.config, member), member.profile,
                                      mcp=_features.mcp_spec(layout, team_paths))
    naming = None
    try:
        launch_args, naming = session_names.prepare(kind, name, launch_args)
    except (OSError, HerdrTeamError) as err:
        warn(args, "{}: native naming unavailable: {}".format(name, err))
    try:
        from herdr_team import staffing
        staffing.launch_guard(roster.load(), member, starting=True)
        staffing.launch_context_guard(roster.load(), member, env)
        started = _start_agent(api, name, kind, pane_id, args=launch_args)
        started_terminal = started.get("terminal_id")
        if started_terminal and started_terminal != member.terminal_id:
            # the CLI's agent_started result names the terminal the agent runs in;
            # trust it over the pre-start pane.get guess so a failed member still
            # points at the right terminal for ``bind``
            member = roster.set_status(name, "starting", terminal_id=started_terminal)
            out["member"] = _member_json(member, False)
        resolved = _wait_for_agent(api, pane_id, kind, AGENT_START_TIMEOUT_MS / 1000.0)
    except HerdrTeamError as err:
        resolved = None
        warn(args, "{}: agent start failed in {}: {}".format(name, pane_id, err.message))
    if resolved is None:
        failed = roster.set_status(name, "failed", last_seen_at=_roster.now_iso())
        warn(args, "{} did not settle in {} within {:g}s; marked failed (bind it once the dialog is answered)".format(name, pane_id, AGENT_START_TIMEOUT_MS / 1000.0))
        _toast_job(team_paths, author, "herdr-synapse {}: {} failed to start".format(team.team, name), "{} in {} never settled; answer its dialog and run: herdr-synapse bind {} {} {}".format(name, pane_id, team.team, name, pane_id))
        out["member"] = _member_json(failed, False)
        return out
    renamed = False
    if resolved.name != name:
        try:
            _roster.rename_agent(api, resolved.pane_id, name)
            renamed = True
        except HerdrTeamError as err:
            warn(args, "{}: rename failed ({}); the daemon re-applies it".format(name, err.code))
    _roster.label_pane(api, resolved.pane_id, label)
    active = roster.set_status(
        name, "active", terminal_id=resolved.terminal_id, pane_id=resolved.pane_id, workspace_id=resolved.workspace_id,
        tab_id=resolved.tab_id, cwd=resolved.cwd or leaf.get("cwd"), last_seen_at=_roster.now_iso(), managed=True,
    )
    if member.terminal_id and member.terminal_id != resolved.terminal_id:
        _roster.remove_pane_record(layout.session, member.terminal_id)
    _roster.write_pane_record(layout.session, resolved.terminal_id, team.team, name, 1)
    _roster.execute_token_commands(api, _roster.token_commands(active, team.team, color_slot=team.color_slot))
    if naming is not None:
        try:
            session_names.arm(team_paths, active, naming, resolved.agent_session)
        except (OSError, HerdrTeamError) as err:
            warn(args, "{}: started, but native naming could not be queued: {}".format(name, err))
    try:
        from herdr_team.cmd_board import board_max_seq, cursor_advance

        cursor_advance(team_paths, name, board_max_seq(team_paths), resolved.terminal_id, "cli")
    except HerdrTeamError:
        pass
    out["member"] = _member_json(active, renamed)
    if not leaf.get("defer_briefing"):
        out["job"] = _queue_spawn_briefing(layout, team_paths, leaf, active, author)
    team.members = roster.load().members
    return out


def _queue_spawn_briefing(layout: Layout, team_paths: TeamPaths, leaf: Dict[str, Any], member: _roster.Member, author: Author) -> str:
    """Publish creation jobs after leadership and canonical instructions are ready for the daemon."""
    name, kind = member.name, member.kind
    after = _models.post_start_keystrokes(kind, leaf.get("launch_effort"))
    if after:
        # OpenCode's full TUI has no --variant launch flag. Select the exact
        # provider-defined variant through its native picker, then let the
        # daemon deliver the normal briefing. Keeping both steps in one
        # control chain prevents two jobs for the same member overwriting one
        # another in the daemon's single pending slot.
        from herdr_team.cmd_board import board_append, build_record, enqueue_job

        setting = _models.label(leaf.get("launch_model"), leaf.get("launch_effort"))
        record = build_record(author, [name], "direct", "model {} after start: {}".format(name, "; ".join(after)),
                              socket_path=os.fspath(layout.socket))
        record["control"] = {"action": "model", "kind": kind, "model": None,
                             "effort": leaf.get("launch_effort"), "setting": setting,
                             "keystrokes": after, "brief_after": True}
        seq = board_append(team_paths, record)
        job = enqueue_job(team_paths, "control", name, author, extra={"seq": seq, "action": "model"})
    else:
        job = _roster.write_briefing_job(team_paths, name, requested_by=_requested_by(author)).stem
    return job


# --------------------------------------------------------------------------
# create


def _add_create_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("team_pos", metavar="team")
    parser.add_argument("--charter", metavar="TEXT")
    parser.add_argument("--charter-file", dest="charter_file", metavar="PATH")
    parser.add_argument("--ref", action="append", default=[], metavar="PATH")
    parser.add_argument("--member", action="append", default=[], metavar="TARGET[:ROLE[:NAME]]")
    parser.add_argument("--expect-terminal", action="append", default=[], metavar="NAME=ID", help="refuse a live member whose terminal differs from this creation selection")
    parser.add_argument("--brief", action="append", default=[], metavar="NAME=TEXT", help="required Mission for a new member, keyed by final name or role; repeat for every member")
    parser.add_argument("--project", metavar="PATH", help="the team's project directory; creates <path>/.herdr-synapse/<team>/")
    parser.add_argument("--rules", metavar="TEXT", help="the team's DOs and DON'Ts (human only)")
    parser.add_argument("--rules-file", dest="rules_file", metavar="PATH", help="read the rules from a file (human only)")
    parser.add_argument("--instructions", action="append", default=[], metavar="NAME=TEXT", help="long-form instructions for one member; a non-empty Mission can supply its required brief (human only)")
    parser.add_argument("--from-workspace", dest="from_workspace", metavar="ID")
    parser.add_argument("--names", choices=("prefixed", "plain"), default="prefixed")
    parser.add_argument("--rename", action="store_true", help="rename targets that already carry a name")
    parser.add_argument("--steal", action="store_true")
    parser.add_argument("--reuse", action="store_true", help="add to an existing team of this name")
    parser.add_argument("--use", action="store_true", help="make this team the default even when another team exists")
    parser.add_argument("--new", action="store_true", help="lay out fresh panes and start agents (--spawn)")
    parser.add_argument("--workspace", metavar="ID", help="workspace for --new (default: the current one)")
    parser.add_argument("--spawn", action="append", default=[], metavar="ROLE:HARNESS[/PROFILE][:CWD]",
                        help="start a member: its role, the harness, optionally one of the harness's profiles (see: herdr-synapse available)")
    parser.add_argument("--spawn-name", action="append", default=[], metavar="ROLE=NAME", help="exact name for a uniquely named --spawn role (otherwise allocated automatically)")
    parser.add_argument("--permissions", choices=_permissions.MODES, help="team launch default: yolo (default) or native agent settings")
    parser.add_argument("--canvas", action="store_true",
                        help="turn this team's whiteboard canvas on before its members start (a canvas is per team; the operator or a delegate)")
    parser.add_argument("--member-permissions", action="append", default=[], metavar="NAME|ROLE=MODE", help="per-member yolo/native override; repeat as needed")
    leader = parser.add_mutually_exclusive_group()
    leader.add_argument("--leader", dest="manager", metavar="NAME|role:ROLE", help="required for a new team unless its template selects one; duties come from this member's Mission (operator/delegate)")
    leader.add_argument("--manager", dest="manager", metavar="NAME|role:ROLE", help="alias for --leader; existing manager permissions, not operator authority")
    parser.add_argument("--model", action="append", default=[], metavar="ROLE|KIND=MODEL[@EFFORT]",
                        help="a member's model and effort (by --spawn role), or the team default for a kind (claude=opus@medium, codex=gpt-5.6-luna@high)")
    parser.add_argument("--template", metavar="NAME", help="start from a team template (herdr-synapse template list): charter, rules, roles, missions and settings; your own flags win")
    parser.add_argument("--unlisted", action="store_true", help="accept a profile or model the harness does not list here (see: herdr-synapse available)")
    parser.add_argument("--autonomous", action="store_true", help="opt-in manager-only start with bounded same-team staffing; manual creation is unchanged")
    parser.add_argument("--allow-provider", action="append", default=[], metavar="HARNESS:PROVIDER", help="operator-approved autonomous provider pool (repeatable)")
    parser.add_argument("--max-workers", type=int, help="autonomous worker concurrency (default four; no total-start cap or expiry)")
    parser.add_argument("--acceptance", help="completion evidence for the autonomous team's task")
    parser.add_argument("--inherit", metavar="TEAM|PATH",
                        help="adopt that team's rules, facts and canvas into the new team once it is up (the operator; the same as "
                             "herdr-synapse knowledge import). Implies --canvas.")
    from herdr_team.cmd_knowledge import add_inherit_arguments

    add_inherit_arguments(parser, own_source=True)


def parse_model_args(items: List[str]) -> Tuple[Dict[str, Tuple[Optional[str], Optional[str]]], Dict[str, Tuple[Optional[str], Optional[str]]]]:
    """``--model KEY=MODEL[@EFFORT]`` entries split into kind defaults and member overrides.

    A key that is a supported kind (``claude``) is a team default; a key that
    is some other kind label is refused now rather than at spawn, because
    nothing verified can be passed to it; anything else is a ``--spawn`` role
    (or a member name), checked against the spawn list by the caller.
    """
    defaults: Dict[str, Tuple[Optional[str], Optional[str]]] = {}
    members: Dict[str, Tuple[Optional[str], Optional[str]]] = {}
    for item in items:
        key, sep, setting = str(item).partition("=")
        key = key.strip()
        if not sep or not key:
            raise UsageError("--model expects <role|kind>=<model>[@<effort>], for example claude=opus@medium or reviewer=@high")
        model, effort = _models.parse_setting(setting)
        if key in _models.KINDS:
            _models.validate(key, model, effort)
            defaults[key] = (model, effort)
        elif key in _roster.KIND_LABELS:
            _models.validate(key, model, effort)  # raises model_unsupported
        else:
            members[key] = (model, effort)
    return defaults, members


def _run_create(args: argparse.Namespace) -> int:
    layout = layout_for(args)
    api = api_for(args, layout)
    env = env_of(args)
    team_name = _paths.validate_team_name(args.team_pos)
    author = _create_author(args, layout, api, team_name)
    from herdr_team import staffing
    staffing.direct_create_guard(layout, author)
    creation_audit_team = team_name if layout.team(team_name).team_json.is_file() else None
    explicit_briefs = _parse_brief_args(args.brief)
    explicit_instructions = _parse_brief_args(args.instructions, flag="--instructions")
    template = None
    template_notes: List[str] = []
    if getattr(args, "template", None):
        from herdr_team import templates as _templates

        template = _templates.load(args.template, layout.config_dir)
        if template.claude_accounts:
            if not args.new or args.spawn or args.member or args.from_workspace:
                raise UsageError("Claude Accounts needs --new with template roles only")
            if not args.permissions and "permissions" not in template.settings:
                args.permissions = "native"
        template_notes = _templates.fill_create_args(args, template)
        if template.source == "user":
            template_notes.append("template {} is one of yours: {}".format(template.name, template.path))
        _human_only(layout, creation_audit_team, author, "create --template")
    # carried to ``_create_members``, which sets the manager and settings once the members exist
    args._template = template
    args._template_notes = template_notes
    if args.charter is not None and args.charter_file is not None:
        raise UsageError("pass --charter or --charter-file, not both")
    if args.charter is not None or args.charter_file is not None:
        _human_only(layout, creation_audit_team, author, "create --charter")
    if args.rules is not None and args.rules_file is not None:
        raise UsageError("pass --rules or --rules-file, not both")
    if args.rules is not None or args.rules_file is not None or args.instructions or args.project is not None:
        _human_only(layout, creation_audit_team, author, "create --project/--rules/--instructions")
    if args.manager:
        # Refusing a new appointment must not materialize the refused team merely to audit it.
        _human_only(layout, creation_audit_team, author, "create --manager")
    if args.permissions is not None or args.member_permissions:
        _human_only(layout, creation_audit_team, author, "create --permissions/--member-permissions")
    if getattr(args, "canvas", False):
        from herdr_team import features as _features

        _features.check_authority(author, _features.LEVEL_TEAM, layout, creation_audit_team)
    permission_members = _parse_brief_args(args.member_permissions, flag="--member-permissions")
    for mode in permission_members.values():
        _permissions.validate(mode)
    # Resolved before any write, so a bad path fails before the team exists.
    project_dir = _workdir.resolve_project_dir(args.project, state_root=layout.state_root.path) if args.project is not None else None
    if getattr(args, "inherit", None):
        # The flag *is* the opt-in (decision 3: inheritance is never automatic), so it carries the operator's authority
        # and it turns the canvas on, because a canvas that is off has nothing to import into.
        _human_only(layout, creation_audit_team, author, "create --inherit")
        if not getattr(args, "no_canvas", False):
            args.canvas = True
        if project_dir is None:
            project_dir = _inherited_project_dir(args.inherit, layout)
        if project_dir is None:
            raise UsageError("create --inherit needs a project directory: pass --project <dir>, or inherit from a team's "
                             "folder inside one (the one holding knowledge.md and canvas.json)")
    instructions = _parse_brief_args(args.instructions, flag="--instructions")
    expected_terminals = _parse_brief_args(args.expect_terminal, flag="--expect-terminal")
    if args.new and (args.member or args.from_workspace):
        raise UsageError("--new takes --spawn, not --member or --from-workspace")
    if not args.new and not args.member and not args.from_workspace:
        raise UsageError("create needs --member, --from-workspace, or --new --spawn")
    briefs = _parse_brief_args(args.brief)
    names_plain = args.names == "plain"
    known_before = layout.session.list_teams()
    existing_paths = layout.team(team_name)
    fresh = not existing_paths.team_json.is_file()
    if existing_paths.team_json.is_file() and not args.reuse:
        raise HerdrTeamError("team_exists", "team {!r} already exists (use --reuse)".format(team_name), EXIT_REFUSED, {"team": team_name})
    model_defaults, model_members = parse_model_args(list(getattr(args, "model", None) or []))
    for default_kind, (default_model, default_effort) in model_defaults.items():
        _harnesses.check_model(default_kind, default_model, default_effort, None, env, unlisted=args.unlisted)
    existing_models = {}
    if existing_paths.team_json.is_file():
        existing_config = _roster.load_team(existing_paths).config
        if args.permissions is not None and args.permissions != _permissions.effective(existing_config, {}):
            raise UsageError("change an existing team default with: permissions --default MODE; then create --reuse")
        existing_models = existing_config.get("models") if isinstance(existing_config.get("models"), dict) else {}
    args._model_defaults = model_defaults

    # Phase 1: resolve and validate everything before any write.
    specs: List[_JoinSpec] = []
    spawn: List[Dict[str, Any]] = []
    spawn_names = _parse_brief_args(args.spawn_name, flag="--spawn-name")
    if spawn_names and not args.new:
        raise UsageError("--spawn-name takes --new --spawn")
    spawn_roles = [parse_spawn_spec(item)[0] for item in args.spawn] if args.new else []
    for role, name in spawn_names.items():
        if spawn_roles.count(role) != 1:
            raise UsageError("--spawn-name role {!r} must occur exactly once in --spawn".format(role))
        _roster.validate_member_name(name)
    reserved_names = list(spawn_names.values())
    existing_names = _roster.load_team(existing_paths).names() if not fresh else []
    if len(reserved_names) != len(set(reserved_names)):
        raise HerdrTeamError("name_taken", "--spawn-name repeats a member name", EXIT_REFUSED)
    if args.new:
        roles_seen: List[str] = []
        for item in args.spawn:
            role, kind, profile, cwd = parse_spawn_spec(item)
            where = os.path.expanduser(cwd) if cwd else os.getcwd()
            if names_plain and role in roles_seen:
                raise HerdrTeamError("name_invalid", "--names plain needs distinct roles; role {!r} repeats".format(role), EXIT_REFUSED, {"role": role})
            roles_seen.append(role)
            base = _roster.derive_name(team_name, role, "plain" if names_plain else "prefixed")
            taken = [s["name"] for s in spawn] + _roster.live_names(api) + existing_names
            if role in spawn_names:
                name = spawn_names[role]
                if name in taken:
                    raise HerdrTeamError("name_taken", "spawn name {!r} is taken".format(name), EXIT_REFUSED, {"name": name})
            else:
                name = _roster.unique_name(base, taken + reserved_names)
            override = model_members.pop(role, None) or model_members.pop(name, None) or (None, None)
            default = model_defaults.get(kind) or (
                (existing_models.get(kind) or {}).get("model"), (existing_models.get(kind) or {}).get("effort")) if isinstance(existing_models.get(kind), dict) else model_defaults.get(kind) or (None, None)
            launch_model = override[0] or default[0] or None
            launch_effort = override[1] or default[1] or None
            _models.validate(kind, launch_model, launch_effort)  # a kind with no verified flags is refused before anything is laid out
            # the harness's own lists, before any pane exists: a typo is refused with the choices
            profile = _harnesses.check_profile(kind, profile, where, env, unlisted=args.unlisted)
            _harnesses.check_model(kind, launch_model, launch_effort, where, env, unlisted=args.unlisted)
            spawn.append({"role": role, "kind": kind, "cwd": cwd, "name": name, "model": override[0], "effort": override[1],
                          "launch_model": launch_model, "launch_effort": launch_effort, "profile": profile})
        if template and template.claude_accounts:
            for leaf in spawn:
                if leaf["kind"] == "claude":
                    account = template.claude_accounts[leaf["role"]]
                    leaf["claude_config_dir"] = _templates.claude_directory(account, env)
        if not spawn:
            raise UsageError("--new needs at least one --spawn")
    if args.new and model_members:
        raise UsageError("--model names {}, which is not a --spawn role".format(", ".join(sorted(model_members))))
    else:
        for item in args.member:
            specs.append(parse_member_spec(item))
        if args.from_workspace:
            settled, still_pending = settle_workspace_agents(api, args.from_workspace)
            for row in settled:
                if any(s.target in (row.get("pane_id"), row.get("name")) for s in specs):
                    continue
                specs.append(_JoinSpec(str(row.get("pane_id")), None, None))
            for row in still_pending:
                warn(args, "skipping {}: still starting after {:g}s; add it later with: herdr-synapse add {} {}".format(row.get("pane_id"), FROM_WORKSPACE_SETTLE_S, team_name, row.get("pane_id")))
            args._still_pending = [str(r.get("pane_id")) for r in still_pending]
            if not specs:
                raise HerdrTeamError("agent_not_found", "no settled agents in workspace {}".format(args.from_workspace), EXIT_REFUSED, {"workspace_id": args.from_workspace, "pending": args._still_pending})
    charter_body: Optional[str] = None
    if args.charter is not None:
        charter_body = _charter._sanitize_charter_text(args.charter)
    shell = _roster.Team(team=team_name, socket=os.fspath(layout.socket), state_dir=os.fspath(layout.state_root.path), created_at=_roster.now_iso(), naming="plain" if names_plain else "prefixed")
    if existing_paths.team_json.is_file():
        shell = _roster.load_team(existing_paths)
    if specs:
        validate_join_batch(shell, api, specs, names_plain, layout=layout, steal=args.steal)
        for spec in specs:
            expected = expected_terminals.pop(spec.final_name, None)
            if expected is not None and (spec.resolved is None or spec.resolved.terminal_id != expected):
                raise HerdrTeamError("pane_mismatch", "{} no longer hosts the selected terminal; refresh the selection".format(spec.target), EXIT_REFUSED,
                                     {"name": spec.final_name, "expected_terminal_id": expected, "terminal_id": spec.resolved.terminal_id if spec.resolved else None})
            override = model_members.pop(spec.final_name, None) or model_members.pop(spec.final_role, None)
            if override is not None:
                # A live agent keeps its launch flags; the setting is recorded
                # (``resume`` and ``who`` use it) and applied later, live for
                # Claude through ``model``, at the next resume otherwise.
                _models.validate(spec.resolved.kind if spec.resolved else None, *override)
                if spec.resolved is not None:
                    _harnesses.check_model(spec.resolved.kind, override[0], override[1], spec.resolved.cwd, env, unlisted=args.unlisted)
                spec.setting = override
    if expected_terminals:
        raise UsageError("--expect-terminal names {}, which is not a live member being added".format(", ".join(sorted(expected_terminals))))
    if model_members:
        raise UsageError("--model names {}, which is not a member being added".format(", ".join(sorted(model_members))))
    for unknown in set(briefs) - {s.final_name for s in specs} - {s.final_role for s in specs} - {s["name"] for s in spawn} - {s["role"] for s in spawn}:
        raise HerdrTeamError("member_not_found", "--brief names {!r}, which is not being added".format(unknown), EXIT_REFUSED, {"name": unknown})
    planned = [(s.final_name, s.final_role) for s in specs] + [(str(s["name"]), str(s["role"])) for s in spawn]
    if template is not None:
        for name, role in planned:
            brief = explicit_briefs.get(name) or explicit_briefs.get(role)
            if brief and name not in explicit_instructions and role not in explicit_instructions:
                # A user flag replaces a template Mission, not the template's other sections.
                sections = _instructions_doc.parse(instructions.get(name) or instructions.get(role))
                instructions[name] = _instructions_doc.to_text(_instructions_doc.with_section(sections, "Mission", brief.splitlines()))
    initial_documents = _initial_member_documents(planned, briefs, instructions)
    from herdr_team import leadership

    selector = args.manager
    if fresh and not selector and template is not None and template.settings.get("manager"):
        selector = "role:" + template.settings["manager"]
    candidates = planned + [(m.name, m.role) for m in shell.members if not m.is_human and m.status != "left"]
    args._leader_name = leadership.resolve(selector, candidates, required=fresh)
    args._staffing_policy = None
    if getattr(args, "autonomous", False):
        staffing.operator(author)
        if not fresh or len(planned) != 1 or planned[0][0] != args._leader_name:
            raise UsageError("--autonomous starts a fresh manager-only team; existing/manual teams are unchanged")
        if not project_dir or not charter_body or not getattr(args, "acceptance", None):
            raise UsageError("--autonomous needs --project, --charter (task) and --acceptance")
        if len(args.acceptance) > 1000 or not args.acceptance.strip():
            raise UsageError("--acceptance must contain completion evidence (at most 1000 characters)")
        leader_kind = spawn[0]["kind"] if spawn else (specs[0].resolved.kind if specs and specs[0].resolved else None)
        if leader_kind not in staffing.I.KINDS:
            raise UsageError("autonomous v1 leaders use Claude Code, Codex or OpenCode; other agents remain available for manual teams")
        for leaf in spawn:
            leaf["cwd"] = os.fspath(project_dir)
            leaf["profile"] = _harnesses.check_profile(leaf["kind"], leaf.get("profile"), leaf["cwd"], env, unlisted=args.unlisted)
            _harnesses.check_model(leaf["kind"], leaf.get("launch_model"), leaf.get("launch_effort"), leaf["cwd"], env, unlisted=args.unlisted)
        daemon_info = _store.read_json(layout.session.daemon_json, default={})
        if notifier_state(layout.session) != "alive" or (daemon_info.get("capabilities") or {}).get(staffing.CAPABILITY) is not True:
            raise HerdrTeamError("staffing_capability_unavailable", "start a compatible notifier advertising autonomous_staffing_v1 before autonomous creation", EXIT_REFUSED)
        maximum = staffing.max_workers(args.max_workers if args.max_workers is not None else staffing.DEFAULT_MAX_WORKERS)
        approved = staffing.approve(args.allow_provider, os.fspath(project_dir), env)
        args._staffing_policy = {"version": 1, "enabled": True, "paused": False, "max_workers": maximum,
                                 "approved": approved, "cwd": os.fspath(project_dir), "task": charter_body,
                                 "acceptance": args.acceptance, "knowledge_dir": os.fspath(_workdir.team_root(os.fspath(project_dir), team_name)), "attempts": {}}
    elif getattr(args, "allow_provider", None) or getattr(args, "max_workers", None) is not None or getattr(args, "acceptance", None):
        raise UsageError("--allow-provider/--max-workers/--acceptance need --autonomous; manual creation needs no staffing policy")
    if args._leader_name:
        _human_only(layout, team_name if not fresh else None, author, "create --manager")
    for spec in specs:
        spec.brief = briefs.get(spec.final_name) or briefs.get(spec.final_role)
        spec.initial_instructions = initial_documents[spec.final_name]
        spec.permissions = permission_members.pop(spec.final_name, None) or permission_members.pop(spec.final_role, None)
        spec.leader = spec.final_name == args._leader_name
        spec.defer_briefing = True
    for leaf in spawn:
        leaf["permissions"] = permission_members.pop(leaf["name"], None) or permission_members.pop(leaf["role"], None)
        leaf["initial_instructions"] = initial_documents[str(leaf["name"])]
        leaf["leader"] = leaf["name"] == args._leader_name
        leaf["defer_briefing"] = True

    if permission_members:
        raise UsageError("--member-permissions names {}, which is not a member being added".format(", ".join(sorted(permission_members))))
    if args.permissions is not None or args.member_permissions:
        _permissions.ensure_current_daemon(layout, env)

    # Phase 2: writes.
    team = _roster.create_team(layout, team_name, naming="plain" if names_plain else "prefixed", charter=None, reuse=args.reuse, expected_exists=not fresh)
    team_paths = layout.team(team_name)
    if fresh and getattr(author, "operator", False):
        audit(layout, team_name, "operator_action", author, {"action": "create", "resolved": author.name, "via": author.via})
    if fresh:
        team = _roster.update_team(team_paths, lambda doc: doc.config.update(document_sync="auto", permissions=args.permissions or "yolo"))
        if args._staffing_policy:
            team = _roster.update_team(team_paths, lambda doc: doc.config.update(staffing=args._staffing_policy))
    if getattr(args, "canvas", False):
        # Before any member starts, so those Synapse launches get the canvas tools and every briefing says so.
        from herdr_team import features as _features

        before = _features.team_switch(layout.session, team_paths)
        if _features.set_team(team_paths, enabled=True, by=author.name, via=author.via)["changed"] and not fresh:
            _features.announce(layout, team_paths, before, _features.team_switch(layout.session, team_paths), author.name)
        team = _roster.load_team(team_paths)
    try:
        with _store.FileLock(team_paths.root / "restore.lock", timeout=0, code="create_busy"):
            team = _roster.load_team(team_paths)
            return _create_members(args, layout, api, env, author, team, team_paths, specs, spawn, briefs, names_plain, charter_body, known_before, project_dir, instructions)
    except BaseException as err:
        retained = agent_members(load_doc(team_paths))
        if fresh and not retained:
            shutil.rmtree(team_paths.root, ignore_errors=True)
        elif retained and isinstance(err, Exception):
            # Reuse can join several members before failing too; report the saved roster, not only the earlier batch.
            saved = _roster.load_team(team_paths)
            manager = saved.manager()
            recovery = "Inspect the retained team with herdr-synapse who --team {}. No replacement was elected.".format(team_name)
            if args._leader_name:
                recovery = "Inspect with herdr-synapse who --team {}; recover/add the selected member, then use herdr-synapse manager {} --team {}. No replacement was elected.".format(team_name, args._leader_name, team_name)
            details = {"team": team_name, "team_created_with": [m["name"] for m in retained],
                       "selected_leader": args._leader_name, "manager": manager.name if manager else None,
                       "leader_status": manager.status if manager else "unappointed", "recovery": recovery}
            if isinstance(err, HerdrTeamError):
                err.details.update(details)
            else:
                raise HerdrTeamError("create_partial", "creation failed with a retained roster: {}".format(err), EXIT_REFUSED, details) from err
        raise


def _inherited_project_dir(source: Any, layout: Layout) -> Optional[Path]:
    """The project directory implied by ``--inherit <path>``, when the path is a team's folder inside one.

    ``<project>/.herdr-synapse/<team>`` is the only shape that implies one; a dissolved team's name or an archive
    directory implies nothing, so the operator is asked for ``--project``.
    """
    candidate = Path(os.path.expanduser(str(source))).expanduser()
    if candidate.parent.name != _workdir.DIR_NAME or not candidate.is_dir():
        return None
    return _workdir.resolve_project_dir(os.fspath(candidate.parent.parent), state_root=layout.state_root.path)


def _inherit_offer(project_dir: Optional[Path], team_name: str) -> List[str]:
    """One line when the project directory already carries a durable record, and nobody asked to inherit.

    This is the whole discoverability story for inheritance, and it costs one directory listing: without it the
    operator has to already know that ``knowledge import`` exists to find out that anything is there to import.
    The team's *own* directory is listed too, because the headline scenario -- a same-named team recreated on the same
    knowledge path -- is the one case where the folder to inherit from carries this team's name; the mirror holds a
    previous team's file rather than writing over it, so the record is counted where it is.
    """
    if project_dir is None:
        return []
    shared = Path(project_dir) / _workdir.DIR_NAME
    try:
        others = sorted(entry.name for entry in os.scandir(shared) if entry.is_dir())
    except OSError:
        return []
    from herdr_team import facts as _facts
    from herdr_team import document_sync as _sync

    for other in others:
        folder = shared / other
        marks = facts = 0
        try:
            payload = _store.read_json(folder / "canvas.json", default=None)
            if isinstance(payload, dict):
                marks = len(payload.get("elements") or []) if isinstance(payload.get("elements"), list) else int(payload.get("element_count") or 0)
        except (OSError, ValueError):
            marks = 0
        try:
            facts = len(_facts.parse_mirror((folder / "facts.md").read_text(encoding="utf-8")))
        except (OSError, ValueError, AttributeError, HerdrTeamError):
            facts = 0
        if not marks and not facts:
            continue
        # Hedged for the same-name case: a team that was dissolved cannot be identified from its leftovers.
        whose = "a previous team of this name" if other == team_name else other
        carries = " and ".join([p for p in ("{}'s canvas ({} marks)".format(whose, marks) if marks else "",
                                            "{} facts".format(facts) if facts else "") if p])
        return ["this knowledge path carries {};".format(carries),
                "see what you would inherit with  herdr-synapse knowledge import --from {} --dry-run{}".format(
                    _sync.quote(folder), _sync.team_flag(team_name))]
    return []


def _apply_workdir_setup(
    args: argparse.Namespace, layout: Layout, team_name: str, team_paths: TeamPaths, author: Author,
    project_dir: Optional[Path], instructions: Optional[Dict[str, str]], members_out: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """``create --project/--rules/--instructions``, applied once the roster exists.

    Returns what to show. When no project directory was asked for, this only
    *suggests* one: the plugin never writes into a repository the operator did
    not name, so the hint carries the exact command rather than acting on it.
    """
    out: Dict[str, Any] = {"project_dir": None, "folder": None, "hints": [], "warnings": []}
    if project_dir is not None:
        def apply(doc: _roster.Team) -> None:
            doc.config["project_dir"] = os.fspath(project_dir)

        _roster.update_team(team_paths, apply)
        out["project_dir"] = os.fspath(project_dir)
        out["folder"] = os.fspath(_workdir.team_root(os.fspath(project_dir), team_name))

    if args.rules is not None or args.rules_file is not None:
        _charter.set_rules(layout, team_name, author, args.rules, args.rules_file)

    # keyed by final name or by role, as ``_initial_member_documents`` applies them (templates key by role)
    live = {str(m.get("name")) for m in members_out} | {str(m.get("role")) for m in members_out if m.get("role")}
    for name in (instructions or {}):
        if name not in live:
            out["warnings"].append("--instructions {}=…: no member of that name joined; skipped".format(name))

    if project_dir is not None:
        result = _workdir.render(layout, team_name)
        held = {str(record.get("path")) for record in result.get("holds") or []}
        for path in result.get("skipped") or []:
            if path not in held:
                out["warnings"].append("left {} alone; it is not ours (pass --force to project render)".format(path))
        # ``create --project`` renders immediately, so this is where the team first meets a folder a previous team
        # filled: every hold is named here, with its reason and the commands that resolve it, and spent.
        from herdr_team import document_sync as _sync

        found = list(result.get("holds") or [])
        seen = {str(record.get("path")) for record in found}
        found.extend(record for record in result.get("inherited") or [] if str(record.get("path")) not in seen)
        if found:
            out["found_in_place"] = found
            out["hints"].extend("  " + _sync.describe_inherited(record, style="list") for record in found)
            _sync.mark_reported(team_paths, found)
        if not getattr(args, "inherit", None):
            out["hints"].extend(_inherit_offer(project_dir, team_name))
        return out

    # No folder asked for. Name the directory the members share, if they share one.
    # ``member_roots`` reads dicts, not ``Member`` objects: it silently sees no
    # cwd on a dataclass, so the roster document is what has to go in.
    shared = _roster.member_roots(members_of(load_doc(team_paths)))
    if shared:
        out["hints"].append("team folder: none. All members are in {}; to give the team one, run:".format(shared[0]))
        out["hints"].append("  herdr-synapse project set {} --team {}".format(shared[0], team_name))
    return out


def _run_inherit(args: argparse.Namespace, layout: Layout, team_name: str, author: Author) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    """``create --inherit``, run last: the members exist, so the member listing is right, and the canvas is on.

    A failure here does not fail ``create``. The team exists and its agents are running; the right answer to a bad
    ``--inherit`` is to say what went wrong and print the command that retries it, not to tear a live team down.
    """
    source_arg = getattr(args, "inherit", None)
    if not source_arg:
        return None, []
    from herdr_team import canvas as C
    from herdr_team import cmd_knowledge as _knowledge

    from herdr_team.document_sync import quote

    retry = "retry it with:  herdr-synapse knowledge import --from {} --team {}".format(quote(source_arg), team_name)
    try:
        team_paths = layout.team(team_name)
        source = _knowledge._resolve_source(layout, source_arg)
        canvas_author = C.author_from_identity(author, load_doc(team_paths), via="cli")
        result = _knowledge.inherit(args, layout, team_name, author, source, _knowledge.inherit_options(args, canvas_author))
    except (HerdrTeamError, UsageError, OSError, ValueError) as err:
        return ({"from": source_arg, "code": getattr(err, "code", "usage"), "reason": str(getattr(err, "message", err)),
                 "retry": retry},
                ["inherit from {} failed ({}): {}".format(source_arg, getattr(err, "code", "usage"), getattr(err, "message", err)), retry])
    return result, _knowledge.inherit_text(result).splitlines()


def _create_members(args: argparse.Namespace, layout: Layout, api: Any, env: Dict[str, str], author: Author, team: _roster.Team, team_paths: TeamPaths, specs: List[_JoinSpec], spawn: List[Dict[str, Any]], briefs: Dict[str, str], names_plain: bool, charter_body: Optional[str], known_before: List[str], project_dir: Optional[Path] = None, instructions: Optional[Dict[str, str]] = None) -> int:
    team_name = team.team
    charter_doc: Optional[Dict[str, Any]] = None
    if charter_body is not None or args.charter_file is not None:
        charter = _charter.set_charter(layout, team_name, author, charter_body, args.charter_file, list(args.ref))
        charter_doc = charter.to_json()
        team = _roster.load_team(team_paths)
    members_out: List[Dict[str, Any]] = []
    jobs: List[str] = []
    failed: List[Dict[str, Any]] = []
    leader_name = getattr(args, "_leader_name", None)
    previous_manager = team.manager().name if team.manager() else None
    planned_names = {s.final_name for s in specs} | {leaf["name"] for leaf in spawn}
    if leader_name and leader_name not in planned_names:
        set_manager(layout, team_name, author, leader_name)
    defaults = getattr(args, "_model_defaults", None) or {}
    if defaults:
        def set_defaults(t: _roster.Team) -> None:
            models = dict(t.config.get("models") or {}) if isinstance(t.config.get("models"), dict) else {}
            for kind, (model, effort) in defaults.items():
                models[kind] = {"model": model, "effort": effort}
            t.config["models"] = models

        team = _roster.update_team(team_paths, set_defaults)
        audit(layout, team_name, "models_set", author, {"defaults": {k: _models.label(*v) for k, v in defaults.items()}})
    if args.new:
        request = build_layout_request(team_name, spawn, os.fspath(team_paths.root), args.workspace)
        applied = api.request("layout.apply", request, timeout=15.0)
        root = applied.get("layout", applied).get("root") if isinstance(applied, dict) else None
        pane_ids = layout_pane_ids(root)
        if len(pane_ids) != len(spawn):
            raise HerdrTeamError("layout_failed", "layout.apply returned {} panes for {} leaves".format(len(pane_ids), len(spawn)), EXIT_REFUSED, {"pane_ids": pane_ids})
        pairs = list(zip(spawn, pane_ids))
        # Pane/layout order stays unchanged, but the leader's SessionStart must see its designation.
        pairs.sort(key=lambda pair: not pair[0].get("leader"))
        for leaf, pane_id in pairs:
            outcome = _spawn_member(layout, api, team, team_paths, leaf, pane_id, briefs, env, author, args)
            members_out.append(outcome["member"])
            if outcome.get("job"):
                jobs.append(outcome["job"])
            if outcome["member"].get("status") == "failed":
                failed.append(outcome["member"])
        if failed and len(failed) == len(spawn):
            warn(args, "no member started; the team {} is kept with {} failed member(s); fix the panes and run: herdr-synapse bind".format(team_name, len(failed)))
        by_name = {m["name"]: m for m in members_out}
        members_out = [by_name[leaf["name"]] for leaf in spawn]
    else:
        for spec in specs:
            member, job = perform_join(layout, api, team, spec, args.steal, args.rename, env, author)
            if spec.setting is not None:
                member = _record_setting(layout, team_name, member, spec.setting)
            if spec.permissions is not None:
                def set_permissions(doc: _roster.Team) -> None:
                    row = doc.find(member.name)
                    if row is None or row.status == "left":
                        raise HerdrTeamError("member_not_found", "member changed while joining", EXIT_REFUSED)
                    row.permissions = spec.permissions
                member = _roster.update_team(team_paths, set_permissions).find(member.name)
            members_out.append(_member_json(member, spec.renamed))
            if job:
                jobs.append(job)
    default_team = default_team_of(layout.session)
    set_default = False
    others = [k for k in known_before if k != team_name]
    if default_team in (None, team_name) and not others:
        _set_default_team(layout, team_name)
        set_default = True
    elif args.use:
        _set_default_team(layout, team_name)
        set_default = True
    elif default_team != team_name:
        warn(args, "default team stays {!r}; run: herdr-synapse use {}".format(default_team or (others[0] if others else "?"), team_name))
    template = getattr(args, "_template", None)
    template_notes = list(getattr(args, "_template_notes", None) or [])
    if leader_name:
        _roster.append_system_record(team_paths, "manager_changed", MANAGER_TEXT.format(name=leader_name),
                                     to=[m["name"] for m in members_out] + ["human", "all"],
                                     extra={"member": leader_name, "previous": previous_manager, "urgent": True}, socket=os.fspath(layout.socket))
        audit(layout, team_name, "manager_set", author, {"member": leader_name, "previous": previous_manager})
    # After the roster exists, so the folder renders one file per member.
    workdir_result = _apply_workdir_setup(args, layout, team_name, team_paths, author, project_dir, instructions, members_out)
    template_settings: Dict[str, Any] = {}
    if template is not None:
        from herdr_team import templates as _templates

        template_settings = _templates.apply_settings(team_paths, template)
        audit(layout, team_name, "template_applied", author, {"template": template.name, "settings": sorted(template_settings)})
    saved_team = _roster.load_team(team_paths)
    manager = saved_team.manager()
    manager_name = manager.name if manager else None
    if manager is not None and manager.status not in ("active", "starting"):
        warn(args, "selected leader {} is {}; no replacement is elected. Recover it with: herdr-synapse bind".format(manager.name, manager.status))
    for item in members_out:
        saved_member = saved_team.find(item["name"])
        item["manager"] = bool(saved_member and saved_member.manager)
        item["launch_permissions"] = _permissions.view(saved_team.config, saved_member)
    if args.new:
        for leaf in spawn:
            member = saved_team.find(leaf["name"])
            if member is not None and member.status == "active":
                jobs.append(_queue_spawn_briefing(layout, team_paths, leaf, member, author))
    else:
        for item in members_out:
            jobs.append(_roster.write_briefing_job(team_paths, item["name"], requested_by=_requested_by(author)).stem)
    _ensure_daemon(layout, env)
    inherited, inherited_text = _run_inherit(args, layout, team_name, author)
    payload = {
        "manager": manager_name,
        "team": team_name, "team_dir": os.fspath(team_paths.root), "created": True, "members": members_out,
        "charter": {"seq": charter_doc["seq"], "headline": charter_headline(charter_doc)} if charter_doc else None,
        "notifier": notifier_state(layout.session), "default_team": set_default, "briefing_jobs": jobs,
        "pending": list(getattr(args, "_still_pending", []) or []), "failed": [m["name"] for m in failed],
        "project_dir": workdir_result.get("project_dir"), "team_folder": workdir_result.get("folder"),
        "template": {"name": template.name, "settings": template_settings, "notes": template_notes} if template is not None else None,
        "inherited": inherited,
        # Files the folder already held when the team was pointed at it: held, left exactly as they are.
        "found_in_place": workdir_result.get("found_in_place") or [],
    }

    def human() -> str:
        lines = ["team {} created ({} member{})".format(team_name, len(members_out), "" if len(members_out) == 1 else "s")]
        for m in members_out:
            lines.append("  {} ({}, {}) {}{}{}".format(m["name"], m["role"], m["kind"], m["pane_id"], " renamed" if m.get("renamed") else "", "" if m.get("status") in (None, "active") else " " + str(m.get("status"))))
            policy = m["launch_permissions"]
            lines.append("    launch permissions: {} ({}) — {}".format(policy["mode"], policy["source"], policy["effect"]))
        lines.append("leader: {}{}".format(manager_name or "none (existing team unchanged)", " ({})".format(manager.status) if manager and manager.status != "active" else ""))
        for pane_id in payload["pending"]:
            lines.append("  {} still starting; add it later".format(pane_id))
        if charter_doc:
            lines.append("charter #{}: {}".format(charter_doc["seq"], charter_headline(charter_doc)))
        if payload.get("team_folder"):
            lines.append("team folder: {}".format(payload["team_folder"]))
        for hint in workdir_result.get("hints") or []:
            lines.append(hint)
        if template is not None:
            lines.append("template {}: {}".format(template.name, ", ".join("{}={}".format(k, v if not isinstance(v, dict) else v.get("mode", v)) for k, v in template_settings.items() if k != "template") or "no settings"))
            lines.extend(template_notes)
        lines.append("notifier: {}".format(payload["notifier"]))
        lines.extend(inherited_text)
        return "\n".join(lines)

    for hint in workdir_result.get("warnings") or []:
        warn(args, hint)
    return emit(args, payload, human)


# --------------------------------------------------------------------------
# add / remove / leave / bind / dissolve / use / teams / rename


def _add_add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("team_pos", metavar="team")
    parser.add_argument("target")
    parser.add_argument("--role", metavar="ROLE")
    parser.add_argument("--as", dest="as_name", metavar="NAME")
    parser.add_argument("--brief", metavar="TEXT", help="required Mission for the new member")
    parser.add_argument("--steal", action="store_true")
    parser.add_argument("--rename", action="store_true")
    parser.add_argument("--model", metavar="MODEL[@EFFORT]", help="record the member's model and effort (applies at its next resume; see herdr-synapse model)")
    parser.add_argument("--unlisted", action="store_true", help="accept a model the harness does not list here")


def _record_setting(layout: Layout, team_name: str, member: _roster.Member, setting: Tuple[Optional[str], Optional[str]]) -> _roster.Member:
    """Write a joined member's model/effort halves to the roster; the running agent keeps its flags until it is resumed or told."""
    model, effort = setting

    def set_model(t: _roster.Team) -> None:
        row = t.find(member.name)
        if row is not None:
            row.model, row.effort = model or row.model, effort or row.effort

    _roster.update_team(layout.team(team_name), set_model)
    member.model, member.effort = model or member.model, effort or member.effort
    return member


def _run_add(args: argparse.Namespace) -> int:
    layout = layout_for(args)
    api = api_for(args, layout)
    team_name = _paths.validate_team_name(args.team_pos)
    author = _author(args, layout, api, team=team_name)
    team = _roster.load_team(layout.team(team_name))
    _roster.check_session(layout, team, allow_mismatch=bool(getattr(args, "socket", None)))
    spec = _JoinSpec(args.target, args.role, args.as_name, args.brief)
    validate_join_batch(team, api, [spec], team.naming == "plain", layout=layout, steal=args.steal)
    briefs = {spec.final_name: str(args.brief or "")}
    initial = _initial_member_documents([(spec.final_name, spec.final_role)], briefs, {})
    spec.brief = briefs[spec.final_name]
    spec.initial_instructions = initial[spec.final_name]
    setting = _models.parse_setting(args.model) if getattr(args, "model", None) else (None, None)
    if setting != (None, None) and spec.resolved is not None:
        # before the join, so a refused setting leaves the team untouched
        _models.validate(spec.resolved.kind, *setting)
        _harnesses.check_model(spec.resolved.kind, setting[0], setting[1], spec.resolved.cwd, env_of(args), unlisted=args.unlisted)
    member, job = perform_join(layout, api, team, spec, args.steal, args.rename, env_of(args), author)
    if setting != (None, None):
        _models.validate(member.kind, *setting)
        member = _record_setting(layout, team_name, member, setting)
    # Every other member hears about the newcomer: an urgent system broadcast the daemon nudges for
    # (the newcomer itself gets the briefing instead, which lists its teammates).
    joined = _roster.append_system_record(
        layout.team(team_name), "member_joined",
        "{} joined team {} as {} ({}, {})".format(member.name, team_name, member.role, member.kind, member.pane_id),
        to=["all"], extra={"urgent": True, "member": member.name, "role": member.role, "member_kind": member.kind}, socket=os.fspath(layout.socket),
    )
    _ensure_daemon(layout, env_of(args))
    kind_trusted = _roster.kind_trusted(store.read_json(layout.session.kinds_json, default=None), str(member.kind or ""))
    if not kind_trusted:
        # Gate 4 holds every delivery to an untrusted kind; say so now instead of leaving the member "unbriefed".
        warn(args, "{} is a {} agent and that kind is not trusted for delivery yet: nothing is typed into it (no briefing, no nudges) until you run: herdr-synapse kinds trust {}".format(member.name, member.kind, member.kind))
    payload = {"team": team_name, "member": _member_json(member, spec.renamed), "renamed": spec.renamed, "notifier": notifier_state(layout.session), "briefing_job": job, "joined_record": joined, "kind_trusted": kind_trusted}
    return emit(args, payload, "{} joined {} as {} ({})".format(member.name, team_name, member.role, member.pane_id))


def _add_remove_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("team_pos", metavar="team")
    parser.add_argument("name")
    parser.add_argument("--keep-name", dest="keep_name", action="store_true")


def _run_remove(args: argparse.Namespace) -> int:
    layout = layout_for(args)
    api = api_for(args, layout)
    team_name = _paths.validate_team_name(args.team_pos)
    author = _author(args, layout, api, team=team_name)
    _human_only(layout, team_name, author, "remove")
    check_write_session(args, layout, team_name)
    result = _roster.Roster(layout, team_name).remove_member(api, args.name, keep_name=args.keep_name, reason="removed by {}".format(author.name), socket=os.fspath(layout.socket))
    payload = {"team": team_name, "removed": result["removed"], "tokens_cleared": bool(result["tokens_cleared"]), "name_cleared": bool(result["name_cleared"])}
    return emit(args, payload, "{} removed from {}".format(result["removed"], team_name))


def _run_leave(args: argparse.Namespace) -> int:
    layout = layout_for(args)
    api = api_for(args, layout)
    author = _author(args, layout, api)
    if not author.is_member or not author.team:
        raise HerdrTeamError("not_a_member", "leave runs from a member pane", EXIT_UNREACHABLE, {"author": author.name})
    result = _roster.Roster(layout, author.team).leave(api, author.name, socket=os.fspath(layout.socket))
    return emit(args, {"team": author.team, "left": result["left"]}, "{} left {}".format(result["left"], author.team))


def _add_bind_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("team_pos", metavar="team")
    parser.add_argument("name")
    parser.add_argument("target")


def _run_bind(args: argparse.Namespace) -> int:
    layout = layout_for(args)
    api = api_for(args, layout)
    team_name = _paths.validate_team_name(args.team_pos)
    _author(args, layout, api, team=team_name)
    check_write_session(args, layout, team_name)
    target = _roster.resolve_target(api, args.target)
    result = _roster.Roster(layout, team_name).bind(api, args.name, target, socket=os.fspath(layout.socket))
    _ensure_daemon(layout, env_of(args))
    member = result["member"]
    member.pop("brief", None)
    return emit(args, {"team": team_name, "member": member, "previous_terminal_id": result["previous_terminal_id"]}, "{} bound to {}".format(member["name"], member["pane_id"]))


def _add_resume_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("name", help="the member whose harness session to reopen")
    parser.add_argument("--print", dest="print_only", action="store_true", help="print the command instead of running it")


#: Patched in tests; ``resume`` replaces the CLI process with the harness so the pane becomes the agent.
_execvp = os.execvp


def resume_plan(team_name: str, member: _roster.Member, config: Optional[Dict[str, Any]] = None, mcp: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """What ``resume`` would run for ``member``: the argv (with its model and effort flags), the directory, and the recorded session.

    ``mcp`` is ``features.mcp_spec`` for the team (None while its canvas is off).
    """
    model, effort = _models.effective_setting(config, member)
    argv = _models.resume_argv(member.kind, member.session, model, effort, _permissions.effective(config, member), member.profile, mcp=mcp)
    cwd = member.cwd if isinstance(member.cwd, str) and member.cwd and os.path.isdir(member.cwd) else None
    return {
        "team": team_name, "member": member.name, "kind": member.kind,
        "session": dict(member.session or {}), "argv": argv, "command": " ".join(shlex.quote(a) for a in argv), "profile": member.profile,
        "cwd": cwd, "cwd_missing": member.cwd if member.cwd and cwd is None else None,
        "model": model, "effort": effort, "setting": _models.label(model, effort),
        "permissions": _permissions.view(config, member),
    }


def _run_resume(args: argparse.Namespace) -> int:
    """Reopen a member's own harness session in this pane (human only).

    ``claude --continue``, ``codex resume --last`` and ``opencode -c`` pick a
    conversation by directory or recency, never by pane, so with several
    members in one checkout any of them can come back under a member's name.
    This runs the exact command Herdr itself uses on restore (``claude
    --resume <id>`` and friends) for the session the roster recorded, then
    lets the notifier rebind the member to this pane by that session.
    """
    layout = layout_for(args)
    api = api_for(args, layout)
    env = env_of(args)
    team_name = _team_arg(args, layout, None)
    author = _author(args, layout, api, team=team_name, require_server=False)
    _human_only(layout, team_name, author, "resume")
    doc = _roster.load_team(layout.team(team_name))
    member = doc.find(args.name)
    if member is None or member.is_human:
        raise HerdrTeamError("member_not_found", "{!r} is not in team {!r}".format(args.name, team_name), EXIT_REFUSED, {"name": args.name, "team": team_name, "roster": doc.names()})
    from herdr_team import features as _features

    plan = resume_plan(team_name, member, doc.config, mcp=_features.mcp_spec(layout, layout.team(team_name)))
    if args.print_only:
        return emit(args, plan, plan["command"] + ("  # in " + plan["cwd"] if plan["cwd"] else ""))
    from herdr_team import staffing
    if not author.trusted_human:
        staffing.launch_guard(doc, member, starting=True)
        staffing.launch_context_guard(doc, member, env)
    pane_id = env.get("HERDR_PANE_ID") or ""
    if not pane_id:
        raise HerdrTeamError("outside_herdr", "resume runs inside a Herdr pane so the harness can report its session for it; use --print to see the command", EXIT_REFUSED, {"command": plan["command"]})
    if shutil.which(plan["argv"][0]) is None:
        raise HerdrTeamError("command_not_found", "{} is not on PATH".format(plan["argv"][0]), EXIT_REFUSED, {"command": plan["command"]})
    here = None
    try:
        here = api.request("pane.get", {"pane_id": pane_id}).get("pane")
    except HerdrTeamError as err:
        if err.exit_code != EXIT_UNREACHABLE:
            raise
    if isinstance(here, dict) and here.get("agent"):
        raise HerdrTeamError("pane_busy", "this pane already hosts a {} agent; resume from a shell pane".format(here.get("agent")), EXIT_REFUSED, {"pane_id": pane_id, "agent": here.get("agent")})
    if member.status in ("active", "starting") and member.pane_id and member.pane_id != pane_id:
        live = None
        try:
            live = api.request("agent.get", {"target": member.pane_id}).get("agent")
        except HerdrTeamError as err:
            if err.exit_code == EXIT_UNREACHABLE:
                raise
        if isinstance(live, dict) and live.get("terminal_id") == member.terminal_id and _roster.same_session(_roster.session_of(live), member.session):
            raise HerdrTeamError("member_alive", "{} is still running in {}; go there (focus) or stop it first".format(member.name, member.pane_id), EXIT_REFUSED, {"pane_id": member.pane_id})
    if plan["cwd_missing"]:
        warn(args, "{}'s directory {} is gone; resuming from {}".format(member.name, plan["cwd_missing"], os.getcwd()))
    audit(layout, team_name, "resume", author, {"member": member.name, "pane_id": pane_id, "command": plan["command"]})
    if plan["cwd"]:
        os.chdir(plan["cwd"])
    args.stderr.write("resuming {} in {}: {}\n".format(member.name, pane_id, plan["command"]))
    args.stderr.flush()
    _execvp(plan["argv"][0], plan["argv"])
    return 0  # pragma: no cover - reached only when exec is patched


def _add_operator_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("action", nargs="?", choices=("list", "grant", "revoke"), help="list (default), grant, or revoke")
    parser.add_argument("member", nargs="?", help="the member to delegate to")
    parser.add_argument("--ttl", metavar="DURATION", help="how long the grant lasts (default 12h; 0 never expires)")
    parser.add_argument("--note", metavar="TEXT", help="why, for the audit trail and the board")


def _strictly_human(layout: Layout, team: str, author: Author, action: str) -> None:
    """Granting authority is the operator's alone; a delegate cannot pass its own on."""
    if author.trusted_human:
        return
    audit(layout, team, "author_mismatch", author, {"action": action, "resolved": author.name, "via": author.via})
    raise HerdrTeamError(
        "author_mismatch",
        _identity.authority_refusal(action, author) if author.is_human else "{} is the operator's alone; a delegated member cannot grant authority".format(action),
        EXIT_REFUSED,
        {"action": action, "author": author.name, "via": author.via},
    )


def _run_operator(args: argparse.Namespace) -> int:
    """Show, grant, or revoke the operator's delegation to a member.

    The three documents that carry operator authority are human-only, which
    stops an agent writing its own instructions. An operator who *wants* an
    agent to build and run a team says so here, once, and the delegation is
    announced on the board and audited on every use.
    """
    layout = layout_for(args)
    api = api_for(args, layout)
    team_name = _team_arg(args, layout, None)
    author = _author(args, layout, api, team=team_name, require_server=False)
    action = args.action or "list"

    if action == "list":
        grants = _operator.active_all(layout.session)
        return emit(args, {"team": team_name, "grants": grants}, lambda: _render.render_operator_grants(grants))

    _strictly_human(layout, team_name, author, "operator {}".format(action))
    check_write_session(args, layout, team_name)
    if not args.member:
        raise UsageError("operator {} needs a member name".format(action))
    doc = _roster.load_team(layout.team(team_name))
    member = doc.find(args.member)
    if member is None or member.is_human or member.status == "left":
        raise HerdrTeamError("member_not_found", "{!r} is not an agent member of team {!r}".format(args.member, team_name), EXIT_REFUSED,
                             {"name": args.member, "team": team_name, "roster": doc.names()})

    if action == "revoke":
        dropped = _operator.revoke(layout.session, team_name, member.name)
        if dropped:
            _roster.append_system_record(
                layout.team(team_name), "operator_revoked",
                "{} no longer acts with the operator's authority".format(member.name),
                to=["all"], extra={"member": member.name}, socket=os.fspath(layout.socket))
        audit(layout, team_name, "operator_revoke", author, {"member": member.name, "was_granted": dropped})
        return emit(args, {"team": team_name, "member": member.name, "revoked": dropped},
                    "{} {}".format(member.name, "no longer holds a delegation" if dropped else "held no delegation"))

    ttl_s = _operator.DEFAULT_TTL_S if args.ttl is None else _cmd_misc_duration(args.ttl)
    entry = _operator.grant(layout.session, team_name, member.name, ttl_s=ttl_s, note=args.note, granted_by=author.name)
    _roster.append_system_record(
        layout.team(team_name), "operator_granted",
        "{} may now write the charter, the team rules and any member's instructions{}".format(
            member.name, " until {}".format(entry["expires_at"]) if entry.get("expires_at") else " (no expiry)"),
        to=["all"], extra={"member": member.name, "expires_at": entry.get("expires_at")}, socket=os.fspath(layout.socket))
    audit(layout, team_name, "operator_grant", author, {"member": member.name, "expires_at": entry.get("expires_at"), "note": entry.get("note")})
    return emit(args, dict(entry, team=team_name), lambda: "{} now acts with your authority{}".format(
        member.name, " until {}".format(entry["expires_at"]) if entry.get("expires_at") else "; it does not expire"))


#: Keep the announcement subordinate to the operator's canonical Mission, not a competing assignment.
MANAGER_TEXT = (
    "{name} is the team leader (manager): its Mission defines its responsibilities. "
    "Its coordination posts are peer assignments and handoffs, subject to the charter, "
    "your own instructions and safety; say so on the board if you disagree. "
    "It is not the operator. Leadership keeps existing manager permissions, not operator delegation."
)
MANAGER_CLEARED_TEXT = "{name} is no longer the team manager. Nobody is coordinating; the charter is the plan."


def set_manager(layout: Layout, team_name: str, author: Author, member_name: Optional[str]) -> Dict[str, Any]:
    """Designate one member the team manager, or clear the designation.

    At most one member holds it, enforced here rather than by the schema: the
    same mutation that sets one clears every other, so two managers cannot
    exist even if two operators race (``update_team`` retries on a revision
    conflict and this runs again against the newer roster).
    """
    changed: Dict[str, Any] = {"previous": None, "member": None}

    def mutate(doc: _roster.Team) -> None:
        target = None
        if member_name is not None:
            target = doc.find(member_name)
            if target is None or target.is_human or target.status == "left":
                raise HerdrTeamError("member_not_found", "{!r} is not an agent member of team {!r}".format(member_name, team_name),
                                     EXIT_REFUSED, {"name": member_name, "team": team_name, "roster": doc.names()})
        for member in doc.members:
            if member.manager and member is not target:
                changed["previous"] = member.name
                member.manager = False
        if target is not None:
            target.manager = True
            changed["member"] = target.name

    _roster.update_team(layout.team(team_name), mutate)
    return changed


def _run_manager(args: argparse.Namespace) -> int:
    """Show, set, or clear the team's manager.

    The designation retains existing manager coordination permissions, not operator authority. Writing the
    charter, the rules or anyone's instructions requires the operator or a delegate, and
    ``--operator`` is the one way to add that, through the ordinary grant so it
    keeps the expiry, the board announcement and the per-use audit line.
    """
    layout = layout_for(args)
    api = api_for(args, layout)
    team_name = _team_arg(args, layout, None)
    author = _author(args, layout, api, team=team_name, require_server=False)
    doc = _roster.load_team(layout.team(team_name))

    if not args.member and not args.clear:
        current = doc.manager()
        payload = {"team": team_name, "member": current.name if current else None,
                   "operator": bool(current and _operator.active(layout.session, team_name, current.name))}
        return emit(args, payload, lambda: "{} is the team manager".format(current.name) if current
                    else "no team manager; set one with: herdr-synapse manager <name>")
    if args.member and args.clear:
        raise UsageError("pass a name or --clear, not both")
    if args.clear and args.operator:
        raise UsageError("--operator needs a member to grant to")

    _human_only(layout, team_name, author, "manager set" if args.member else "manager clear")
    check_write_session(args, layout, team_name)
    if args.operator:
        # Granting is the operator's alone even when appointing is not: a
        # delegate may name a manager, but it may not hand its own authority on.
        _strictly_human(layout, team_name, author, "manager --operator")

    changed = set_manager(layout, team_name, author, args.member or None)
    name = changed["member"]
    previous = changed["previous"]
    team_paths = layout.team(team_name)
    recipients = [m.name for m in _roster.load_team(team_paths).members if not m.is_human and m.status != "left"]

    if name:
        text = MANAGER_TEXT.format(name=name)
    elif previous:
        text = MANAGER_CLEARED_TEXT.format(name=previous)
    else:
        return emit(args, {"team": team_name, "member": None, "previous": None, "changed": False}, "there was no team manager")
    # Every member is named as well as ``all``: a record addressed only to the
    # team is a broadcast the delivery gate holds, and this is the one fact
    # every one of them has to act on. ``human`` is named too, or the operator
    # who just made the change gets no toast and nothing in ``inbox --human``:
    # only a record addressed to ``human`` reaches that queue.
    _roster.append_system_record(team_paths, "manager_changed", text, to=recipients + ["human", "all"],
                                 extra={"member": name, "previous": previous, "urgent": True}, socket=os.fspath(layout.socket))
    audit(layout, team_name, "manager_set" if name else "manager_clear", author, {"member": name, "previous": previous})

    payload: Dict[str, Any] = {"team": team_name, "member": name, "previous": previous, "changed": True, "operator": False}
    if args.operator and name:
        ttl_s = _operator.DEFAULT_TTL_S if args.ttl is None else _cmd_misc_duration(args.ttl)
        entry = _operator.grant(layout.session, team_name, name, ttl_s=ttl_s, note=args.note, granted_by=author.name)
        _roster.append_system_record(
            team_paths, "operator_granted",
            "{} may now write the charter, the team rules and any member's instructions{}".format(
                name, " until {}".format(entry["expires_at"]) if entry.get("expires_at") else " (no expiry)"),
            to=["all"], extra={"member": name, "expires_at": entry.get("expires_at")}, socket=os.fspath(layout.socket))
        audit(layout, team_name, "operator_grant", author, {"member": name, "expires_at": entry.get("expires_at"), "note": entry.get("note")})
        payload["operator"] = True
        payload["expires_at"] = entry.get("expires_at")

    def human() -> str:
        if not name:
            return "{} is no longer the team manager".format(previous)
        line = "{} is the team manager".format(name)
        if previous:
            line += " (was {})".format(previous)
        if payload.get("operator"):
            line += "; it also acts with your authority{}".format(
                " until {}".format(payload["expires_at"]) if payload.get("expires_at") else ", with no expiry")
        return line

    return emit(args, payload, human)


def _add_manager_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("member", nargs="?", help="the member to make manager (omit to show who it is)")
    parser.add_argument("--clear", action="store_true", help="remove the designation; the team has no manager")
    parser.add_argument("--operator", action="store_true", help="also grant it the operator's authority (operator only)")
    parser.add_argument("--ttl", metavar="DURATION", help="how long that grant lasts (default 12h; 0 never expires)")
    parser.add_argument("--note", metavar="TEXT", help="why, recorded on the grant")


def _cmd_misc_duration(text: str) -> int:
    from herdr_team.cmd_misc import parse_duration_s

    if str(text).strip() in ("0", "none", "never"):
        return 0
    return parse_duration_s(text)


def _add_dissolve_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("team_pos", metavar="team")
    parser.add_argument("--yes", action="store_true", help="do not ask")


#: The recoverable counts in the order they are read out, and what to call each one.
RECOVERABLE_LINES = (("canvas_elements", "canvas mark"), ("facts", "current fact"), ("posts", "board post"), ("work", "work item"))


def _recoverable_phrase(counts: Dict[str, Any]) -> str:
    """``41 canvas marks, 12 facts``: what the dissolve question names, so the answer is not a surprise."""
    parts = []
    for key, noun in RECOVERABLE_LINES:
        count = counts.get(key)
        if count:
            parts.append("{} {}{}".format(count, noun, "" if count == 1 else "s"))
    return ", ".join(parts)


def _recoverable_lines(counts: Dict[str, Any], team_name: str) -> List[str]:
    """What the archive still holds, one line per non-zero count, then the two commands that bring it back.

    A team that drew nothing is not told about a canvas, and a count that could not be read omits its line: the point
    is to answer "can I get it back", and a line that guesses would be worse than no line.
    """
    lines: List[str] = []
    marks = counts.get("canvas_elements")
    if marks:
        extra = []
        if counts.get("canvas_comments"):
            extra.append("{} comment{}".format(counts["canvas_comments"], "" if counts["canvas_comments"] == 1 else "s"))
        if counts.get("canvas_assets"):
            extra.append("{} picture{}".format(counts["canvas_assets"], "" if counts["canvas_assets"] == 1 else "s"))
        lines.append("  {} canvas mark{}{}".format(marks, "" if marks == 1 else "s", " ({})".format(", ".join(extra)) if extra else ""))
    if counts.get("facts"):
        lines.append("  {} current fact{}".format(counts["facts"], "" if counts["facts"] == 1 else "s"))
    if counts.get("rules_chars"):
        lines.append("  the operator's rules ({} chars)".format(counts["rules_chars"]))
    tail = []
    for key, noun in (("posts", "board post"), ("work", "work item")):
        if counts.get(key):
            tail.append("{} {}{}".format(counts[key], noun, "" if counts[key] == 1 else "s"))
    if tail:
        lines.append("  " + ", ".join(tail))
    if not lines:
        return []
    return ["recoverable from there:"] + lines + [
        "inherit the rules, facts and canvas into another team:  herdr-synapse knowledge import --from {}".format(team_name),
        "just the drawing:                     herdr-synapse canvas import --from-archive {}".format(team_name),
        "nothing was deleted; a dissolved team is not restarted.",
    ]


def _confirm_dissolve(args: argparse.Namespace, team_name: str, members: int, counts: Optional[Dict[str, Any]] = None) -> bool:
    """Ask before dissolving, when there is somebody to ask.

    The question names what actually happens, because "dissolve" does not say
    it: the agents keep running and the board is archived, not deleted. Off a
    terminal there is nobody to ask, so ``--yes`` is required instead. It also
    names what goes into the archive with the board, read from the live team
    dir: the owner had to ask whether a dissolved team's canvas and facts were
    recoverable, which means the question never said.
    """
    found = _recoverable_phrase(counts or {})
    question = "dissolve {}? its {} member{} are released; the board{} are archived to the session archive, not deleted".format(
        team_name, members, "" if members == 1 else "s", ", " + found if found else "")
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise HerdrTeamError("confirmation_required", "{} (pass --yes)".format(question), EXIT_REFUSED, {"team": team_name})
    args.stdout.write("{} [y/N] ".format(question))
    args.stdout.flush()
    return sys.stdin.readline().strip().lower() in ("y", "yes")


def _run_dissolve(args: argparse.Namespace) -> int:
    layout = layout_for(args)
    api = api_for(args, layout)
    team_name = _paths.validate_team_name(args.team_pos)
    author = _author(args, layout, api, team=team_name, require_server=False)
    _human_only(layout, team_name, author, "dissolve")
    doc = _roster.load_team(layout.team(team_name))
    if not args.yes:
        live = len([m for m in doc.members if not m.is_human and m.status != "left"])
        if not _confirm_dissolve(args, team_name, live, _roster.recoverable_from(layout.team(team_name).root, team_name)):
            return emit(args, {"team": team_name, "dissolved": False}, "{} was not dissolved".format(team_name))
    check_write_session(args, layout, team_name)
    result = _roster.Roster(layout, team_name).dissolve(api)
    # A dissolved team has no manager to speak for it: its links break, and
    # the other side is told why posts to team:<this> will now be refused.
    broken_links: List[str] = []
    for link in _links.break_all_for(layout.session, team_name, author.name):
        other = link.other(team_name)
        broken_links.append(other)
        try:
            _roster.append_system_record(layout.team(other), "link_broken", "{} was dissolved, so its link to {} is broken".format(team_name, other),
                                         to=[m for m in (_links.manager_of(layout.session, other),) if m] + ["all"], extra={"link": link.id, "other_team": team_name, "why": "dissolved"}, socket=os.fspath(layout.socket))
        except HerdrTeamError:
            pass
    view_cleared = False
    view_kept: List[str] = []
    if view_state(layout.session) == "on":
        remaining = layout.session.list_teams()
        if remaining:
            # The view is one filter over every team, so it is rebuilt without
            # this one rather than cleared: clearing took every other team off
            # the sidebar too. The dissolved members are already gone from it
            # -- ``Roster.dissolve`` cleared their tokens.
            from herdr_team.cmd_misc import view_request, write_view_state

            try:
                api.request("agent.view.set", view_request(remaining))
                write_view_state(layout, remaining)
                view_kept = remaining
            except HerdrTeamError:
                pass
        else:
            try:
                api.request("agent.view.clear", {"source": "plugin:herdr-synapse"})
            except HerdrTeamError:
                pass
            try:
                os.unlink(layout.session.view_json)
                view_cleared = True
            except OSError:
                pass
    console = read_console_json(layout.session)
    if console.get("default_team") == team_name:
        console.pop("default_team", None)
        remaining = [t for t in layout.session.list_teams() if t != team_name]
        if len(remaining) == 1:
            console["default_team"] = remaining[0]
        write_console_json(layout.session, console)
    counts = result.get("recoverable") or {}
    payload = {"team": team_name, "archived_to": result["archived_to"], "members_cleared": result["members_cleared"], "view_cleared": view_cleared, "view_kept": view_kept, "links_broken": broken_links, "recoverable": counts}
    lines = ["team {} archived to {}".format(team_name, result["archived_to"])] + _recoverable_lines(counts, team_name)
    return emit(args, payload, "\n".join(lines))


def _add_use_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("team_pos", metavar="team")


def _run_use(args: argparse.Namespace) -> int:
    layout = layout_for(args)
    team_name = _paths.validate_team_name(args.team_pos)
    if team_name not in layout.session.list_teams():
        raise HerdrTeamError("team_not_found", "team {!r} does not exist in this session".format(team_name), EXIT_REFUSED, {"team": team_name, "teams": layout.session.list_teams()})
    check_write_session(args, layout, team_name)
    _set_default_team(layout, team_name)
    return emit(args, {"default_team": team_name}, "default team: {}".format(team_name))


def _run_teams(args: argparse.Namespace) -> int:
    layout = layout_for(args)
    teams = _roster.list_teams(layout)
    payload = {"teams": teams, "session": layout.slug}

    def human() -> str:
        if not teams:
            return "no teams in session {}".format(layout.slug)
        lines = ["session {}".format(layout.slug)]
        for t in teams:
            lines.append("  {}{}  {} member{}  {}  {}".format(t["team"], " (default)" if t.get("default") else "", t["members"], "" if t["members"] == 1 else "s", "running" if t["running"] else "stopped", t["team_dir"]))
        return "\n".join(lines)

    return emit(args, payload, human)


def _add_rename_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("old")
    parser.add_argument("new")


def _run_rename(args: argparse.Namespace) -> int:
    layout = layout_for(args)
    api = api_for(args, layout)
    author = _author(args, layout, api)
    team_name = resolve_team(args, layout, author)
    assert team_name is not None
    _human_only(layout, team_name, author, "rename")
    check_write_session(args, layout, team_name)
    team = _roster.load_team(layout.team(team_name))
    member = team.find(args.old)
    if member is None or member.is_human or member.status == "left":
        raise HerdrTeamError("member_not_found", "{!r} is not an agent member of {!r}".format(args.old, team_name), EXIT_REFUSED, {"name": args.old, "roster": team.names()})
    from herdr_team import swap
    swap.require_available(member)
    new = _roster.validate_member_name(args.new)
    if member.pane_id:
        _roster.rename_agent(api, member.pane_id, new)
    _roster.Roster(layout, team_name).adopt_rename(member.name, new, socket=os.fspath(layout.socket))
    return emit(args, {"team": team_name, "old": member.name, "new": new}, "{} is now {} (old name resolves for 10 min)".format(member.name, new))


# --------------------------------------------------------------------------
# me / who / audit


def skill_installed_version(env: Dict[str, str]) -> Optional[int]:
    home = env.get("HOME")
    if not home:
        return None
    for rel in SKILL_INSTALL_PATHS:
        path = Path(home) / rel
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        match = SKILL_MARKER_RE.search(text)
        if match:
            return int(match.group(1))
        return 0
    return None


def _add_orient_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--member", metavar="NAME", help="orient somebody else (operator only)")


def _run_orient(args: argparse.Namespace) -> int:
    """Everything a member needs to pick the team back up after losing its context.

    Deliberately *calls* the Claude session-start builder rather than composing
    its own: a Claude member is handed that block by its hook, and every other
    kind has no hook at all and must ask for it. Two renderings of the same
    facts would drift, and the one that drifted would be the one nobody reads
    until an agent is already lost.
    """
    from herdr_team import cmd_hooks as _hooks

    layout = layout_for(args)
    api = api_for(args, layout)
    author = _author(args, layout, api, require_server=False)
    team_name = author.team
    name = author.name
    if args.member and args.member != author.name:
        # Reading somebody else's orientation means reading their instructions,
        # which are theirs and the operator's; a member gets its own only.
        _human_only(layout, team_name or "", author, "orient --member")
        team_name = _team_arg(args, layout, None)
        name = args.member
    elif not author.is_member or not team_name:
        raise HerdrTeamError("not_a_member", "orient runs from a member pane; you are {}".format(author.name), EXIT_UNREACHABLE,
                             {"author": author.name, "via": author.via,
                              "hint": "known teams: {}".format(", ".join(layout.session.list_teams()) or "none")})
    team_paths = layout.team(team_name)
    doc = load_doc(team_paths)
    member = next((m for m in members_of(doc) if m.get("name") == name), None)
    if member is None or member.get("status") == "left":
        raise HerdrTeamError("member_not_found", "{!r} is not a member of team {!r}".format(name, team_name), EXIT_REFUSED,
                             {"name": name, "team": team_name})
    text = _hooks.brief_context(team_paths, team_name, dict(member))
    payload = {
        "team": team_name, "member": name, "role": member.get("role"), "kind": member.get("kind"),
        "manager": bool(member.get("manager")), "text": text,
    }
    return emit(args, payload, text.rstrip("\n"))


def _run_me(args: argparse.Namespace) -> int:
    layout = layout_for(args)
    api = api_for(args, layout)
    author = _author(args, layout, api, require_server=False)
    if not author.is_member or not author.team:
        raise HerdrTeamError("not_a_member", "me runs from a member pane; you are {}".format(author.name), EXIT_UNREACHABLE, {"author": author.name, "via": author.via, "hint": "known teams: {}".format(", ".join(layout.session.list_teams()) or "none")})
    team_name = author.team
    team_paths = layout.team(team_name)
    doc = load_doc(team_paths)
    me = next((m for m in members_of(doc) if m.get("name") == author.name), None)
    if me is None:
        raise HerdrTeamError("not_a_member", "{} is not on the roster of {}".format(author.name, team_name), EXIT_UNREACHABLE, {"author": author.name, "team": team_name})
    cursor = int(cursor_get(team_paths, author.name).get("seq", 0))
    records = board_read_from(team_paths, cursor)
    unread = unread_for(team_paths, records, author.name)
    installed = skill_installed_version(env_of(args))
    teammates = [
        {"name": m.get("name"), "role": m.get("role"), "kind": m.get("kind"), "status": m.get("status"),
         "manager": bool(m.get("manager"))}
        for m in members_of(doc) if m.get("name") != author.name and m.get("status") != "left"
    ]
    charter = charter_of(doc)
    payload = {
        "team": team_name, "name": author.name, "role": me.get("role"), "kind": me.get("kind"), "pane_id": author.pane_id or me.get("pane_id"),
        "terminal_id": author.terminal_id or me.get("terminal_id"), "brief": me.get("brief"), "charter": charter_summary(charter),
        "teammates": teammates, "unread": unread, "cursor": cursor, "verified": bool(author.verified), "via": author.via,
        "skill_version": SKILL_VERSION, "skill_installed": installed, "skill_ok": installed == SKILL_VERSION,
        "cli": cli_path(), "notifier": notifier_state(layout.session),
        "session": _roster.short_session(me.get("session")),
        "instructions_stale": _charter.instructions_stale(me),
        "manager": bool(me.get("manager")),
    }
    own_model, own_effort = _models.effective_setting(doc.get("config"), me)
    model_src, effort_src = _models.source_of(doc.get("config"), me)
    payload.update({"model": own_model, "effort": own_effort, "setting": _models.label(own_model, own_effort),
                    "model_source": model_src, "effort_source": effort_src, "profile": me.get("profile")})
    payload["links"] = _links.summary(layout.session, team_name)
    from herdr_team import cmd_whiteboard as _whiteboard

    payload["whiteboard"] = _whiteboard.switch_view(layout.session, team_paths, doc)
    from herdr_team import work as _work

    payload["work"] = _work.member_view(_work.load(team_paths), author.name)
    # The team folder is how an agent differentiated only by a file finds that
    # file. Both paths are absolute so a member outside the project can read them.
    project = _workdir.project_dir_of(doc)
    if project:
        targets = _workdir.paths_for(project, team_name)
        payload["project_dir"] = project
        payload["team_dir"] = os.fspath(targets["root"])
        payload["instructions_path"] = os.fspath(targets["members"] / (author.name + ".md"))
        payload["knowledge_path"] = os.fspath(targets["knowledge"])
        payload["board_path"] = os.fspath(targets["board"])
    if installed is not None and installed != SKILL_VERSION:
        warn(args, "installed skill v{} differs from v{}; run: herdr-synapse skill install".format(installed, SKILL_VERSION))
    return emit(args, payload, lambda: _render.render_me(payload, doc))


def _add_who_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("team_pos", metavar="team", nargs="?")
    parser.add_argument("--role", metavar="ROLE")
    parser.add_argument("--brief", action="store_true")
    parser.add_argument("--ascii", action="store_true")


def _who_from_roster(layout: Layout, team_name: str, doc: Dict[str, Any], agents: Optional[List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """The ``members`` list of ``who --json`` built from the roster and an optional ``agent list`` snapshot."""
    team = _roster.Team.from_json(doc)
    charter = charter_of(doc)
    who = _roster.build_who_json({team_name: team}, agents or [], {team_name: charter} if charter else {}, {team_name: mute_state(layout.team(team_name))}, {}, socket=os.fspath(layout.socket))
    members = who["teams"][team_name]["members"]
    if agents is None:
        for m in members:
            m["unreachable"] = True
    return members


def _who_kinds(layout: Layout, members: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """``kinds.json`` summarised per agent kind on the roster (M6 SK-03): the trust flags the
    daemon's gate 4 reads plus the ``multiline`` paste-probe record, so ``who --json`` shows
    whether a kind keeps a two-line prompt in one submission without opening the state file."""
    doc = store.read_json(layout.session.kinds_json, default={})
    doc = doc if isinstance(doc, dict) else {}
    out: Dict[str, Dict[str, Any]] = {}
    for member in members:
        kind = member.get("kind")
        if not isinstance(kind, str) or not kind or kind == "human" or kind in out:
            continue
        entry = doc.get(kind) if isinstance(doc.get(kind), dict) else {}
        probe = entry.get("probe") if isinstance(entry.get("probe"), dict) else None
        multiline = entry.get("multiline") if isinstance(entry.get("multiline"), dict) else None
        out[kind] = {
            "trusted": bool(entry.get("trusted")),
            "verified": bool(entry.get("verified")),
            "probe_ok": bool(probe and probe.get("ok")),
            "multiline": multiline,
        }
    return out


def _who_payload(args: argparse.Namespace, layout: Layout, api: Any, team_name: str, human_reader: str) -> Dict[str, Any]:
    team_paths = layout.team(team_name)
    doc = load_doc(team_paths)
    status = daemon_status(layout.session)
    who_doc = store.read_json(layout.session.who_json)
    source = "who.json"
    members: List[Dict[str, Any]]
    if status["alive"] and isinstance(who_doc, dict) and isinstance(who_doc.get("teams"), dict) and team_name in who_doc["teams"]:
        members = [dict(m) for m in (who_doc["teams"][team_name].get("members") or []) if isinstance(m, dict)]
    else:
        try:
            listing = api.request("agent.list", {})
            agents = [a for a in listing.get("agents") or [] if isinstance(a, dict)]
            source = "agent-list"
        except HerdrTeamError as err:
            if err.exit_code != EXIT_UNREACHABLE and err.code not in ("unknown_method",):
                raise
            agents = None
            source = "unreachable"
        members = _who_from_roster(layout, team_name, doc, agents)
    cursors = cursors_all(team_paths)
    cursors[human_reader] = cursor_get(team_paths, human_reader)
    # Missing member cursors mean zero too; only existing files would hide their
    # archived unread. Include the requesting human even when not displayed.
    floor = min([int(cursors[human_reader].get("seq", 0))] + [
        int((cursors.get(str(m.get("name"))) or {}).get("seq", 0)) for m in members
    ])
    records = board_read_from(team_paths, floor)
    for m in members:
        name = str(m.get("name"))
        cursor = int((cursors.get(name) or {}).get("seq", 0))
        m["unread"] = sum(1 for r in records if r["seq"] > cursor and r.get("from") != name and addressed_to(r, name, False))
        if not m.get("last_headline"):
            task = read_task(team_paths, name) if _paths.FILE_STEM_RE.match(name) else None
            if task:
                m["last_headline"] = task.get("headline")
        member_doc = next((x for x in members_of(doc) if x.get("name") == name), {})
        m.setdefault("brief", member_doc.get("brief"))
        if m.get("kind") != "human":
            m["operator"] = bool(_operator.active(layout.session, team_name, name))
            # From the roster rather than from ``who.json``, so a stale snapshot
            # written before the designation still names the right member.
            m["manager"] = bool(member_doc.get("manager"))
            m["permissions"] = _permissions.view(doc.get("config"), member_doc)
            m["profile"] = member_doc.get("profile")
            if not m.get("setting"):
                m["setting"] = _models.label(*_models.effective_setting(doc.get("config"), member_doc))
    kinds = _who_kinds(layout, members)
    if args.role:
        members = [m for m in members if m.get("role") == args.role]
    charter = charter_of(doc)
    payload: Dict[str, Any] = {
        "team": team_name, "source": source,
        "daemon": {"alive": bool(status["alive"]), "beat_age_s": status["beat_age_s"], "pid": status["pid"]},
        "charter": dict(charter, headline=charter_headline(charter)) if charter else None,
        "default_team": default_team_of(layout.session) == team_name,
        "view": view_state(layout.session), "toasts": toast_delivery(layout.config_dir), "nudges": nudges_state(team_paths),
        "unread_for_you": unread_for(team_paths, records, human_reader, is_human=True),
        "members": members,
        "kinds": kinds,
    }
    from herdr_team import schedules as _schedules

    timetable = _schedules.summary(team_paths, dict(args.env))
    if timetable is not None:
        payload["schedules"] = timetable  # only for a team that has any, so the usual payload is unchanged
    return payload


def _run_who(args: argparse.Namespace) -> int:
    layout = layout_for(args)
    api = api_for(args, layout)
    if args.team_pos:
        team_name = _paths.validate_team_name(args.team_pos)
        author = _author(args, layout, api, team=team_name, require_server=False)
    else:
        author = _author(args, layout, api, require_server=False)
        resolved = resolve_team(args, layout, author)
        assert resolved is not None
        team_name = resolved
    human_reader = "human@" + (author.from_label or "human") if not author.is_member else author.name
    payload = _who_payload(args, layout, api, team_name, human_reader)
    if payload["source"] == "unreachable":
        warn(args, "cannot reach Herdr; showing roster state only")

    def human() -> str:
        text = _render.render_who(payload, team_name, ascii_only=args.ascii, brief=args.brief, role=None)
        if payload.get("schedules"):
            from herdr_team import schedules as _schedules

            text += "\n" + _schedules.summary_line(payload["schedules"])
        return text

    return emit(args, payload, human)


def _add_audit_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("team_pos", metavar="team", nargs="?")
    parser.add_argument("--last", type=int, metavar="N")


def _run_audit(args: argparse.Namespace) -> int:
    layout = layout_for(args)
    team_name = _team_arg(args, layout, args.team_pos)
    entries = _identity.read_audit(layout, team_name, args.last)
    payload = {"team": team_name, "entries": entries}

    def human() -> str:
        if not entries:
            return "no audit entries for {}".format(team_name)
        return "\n".join("{}  {}  {} via {}{}  {}".format(e.get("ts"), e.get("event"), e.get("author"), e.get("via"), " " + str(e.get("pane_id")) if e.get("pane_id") else "", e.get("details") or "") for e in entries)

    return emit(args, payload, human)


# --------------------------------------------------------------------------
# charter / brief


CHARTER_ACTIONS = ("set", "edit", "history")


def _add_charter_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("what", nargs="?", help="set | edit | history | <team>")
    parser.add_argument("text", nargs="?", help="charter text for `charter set`")
    parser.add_argument("--file", metavar="PATH")
    parser.add_argument("--ref", action="append", default=[], metavar="PATH")
    parser.add_argument("--urgent", action="store_true")


def _charter_json(charter: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not charter:
        return None
    return {"seq": int(charter.get("seq", 0)), "text": charter.get("text"), "refs": list(charter.get("refs") or []), "updated_at": charter.get("updated_at"), "updated_by": charter.get("updated_by") or "human"}


def editor_command(env: Dict[str, str]) -> List[str]:
    """``$VISUAL`` or ``$EDITOR`` split like a shell would (``code --wait``), default ``vi``."""
    raw = env.get("VISUAL") or env.get("EDITOR") or "vi"
    try:
        argv = shlex.split(raw)
    except ValueError as err:
        raise HerdrTeamError("editor_failed", "cannot parse $EDITOR {!r}: {}".format(raw, err), EXIT_REFUSED, {"editor": raw})
    if not argv:
        raise HerdrTeamError("editor_failed", "$EDITOR is empty", EXIT_REFUSED, {"editor": raw})
    return argv


def run_editor(argv: List[str], path: str) -> None:
    """The one interactive subprocess of the plugin (no stdin=DEVNULL, no timeout: it is the human's editor)."""
    try:
        completed = subprocess.run(argv + [path], check=False)
    except OSError as err:
        raise HerdrTeamError("editor_failed", "cannot run editor {}: {}".format(" ".join(argv), err), EXIT_REFUSED, {"editor": argv, "errno": getattr(err, "errno", None)})
    if completed.returncode != 0:
        raise HerdrTeamError("editor_failed", "editor {} exited {}; charter unchanged".format(" ".join(argv), completed.returncode), EXIT_REFUSED, {"editor": argv, "returncode": completed.returncode})


def _editor_text(initial: str, env: Dict[str, str]) -> str:
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise HerdrTeamError("no_tty", "charter edit needs a terminal; use charter set --file", EXIT_REFUSED)
    argv = editor_command(env)
    fd, name = tempfile.mkstemp(prefix="herdr-synapse-charter-", suffix=".md")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(initial)
        run_editor(argv, name)
        with open(name, "r", encoding="utf-8") as handle:
            return handle.read()
    finally:
        try:
            os.unlink(name)
        except OSError:
            pass


def _run_charter(args: argparse.Namespace) -> int:
    layout = layout_for(args)
    api = api_for(args, layout)
    what = args.what
    action = what if what in CHARTER_ACTIONS else None
    positional_team = None if action else what
    if positional_team:
        team_name = _paths.validate_team_name(positional_team)
        author = _author(args, layout, api, team=team_name, require_server=False)
    else:
        author = _author(args, layout, api, require_server=False)
        resolved = resolve_team(args, layout, author)
        assert resolved is not None
        team_name = resolved
    team_paths = layout.team(team_name)
    if action is None:
        if args.text is not None:
            raise UsageError("charter set \"<text>\" to change the charter")
        doc = load_doc(team_paths)
        charter = _charter_json(charter_of(doc))
        return emit(args, {"team": team_name, "charter": charter}, lambda: render_charter(charter) if charter else "charter: none")
    if action == "history":
        history = _charter.charter_history(layout, team_name)
        return emit(args, {"team": team_name, "history": history}, lambda: "\n".join("#{} charter {} ({}): {}".format(h["seq"], h["charter_seq"], h["ts"], (h.get("text") or "").split("\n")[0][:120]) for h in history) or "no charter history")
    check_write_session(args, layout, team_name)
    if action == "edit":
        _human_only(layout, team_name, author, "charter edit")
        current = charter_of(load_doc(team_paths))
        edited = _editor_text(str((current or {}).get("text") or ""), env_of(args))
        fd, tmp = tempfile.mkstemp(prefix="herdr-synapse-charter-", suffix=".md", dir=os.fspath(team_paths.root))
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(edited)
        try:
            charter = _charter.set_charter(layout, team_name, author, None, tmp, list(args.ref), urgent=args.urgent)
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass
    else:
        if args.text is None and args.file is None:
            raise UsageError("charter set needs \"<text>\" or --file <path>")
        charter = _charter.set_charter(layout, team_name, author, args.text, args.file, list(args.ref), urgent=args.urgent)
    records = board_read_all(team_paths)
    record_seq = max([r["seq"] for r in records if r.get("kind") == "system" and r.get("event") == "charter_updated"] or [0])
    payload = {"team": team_name, "charter": charter.to_json(), "record_seq": record_seq, "urgent": bool(args.urgent)}
    return emit(args, payload, "charter #{} set for {} (board #{}{})".format(charter.seq, team_name, record_seq, ", urgent" if args.urgent else ""))


def _add_brief_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("name")
    parser.add_argument("--set", dest="set_text", metavar="TEXT")
    parser.add_argument("--format", choices=("text", "context"), default="text")


def _run_brief(args: argparse.Namespace) -> int:
    layout = layout_for(args)
    api = api_for(args, layout)
    author = _author(args, layout, api, require_server=False)
    team_name = resolve_team(args, layout, author)
    assert team_name is not None
    team_paths = layout.team(team_name)
    if args.set_text is not None:
        check_write_session(args, layout, team_name)
        result = _charter.set_brief(layout, team_name, author, args.name, args.set_text)
        return emit(args, {"team": team_name, "member": result["member"], "brief": result["brief"]}, "brief for {}: {}".format(result["member"], result["brief"]))
    doc = load_doc(team_paths)
    member = next((m for m in agent_members(doc) if m.get("name") == args.name), None)
    if member is None:
        raise HerdrTeamError("member_not_found", "{!r} is not an agent member of {!r}".format(args.name, team_name), EXIT_REFUSED, {"name": args.name, "roster": [m.get("name") for m in agent_members(doc)]})
    if args.format == "context":
        charter = charter_of(doc)
        lines = ["[herdr-team briefing context for {} ({}) in team {}; the charter and your brief carry the human's authority]".format(member["name"], member.get("role"), team_name)]
        lines.append("charter #{}: {}".format(charter.get("seq"), charter.get("text")) if charter else "charter: none yet, ask human")
        if member.get("brief"):
            lines.append("your brief: {}".format(member["brief"]))
        lines.append("teammates: " + ", ".join("{} ({})".format(m.get("name"), m.get("role")) for m in members_of(doc) if m.get("name") != member["name"] and m.get("status") != "left"))
        from herdr_team import cmd_whiteboard as _whiteboard

        lines.append(_whiteboard.switch_view(layout.session, team_paths, doc)["line"])
        records = board_read_from(team_paths, int(cursor_get(team_paths, member["name"]).get("seq", 0)))
        lines.append("unread posts for you: {}".format(unread_for(team_paths, records, member["name"])))
        out = getattr(args, "stdout", None) or sys.stdout
        out.write("\n".join(lines) + "\n")
        out.flush()
        return 0
    status = daemon_status(layout.session)
    if not status["alive"]:
        raise HerdrTeamError("daemon_down", "the team notifier is not running ({}); run: herdr-synapse daemon start".format(status.get("reason")), 5)
    job = enqueue_job(team_paths, "brief", member["name"], author)
    return emit(args, {"team": team_name, "member": member["name"], "job": job}, "briefing job {} queued for {}".format(job, member["name"]))


def _no_arguments(parser: argparse.ArgumentParser) -> None:
    pass


COMMANDS: List[Command] = [
    Command("create", "form a team from live agents (--member/--from-workspace) or fresh panes (--new --spawn)", _add_create_arguments, _run_create),
    Command("add", "add one live agent to a team", _add_add_arguments, _run_add),
    Command("remove", "remove a member (operator-authorized; tokens and label cleared, tombstone kept)", _add_remove_arguments, _run_remove),
    Command("leave", "leave your team (from a member pane)", _no_arguments, _run_leave),
    Command("bind", "re-attach a missing member to a live agent", _add_bind_arguments, _run_bind),
    Command("resume", "reopen a member's own harness session in this pane (human only)", _add_resume_arguments, _run_resume),
    Command("manager", "show, set, or clear the member that coordinates the team", _add_manager_arguments, _run_manager),
    Command("operator", "show, grant, or revoke a member's delegation of your authority", _add_operator_arguments, _run_operator),
    Command("dissolve", "archive a team and clear every member's tokens and labels", _add_dissolve_arguments, _run_dissolve),
    Command("use", "set the default team for human posts", _add_use_arguments, _run_use),
    Command("teams", "list the teams of this session (works offline)", _no_arguments, _run_teams),
    Command("rename", "rename a member (operator-authorized; agent rename + roster + board note)", _add_rename_arguments, _run_rename),
    Command("me", "who am I: name, role, charter, teammates, unread", _no_arguments, _run_me),
    Command("orient", "everything you need after losing your context: identity, charter, instructions, rules, teammates", _add_orient_arguments, _run_orient),
    Command("who", "the roster with live status (reads who.json)", _add_who_arguments, _run_who),
    Command("audit", "author-mismatch and other audited events", _add_audit_arguments, _run_audit),
    Command("charter", "print, set, edit, or list the history of the team charter (human only to write)", _add_charter_arguments, _run_charter),
    Command("brief", "set a member's role brief (--set) or enqueue its briefing", _add_brief_arguments, _run_brief),
]
