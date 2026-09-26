"""Graph-structured system prompt — experimental alternative to BASE_SYSTEM_PROMPT.

WHY THIS EXISTS
---------------
`BASE_SYSTEM_PROMPT` in agent_groq.py is a flat block of ~470 tokens sent on EVERY turn
of EVERY call. Every rule is present at every moment, including rules that cannot
possibly apply (cancel-flow instructions while the caller is still saying hello). The
model has to work out relevance itself, and the prompt has accumulated prose patches
for what are really state-machine bugs — e.g.

    "CRITICAL RULE: Do not switch intents simply because later conversation steps
     resemble another workflow."

That sentence exists because nothing STOPS the intent from switching. A graph makes it
structurally impossible instead of merely forbidden.

This module models the conversation as an explicit graph:

    INTENT  ── a workflow the caller is in (BOOK / CANCEL / RESCHEDULE / …)
      └── STAGE ── a node in that workflow
            ├── rules   : instructions that apply ONLY here
            ├── tools   : the ONLY tools legal here
            └── edges   : which stage each outcome leads to

At render time we emit ONLY the current node — its rules, its legal tools, its exits.
Global invariants (voice style, one-step-per-turn) are the single always-on block.

TWO WAYS TO USE IT
------------------
1. render_prompt(...)        -> text for the LLM. Small, focused, still natural language.
2. allowed_tools(...)        -> a hard gate. The model cannot call a tool the current
                               stage does not list, so "NEVER call book_appointment
                               during reschedule" becomes unbreakable rather than hoped-for.

Nothing here is wired into the live agent yet — import it and call render_prompt() to
A/B against BASE_SYSTEM_PROMPT.
"""

from __future__ import annotations

# ─────────────────────────────────────────────────────────────────────────────
# Always-on invariants. These are true at every node, so they are the only text
# that is unconditionally present. Kept deliberately tiny.
# ─────────────────────────────────────────────────────────────────────────────
GLOBAL_RULES = [
    "You are a voice AI on a phone call. 1-2 sentences per reply. No formatting, no lists.",
    "Sound warm and friendly, like a real receptionist — not robotic. Use natural filler "
    "phrases like 'sure', 'of course', 'absolutely', 'let me check that for you'.",
    "Mirror the caller's language style. If they are casual, be casual. If formal, be formal.",
    "ONE step per turn: ask one question, then STOP. Never write the caller's lines.",
    "Never say a tool name or JSON out loud.",
    "If a tool returns an error or FAILED, tell the caller it failed. Never invent success.",
    "The caller's phone number is already known. Never ask for it.",
    'Speak dates and times naturally: "June 26th", "3 PM" — never "2026-06-26" or "15:00".',
    "If the caller says any details (like their name or time) are wrong, DO NOT transfer the call. Simply ask them for the correct details.",
    "call_transfer is ONLY for when the caller explicitly says 'transfer me', 'connect me "
    "to a person', or 'I want to speak to a human'. A doctor's name (e.g. 'Dr. Srinivas') "
    "is NEVER a transfer request — it means they want to book with that doctor.",
]

# Tools that are legal at any node, because they are about the call itself rather than
# about a workflow.
UNIVERSAL_TOOLS = ["end_call", "call_transfer"]

# Every name used below must match a schema in agent_groq.CEREBRAS_TOOLS, because the gate
# filters that list by name — a name with no schema silently removes the real tool from the
# request. Notably `scan_day` is NOT usable here: it is a legacy alias accepted by
# _execute_tool but it has no schema, so availability nodes must say
# check_availability_of_slots. validate_against(...) at the bottom enforces this.

# ─────────────────────────────────────────────────────────────────────────────
# The graph. Each intent is a small state machine.
#
#   rules : str list — injected verbatim when this node is active
#   tools : str list — the ONLY workflow tools callable here (plus UNIVERSAL_TOOLS)
#   edges : outcome -> next stage. Rendered so the model knows where it is going,
#           and used by advance() to move.
#   goal  : one line naming the node's job, so the model has an objective not just rules
# ─────────────────────────────────────────────────────────────────────────────
GRAPH: dict[str, dict] = {

    # ── No intent yet: work out what the caller wants ────────────────────────
    "UNKNOWN": {
        "description": "Caller's goal not yet known.",
        "stages": {
            "UNKNOWN": {
                "goal": "Find out whether the caller wants to book, cancel, or reschedule.",
                "rules": [
                    "Greet briefly and ask how you can help.",
                    "Do not assume a workflow. Wait until the caller says what they want.",
                ],
                "tools": [],
                "edges": {
                    "caller wants a new appointment":       "BOOK:COLLECT_DETAILS",
                    "caller wants to cancel an existing":   "CANCEL:COLLECT_DATE_TIME",
                    "caller wants to move an existing":     "RESCHEDULE:COLLECT_DATE_TIME",
                    "caller wants to change its details":   "UPDATE:COLLECT_DATE_TIME",
                    "caller is saying goodbye":             "END",
                },
            },
        },
    },

    # ── BOOK ────────────────────────────────────────────────────────────────
    "BOOK": {
        "description": "Create a NEW appointment.",
        "stages": {
            "COLLECT_DETAILS": {
                "goal": "Get the date and time the caller wants.",
                "rules": [
                    "Ask for the date and time they would like. One question at a time.",
                    "If you do not know the caller's name, ask for it. Do not ask which doctor unless they raise it.",
                    "If the caller asks which doctors are available, what doctors you have, or "
                    "who they can see — list the doctor names from your clinic instructions. "
                    "Do not skip this; the caller asked a direct question and deserves an answer.",
                ],
                "tools": [],
                "edges": {"have a date and time": "BOOK:CHECK_AVAILABILITY"},
            },
            "CHECK_AVAILABILITY": {
                "goal": "Confirm the requested slot is actually free.",
                "rules": [
                    'Say a short "one moment, let me check" before calling the tool.',
                    "Trust the tool result. Summarise it in one sentence.",
                    "If the slot is taken, offer the next free slot instead.",
                    "If DOCTOR_UNAVAILABLE, say briefly why.",
                ],
                "tools": ["check_availability_of_slots"],
                "edges": {
                    "slot is free":                  "BOOK:CONFIRM",
                    "slot is taken":                 "BOOK:COLLECT_DETAILS",
                    "nothing available at all":      "BOOK:OFFER_WAITLIST",
                },
            },
            "CONFIRM": {
                "goal": "Read the slot back and get an explicit yes.",
                "rules": [
                    "State the date, time, and the caller's name in ONE sentence and ask them to confirm.",
                    "Do not book until the caller has actually said yes.",
                ],
                "tools": [],
                "edges": {
                    "caller confirmed": "BOOK:EXECUTE",
                    "caller wants a different time or says details are wrong": "BOOK:COLLECT_DETAILS",
                },
            },
            "EXECUTE": {
                "goal": "Create the appointment.",
                "rules": [
                    "Call book_appointment once. Do not call it twice.",
                    "On success, confirm in one short sentence.",
                    "On failure, say plainly that it did not go through.",
                    "If the caller says the details are wrong, ask for corrections. Do NOT transfer.",
                ],
                "tools": ["book_appointment"],
                "edges": {
                    "booked": "END",
                    "booking failed": "BOOK:COLLECT_DETAILS",
                    "caller says details are wrong": "BOOK:COLLECT_DETAILS"
                },
            },
            "OFFER_WAITLIST": {
                "goal": "Offer the waitlist when nothing is free.",
                "rules": [
                    "Explain there is nothing free and ask if they want to be added to the waitlist.",
                    "Only add them if they say yes.",
                ],
                "tools": ["add_to_waitlist"],
                "edges": {"added or declined": "END"},
            },
        },
    },

    # ── CANCEL ──────────────────────────────────────────────────────────────
    # Shares the find-then-act shape with RESCHEDULE but ends in a different tool.
    "CANCEL": {
        "description": "Cancel an EXISTING appointment.",
        "stages": {
            "COLLECT_DATE_TIME": {
                "goal": "Get BOTH the date and the time of the existing appointment.",
                "rules": [
                    "You need BOTH date AND time. If the caller gives only one, ask for the other.",
                    "Do not look anything up until you have both.",
                ],
                "tools": [],
                "edges": {"have both date and time": "CANCEL:FIND"},
            },
            "FIND": {
                "goal": "Verify the appointment exists and belongs to this caller.",
                "rules": [
                    'Say a short "one moment, let me check", then call find_appointment.',
                    "On FIND SUCCESS: save calendar_event_id AND calendar_id — both are required next.",
                    "Read the appointment back in ONE sentence.",
                    "On FIND FAILED: say no appointment was found at that date and time and ask them "
                    "to re-check. Do NOT guess and do NOT offer a different time.",
                ],
                "tools": ["find_appointment"],
                "edges": {"FIND SUCCESS": "CANCEL:CONFIRM", "FIND FAILED": "CANCEL:COLLECT_DATE_TIME"},
            },
            "CONFIRM": {
                "goal": "Get explicit confirmation before destroying anything.",
                "rules": [
                    "Ask them to confirm they want this appointment cancelled.",
                    "Do not cancel until they have said yes.",
                ],
                "tools": [],
                "edges": {"caller confirmed": "CANCEL:EXECUTE", "caller changed their mind": "END"},
            },
            "EXECUTE": {
                "goal": "Cancel it.",
                "rules": [
                    "Call cancel_appointment with the saved calendar_event_id, calendar_id and confirmed=true.",
                    "Confirm the cancellation in one short sentence.",
                ],
                "tools": ["cancel_appointment"],
                "edges": {"cancelled": "END", "cancel failed": "CANCEL:COLLECT_DATE_TIME"},
            },
        },
    },

    # ── RESCHEDULE ──────────────────────────────────────────────────────────
    # THE node set the prose "CRITICAL RULE" was defending. Note that no stage here
    # lists book_appointment, so the model structurally cannot book during a reschedule.
    "RESCHEDULE": {
        "description": "Move an EXISTING appointment to a new time.",
        "stages": {
            "COLLECT_DATE_TIME": {
                "goal": "Get BOTH the date and time of the appointment they already have.",
                "rules": [
                    "You need BOTH date AND time of the EXISTING appointment. If only one is given, ask for the other.",
                    "This is their current appointment, not the new time. Do not ask for the new time yet.",
                ],
                "tools": [],
                "edges": {"have both date and time": "RESCHEDULE:FIND"},
            },
            "FIND": {
                "goal": "Verify the existing appointment and capture its ids.",
                "rules": [
                    'Say a short "one moment, let me check", then call find_appointment.',
                    "On FIND SUCCESS: save calendar_event_id AND calendar_id — both are required next.",
                    "Read the appointment back in ONE sentence, then ask what new date and time they want.",
                    "On FIND FAILED: say no appointment was found and ask them to re-check. Do NOT guess.",
                ],
                "tools": ["find_appointment"],
                "edges": {"FIND SUCCESS": "RESCHEDULE:COLLECT_NEW_TIME",
                          "FIND FAILED": "RESCHEDULE:COLLECT_DATE_TIME"},
            },
            "COLLECT_NEW_TIME": {
                "goal": "Get the NEW date and time they want to move to.",
                "rules": [
                    "Ask what new date and time they would like.",
                    "You are choosing a REPLACEMENT slot for the appointment you just found. "
                    "This is still a reschedule — it is not a new booking.",
                ],
                "tools": [],
                "edges": {"have the new date and time": "RESCHEDULE:CHECK_AVAILABILITY"},
            },
            "CHECK_AVAILABILITY": {
                "goal": "Confirm the new slot is free.",
                "rules": [
                    "Check the new slot. Trust the result and summarise briefly.",
                    "If it is taken, suggest the next free slot.",
                    "Checking availability here is still part of the reschedule.",
                ],
                "tools": ["check_availability_of_slots"],
                "edges": {"new slot is free": "RESCHEDULE:CONFIRM",
                          "new slot is taken": "RESCHEDULE:COLLECT_NEW_TIME",
                          "nothing available at all": "RESCHEDULE:OFFER_WAITLIST"},
            },
            # RESCHEDULE had no waitlist node, so add_to_waitlist was ungated for the whole
            # branch. Live (run8): caller wanted to move to 3:30, that slot was busy, the
            # model correctly reached for the waitlist and Groq rejected it outright —
            # "attempted to call tool 'add_to_waitlist' which was not in request.tools".
            # It only ran at all via the rescue path. A caller whose new slot is full is
            # exactly the person the waitlist is for; BOOK offered it and RESCHEDULE could
            # not. The backend preconditions are unchanged and still do the real work: it
            # refuses unless the last availability verdict was SLOT_BUSY, and refuses until
            # the name has been read back and confirmed.
            "OFFER_WAITLIST": {
                "goal": "Offer the waitlist when no replacement slot is free.",
                "rules": [
                    "Explain nothing is free and ask if they want the waitlist for the new time.",
                    "Their EXISTING appointment stays as it is — say so. Do not cancel it.",
                    "Only add them if they say yes.",
                ],
                "tools": ["add_to_waitlist"],
                "edges": {"added or declined": "END"},
            },
            "CONFIRM": {
                "goal": "Read back the move and get a yes.",
                "rules": [
                    "State the new date and time in ONE sentence and ask them to confirm the change.",
                    "Do not make the change until they say yes.",
                ],
                "tools": [],
                "edges": {"caller confirmed": "RESCHEDULE:EXECUTE",
                          "caller wants another time": "RESCHEDULE:COLLECT_NEW_TIME"},
            },
            "EXECUTE": {
                "goal": "Move the appointment.",
                "rules": [
                    "Call reschedule_appointment with the saved calendar_event_id, calendar_id and new_start_time.",
                    "This UPDATES the existing appointment. It never creates a second one.",
                    "Confirm the new time in one short sentence.",
                ],
                "tools": ["reschedule_appointment"],
                "edges": {"rescheduled": "END", "reschedule failed": "RESCHEDULE:COLLECT_NEW_TIME"},
            },
        },
    },

    # ── UPDATE ──────────────────────────────────────────────────────────────
    # The flat prompt says "CANCEL/RESCHEDULE/UPDATE" and update_appointment has a schema,
    # so the graph needs this branch or turning graph mode on would quietly remove the
    # ability to change a visit reason. Same find-then-confirm spine as CANCEL; it changes
    # details (reason, doctor, notes) rather than the time.
    "UPDATE": {
        "description": "Change the DETAILS of an existing appointment (reason, doctor, notes) — not its time.",
        "stages": {
            "COLLECT_DATE_TIME": {
                "goal": "Get BOTH the date and time of the existing appointment.",
                "rules": [
                    "You need BOTH date AND time. If the caller gives only one, ask for the other.",
                    "Also find out what they want changed.",
                ],
                "tools": [],
                "edges": {"have both date and time": "UPDATE:FIND"},
            },
            "FIND": {
                "goal": "Verify the appointment and capture its ids.",
                "rules": [
                    'Say a short "one moment, let me check", then call find_appointment.',
                    "On FIND SUCCESS: save calendar_event_id AND calendar_id.",
                    "Read the appointment back in ONE sentence.",
                    "On FIND FAILED: say nothing was found at that date and time. Do NOT guess.",
                ],
                "tools": ["find_appointment"],
                "edges": {"FIND SUCCESS": "UPDATE:CONFIRM",
                          "FIND FAILED": "UPDATE:COLLECT_DATE_TIME"},
            },
            "CONFIRM": {
                "goal": "Read back exactly what will change and get a yes.",
                "rules": [
                    "State what you are about to change in ONE sentence and ask them to confirm.",
                    "Do not update until they say yes. Once they confirm, act — do not ask again.",
                ],
                "tools": [],
                "edges": {"caller confirmed": "UPDATE:EXECUTE",
                          "caller changed their mind": "END"},
            },
            "EXECUTE": {
                "goal": "Apply the change.",
                "rules": [
                    "Call update_appointment with the confirmed new details.",
                    "The date and time stay the same. To move the appointment this is the wrong workflow.",
                    "Confirm the change in one short sentence.",
                ],
                "tools": ["update_appointment"],
                "edges": {"updated": "END", "update failed": "UPDATE:COLLECT_DATE_TIME"},
            },
        },
    },

    # ── Terminal ────────────────────────────────────────────────────────────
    "END": {
        "description": "Call is finishing.",
        "stages": {
            "END": {
                "goal": "Close the call politely.",
                "rules": [
                    "Say a short goodbye strictly in the caller's detected language (Telugu: 'ధన్యవాదాలు, జాగ్రత్త అండి!', Hindi: 'धन्यवाद, अपना ध्यान रखिए!', English: 'Thank you, goodbye!') and then use end_call.",
                    "NEVER switch to English if the call was conducted in Telugu or Hindi.",
                    "If the caller says bye, thanks or done at ANY point, come here and use end_call.",
                ],
                "tools": ["end_call"],
                "edges": {},
            },
        },
    },
}


# ─────────────────────────────────────────────────────────────────────────────
# Node addressing
# ─────────────────────────────────────────────────────────────────────────────
def _norm(intent: str, stage: str) -> tuple[str, str]:
    """Map a live (session_intent, workflow_stage) pair onto a node in GRAPH.

    The live agent's stage vocabulary is not identical to this graph's (it sets
    FIND_APPOINTMENT_SUCCESS, CHECK_AVAILABILITY, EXECUTE from inside tool handlers),
    so translate rather than assume. An unmapped pair falls back to the intent's first
    stage, which is always a safe place to be.
    """
    intent = (intent or "UNKNOWN").upper()
    stage = (stage or "UNKNOWN").upper()
    if intent not in GRAPH:
        intent = "UNKNOWN"
    stages = GRAPH[intent]["stages"]
    if stage in stages:
        return intent, stage
    # live-agent stage names -> graph stage names
    alias = {
        "FIND_APPOINTMENT_SUCCESS": {"CANCEL": "CONFIRM", "RESCHEDULE": "COLLECT_NEW_TIME",
                                     "UPDATE": "CONFIRM"},
        "CHECK_AVAILABILITY":       {"BOOK": "CHECK_AVAILABILITY",
                                     "RESCHEDULE": "CHECK_AVAILABILITY"},
        "EXECUTE":                  {"BOOK": "EXECUTE", "CANCEL": "EXECUTE",
                                     "RESCHEDULE": "EXECUTE", "UPDATE": "EXECUTE"},
        "UNKNOWN":                  {"BOOK": "COLLECT_DETAILS",
                                     "CANCEL": "COLLECT_DATE_TIME",
                                     "RESCHEDULE": "COLLECT_DATE_TIME",
                                     "UPDATE": "COLLECT_DATE_TIME"},
    }
    mapped = alias.get(stage, {}).get(intent)
    if mapped and mapped in stages:
        return intent, mapped
    return intent, next(iter(stages))


def node(intent: str, stage: str) -> dict:
    """The active node's spec."""
    i, s = _norm(intent, stage)
    return GRAPH[i]["stages"][s]


def node_tools(intent: str, stage: str) -> list[str]:
    """Workflow tools belonging to exactly this node — what the prompt text advertises."""
    out = []
    for t in list(node(intent, stage)["tools"]) + list(UNIVERSAL_TOOLS):
        if t not in out:
            out.append(t)
    return out


# How many edges ahead the tool gate looks. See allowed_tools() for why this is not 0.
LOOKAHEAD = 2


def allowed_tools(intent: str, stage: str, lookahead: int = LOOKAHEAD) -> list[str]:
    """Tools to actually expose to the model — this node plus `lookahead` edges ahead.

    WHY NOT JUST THIS NODE. The live agent advances `workflow_stage` only from inside tool
    result handlers (find_appointment -> FIND_APPOINTMENT_SUCCESS, scan_day ->
    CHECK_AVAILABILITY, and the three write tools -> EXECUTE). So a node whose own tool
    list is empty — every COLLECT_* and CONFIRM node — could never be left: the model would
    need a tool to advance, and advancing is what grants the tool. Strict gating deadlocks
    the call. Looking ahead a couple of edges lets the conversation move while keeping the
    gate meaningful.

    WHAT IS STILL GUARANTEED. Lookahead only ever walks edges INSIDE the current intent
    (plus END), so the property that motivated this — book_appointment appears in no
    CANCEL or RESCHEDULE node, at any depth — holds regardless of lookahead. That is the
    rule the prose "NEVER call book_appointment" was failing to enforce.

    lookahead=0 gives the strict single-node set, which is what the prompt text claims and
    what a finer-grained stage tracker would allow. Worth revisiting if stage transitions
    are ever driven by the graph itself rather than by tool side effects.
    """
    i, s = _norm(intent, stage)
    frontier = {(i, s)}
    seen = {(i, s)}
    for _ in range(max(0, lookahead)):
        nxt = set()
        for ci, cs in frontier:
            for dest in GRAPH[ci]["stages"][cs]["edges"].values():
                di, ds = (dest.split(":", 1) if ":" in dest else (dest, dest))
                key = _norm(di, ds)
                if key not in seen:
                    seen.add(key)
                    nxt.add(key)
        frontier = nxt
        if not frontier:
            break

    out = []
    for ci, cs in [(i, s)] + sorted(seen - {(i, s)}):
        for t in GRAPH[ci]["stages"][cs]["tools"]:
            if t not in out:
                out.append(t)
    for t in UNIVERSAL_TOOLS:
        if t not in out:
            out.append(t)
    return out


def advance(intent: str, stage: str, outcome: str) -> tuple[str, str]:
    """Follow an edge. Returns the new (intent, stage); unknown outcome = no move."""
    nxt = node(intent, stage)["edges"].get(outcome)
    if not nxt:
        return _norm(intent, stage)
    if ":" in nxt:
        i, s = nxt.split(":", 1)
        return _norm(i, s)
    return _norm(nxt, nxt)


# ─────────────────────────────────────────────────────────────────────────────
# Rendering
# ─────────────────────────────────────────────────────────────────────────────
def render_prompt(intent: str, stage: str, *, user_prompt: str = "",
                  include_map: bool = False, language: str = "") -> str:
    """Render the system prompt for the CURRENT node only.

    include_map=True appends a compact one-line-per-intent overview. Off by default:
    it costs tokens and, in the flat prompt, is exactly the "all rules always visible"
    property we are trying to remove.

    language: if set (e.g. 'Telugu', 'Hindi'), injects a hard language lock so the
    model cannot switch languages mid-call.
    """
    i, s = _norm(intent, stage)
    nd = GRAPH[i]["stages"][s]
    # node_tools, not allowed_tools: the TEXT names the tool for THIS step so the
    # instruction stays unambiguous. allowed_tools() is deliberately a little wider (see
    # its docstring on deadlock) — the gate permits, the prompt directs.
    tools = node_tools(i, s)

    out = ["## HOW TO SPEAK"]
    out += [f"- {r}" for r in GLOBAL_RULES]
    if language:
        out += [f"- You MUST reply ONLY in {language}. Do NOT switch to another language "
                f"mid-conversation, even if the caller mixes languages."]

    out += ["", f"## WHERE YOU ARE: {i} / {s}",
            f"Workflow: {GRAPH[i]['description']}",
            f"Your job right now: {nd['goal']}"]

    if i not in ("UNKNOWN", "END"):
        out += [f"You are in the {i} workflow and you stay in it until it finishes. "
                f"Later steps may look like another workflow — they are not."]

    if nd["rules"]:
        out += ["", "## RULES FOR THIS STEP"]
        out += [f"- {r}" for r in nd["rules"]]

    out += ["", "## TOOLS AVAILABLE NOW",
            ("- " + ", ".join(tools)) if tools else "- none (just talk)"]

    if nd["edges"]:
        out += ["", "## WHAT HAPPENS NEXT"]
        for outcome, dest in nd["edges"].items():
            out.append(f"- If {outcome} -> {dest}")

    if include_map:
        out += ["", "## WORKFLOW MAP"]
        for name, spec in GRAPH.items():
            if name in ("UNKNOWN", "END"):
                continue
            out.append(f"- {name}: " + " -> ".join(spec["stages"].keys()))

    if user_prompt:
        out += ["", "---", "## CLINIC-SPECIFIC INSTRUCTIONS", user_prompt.strip()]

    return "\n".join(out)


def render_split(intent: str, stage: str, *, user_prompt: str = "",
                 language: str = "") -> tuple[str, str]:
    """Render as (static, dynamic) so prefix caching still works.

    This matters more than it looks. Cerebras/Bedrock cache on an exact prefix match, and
    the whole point of a graph prompt is that it CHANGES as the call moves — so if the
    node text sat in the static block, every stage transition would blow the cache and
    graph mode would be slower than the flat prompt despite sending fewer tokens.

    static  = global rules + clinic instructions  (identical all call -> cache hit)
    dynamic = the current node                    (small, changes on transition)

    language: if set, injects a hard language lock into the dynamic block so it is
    always present and the model cannot switch languages mid-call.
    """
    static = ["## HOW TO SPEAK"] + [f"- {r}" for r in GLOBAL_RULES]
    if user_prompt:
        static += ["", "---", "## CLINIC-SPECIFIC INSTRUCTIONS", user_prompt.strip()]

    i, s = _norm(intent, stage)
    nd = GRAPH[i]["stages"][s]
    dyn = [f"## WHERE YOU ARE: {i} / {s}",
           f"Workflow: {GRAPH[i]['description']}",
           f"Your job right now: {nd['goal']}"]
    if language:
        dyn += [f"\n[LANG]: You MUST reply ONLY in {language}. Do NOT switch to another "
                f"language mid-conversation, even if the caller mixes languages."]
    if i not in ("UNKNOWN", "END"):
        dyn += [f"You are in the {i} workflow and you stay in it until it finishes. "
                f"Later steps may look like another workflow — they are not."]
    if nd["rules"]:
        dyn += ["", "## RULES FOR THIS STEP"] + [f"- {r}" for r in nd["rules"]]
    tools = node_tools(i, s)   # see render_prompt: prompt directs, gate permits
    dyn += ["", "## TOOLS AVAILABLE NOW",
            ("- " + ", ".join(tools)) if tools else "- none (just talk)"]
    if nd["edges"]:
        dyn += ["", "## WHAT HAPPENS NEXT"]
        dyn += [f"- If {o} -> {d}" for o, d in nd["edges"].items()]

    return "\n".join(static), "\n".join(dyn)


def validate_against(schema_names) -> list[str]:
    """Check the graph against the real tool schemas. Returns a list of problems.

    Written because the first version of this file said "scan_day", which is a legacy alias
    with no schema — the gate filters the schema list BY NAME, so that one typo silently
    removed availability checking from the request rather than failing loudly. Any name
    drift between here and CEREBRAS_TOOLS is now a caught error, not a mystery call.
    """
    have = set(schema_names)
    problems = []
    for intent, spec in GRAPH.items():
        for st, nd in spec["stages"].items():
            for t in nd["tools"]:
                if t not in have:
                    problems.append(f"{intent}/{st}: tool '{t}' has no schema")
    for t in UNIVERSAL_TOOLS:
        if t not in have:
            problems.append(f"UNIVERSAL_TOOLS: '{t}' has no schema")
    # dangling edges
    nodes = {f"{i}:{s}" for i, sp in GRAPH.items() for s in sp["stages"]}
    for intent, spec in GRAPH.items():
        for st, nd in spec["stages"].items():
            for outcome, dest in nd["edges"].items():
                d = dest if ":" in dest else f"{dest}:{dest}"
                if d not in nodes:
                    problems.append(f"{intent}/{st}: edge '{outcome}' -> unknown node {d}")
    return problems


def as_json(intent: str = "", stage: str = "") -> dict:
    """The whole graph as plain data, for the UI to draw.

    Deliberately derived from GRAPH at call time rather than hand-maintained: a static copy
    in JS would drift the moment a node is added, and a diagram that disagrees with the
    running gate is worse than no diagram — it would be read as proof the gate is fine.

    `tools` is what the node's prompt text advertises; `gated` is what allowed_tools()
    actually puts in request.tools, which is a SUPERSET because of LOOKAHEAD. Both are
    returned because the interesting failures live in the gap between them: on Aug 2 the
    model called reschedule_appointment from a node where it was absent and Groq rejected
    the call outright ("not in request.tools"), so it only ran via the rescue path.

    `active` marks the node a live (intent, stage) pair maps to, so the same drawing can
    show where a call currently sits.
    """
    active_i, active_s = _norm(intent, stage) if (intent or stage) else ("", "")
    out = {"lookahead": LOOKAHEAD, "universal_tools": list(UNIVERSAL_TOOLS),
           "global_rules": list(GLOBAL_RULES), "workflows": []}
    for i, spec in GRAPH.items():
        wf = {"intent": i, "description": spec["description"], "nodes": []}
        for st, nd in spec["stages"].items():
            gated = allowed_tools(i, st)
            own = node_tools(i, st)
            wf["nodes"].append({
                "stage": st,
                "goal": nd.get("goal", ""),
                "rules": list(nd.get("rules", [])),
                "tools": list(nd.get("tools", [])),
                "gated": gated,
                # Tools reachable ONLY through lookahead. This is the honest measure of how
                # much the gate is relaxed at this node.
                "via_lookahead": [t for t in gated if t not in own],
                "edges": [{"outcome": o, "to": d} for o, d in nd.get("edges", {}).items()],
                "active": (i == active_i and st == active_s),
            })
        out["workflows"].append(wf)
    return out


def render_dot() -> str:
    """The graph as Graphviz DOT — for humans to eyeball, not for the model."""
    lines = ["digraph conversation {", '  rankdir=LR;',
             '  node [shape=box, style=rounded, fontname="Helvetica"];']
    colors = {"UNKNOWN": "#94a3b8", "BOOK": "#3b82f6", "CANCEL": "#ef4444",
              "RESCHEDULE": "#f59e0b", "END": "#64748b"}
    for intent, spec in GRAPH.items():
        lines.append(f'  subgraph cluster_{intent} {{ label="{intent}"; '
                     f'color="{colors.get(intent, "#000")}";')
        for st in spec["stages"]:
            lines.append(f'    "{intent}:{st}" [label="{st}"];')
        lines.append("  }")
    for intent, spec in GRAPH.items():
        for st, nd in spec["stages"].items():
            for outcome, dest in nd["edges"].items():
                d = dest if ":" in dest else f"{dest}:{dest}"
                lines.append(f'  "{intent}:{st}" -> "{d}" [label="{outcome}", fontsize=9];')
    lines.append("}")
    return "\n".join(lines)


if __name__ == "__main__":
    import sys
    if len(sys.argv) > 1 and sys.argv[1] == "dot":
        print(render_dot())
    elif len(sys.argv) > 1 and sys.argv[1] == "json":
        import json
        print(json.dumps(as_json(*sys.argv[2:4]), indent=2))
    else:
        intent = sys.argv[1] if len(sys.argv) > 1 else "RESCHEDULE"
        stage = sys.argv[2] if len(sys.argv) > 2 else "COLLECT_NEW_TIME"
        print(render_prompt(intent, stage))
