"""`core/routes.toml`: the model panel and the task table, checked before anyone uses them."""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any

from open_centaur.paths import get_repo_root

SUPPORTED_RUNTIMES = ("tern", "t3")
# Subscriptions billed per use: always offered last. Whether to ask first is up to `confirm_spend` alone.
PREPAID = ("opencode",)
T3_ROLES = frozenset({"implementation", "research", "review", "design", "test", "general"})


def load_routes(repo_root: Path | None = None) -> dict[str, Any]:
    """Load and validate `core/routes.toml`."""
    r_root = (repo_root or get_repo_root()).resolve()
    path = r_root / "core" / "routes.toml"
    if not path.is_file():
        raise FileNotFoundError(f"Missing routing registry: {path}")
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    validate_routes(data)
    return data


def parse_ref(ref: str) -> tuple[str, str]:
    if ":" not in ref:
        raise ValueError(f"Invalid route entry {ref!r}; expected SLOT:effort")
    slot, effort = ref.split(":", 1)
    return slot.strip(), effort.strip()


def overflow(data: dict[str, Any]) -> dict[str, Any]:
    """`[overflow]` with its defaults. tern-orchestrator's `panel.load_overflow` must read it the same way."""
    raw = data.get("overflow") or {}
    return {
        # Only an empty list turns what is prepaid on, so a list that names something else doesn't.
        "off": tuple(dict.fromkeys([*(str(x).lower() for x in off), *PREPAID])) if (off := raw.get("off", PREPAID)) else (),
        "stencil_week_max": float(raw.get("stencil_week_max", 50)),
        "confirm_spend": tuple(str(x).lower() for x in raw.get("confirm_spend", PREPAID)),
    }


def approvals(data: dict[str, Any], sid: str, effort: str, subscription: str | None) -> list[str]:
    """The `delegate_spawn` flags that need the owner's yes for this slot, effort and subscription.

    The effort rule is the slot's, so it is the same on the omp pass and on OpenCode.
    """
    needs = []
    if effort in (data["slots"][sid].get("confirm_efforts") or ()):
        needs.append("confirm_effort")
    if subscription and subscription.lower() in overflow(data)["confirm_spend"]:
        needs.append("confirm_spend")
    return needs


def subscription_for(provider: str, model: str | None = None) -> str:
    """The subscription bucket implied by `(provider, model)`."""
    prov = provider.strip().lower()
    if prov == "omp" and model:
        low = model.strip().lower()
        if low.startswith("stencil/"):
            return "stencil"
        if low.startswith("opencode"):  # opencode-zen/, opencode-go/, opencode/
            return "opencode"
        if low.startswith("llama.cpp/"):
            return "glimmer"
    return prov


def _is_retired(model: str, retired: set[str]) -> bool:
    low = model.lower()
    return low in retired or low.rsplit("/", 1)[-1] in retired


def validate_routes(data: dict[str, Any]) -> None:
    """Ensure slots, efforts, tasks, runtime bindings, fallbacks, and retired-model bans are consistent."""
    slots = data.get("slots") or {}
    tasks = data.get("tasks") or {}
    retired = {str(m).lower() for m in data.get("retired") or ()}
    if not slots or not tasks:
        raise ValueError("routes.toml must define non-empty [slots] and [tasks]")

    for scope, limits in (("[quota]", data.get("quota") or {}), *((f"Task {t!r}", s) for t, s in tasks.items())):
        for key in ("session_max", "week_max"):
            if key in limits and not (isinstance(limits[key], (int, float)) and 0 < limits[key] <= 100):
                raise ValueError(f"{scope} {key} must be a percentage from 1 to 100")

    spill = data.get("overflow", {})
    if not isinstance(spill, dict):
        raise ValueError("[overflow] must be a table")
    cap = spill.get("stencil_week_max", 50)
    if isinstance(cap, bool) or not isinstance(cap, (int, float)) or not 0 < cap <= 100:
        raise ValueError("[overflow] stencil_week_max must be a percentage from 1 to 100")
    for key in ("confirm_spend", "off"):
        names = spill.get(key, [])
        if not isinstance(names, list) or not all(isinstance(x, str) and x.strip() for x in names):
            raise ValueError(f"[overflow] {key} must be a list of subscriptions")
    known = {str(fb.get("subscription")).lower() for s in slots.values() for fb in s.get("fallbacks") or () if isinstance(fb, dict)}
    if unknown := [x for x in spill.get("off", []) if x.lower() not in known | set(PREPAID)]:
        raise ValueError(f"[overflow] off names unknown subscriptions: {', '.join(unknown)}")

    for name, spec in data.get("wrappers", {}).items():
        efforts = spec.get("efforts")
        if not isinstance(efforts, list) or not efforts or not all(isinstance(e, str) for e in efforts):
            raise ValueError(f"[wrappers.{name}] efforts must be a non-empty list of strings")

    for section in ("handoff", "tab_renamer"):
        if section not in data:
            continue
        handoff = data[section]
        if not isinstance(handoff, dict):
            raise ValueError(f"[{section}] must be a table")
        order = handoff.get("order")
        if not isinstance(order, list) or not order or not all(isinstance(x, str) and x.strip() for x in order):
            raise ValueError(f"[{section}] order must be a non-empty list of strings")
        if section == "tab_renamer" and set(order) - {"subscriptions", "glimmer"}:
            raise ValueError("[tab_renamer] only supports subscriptions and glimmer")
        if "subscription_slots" in handoff:
            names = handoff["subscription_slots"]
            if not isinstance(names, list) or not names or any(
                not isinstance(name, str) or name not in slots for name in names
            ):
                raise ValueError(f"[{section}] subscription_slots must list known slots")
        for key in ("glimmer_model", "glimmer_effort"):
            if key in handoff and (not isinstance(handoff[key], str) or not handoff[key].strip()):
                raise ValueError(f"[{section}] {key} must be a non-empty string")

    t3_slots: list[str] = []
    for sid, spec in slots.items():
        model = str(spec.get("model", "")).strip()
        if not model:
            raise ValueError(f"Slot {sid!r} missing model")
        if _is_retired(model, retired):
            raise ValueError(f"Slot {sid!r} references retired model {model!r}")
        efforts = list(spec.get("efforts") or ())
        if not efforts:
            raise ValueError(f"Slot {sid!r} missing efforts list")
        default_eff = spec.get("default_effort")
        if default_eff and default_eff not in efforts:
            raise ValueError(f"Slot {sid!r} default_effort {default_eff!r} not in {efforts}")

        fallbacks = spec.get("fallbacks")
        if fallbacks is not None:
            if not isinstance(fallbacks, list):
                raise ValueError(f"Slot {sid!r} fallbacks must be a list")
            for idx, fb in enumerate(fallbacks):
                if not isinstance(fb, dict):
                    raise ValueError(f"Slot {sid!r} fallback #{idx + 1} must be a table")
                for field in ("provider", "subscription", "model"):
                    if not str(fb.get(field, "")).strip():
                        raise ValueError(f"Slot {sid!r} fallback #{idx + 1} missing {field}")
                fb_prov = str(fb["provider"]).strip()
                fb_sub = str(fb["subscription"]).strip()
                fb_model = str(fb["model"]).strip()
                if _is_retired(fb_model, retired):
                    raise ValueError(f"Slot {sid!r} fallback #{idx + 1} references retired model {fb_model!r}")
                implied = subscription_for(fb_prov, fb_model)
                if implied != fb_sub.lower():
                    raise ValueError(
                        f"Slot {sid!r} fallback #{idx + 1} subscription {fb_sub!r} does not match "
                        f"{fb_prov}/{fb_model} (expected {implied!r})"
                    )

        t3_spec = spec.get("t3")
        if t3_spec is not None:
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
        if tspec.get("direct"):
            continue
        refs = list(tspec.get("chain") or ()) + list(tspec.get("parallel") or ())
        if tspec.get("synthesizer"):
            refs.append(tspec["synthesizer"])
        if not refs:
            raise ValueError(f"Task {tid!r} must define chain, parallel, or direct=true")
        for ref in refs:
            sid, effort = parse_ref(ref)
            if sid not in slots:
                raise ValueError(f"Task {tid!r} references unknown slot {sid!r}")
            allowed = set(slots[sid].get("efforts") or ())
            if effort not in allowed:
                raise ValueError(f"Task {tid!r} uses unsupported effort {effort!r} for slot {sid!r} ({sorted(allowed)})")


def panel(data: dict[str, Any]) -> dict[str, Any]:
    """The Tern-side panel as plain JSON, for tools that can't parse TOML."""
    models: dict[str, list[str]] = {}
    for spec in data["slots"].values():
        models.setdefault(str(spec["provider"]), []).append(str(spec["model"]))
        for fb in spec.get("fallbacks") or ():
            models.setdefault(str(fb["provider"]), []).append(str(fb["model"]))
    return {
        "models": {k: list(dict.fromkeys(v)) for k, v in models.items()},
        "slots": {sid: f"{s['provider']}/{s['model']}" for sid, s in data["slots"].items()},
        "routes": {tid: list(t["chain"]) for tid, t in data["tasks"].items() if t.get("chain")},
    }
