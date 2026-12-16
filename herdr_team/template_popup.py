"""Template launch dialog for the Synapse team picker."""

from __future__ import annotations

from pathlib import Path
import textwrap


from herdr_team import templates, paths
from herdr_team.errors import HerdrTeamError


def command(spec):
    args = [
        "create",
        spec["team"],
        "--template",
        spec["template"],
        "--new",
        "--permissions",
        "native",
        "--project",
        spec["project"],
    ]
    if spec.get("workspace"):
        args.extend(["--workspace", spec["workspace"]])
    return args


def choose(screen, config, workspace):
    from herdr_team.console import draw_lines, read_key

    names = sorted(templates.available(config))
    if not names:
        return None
    i = step = 0
    fields = ["", ""]
    error = ""
    pasting = False
    while True:
        height, width = screen.getmaxyx()
        name = names[i]
        lines = ["Synapse  /  New team from template", ""]
        if not step:
            n = max(1, height - 6)
            start = max(0, i - n + 1)
            lines += [("> " if k == i else "  ") + names[k] for k in range(start, min(len(names), start + n))]
            lines += ["", "Up/Down choose   Enter review   Esc back"]
        else:
            lines += [
                name + "   |   Native permissions",
                "Leader: " + t.settings["manager"],
                "Team     " + fields[0],
                "Project  " + fields[1],
            ]
            lines += [
                "",
                "Team name, then Enter"
                if step == 1
                else "Project folder, then Enter"
                if step == 2
                else "Press y to launch all roles   Esc back",
            ]
            lines += ["", "Roles and launch settings"]
            lines += [r.name + "  →  " + getattr(t, "claude_accounts", {}).get(r.name, r.kind) for r in t.roles]
        if error:
            lines.insert(1, error)
        lines = [
            part
            for line in lines
            for part in (
                textwrap.wrap(line, max(1, width - 2), replace_whitespace=False, drop_whitespace=False) or [""]
            )
        ]
        if len(lines) >= height:
            lines = ["Enlarge the window to review all fields", "Esc back"] + lines[: max(0, height - 3)]
            clipped = True
        else:
            clipped = False
        draw_lines(screen, lines)
        key = read_key(screen, 250)
        if key is None or key == "RESIZE":
            continue
        if key in ("PASTE_START", "PASTE_END"):
            pasting = key == "PASTE_START"
            continue
        if pasting and (len(key) != 1 or step not in (1, 2)):
            continue
        error = ""
        if key == "CTRL_C":
            return None
        if key == "ESC":
            if not step:
                return None
            step -= 1
        elif step == 0:
            if key in ("DOWN", "UP"):
                i = (i + (1 if key == "DOWN" else -1)) % len(names)
            elif key == "ENTER":
                try:
                    t = templates.load(name, config)
                    if not t.settings.get("manager"):
                        error = "Set a manager role in the template before launching"
                        continue
                    step = 1
                except (HerdrTeamError, OSError, ValueError) as exc:
                    error = str(exc)[: max(1, width - 2)]
        elif step < 3:
            j = step - 1
            if key == "BACKSPACE":
                fields[j] = fields[j][:-1]
            elif key == "CTRL_U":
                fields[j] = ""
            elif key == "ENTER":
                try:
                    if j == 0:
                        paths.validate_team_name(fields[0])
                    else:
                        p = Path(fields[1]).expanduser()
                        if not p.is_absolute() or not p.is_dir():
                            error = "Enter an existing folder using ~ or /"
                            continue
                        fields[1] = str(p.resolve())
                    step += 1
                except (HerdrTeamError, RuntimeError, OSError, ValueError) as exc:
                    error = str(exc)[: max(1, width - 2)]
            elif len(key) == 1 and key.isprintable():
                fields[j] += key
        elif key == "y" and not clipped:
            return dict(template=name, team=fields[0], project=fields[1], workspace=workspace)
