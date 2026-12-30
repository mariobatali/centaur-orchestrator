"""The model panel, read from core/routes.toml so model IDs live in one place.

If that file is missing or broken, delegates still start: Claude falls back to the CLI's own
`opus` alias, and Codex, agy, and omp to whatever model their CLI defaults to.
"""

from __future__ import annotations

import os
import tomllib
from pathlib import Path
from typing import Any

# The slot each provider uses when a delegate names no model.
DEFAULT_SLOTS = {"claude": "opus", "codex": "astra", "agy": "helium", "omp": "helium"}
FALLBACK_MODELS = {"claude": "opus"}
FALLBACK_CONFIRM_EFFORTS = {"claude": ("xhigh", "max"), "codex": ("xhigh", "max", "ultra")}
DEFAULT_HANDOFF: dict[str, Any] = {
    "order": ("subscriptions", "glimmer", "stencil"),
    "subscription_slots": ("helium", "astra", "sonnet"),
    "glimmer_model": "llama.cpp/muse-glimmer-30b",
    "glimmer_effort": "medium",
}
# Billed per use, so always reported as costing money. Whether to ask first is up to `confirm_spend`
# alone. The same as in open_centaur/routes.py.
PREPAID = ("opencode",)
DEFAULT_WRAPPER_EFFORTS = {"omp": ("minimal", "low", "medium", "high", "xhigh", "max")}
# Used when the registry can't be read, so it errs towards not spending.
DEFAULT_OVERFLOW: dict[str, Any] = {"off": PREPAID, "stencil_week_max": 50.0, "confirm_spend": PREPAID}


def main_checkout(root: Path) -> tuple[Path, ...]:
    """The folders above the main checkout, when `root` is a linked worktree of it."""
    try:
        text = (root / ".git").read_text(encoding="utf-8")
    except OSError:  # a folder (this is the main checkout) or no git at all
        return ()
    if not text.startswith("gitdir:"):
        return ()
    # <main>/.git/worktrees/<name>, which git may write relative to the worktree.
    git_dir = (root / text.removeprefix("gitdir:").strip()).resolve()
    return tuple(git_dir.parents)


def _main_repo(root: Path) -> Path | None:
    """The main checkout `root` is a linked worktree of. None for a submodule, whose `.git` is a file too."""
    parents = main_checkout(root)
    if len(parents) >= 3 and parents[0].name == "worktrees" and parents[1].name == ".git":
        return parents[2]
    return None


def workspace_root(project_root: Path) -> Path:
    """Folder beside the repo for `.tern_worktrees` and `.tern_handoffs`.

    When nested inside `centaur-orchestrator/tern-orchestrator/`, step above the outer repo
    so neither folder lands inside git; standalone checkouts use `project_root.parent`.
    A linked worktree counts as its main checkout, or its delegates would nest
    `.tern_worktrees` inside `.tern_worktrees`.
    """
    parent = (_main_repo(project_root) or project_root).parent
    if outer := _main_repo(parent):
        return outer.parent
    if (parent / "core" / "routes.toml").is_file():
        return parent.parent
    return parent


def routes_path() -> Path | None:
    override = os.environ.get("CENTAUR_ROUTES")
    if override:
        return Path(override)
    here = Path(__file__).resolve()
    extra: list[Path] = []
    for idx in (2, 3):
        if len(here.parents) > idx:
            extra.extend(main_checkout(here.parents[idx]))
    # Nested in this repo (`<repo>/core/routes.toml`), or beside a sibling checkout of it, under either name.
    for folder in (*here.parents, *extra):
        for rel in (("core", "routes.toml"), ("centaur-orchestrator", "core", "routes.toml"), ("open_centaur", "core", "routes.toml")):
            candidate = folder.joinpath(*rel)
            if candidate.is_file():
                return candidate
    return None


def _load_doc(path: Path | None = None) -> dict[str, Any]:
    path = path or routes_path()
    if path is None:
        return {}
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def load_slots(path: Path | None = None) -> dict[str, dict[str, str]]:
    """{slot: {"provider", "model", "family"}}, or {} when the registry can't be read."""
    try:
        slots = _load_doc(path)["slots"]
        return {
            str(name): {"provider": str(s["provider"]), "model": str(s["model"]), "family": str(s.get("family") or "")}
            for name, s in slots.items()
        }
    except (KeyError, TypeError, AttributeError):
        return {}


def load_fallbacks(path: Path | None = None) -> dict[str, tuple[dict[str, str], ...]]:
    """{slot: ({"provider", "subscription", "model"}, ...)} for subscription overflow."""
    try:
        slots = _load_doc(path)["slots"]
        out: dict[str, tuple[dict[str, str], ...]] = {}
        for name, spec in slots.items():
            raw = spec.get("fallbacks") or ()
            items = tuple(
                {
                    "provider": str(fb["provider"]),
                    "subscription": str(fb["subscription"]),
                    "model": str(fb["model"]),
                }
                for fb in raw
                if isinstance(fb, dict) and fb.get("provider") and fb.get("subscription") and fb.get("model")
            )
            if items:
                out[str(name)] = items
        return out
    except (KeyError, TypeError, AttributeError):
        return {}


def load_review(path: Path | None = None) -> dict[str, int]:
    raw = _load_doc(path).get("review")
    limits = {"before_asking": 3, "quiet_hours": 12}
    if isinstance(raw, dict):
        for key in limits:
            if type(raw.get(key)) is int and raw[key] > 0:
                limits[key] = raw[key]
    return limits


def load_handoff(path: Path | None = None) -> dict[str, Any]:
    """Handoff writer order and local Glimmer fallback settings."""
    return _writer_config(_load_doc(path).get("handoff"), DEFAULT_HANDOFF)


def load_tab_renamer(path: Path | None = None) -> dict[str, Any]:
    defaults = {**load_handoff(path), "order": ("subscriptions", "glimmer"), "glimmer_effort": "high"}
    return _writer_config(_load_doc(path).get("tab_renamer"), defaults)


def _writer_config(raw: Any, defaults: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return dict(defaults)
    order = raw.get("order")
    parsed_order = (
        tuple(str(x).strip() for x in order if isinstance(x, str) and x.strip())
        if isinstance(order, list)
        else ()
    )
    slots = raw.get("subscription_slots")
    return {
        "order": parsed_order or defaults["order"],
        "subscription_slots": tuple(str(x) for x in slots)
        if isinstance(slots, list)
        else defaults["subscription_slots"],
        "glimmer_model": str(raw.get("glimmer_model") or defaults["glimmer_model"]),
        "glimmer_effort": str(raw.get("glimmer_effort") or defaults["glimmer_effort"]),
    }


def load_overflow(path: Path | None = None) -> dict[str, Any]:
    """What is switched off, how much of the omp pass helpers may use, and what the owner must approve first."""
    raw = _load_doc(path).get("overflow")
    raw = raw if isinstance(raw, dict) else {}
    cap = raw.get("stencil_week_max")
    ask, off = raw.get("confirm_spend"), raw.get("off")
    named = [str(x).lower() for x in off] if isinstance(off, list) else []
    return {
        # Only an empty list turns what is prepaid on, so a list that names something else doesn't.
        "off": () if off == [] else tuple(dict.fromkeys([*named, *PREPAID])),
        "stencil_week_max": float(cap)
        if isinstance(cap, (int, float)) and not isinstance(cap, bool)
        else DEFAULT_OVERFLOW["stencil_week_max"],
        "confirm_spend": tuple(str(x).lower() for x in ask)
        if isinstance(ask, list)
        else DEFAULT_OVERFLOW["confirm_spend"],
    }


def load_confirm_efforts(path: Path | None = None) -> dict[str, tuple[str, ...]]:
    """{provider: efforts the owner must approve first}, or the fallback when the registry can't be read."""
    doc = _load_doc(path)
    if not doc:
        return dict(FALLBACK_CONFIRM_EFFORTS)
    found: dict[str, tuple[str, ...]] = {}
    try:
        for slot in doc["slots"].values():
            efforts = slot.get("confirm_efforts", [])
            if not isinstance(efforts, list):
                raise TypeError("confirm_efforts must be a list")
            name = str(slot["provider"])
            found[name] = tuple(dict.fromkeys([*found.get(name, ()), *map(str, efforts)]))
    except (KeyError, TypeError, AttributeError):
        return dict(FALLBACK_CONFIRM_EFFORTS)
    return {name: efforts for name, efforts in found.items() if efforts}


def load_slot_efforts(path: Path | None = None) -> dict[str, tuple[str, ...]]:
    """{slot: efforts the owner must approve first}, whichever subscription the slot runs on."""
    slots = _load_doc(path).get("slots")
    found: dict[str, tuple[str, ...]] = {}
    for name, slot in slots.items() if isinstance(slots, dict) else ():
        efforts = slot.get("confirm_efforts", []) if isinstance(slot, dict) else None
        if not isinstance(efforts, list):
            return {}  # `needs_effort_approval` then goes by provider
        found[str(name)] = tuple(map(str, efforts))
    return found


def load_wrapper_efforts(path: Path | None = None) -> dict[str, tuple[str, ...]]:
    """{CLI: the efforts it takes for any model it wraps}, which `cent-orc route` goes by too."""
    try:
        found = {str(k): tuple(map(str, v["efforts"])) for k, v in _load_doc(path)["wrappers"].items()}
    except (KeyError, TypeError, AttributeError):
        found = {}
    return {**DEFAULT_WRAPPER_EFFORTS, **{k: v for k, v in found.items() if v}}


REVIEW = load_review()
SLOTS = load_slots()
FALLBACKS = load_fallbacks()
HANDOFF = load_handoff()
TAB_RENAMER = load_tab_renamer()
OVERFLOW = load_overflow()
CONFIRM_EFFORTS = load_confirm_efforts()
SLOT_EFFORTS = load_slot_efforts()
WRAPPER_EFFORTS = load_wrapper_efforts()


def subscription_for(provider: str, model: str | None = None) -> str:
    """The quota bucket name for a `(provider, model)` pair."""
    if provider == "omp" and model:
        low = model.strip().lower()
        if low.startswith("stencil/"):
            return "stencil"
        if low.startswith("opencode"):  # opencode-zen/ and its siblings are one account
            return "opencode"
        if low.startswith("llama.cpp/"):
            return "glimmer"
    return provider


def switched_off() -> frozenset[str]:
    """What nothing may be sent to. Read again each time: switching off counts at once, also in a server or worker that
    started before. Switching on needs a new one."""
    return frozenset((*OVERFLOW["off"], *load_overflow()["off"]))


def is_off(subscription: str) -> bool:
    return subscription.lower() in switched_off()


def costs_money(subscription: str) -> bool:
    return subscription.lower() in {*PREPAID, *OVERFLOW["confirm_spend"]}


def needs_effort_approval(provider: str, model: str | None, effort: str | None) -> bool:
    """Whether the owner must approve this effort first: the rule of the slot behind the model, also
    when it runs through the omp pass or OpenCode. A model no slot lists gets the provider's strictest
    rule, and one behind omp the strictest of all."""
    model = (model or default_model(provider) or "").strip().lower()
    if subscription_for(provider, model) == "glimmer":  # local and free
        return False
    base, _, suffix = model.partition(":")  # omp also takes the effort as `model:max`
    asked = {effort, suffix}
    tail = base.rsplit("/", 1)[-1]
    slot = slot_for(provider, base)
    if slot in SLOT_EFFORTS and tail in {
        slot,
        SLOTS[slot]["model"].lower(),
        *(fb["model"].lower().rsplit("/", 1)[-1] for fb in FALLBACKS.get(slot, ())),
    }:
        return bool(asked & set(SLOT_EFFORTS[slot]))
    known = CONFIRM_EFFORTS if provider != "omp" else {"": sum(CONFIRM_EFFORTS.values(), ())}
    return bool(asked & set(known.get(provider if provider != "omp" else "", ())))


def family_for(provider: str | None, model: str | None) -> str | None:
    """Only an exact panel binding can identify a judge."""
    if not provider:
        return None
    target = model or default_model(provider)
    if provider == "omp" and target:
        target = target.partition(":")[0]
    for name, slot in SLOTS.items():
        for binding in (slot, *FALLBACKS.get(name, ())):
            if binding["provider"] == provider and binding["model"] == target:
                return slot.get("family") or None
    return None


def slot_for(
    provider: str,
    model: str | None,
    *,
    slots: dict[str, dict[str, str]] | None = None,
    fallbacks: dict[str, tuple[dict[str, str], ...]] | None = None,
) -> str | None:
    """Which panel slot a `(provider, model)` belongs to, or None if unrecognized."""
    slot_map = SLOTS if slots is None else slots
    fb_map = FALLBACKS if fallbacks is None else fallbacks
    target_model = (model or "").strip().lower()
    if provider == "omp":
        target_model = target_model.partition(":")[0]  # omp also takes the effort as `model:max`
    if target_model:
        for name, spec in slot_map.items():
            if spec["provider"] == provider and spec["model"].lower() == target_model:
                return name
        for name, fbs in fb_map.items():
            for fb in fbs:
                if fb["provider"] == provider and fb["model"].lower() == target_model:
                    return name
        # Match bare slot alias (e.g. claude --model opus)
        if target_model in slot_map and slot_map[target_model]["provider"] == provider:
            return target_model
        # Match trailing model id against primary slots
        tail = target_model.rsplit("/", 1)[-1]
        for name, spec in slot_map.items():
            if spec["model"].lower() == tail:
                return name
    default_slot = DEFAULT_SLOTS.get(provider)
    if default_slot and default_slot in slot_map:
        return default_slot
    return None


def fallbacks_for(
    provider: str,
    model: str | None = None,
    *,
    slot: str | None = None,
    tried: set[str] | tuple[str, ...] = (),
    slots: dict[str, dict[str, str]] | None = None,
    fallbacks: dict[str, tuple[dict[str, str], ...]] | None = None,
) -> list[dict[str, str]]:
    """Ordered overflow subscriptions for the equivalent model, excluding `tried`, the current one and any switched off."""
    sid = slot or slot_for(provider, model, slots=slots, fallbacks=fallbacks)
    if not sid:
        return []
    fb_map = FALLBACKS if fallbacks is None else fallbacks
    skip = {subscription_for(provider, model).lower(), *(t.lower() for t in tried)}
    return [dict(fb) for fb in fb_map.get(sid, ()) if fb["subscription"].lower() not in skip and not is_off(fb["subscription"])]


def fallback_model_for(
    slot: str | None,
    subscription: str,
    *,
    fallbacks: dict[str, tuple[dict[str, str], ...]] | None = None,
) -> str | None:
    """Equivalent model id for `slot` on `subscription` (e.g. `stencil` or `opencode`), or a default. None if switched off."""
    fb_map = FALLBACKS if fallbacks is None else fallbacks
    sub = subscription.lower()
    if is_off(sub):
        return None
    if slot and slot in fb_map:
        for fb in fb_map[slot]:
            if fb["subscription"].lower() == sub:
                return fb["model"]
    for fallback_slot in ("helium", "astra", "opus", *fb_map.keys()):
        for fb in fb_map.get(fallback_slot, ()):
            if fb["subscription"].lower() == sub:
                return fb["model"]
    return None


def default_model(
    provider: str,
    slots: dict[str, dict[str, str]] | None = None,
    fallbacks: dict[str, tuple[dict[str, str], ...]] | None = None,
) -> str | None:
    if provider == "omp":
        fb_map = FALLBACKS if fallbacks is None else fallbacks
        preferred = DEFAULT_SLOTS.get("omp", "helium")
        for sid in (preferred, *fb_map.keys()):
            for fb in fb_map.get(sid, ()):
                if fb["provider"] == "omp" and not is_off(fb["subscription"]):
                    return fb["model"]
        return None
    slot = (SLOTS if slots is None else slots).get(DEFAULT_SLOTS[provider])
    if slot is not None and slot["provider"] == provider:
        return slot["model"]
    return FALLBACK_MODELS.get(provider)


def models(
    provider: str,
    slots: dict[str, dict[str, str]] | None = None,
    fallbacks: dict[str, tuple[dict[str, str], ...]] | None = None,
) -> tuple[str, ...]:
    if provider == "omp":
        fb_map = FALLBACKS if fallbacks is None else fallbacks
        found = [fb["model"] for fbs in fb_map.values() for fb in fbs if fb["provider"] == "omp" and not is_off(fb["subscription"])]
        return tuple(dict.fromkeys(found))
    found = [s["model"] for s in (SLOTS if slots is None else slots).values() if s["provider"] == provider]
    fallback = FALLBACK_MODELS.get(provider)
    return tuple(found) or ((fallback,) if fallback else ())


def describe() -> str:
    """`neon (agy/gemini-4-neon), helium (agy/gemini-helium), ...` for the server instructions."""
    if not SLOTS:
        return "the models orchestrator_capabilities recommends"
    return ", ".join(f"{name} ({s['provider']}/{s['model']})" for name, s in SLOTS.items())
