"""Data preparation before a case: find a record the case can use (e.g. an unpaid order),
or create one, then check it is usable. Generic: everything project-specific comes from the pack's rules.
Rules come from the pack's `data_prep` list. Card pay (4242) is allowed on staging/preprod/local;
production never pays. M-Pesa only with an explicit phone on the case."""
from __future__ import annotations

import os
import json
import re

from .models import CaseResult, PlannedCase, Step

PREP_MAX_ACTIONS = int(os.environ.get("PREP_MAX_ACTIONS", "120"))


# Create text that pays (Stripe / card / M-Pesa) is refused on production only.
# Preprod may use the Stripe test card (4242); M-Pesa needs an explicit phone (see mpesa_gate).
_CARD_CREATE = re.compile(r"(?i)\b(pay|stripe|4242|card payment|complete payment)\b")
_MPESA = re.compile(r"(?i)\bm-?pesa\b")
_PHONE_HINT = re.compile(
    r"(?i)\b(?:phone|msisdn|mobile|mpesa[_\s-]?number|till)\b[:\s#=]*([+]?\d[\d\s\-()]{7,}\d)"
    r"|(?<!\d)(\+?\d{10,15})(?!\d)")
_NO_PAY_ENVS = frozenset({"production", "prod"})
_NO_PAY_HINT = re.compile(r"(?i)do not pay|don't pay|never pay")
_NEGATED = re.compile(r"(?i)\b(never|do not|don't|must not|no|without|not)\b")


def _blob_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return " ".join(_blob_text(v) for v in value)
    return str(getattr(value, "text", None) or value or "")


def _case_blobs(case=None, text: str = "") -> list[str]:
    parts = [text or ""]
    if case is not None:
        parts += [
            _blob_text(getattr(case, "title", None)),
            _blob_text(getattr(case, "expected", None)),
            _blob_text(getattr(case, "preconditions", None)),
            _blob_text(getattr(case, "notes", None)),
        ]
        for s in getattr(case, "steps", None) or []:
            parts.append(_blob_text(s))
    return [p for p in parts if p]


def mpesa_phone(case=None, state=None, text: str = "") -> str | None:
    """Return a phone number provided for M-Pesa, or None. Never invent one."""
    blobs: list[str] = list(_case_blobs(case, text))
    if state is not None:
        for v in (getattr(state, "values", None) or {}).values():
            if isinstance(v, dict):
                blobs.append(str(v.get("value") or ""))
            else:
                blobs.append(str(v or ""))
        data = getattr(state, "data", None) or {}
        for key in ("mpesa_phone", "phone", "msisdn", "mobile"):
            if data.get(key):
                blobs.append(str(data[key]))
        for r in (data.get("plan") or {}).get("requirements") or []:
            if isinstance(r, dict) and re.search(r"(?i)phone|mpesa|msisdn|mobile", str(r.get("key") or "")):
                blobs.append(str(r.get("value") or ""))
    env_phone = os.environ.get("MPESA_PHONE") or os.environ.get("QA_MPESA_PHONE")
    if env_phone:
        blobs.append(env_phone)
    for blob in blobs:
        if not blob:
            continue
        m = _PHONE_HINT.search(str(blob))
        if m:
            raw = next((g for g in m.groups() if g), None)
            if raw:
                digits = re.sub(r"[^\d+]", "", raw)
                if len(re.sub(r"\D", "", digits)) >= 9:
                    return digits
    return None


def case_calls_for_mpesa(case=None, text: str = "") -> bool:
    """True when the case / step text itself asks for M-Pesa (not a generic pay)."""
    return bool(_MPESA.search(" ".join(_case_blobs(case, text))))


def mpesa_gate(case=None, state=None, text: str = "") -> str | None:
    """If M-Pesa is required but no phone was provided, return a BLOCKED/skip reason; else None."""
    blob = " ".join(_case_blobs(case, text))
    if not _MPESA.search(blob):
        return None
    if mpesa_phone(case=case, state=state, text=blob):
        return None
    return ("M-Pesa is required but no phone number was provided for it; "
            "skip this step (do not guess a number). Provide a phone on the case, "
            "as MPESA_PHONE, or in run values, then rerun.")


def _create_parts_for_env(plan, rule: dict, parts: list[dict], case=None, state=None) -> list[dict] | str:
    """Refuse pay-bearing create parts on production; allow card on preprod; gate M-Pesa on phone."""
    env = (getattr(plan, "env", None) or "").lower()
    kept = []
    for p in parts:
        text = p.get("text") or ""
        if _NO_PAY_HINT.search(text):
            kept.append(p)
            continue
        if _MPESA.search(text):
            if env in _NO_PAY_ENVS:
                return (f"create needs a payment step, which is not allowed on {plan.env}; "
                        f"top up / pay by hand on this environment and rerun")
            why = mpesa_gate(case=case, state=state, text=text)
            if why:
                return why
            kept.append(p)
            continue
        if env in _NO_PAY_ENVS and _CARD_CREATE.search(text):
            return (f"create needs a payment step, which is not allowed on {plan.env}; "
                    f"top up / pay by hand on this environment and rerun")
        kept.append(p)
    return kept


def _case_text(case) -> str:
    parts = [case.title or "", " ".join(case.preconditions or []), case.expected or ""]
    parts += [s.text for s in case.steps]
    return " ".join(parts).lower()


def matching_rule(case, rules: list[dict]) -> dict | None:
    m = matching_rules(case, rules)
    return m[0] if m else None


def matching_rules(case, rules: list[dict]) -> list[dict]:
    text, out = _case_text(case), []
    for r in rules or []:
        w = r.get("when", {})
        if w.get("areas") and case.area not in w["areas"]:
            continue
        if w.get("all") and not all(re.search(k, text, re.I) for k in w["all"]):
            continue
        if w.get("any") and not any(re.search(k, text, re.I) for k in w["any"]):
            continue
        if not w.get("any") and not w.get("all"):
            continue
        if any(re.search(k, text, re.I) for k in w.get("none", [])):
            continue
        out.append(r)
    return out


# Find outcomes the code reads itself. A successful search with zero matches is
# "not found" (create may run). An error, empty page or login screen is an
# environment problem: no create.
_FIND_NONE = re.compile(
    r"(?i)^\s*(none|not[_\s-]*found|nothing|(?:0|zero|no)\s+(?:matching\s+)?(?:matches|results?|records?|orders?|rows?)"
    r"(?:\s+found)?)\W*$")
_FIND_FAILED = re.compile(
    r"(?i)search[ _-]*failed|empty page|blank page|login (?:page|screen)|sign[ -]?in|"
    r"captcha|can'?t contact|cannot contact|timed? out|\b503\b|\b502\b|\b500\b|"
    r"\b404\b|dns|server error|environment")
_FIND_STATUS = re.compile(r"(?i)^(found|not[_\s-]*found|search[ _-]*failed)\b")


def classify_find(sr, value: str) -> str:
    """'found', 'not_found' or 'search_failed' from the find turn's recorded result and notes."""
    if sr is None:
        return "search_failed"
    values = sr.values or {}
    explicit = str(values.get(f"{value}_find") or "").strip()
    raw0 = str(values.get(value) or "").strip()
    if re.match(r"(?i)search[ _-]*failed", raw0) and not re.match(r"(?i)found\b", explicit):
        return "search_failed"          # a failure the tester wrote on the record is never overridden by not_found
    if explicit:
        m = _FIND_STATUS.match(explicit)
        if m:
            kind = m.group(1).lower().replace("-", "_").replace(" ", "_")
            if kind.startswith("not"):
                return "not_found"
            if "fail" in kind:
                return "search_failed"
            return "found" if not _is_none(values.get(value)) else "search_failed"   # "found" with no record is not a search result
        if _FIND_FAILED.search(explicit):
            return "search_failed"
        if _FIND_NONE.match(explicit):
            return "not_found"
    rec = values.get(value)
    raw = "" if rec is None else str(rec).strip()
    notes = sr.notes or ""
    if raw and _FIND_FAILED.search(raw):
        return "search_failed"
    if raw and _FIND_NONE.match(raw):
        return "not_found"
    if raw and not _is_none(rec):
        if _FIND_FAILED.search(notes) and _is_none(rec):
            return "search_failed"
        return "found"
    blob = f"{raw}\n{notes}"
    if _FIND_FAILED.search(blob):
        return "search_failed"
    return "search_failed"          # no recorded status and no value: never read free text as "nothing matched"


def requirement_text(rule: dict, req=None) -> str:
    """Human-readable requirement for BLOCKED notes. Never includes a record id."""
    if req is not None and getattr(req, "text", None):
        return req.text
    if rule.get("needs"):
        return str(rule["needs"]).strip()
    if req is not None and getattr(req, "state", None):
        bits = [f"{k}={v}" for k, v in dict(req.state).items()]
        kind = getattr(req, "record_type", None) or rule.get("record_type") or "record"
        return f"a {kind} with " + ", ".join(bits) if bits else f"a {kind}"
    state = rule.get("state") or {}
    if state:
        kind = rule.get("record_type") or "record"
        bits = [f"{k}={v}" for k, v in state.items()]
        return f"a {kind} with " + ", ".join(bits)
    return rule.get("id") or "the required test data"


def rule_for_requirement(req, rules: list[dict]) -> dict | None:
    rid = getattr(req, "id", None) or (req.get("id") if isinstance(req, dict) else None)
    if not rid:
        return None
    return next((r for r in rules or [] if r.get("id") == rid), None)


def requirement_from_rule(rule: dict):
    from .models import DataRequirement
    state = dict(rule.get("state") or {})
    if rule.get("min_count") is not None and "min_parcels" not in state:
        state.setdefault("min_count", rule["min_count"])
    return DataRequirement(
        id=rule["id"],
        record_type=str(rule.get("record_type") or "record"),
        state=state,
        text=requirement_text(rule),
    )


def extract_data_requirements(case, rules: list[dict]) -> list:
    """Deterministic requirements from pack data_prep matchers on the case text."""
    return [requirement_from_rule(r) for r in matching_rules(case, rules)]


def merge_requirements(case, rules: list[dict]) -> list:
    """Planner-provided requirements plus any pack match the planner missed, in pack order then extras."""
    from .models import DataRequirement
    have: dict[str, object] = {}
    for req in list(getattr(case, "data_requirements", None) or []):
        if not isinstance(req, DataRequirement):
            req = DataRequirement.model_validate(req)
        have[req.id] = req
    merged = []
    seen = set()
    for rule in matching_rules(case, rules):
        req = have.get(rule["id"]) or requirement_from_rule(rule)
        if not req.text:
            req = req.model_copy(update={"text": requirement_text(rule, req)})
        merged.append(req)
        seen.add(req.id)
    for req in have.values():
        if req.id not in seen:
            merged.append(req)
    return merged


def fill_data_requirements(plan, pack) -> "object":
    """At plan time: stamp each case with structured data_requirements from the pack (and keep planner ones)."""
    cfg = getattr(pack, "config", None) or pack
    rules = (cfg.get("data_prep") if isinstance(cfg, dict) else None) or []
    plan = plan.model_copy(deep=True)
    for case in plan.cases:
        case.data_requirements = merge_requirements(case, rules)
    return plan


def create_refused(plan, case, rule: dict) -> str | None:
    """Hard limits on the create path. None = allowed. Never production; never M-Pesa unless the rule opts in."""
    env = (getattr(plan, "env", None) or "").lower()
    needs = requirement_text(rule)
    if env in _NO_PAY_ENVS:
        return (f"test data missing: {needs}: create is not allowed on {plan.env}")
    create = rule.get("create") or ""
    # a sentence that only forbids M-Pesa ("Never pay with M-Pesa") is not a request to use it
    asks = [x for x in re.split(r"(?<=[.;\n])\s+", create) if _MPESA.search(x) and not _NEGATED.search(x)]
    if asks and not rule.get("allow_mpesa"):
        return (f"test data could not be created: {needs}: this setup will not use M-Pesa")
    return None


def client_label(name: str | None, user: str | None) -> str | None:
    """CRM contact label for prep find/create text.

    The portal (or other client_login_app) account picked for THIS run is the only identity
    when set. Pack ``test_client`` names are ignored whenever a login/email is present so
    env-bound contact names never override the run account.
    """
    if user:
        return f"the client whose login / email is {user}"
    return name


def consumes(case, rule: dict) -> bool:
    """True when the case uses up the record (e.g. pays the order), so the next case needs a fresh one."""
    return any(re.search(k, _case_text(case), re.I) for k in rule.get("consumed_by", []))


def case_matches(case, cond: dict | None) -> bool:
    """A pack condition on the case text: {when: [regex...], unless: [regex...]}. No condition = False."""
    if not cond:
        return False
    text = _case_text(case)
    if any(re.search(k, text, re.I) for k in cond.get("unless", [])):
        return False
    return any(re.search(k, text, re.I) for k in cond.get("when", []))


def verify_text(case, v: dict) -> str:
    """The check's text with {condition} filled for this case from v['condition'] (then / else text)."""
    t = v["text"]
    c = v.get("condition") or {}
    if "{condition}" in t:
        part = c.get("then" if case_matches(case, c) else "else", "")
        t = t.replace("{condition}", part.replace("{space}", " "))
    return t


def _turn(tester, plan, state, rule, app, text, read_only, case_id):
    from .coordinator import brief_for
    from . import learned
    kind = "create" if case_id.endswith("-create") else "find"
    known = [l for l in learned.read(state.data.get("pack_root"), rule.get("area"), app, rule["id"])
             if f"{kind} test data {rule['id']}" in l]
    if known:   # the pack learned this on an earlier run: start from it, re-read the screen, and adapt if it moved
        text += ("\nThis worked before (learned, not yet confirmed; follow it but read each screen first):\n- "
                 + "\n- ".join(known[-2:]))
    pseudo = PlannedCase(id=case_id, title=f"data prep: {rule['id']}", area=rule.get("area"),
                         steps=[Step(text=text, app=app)], values_to_record=[rule["value"]])
    brief = brief_for(plan, pseudo, [0], state)
    brief["data_prep"] = True
    brief["max_tool_calls"] = PREP_MAX_ACTIONS            # creating an order is one long step; let it finish
    brief["actions_per_step"] = PREP_MAX_ACTIONS
    brief["read_only"] = read_only
    brief["values_to_record"] = [rule["value"]] + list(rule.get("extra_values", []))
    return tester(app, brief, state)



def ensure_data(plan, case, state, testers: dict, rules: list[dict]) -> CaseResult | None:
    """Find or create each data requirement, then verify it. None when all are ready.

    A remembered or ticket-named record is only a candidate: it is re-checked against
    the requirement and never edited into shape. If a requirement cannot be met, the
    case is BLOCKED (or NOT TESTED when the UI cannot produce the data) before the
    tester starts.
    """
    reqs = merge_requirements(case, rules)
    try:
        case.data_requirements = reqs
    except Exception:  # noqa: BLE001
        pass
    for req in reqs:
        rule = rule_for_requirement(req, rules)
        if rule is None:
            # A planner-named need with no pack rule cannot be found, created or checked by code, so it
            # must not block the case: record it and let the tester work with what the case says.
            state.checkpoint(f"data prep: no pack rule for planner requirement {getattr(req, 'id', '?')}; not checked by code")
            continue
        r = _ensure_one(plan, case, state, testers, rule, req=req)
        if r is not None:
            return r
    return None



_NONE = {"", "none", "no", "n/a", "na", "null", "not found", "nothing", "-"}


def _is_none(v) -> bool:
    return v is None or str(v).strip().strip("'\"").lower() in _NONE


def _num(v) -> float | None:
    m = re.search(r"-?\d[\d,]*(?:\.\d+)?", str(v or "").replace("\u2212", "-"))
    if not m:
        return None
    try:
        return float(m.group(0).replace(",", ""))
    except ValueError:
        return None


def _answer(v) -> str:
    """'yes', 'no' or 'unclear' for a <value>_ok answer."""
    t = str(v or "").strip().strip("'\"").lower()
    if re.match(r"yes\b", t):
        return "yes"
    if re.match(r"no\b", t):
        return "no"
    return "unclear"


def _call(tester, plan, state, rule, app, text, read_only, case_id, key):
    """One prep turn. Like a case turn, a dropped model server is waited for and the turn replayed,
    as long as nothing was changed yet."""
    from .coordinator import RunPaused
    from .reliability import is_retryable, wait_for_model
    outages = 0
    while True:
        mark = len(state.data.get("action_log", []))
        try:
            return _turn(tester, plan, state, rule, app, text, read_only, case_id)
        except RunPaused:
            raise
        except Exception as e:  # noqa: BLE001
            changed = [a for a in state.data.get("action_log", [])[mark:]
                       if a.get("approval") in ("approved", "pre_approved")]
            if is_retryable(e) and not changed and outages < 3:
                outages += 1
                state.checkpoint(f"data prep {key}: model server unreachable, waiting for it to come back")
                if wait_for_model():
                    continue
            raise


def _usable(rule, rec, used) -> bool:
    if _is_none(rec) or str(rec).strip() in {str(u) for u in used}:
        return False
    if rule.get("min_value") is not None:                   # e.g. a balance: negative or 0 is not enough
        n = _num(rec)
        return n is not None and n >= float(rule["min_value"])
    return True


CREATE_TRIES = 2

_CANNOT_PRODUCE = re.compile(
    r"(?i)cannot produce|can'?t produce|no way to add|not (?:possible|available) (?:in|on|through) the UI|"
    r"cannot be (?:created|produced|added) through the UI|NOT TESTED")


def case_would_modify(case, rule: dict) -> bool:
    """True when the case will change the prepared record (so a shared record must not be used)."""
    if consumes(case, rule) or rule.get("modifies"):
        return True
    return any(getattr(s, "changes_data", False) for s in (getattr(case, "steps", None) or []))


def cannot_produce_reason(sr, extra: str = "") -> str | None:
    blob = " ".join([
        str(getattr(sr, "notes", "") or "") if sr is not None else "",
        extra,
        str(((getattr(sr, "values", None) or {}).get("blocked") if sr is not None else "") or ""),
    ])
    if not _CANNOT_PRODUCE.search(blob):
        return None
    msg = re.sub(r"(?i)^\s*(BLOCKED|NOT TESTED)\s*:?\s*", "", (getattr(sr, "notes", "") if sr else "") or extra)
    return (msg or blob).strip()[:300]


def _keep_if(plan, case, state, rule, rec, record, why, store, key, blocked):
    """If the record itself is fine but the pack names a missing dependency, keep it and BLOCK."""
    keep = (rule.get("verify") or {}).get("keep_record_if") or {}
    if keep.get("reason") and re.search(keep["reason"], why or "", re.I) and (
            not keep.get("only_when_condition") or case_matches(case, rule["verify"].get("condition"))):
        store[key] = {"value": rec, "record": record, "consumed": False, "for": case.id,
                      "created_this_run": _is_this_run_record(state, rec, record, False)}
        state.save()
        return blocked(f"{rec} is fine but {keep.get('note', 'something else it needs is missing')} ({why})")
    return None


def _created_ids(state) -> set[str]:
    return {str(x) for x in (state.data.get("created_records") or []) if x}


def _remember_created(state, rec, record) -> None:
    ids = state.data.setdefault("created_records", [])
    for v in (rec, record):
        if v and not _is_none(v) and str(v) not in {str(x) for x in ids}:
            ids.append(str(v))


def _is_this_run_record(state, rec, record, flag: bool | None) -> bool:
    if flag:
        return True
    known = _created_ids(state)
    return str(rec) in known or (record is not None and str(record) in known)


def _candidate_pattern(rule: dict, state) -> str | None:
    if rule.get("candidate_pattern"):
        return rule["candidate_pattern"]
    cached = (state.data or {}).get("_candidate_pattern")
    if cached is not None:
        return cached or None
    root = (state.data or {}).get("pack_root")
    pattern = None
    if root:
        try:
            import yaml
            from pathlib import Path
            cfg = yaml.safe_load(Path(root).joinpath("pack.yaml").read_text()) or {}
            pattern = (cfg.get("record_candidates") or {}).get("pattern")
        except Exception:  # noqa: BLE001
            pattern = None
    state.data["_candidate_pattern"] = pattern or ""
    return pattern


def named_candidates(plan, case, rule: dict, state) -> list[str]:
    """Ids named in the plan, case steps or ticket text. Candidates only; may be empty."""
    found, seen = [], set()

    def add(raw):
        s = str(raw or "").strip()
        if not s or s.lower() in _NONE or s in seen:
            return
        if ":" in s and not s.startswith("http"):
            # step.record values look like "order:ORD-1"; take the id part when present
            tail = s.split(":", 1)[1].strip()
            if tail:
                s = tail
        seen.add(s)
        found.append(s)

    for s in getattr(case, "steps", None) or []:
        if getattr(s, "record", None):
            add(s.record)
    pat = _candidate_pattern(rule, state)
    blobs = [_case_text(case)]
    blobs.append(str((state.data or {}).get("task_text") or ""))
    for r in getattr(plan, "requirements", None) or []:
        if getattr(r, "kind", None) == "data" and getattr(r, "value", None):
            add(r.value)
            blobs.append(str(r.value))
    if pat:
        try:
            rx = re.compile(pat)
        except re.error:
            rx = None
        if rx:
            for blob in blobs:
                for m in rx.findall(str(blob)):
                    add(m if isinstance(m, str) else (m[0] if m else ""))
    return found


def _blocked_result(plan, case, state, rule, why: str, *, verdict: str = "BLOCKED", env: bool = False) -> CaseResult:
    needs = requirement_text(rule)
    if verdict == "NOT TESTED":
        note = f"NOT TESTED: {why}"
    elif env:
        note = f"environment: {why}"
    elif why.lower().startswith("test data missing") or why.lower().startswith("test data could not"):
        note = why
    else:
        note = f"test data missing: {needs}: {why}"
    state.checkpoint(f"data prep {rule.get('id')} for {case.id}: {note}")
    return CaseResult(case_id=case.id, verdict=verdict, expected=case.expected, note=note)


def _accept(state, case, rule, key, value, rec, record, created: bool, baseline: dict | None) -> None:
    store = state.data.setdefault("prep", {})
    entry = {"value": rec, "record": record, "consumed": False, "for": case.id,
             "created_this_run": bool(created), "baseline": baseline or {}}
    store[key] = entry
    if created:
        _remember_created(state, rec, record)
    state.values[value] = {"value": rec, "source": f"prep/{key}"}
    if record:
        state.values[f"{value}_record"] = {"value": record, "source": f"prep/{key}"}
    for n, v in (baseline or {}).items():
        state.values[f"{value}_baseline_{n}"] = {"value": v, "source": f"prep/{key}"}
    state.data.setdefault("prep_recipes_pending", {}).setdefault(case.id, []).append(key)
    _queue_recipe(state, rule, key, rule.get("app"), case)
    state.save()
    state.checkpoint(f"data prep {key}: using a prepared record for {case.id}"
                     + (" (created this run)" if created else " (shared, read-only)"))


def _harvest_baseline(rule: dict, values: dict | None) -> dict:
    names = list((rule.get("verify") or {}).get("baseline_values") or rule.get("baseline_values") or [])
    out = {}
    for n in names:
        if values and values.get(n) not in (None, ""):
            out[n] = values[n]
    return out


def _purge_prep_values(state, rule: dict) -> None:
    """Drop every run value a prep turn recorded for this rule (record numbers, find/ok/count answers,
    baselines). Only a verified record is put back, by _accept. This keeps a rejected or remembered
    number out of values_so_far, so a later case cannot reuse it unverified."""
    value = rule["value"]
    names = {value, f"{value}_record", f"{value}_find", f"{value}_ok", f"{value}_count"}
    names |= set((rule.get("verify") or {}).get("baseline_values") or rule.get("baseline_values") or [])
    names |= set(rule.get("extra_values") or [])
    for n in list(state.values):
        if n in names or n.startswith(f"{value}_baseline_"):
            state.values.pop(n, None)


def _ensure_one(plan, case, state, testers: dict, rule: dict, req=None) -> CaseResult | None:
    store = state.data.setdefault("prep", {})
    key, value = rule["id"], rule["value"]
    needs = requirement_text(rule, req)
    _purge_prep_values(state, rule)       # a previous case's number is a candidate to re-verify, never a value

    def blocked(why, *, verdict="BLOCKED", env=False):
        _purge_prep_values(state, rule)
        return _blocked_result(plan, case, state, rule, why, verdict=verdict, env=env)

    if rule.get("envs") and plan.env not in rule["envs"]:
        return blocked(rule.get("blocked_note") or f"this preparation is not possible on {plan.env}")
    clients = rule.get("test_client")
    name = clients.get(plan.env) if isinstance(clients, dict) else clients
    app = rule.get("app")
    login_app = rule.get("client_login_app")
    user = next((r.value for r in getattr(plan, "requirements", []) or []
                 if r.value and (r.key.startswith(f"account.{login_app}.") if login_app
                                 else r.key.startswith("account.") and not r.key.startswith(f"account.{app}."))), None)
    if not (name or user):
        return blocked("no test user picked and no test client set for this environment; "
                       "the agent will not create orders for an unconfirmed account")
    client = client_label(name, user)
    for k in ("find", "create"):
        if rule.get(k):
            rule = {**rule, k: rule[k].replace("{client}", client or "")}
    tester = testers.get(app) if app else None
    if tester is None:
        return blocked(f"no tester for {app}" if app else "this prep rule names no app")
    rejected = state.data.setdefault("prep_rejected", {}).setdefault(key, [])
    used = ([s["value"] for s in store.values() if s.get("consumed")] + [r["value"] for r in rejected]
            + list(rule.get("never_use", [])))
    skip = ", ".join(f"{r['value']} ({r['why'][:80]})" for r in rejected)
    skip = ", ".join(x for x in [", ".join(str(u) for u in used if u not in [r["value"] for r in rejected]), skip] if x)

    def rec_of(sr):
        return sr.values.get(value), sr.values.get(f"{value}_record")

    modifies = case_would_modify(case, rule)

    # Candidates only: a cached record, or an id named in the ticket/plan. Re-verify;
    # never edit a mismatch; never modify a record this run did not create.
    candidates = []
    have = store.get(key)
    if have and not have.get("consumed") and _usable(rule, have.get("value"), used):
        candidates.append((have.get("value"), have.get("record"),
                           _is_this_run_record(state, have.get("value"), have.get("record"),
                                               have.get("created_this_run"))))
    for cid in named_candidates(plan, case, rule, state):
        if cid in {str(c[0]) for c in candidates}:
            continue
        if cid in {str(u) for u in used}:
            continue
        candidates.append((cid, None, _is_this_run_record(state, cid, None, None)))

    rec = record = None
    created = False
    baseline = {}
    if rule.get("verify"):
        for cand, cand_rec, ours in candidates:
            verdict, why, vvals = _verify(plan, case, state, testers, rule, cand, cand_rec, key)
            if verdict == "yes":
                if modifies and not ours:
                    state.checkpoint(f"data prep {key}: a named or remembered record matches but is shared; "
                                     "this case would change it, so it is left alone")
                    continue
                rec, record, created = cand, cand_rec, ours
                baseline = _harvest_baseline(rule, vvals)
                break
            if verdict == "error" and cannot_produce_reason(None, why):
                return blocked(cannot_produce_reason(None, why), verdict="NOT TESTED")
            kept = _keep_if(plan, case, state, rule, cand, cand_rec, why, store, key, blocked)
            if kept is not None:
                return kept
            rejected.append({"value": cand, "why": why or verdict or "does not match the requirement"})
            used.append(cand)
            _purge_prep_values(state, rule)
            state.checkpoint(f"data prep {key}: a named or remembered record did not match; "
                             "it will not be edited; moving on to find or create")
    elif candidates and not rule.get("verify"):
        # No verify means we cannot confirm the required state; do not trust the cache.
        state.checkpoint(f"data prep {key}: remembered record not reused without a verify step")

    hint = rule.get("record_hint") or "the record's id from the page URL"
    if rec is None and rule.get("find"):
        find = (f"FIND ONLY. This turn is read-only: open lists and records and read them; change nothing.\n"
                f"{rule['find']}\nDo not use: {skip or 'none'}.\n"
                f"Only an exact fit counts. Never edit, fix, re-status or add to a record to make it fit; a "
                f"near-fit or a wrong type is a 'none'. "
                f"If one fits exactly, record_value('{value}', '<its number exactly as shown>') and "
                f"record_value('{value}_record', '<{hint}>'), and record_value('{value}_find', 'found'), then finish. "
                f"If the list or search opened and returned zero matches, record_value('{value}', 'none') and "
                f"record_value('{value}_find', 'not_found'), then finish. "
                f"If the search failed (an error, an empty or blank page, a login screen), "
                f"record_value('{value}', 'search_failed: <what you saw>') and "
                f"record_value('{value}_find', 'search_failed: <what you saw>'), then finish. Do not create in this turn. "
                f"A number named in the ticket or remembered from another case is only a candidate: search the list "
                f"and re-read it. Do not only consider one remembered record. "
                f"Use the list's search, filters and sorting; open a candidate to check it.")
        sr = None
        try:
            sr = _call(tester, plan, state, rule, app, find, True, f"PREP-{key}-find", key)
        except Exception as e:  # noqa: BLE001
            from .logsetup import short_error
            return blocked("search failed: " + short_error(e, f"data prep {key} find"), env=True)
        outcome = classify_find(sr, value)
        if outcome == "search_failed":
            why = str((sr.values or {}).get(f"{value}_find") or (sr.values or {}).get(value) or sr.notes
                      or "the search failed").strip()
            return blocked("search failed: " + re.sub(r"(?i)^search[ _-]*failed:?\s*", "", why), env=True)
        if outcome == "found":
            rec, record = rec_of(sr)
            if not _usable(rule, rec, used):
                rec = record = None
                _purge_prep_values(state, rule)
            elif modifies and not _is_this_run_record(state, rec, record, False):
                state.checkpoint(f"data prep {key}: found a shared record; this case would change it, so it is left alone")
                rec = record = None
                _purge_prep_values(state, rule)
            elif rule.get("verify"):
                verdict, why, vvals = _verify(plan, case, state, testers, rule, rec, record, key)
                if verdict == "yes":
                    baseline = _harvest_baseline(rule, vvals)
                    created = _is_this_run_record(state, rec, record, False)
                else:
                    if cannot_produce_reason(None, why):
                        return blocked(cannot_produce_reason(None, why), verdict="NOT TESTED")
                    kept = _keep_if(plan, case, state, rule, rec, record, why, store, key, blocked)
                    if kept is not None:
                        return kept
                    rejected.append({"value": rec, "why": why or verdict})
                    used.append(rec)
                    rec = record = None
                    _purge_prep_values(state, rule)
            else:
                created = _is_this_run_record(state, rec, record, False)
        # not_found -> create below

    if rec is not None:
        _accept(state, case, rule, key, value, rec, record, created, baseline)
        return None

    refused = create_refused(plan, case, rule)
    if refused:
        return blocked(refused)
    if not rule.get("create"):
        return blocked(f"test data missing: {needs}: nothing fits and this rule has no create step")

    last_why = ""
    for attempt in range(CREATE_TRIES):
        env_parts = _create_parts_for_env(plan, rule, [{"text": rule["create"]}], case=case, state=state)
        if isinstance(env_parts, str):
            return blocked(env_parts)
        create = (
            f"CREATE as a separate setup step, through the normal flows only, in a fresh context.\n"
            f"{rule['create']}\nDo not reuse: {skip or 'none'}.\n"
            f"Never edit an existing record (including a wrong-type or shared record) to make it fit, "
            f"and never change the database directly. "
            f"If a card payment is required, use only the Stripe test card from the Payments facts "
            f"(4242), never a real card, and never M-Pesa. Never do this on production. "
            f"It is done only when you read the record back and it matches the requirement ({needs}). "
            f"If the UI has no way to produce this data (for example no way to add a package for that "
            f"order type), finish with notes starting 'NOT TESTED:' and the reason; do not force it.\n"
            f"When it matches, record_value('{value}', '<the new number, exactly as shown>') and "
            f"record_value('{value}_record', '<{hint}>'), then finish. "
            f"If you cannot finish it, call finish with notes starting 'BLOCKED:' or 'NOT TESTED:'."
        )
        try:
            # Fresh tester call: a new setup turn, not the case's context.
            sr = _call(tester, plan, state, rule, app, create, False, f"PREP-{key}-create", key)
        except Exception as e:  # noqa: BLE001
            from .logsetup import short_error
            last_why = short_error(e, f"data prep {key} create")
            continue
        reason = cannot_produce_reason(sr)
        if reason:
            return blocked(reason, verdict="NOT TESTED")
        rec, record = rec_of(sr)
        if not _usable(rule, rec, used):
            why = (sr.notes or "").strip()
            why = why[8:].strip() if why.upper().startswith("BLOCKED:") else why
            last_why = why or f"creating a record did not give a usable {value}"
            rec = record = None
            continue
        if rule.get("verify"):
            verdict, why, vvals = _verify(plan, case, state, testers, rule, rec, record, key)
            if verdict == "yes":
                baseline = _harvest_baseline(rule, vvals)
                _remember_created(state, rec, record)
                _accept(state, case, rule, key, value, rec, record, True, baseline)
                return None
            if cannot_produce_reason(None, why):
                return blocked(cannot_produce_reason(None, why), verdict="NOT TESTED")
            kept = _keep_if(plan, case, state, rule, rec, record, why, store, key, blocked)
            if kept is not None:
                return kept
            last_why = why or verdict
            rejected.append({"value": rec, "why": last_why})
            used.append(rec)
            rec = record = None
            _purge_prep_values(state, rule)
            continue
        _remember_created(state, rec, record)
        _accept(state, case, rule, key, value, rec, record, True, baseline)
        return None
    return blocked(f"test data could not be created: {needs}"
                   + (f" ({last_why})" if last_why else f" after {CREATE_TRIES} tries"))


def _queue_recipe(state, rule, key, app, case) -> None:
    """Remember enough to write a create recipe later, only if the case passes. No write yet."""
    pending = state.data.setdefault("prep_recipes_pending", {})
    pending.setdefault(getattr(case, "id", "") or "_", [])
    # keys already appended in _accept; keep a side map of how to write them
    meta = state.data.setdefault("prep_recipe_meta", {})
    meta[key] = {"area": rule.get("area"), "app": app, "what": f"create test data {key}"}


def _learn(state, rule, key, app) -> None:
    """Deprecated immediate write. Recipes are queued and committed only after a passing case."""
    return None


def commit_prep_recipes(state, case, result=None) -> None:
    """Write create recipes to learned.md only after the case PASSES. Ids are placeholders."""
    from . import learned
    verdict = (getattr(result, "verdict", None) or "").upper()
    pending = (state.data.get("prep_recipes_pending") or {}).pop(getattr(case, "id", ""), [])
    if verdict != "PASS" or not pending:
        return
    meta = state.data.get("prep_recipe_meta") or {}
    log = state.data.get("action_log", [])
    for key in pending:
        info = meta.get(key) or {}
        app = info.get("app")
        what = info.get("what") or f"create test data {key}"
        area = info.get("area")
        acts = [a for a in log if a.get("case_id") == f"PREP-{key}-create"]
        if acts and app and learned.record_recipe(state.data.get("pack_root"), area, app, what, acts):
            state.checkpoint(f"data prep {key}: saved the create recipe after the case passed (ids as placeholders)")


def _verify(plan, case, state, testers, rule, rec, record, key) -> tuple[str, str, dict]:
    """Ask the check app whether the record is usable. ('yes'|'no'|'unclear'|'error', reason, values).
    An answer that is not a plain yes / no is asked once more. min_count is enforced in code."""
    v, value = rule["verify"], rule["value"]
    check_app = v.get("app") or rule.get("app")
    vt = testers.get(check_app)
    if vt is None:
        return "error", "no tester for the verify app", {}
    names = list(v.get("baseline_values") or rule.get("baseline_values") or [])
    extra = ""
    if names:
        extra = (" Also record the starting numbers, before any change, with record_value using these "
                 "names: " + ", ".join(names) + ".")
    min_count = v.get("min_count") if v.get("min_count") is not None else rule.get("min_count")
    if min_count is not None:
        extra += (f" Record the matching row or parcel count as record_value('{value}_count', '<number>').")
    text = (verify_text(case, v).replace("{value}", str(rec)).replace("{record}", str(record or "unknown")) +
            extra +
            f"\nIf it is usable, record_value('{value}_ok', 'yes'); otherwise record_value('{value}_ok', 'no: <why>'). "
            f"Record exactly 'yes' or 'no: <why>' as {value}_ok, never a number or amount from the page. "
            f"If the type, status, parcel or package count, or received state does not match, answer no and "
            f"say which part differs; do not edit the record to make it fit.")
    vr = None
    raw = ""
    for n in range(2):
        try:
            vr = _call(vt, plan, state, rule, check_app, text, True, f"PREP-{key}-check", key)
        except Exception as e:  # noqa: BLE001
            from .logsetup import short_error
            return "error", short_error(e, f"data prep {key} check"), {}
        raw = vr.values.get(f"{value}_ok", "")
        a = _answer(raw)
        if a != "unclear":
            why = re.sub(r"^\s*no\b[:\s-]*", "", str(raw), flags=re.I).strip()
            if a == "yes" and min_count is not None:
                count = _num(vr.values.get(f"{value}_count"))
                if count is None or count < float(min_count):
                    return ("no",
                            f"test data missing: need at least {min_count} matching rows "
                            f"(found {int(count) if count is not None else 'none'})",
                            vr.values)
            return a, why, vr.values
        text += (f"\nYour last answer was {str(raw)[:60]!r}, which is not a yes or no. Answer only "
                 f"record_value('{value}_ok', 'yes') or record_value('{value}_ok', 'no: <why>').")
    return "unclear", f"the check gave no yes/no answer ({str(raw)[:60] or (vr.notes or '')[:120] or 'nothing'})", (vr.values if vr else {})


def after_case(case, state, rules: list[dict], result=None) -> None:
    for rule in matching_rules(case, rules):
        if consumes(case, rule) and rule["id"] in state.data.get("prep", {}):
            state.data["prep"][rule["id"]]["consumed"] = True
            state.save()
    commit_prep_recipes(state, case, result)
