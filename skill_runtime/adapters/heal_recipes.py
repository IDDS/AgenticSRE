"""Recipe matching and diagnostic-only action policy shared by both planners."""
import re

from skill_runtime.kubectl_safety import readonly_kubectl_args


def declared_signal_match(text, recipes):
    """Prefer an exact declaration, or a single unambiguous signal in prose."""
    value = " ".join(str(text or "").casefold().split())
    if not value:
        return None
    owners = {}
    for recipe in recipes:
        for signal in recipe.get("signals", []):
            key = " ".join(str(signal).casefold().split())
            if key:
                owners.setdefault(key, set()).add(recipe["fault_type"])
    if value in owners:
        matches = owners[value]
        return next(iter(matches)) if len(matches) == 1 else "UnknownFault"
    # Resource names and metric identifiers often contain common signal words.
    # Match token boundaries and prefer a complete phrase over its fragments.
    hits = [key for key in owners if re.search(r"(?<![\w-])" + re.escape(key) + r"(?![\w-])", value)]
    maximal = [key for key in hits if not any(key != other and key in other for other in hits)]
    if len(maximal) == 1:
        matches = owners[maximal[0]]
        return next(iter(matches)) if len(matches) == 1 else "UnknownFault"
    # Several signals belonging to different recipes need contextual diagnosis.
    return None


def diagnostic_command(command):
    """Accept read operations, including the two read-only rollout subcommands."""
    command = str(command or "").strip()
    if not command.startswith("kubectl "):
        return False
    args = command.removeprefix("kubectl ").lstrip()
    args = re.sub(r"^rollout\s+(?:status|history)(?=\s|$)", "get", args)
    try:
        readonly_kubectl_args(args)
    except ValueError:
        return False
    return True


def recipe_tier(recipe):
    if recipe.get("tier"):
        return recipe["tier"]
    actions = recipe.get("actions") or recipe.get("example_commands") or []
    def diagnostic_template(command):
        return diagnostic_command(re.sub(r"<[a-z_-]+>", "sample", str(command or "")))
    if actions and all(diagnostic_template(a.get("command")) and
                       (not a.get("rollback_command") or diagnostic_template(a["rollback_command"]))
                       for a in actions):
        return "diagnostic"
    return "kubectl"

def reports_zero_desired_replicas(text):
    return bool(re.search(r"(?<![\w.])(?:spec\.)?replicas\s*[:=]\s*0\b|\b(?:scaled to zero|0 desired replicas)\b",
                          str(text or ""), re.IGNORECASE))


def recipe_action_allowed(action, tier, fault_type, zero_desired):
    command = str(action.get("command") or "")
    rollback = str(action.get("rollback_command") or "")
    if (fault_type == "ServiceUnavailable" and command.startswith("kubectl scale ")
            and "--replicas=0" in rollback.split() and not zero_desired):
        return False
    if tier == "diagnostic":
        return all(diagnostic_command(re.sub(r"<[a-z_-]+>", "sample", cmd)) for cmd in (command, rollback) if cmd)
    return True
