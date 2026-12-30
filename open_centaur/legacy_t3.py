"""Frozen route translation for old scripts. Only loaded on explicit use or with a pre-retirement registry."""

from typing import Any

from open_centaur.routes import _is_retired

# Reuse the live panel's model ids. Only the old wire protocol differs.
_PROTOCOL = {
    "agy": ("antigravity", "thought_level"),
    "claude": ("claudeAgent", "effort"),
    "codex": ("codex", "reasoningEffort"),
}
ROLES = {
    "scan": "research", "plan": "design", "debate": "design",
    "build": "implementation", "complex": "implementation",
    "eyecheck": "review", "judge_static": "review", "judge_test": "review", "verdict": "review",
}
T3_ROLES = frozenset({"implementation", "research", "review", "design", "test", "general"})


def validate(slots: dict, tasks: dict, retired: set[str]) -> None:
    """Still reject malformed or retired bindings in an older registry."""
    t3_slots = []
    for sid, spec in slots.items():
        t3_spec = spec.get("t3")
        if "t3" in spec:
            t3_slots.append(sid)
            if not isinstance(t3_spec, dict):
                raise ValueError(f"Slot {sid!r} t3 binding must be a table")
            for field in ("provider", "model", "effort_key"):
                if not str(t3_spec.get(field, "")).strip():
                    raise ValueError(f"Slot {sid!r} t3 binding missing {field}")
            if "service_tier_key" in t3_spec and not str(t3_spec["service_tier_key"]).strip():
                raise ValueError(f"Slot {sid!r} t3 binding has empty service_tier_key")
            t3_model = str(t3_spec["model"]).strip()
            if _is_retired(t3_model, retired):
                raise ValueError(f"Slot {sid!r} t3 binding references retired model {t3_model!r}")

    if t3_slots and len(t3_slots) != len(slots):
        missing = [sid for sid in slots if sid not in t3_slots]
        raise ValueError(f"Incomplete t3 protocol bindings; missing [slots.<id>.t3] for: {', '.join(missing)}")

    for tid, tspec in tasks.items():
        t3_role = tspec.get("t3_role")
        if t3_role is not None and t3_role not in T3_ROLES:
            raise ValueError(f"Task {tid!r} has invalid t3_role {t3_role!r}; expected one of {sorted(T3_ROLES)}")


def binding(sid: str, spec: dict) -> tuple[str, str, dict]:
    if "t3" in spec:
        old = spec["t3"]
        return str(old["provider"]), str(old["model"]), old
    if spec["provider"] not in _PROTOCOL:
        raise ValueError(f"Slot {sid!r} has no legacy protocol binding")
    provider, key = _PROTOCOL[spec["provider"]]
    return provider, str(spec["model"]), {"effort_key": key}


def dispatch(sid: str, spec: dict, effort: str, tspec: dict) -> dict[str, Any]:
    provider, model, t3 = binding(sid, spec)
    options: dict[str, Any] = {str(t3["effort_key"]): effort}
    if spec.get("service_tier"):
        tier_key = str(t3.get("service_tier_key") or "serviceTier")
        options[tier_key] = spec["service_tier"]
    out: dict[str, Any] = {
        "runtime": "t3",
        "slot": sid,
        "provider": provider,
        "family": spec["family"],
        "model": model,
        "effort": effort,
        # T3 has no read-only mode: "read" is an instruction for the brief, not a sandbox.
        "access": tspec.get("access", "read"),
        "isolation": "worktree" if tspec.get("worktree") else "shared",
        "target": {
            "providerInstanceId": provider,
            "model": model,
            "options": options,
        },
    }
    if tspec.get("t3_role"):
        out["role"] = tspec["t3_role"]
    return out


def format_dispatch(d: dict[str, Any]) -> str:
    opts = ", ".join(f"{k}={v}" for k, v in d["target"]["options"].items())
    role = f", role={d['role']}" if d.get("role") else ""
    return f"{d['provider']}/{d['model']} ({opts}, access={d['access']}, isolation={d['isolation']}{role})"
