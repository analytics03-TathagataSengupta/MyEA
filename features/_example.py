"""
Template for a feature plug-in (files starting with _ are not loaded).
Copy to features/<name>.py. See features/__init__.py for the contract.
"""

import features
import tasks

NAME = "example"
PROMPT = "- Example: how the model should use example_list / prepare_example."

TOOLS = [
    {"name": "example_list", "who": "all",
     "description": "What the tool returns and when to use it.",
     "input_schema": {"type": "object", "properties": {"q": {"type": "string"}},
                      "additionalProperties": False}},
    {"name": "prepare_example", "who": "full",
     "description": "Proposes a change; the asker must reply YES.",
     "input_schema": {"type": "object", "properties": {"id": {"type": "integer"}},
                      "required": ["id"], "additionalProperties": False}},
]


def run(scope, phone, name, args, state):
    if name == "example_list":
        rows = tasks._q("SELECT id, name FROM some_db.some_table LIMIT 20", database="some_db")
        return {"rows": rows}
    if name == "prepare_example":
        rid = int(args["id"])
        return features.propose(phone, NAME, "do", {"id": rid}, f"Do the thing to #{rid}?",
                                scope.me["emp_code"])
    raise tasks.ScopeError("Unknown tool.")


def _do(params, actor, phone):
    import writes
    with writes.tx() as cur:
        n = cur.execute("UPDATE some_db.some_table SET done = 1 WHERE id = %s AND done = 0", (params["id"],))
    return "Done." if n else "Not saved: it was already done."


ACTIONS = {"do": _do}
JOBS = []
