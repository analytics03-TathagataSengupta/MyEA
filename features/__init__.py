"""
Feature plug-ins: one module per portal area the bot covers beyond the core
(owner, 11-Dec-2026: "make all 16" -- Sign Desk, PC desk, purchase, sales ...).

Each module in this package defines:

    NAME   = "sign_desk"                 # short id, also the action prefix
    PROMPT = "- Sign Desk: ..."           # lines for the system prompt (DOING THINGS)
    TOOLS  = [ {name, description, input_schema, "who": WHO} , ... ]
        WHO (optional, default "all") decides who gets the tool:
            "all"   every identified employee
            "full"  the full-access list only (scope.all_access)
            callable(scope) -> bool    any other rule (e.g. the portal's own
                                       sales-report access list)
        The "who" key is removed before the tool is sent to the model.
    def run(scope, phone, name, args, state) -> dict
        Answers one tool call. READ freely (tasks._q: direct MySQL or the MCP
        server, read-only). Never WRITE here: a change is proposed with
        features.propose(...) and written only after the asker's YES, by the
        module's ACTIONS. Raise tasks.ScopeError for a refusal the asker should
        see. Files to send go in state["files"] as (bytes, file_name, mime)
        (at most 5 per answer).
    ACTIONS = {"verb": fn(params, actor, phone) -> str}     (optional)
        The confirmed write. Fixed, code-defined statements only (writes.tx()),
        re-checking permission and state inside the transaction. The returned
        text is sent to the asker.
    JOBS = [Job(...)]                                       (optional)
        Scheduled sends (morning lists, weekly summaries): see Job below.

Nothing here may print or log secrets, show personal fields (DOB, personal
phone / email, address, salary, KYC, emergency contacts), or read HRMS /
Alcove Chat data.
"""

import importlib
import logging
import pkgutil

log = logging.getLogger("features")

_MODULES = None


class Job:
    """A scheduled send. `when` is a function(now: datetime) -> bool that is
    True once in the minute the job should run (scheduler.py calls it every
    minute and runs each job at most once per `key(now)`)."""

    def __init__(self, name, when, run, key=None):
        self.name, self.when, self.run = name, when, run
        self.key = key or (lambda now: now.strftime("%Y-%m-%d"))


def modules():
    """Every feature module, imported once. One that fails to import is
    logged and skipped, so a broken feature never takes the bot down."""
    global _MODULES
    if _MODULES is None:
        out = []
        for m in sorted(pkgutil.iter_modules(__path__), key=lambda m: m.name):
            if m.name.startswith("_"):
                continue
            try:
                mod = importlib.import_module(f"{__name__}.{m.name}")
            except Exception:  # noqa: BLE001
                log.exception("feature %s failed to import; skipped", m.name)
                continue
            if getattr(mod, "TOOLS", None) is not None and hasattr(mod, "run"):
                out.append(mod)
        _MODULES = out
    return _MODULES


def _allowed(who, scope):
    if who in (None, "all"):
        return True
    if who == "full":
        return bool(scope.all_access)
    try:
        return bool(who(scope))
    except Exception:  # noqa: BLE001 - a failing rule hides the tool
        log.exception("feature access rule failed")
        return False


def tools_for(scope):
    out = []
    for mod in modules():
        for t in mod.TOOLS:
            if _allowed(t.get("who"), scope):
                out.append({k: v for k, v in t.items() if k != "who"})
    return out


def owner_of(tool_name):
    for mod in modules():
        for t in mod.TOOLS:
            if t["name"] == tool_name:
                return mod, t
    return None, None


def run_tool(scope, phone, name, args, state):
    """(handled, result). Re-checks the tool's access rule at call time."""
    import tasks
    mod, t = owner_of(name)
    if not mod:
        return False, None
    if not _allowed(t.get("who"), scope):
        raise tasks.ScopeError("You don't have access to that.")
    return True, mod.run(scope, phone, name, args or {}, state)


def prompt():
    return "\n".join(p for p in (getattr(m, "PROMPT", "").strip() for m in modules()) if p)


def propose(phone, module_name, verb, params, summary, actor):
    """Stage a confirmed write: actions.execute() calls ACTIONS[verb] of the
    module on the asker's YES."""
    import actions
    return actions.propose(phone, f"feat:{module_name}:{verb}", params, summary, actor)


def execute(action, params, actor, phone):
    """Runs a staged feature action ('feat:<module>:<verb>'); None if not one."""
    if not str(action).startswith("feat:"):
        return None
    _, mod_name, verb = action.split(":", 2)
    for mod in modules():
        if getattr(mod, "NAME", mod.__name__.rsplit(".", 1)[-1]) == mod_name:
            fn = (getattr(mod, "ACTIONS", None) or {}).get(verb)
            if fn:
                return fn(params, actor, phone)
    return f"Not saved: that action ({mod_name}/{verb}) is no longer available."


def jobs():
    return [j for m in modules() for j in (getattr(m, "JOBS", None) or [])]
