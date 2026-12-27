"""Resolve a task to one dispatch: which model, at what effort, with what access."""

from __future__ import annotations

from typing import Any

from open_centaur import quota as quota_mod
from open_centaur.routes import SUPPORTED_RUNTIMES, load_routes, parse_ref, validate_routes

Efforts = dict[str, set[str] | list[str] | tuple[str, ...]] | None


def _slot_supports_effort(
    sid: str,
    spec: dict[str, Any],
    effort: str,
    available_efforts: Efforts,
) -> bool:
    if available_efforts is not None and sid in available_efforts:
        return effort in set(available_efforts[sid])
    return effort in set(spec.get("efforts") or ())


def _slot_binding(sid: str, spec: dict[str, Any], runtime: str) -> tuple[str, str, dict[str, Any]]:
    if runtime == "t3":
        t3 = spec.get("t3")
        if not isinstance(t3, dict):
            raise ValueError(f"Slot {sid!r} missing [slots.{sid}.t3] protocol binding")
        return str(t3["provider"]), str(t3["model"]), t3
    return str(spec["provider"]), str(spec["model"]), {}


def _slot_excluded(sid: str, spec: dict[str, Any], runtime: str, unavailable: set[str]) -> bool:
    """Whether the slot itself (by slot shorthand, family, or model) was explicitly excluded."""
    keys = {sid, spec["family"], spec["model"]}
    t3 = spec.get("t3")
    if runtime == "t3" and isinstance(t3, dict) and t3.get("model"):
        keys.add(str(t3["model"]))
    return bool({key.lower() for key in keys} & unavailable)


def _pick_binding(
    sid: str,
    spec: dict[str, Any],
    runtime: str,
    unavailable: set[str],
    known_subscriptions: set[str] | None,
) -> tuple[str, str, str | None, str | None] | None:
    """Pick `(provider, model, subscription, rerouted_from)` for a slot, or None if no backend can run."""
    if _slot_excluded(sid, spec, runtime, unavailable):
        return None
    primary_provider, primary_model, _ = _slot_binding(sid, spec, runtime)
    primary_keys = {str(spec["provider"]).lower(), primary_provider.lower()}
    if not (primary_keys & unavailable):
        return primary_provider, primary_model, None, None
    if runtime == "tern" and known_subscriptions:
        for fb in spec.get("fallbacks") or ():
            fb_prov = str(fb["provider"])
            fb_sub = str(fb["subscription"])
            fb_model = str(fb["model"])
            if fb_sub.lower() not in known_subscriptions:
                continue
            if {fb_prov.lower(), fb_sub.lower(), fb_model.lower()} & unavailable:
                continue
            return fb_prov, fb_model, fb_sub, str(spec["provider"])
    return None


def _build_dispatch(
    sid: str,
    spec: dict[str, Any],
    effort: str,
    tspec: dict[str, Any],
    *,
    runtime: str = "tern",
    binding: tuple[str, str, str | None, str | None] | None = None,
) -> dict[str, Any]:
    if runtime == "t3":
        provider, model, t3 = _slot_binding(sid, spec, "t3")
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

    provider, model, subscription, rerouted_from = binding or (spec["provider"], spec["model"], None, None)
    out = {
        "slot": sid,
        "provider": provider,
        "family": spec["family"],
        "model": model,
        "effort": effort,
        "access": tspec.get("access", "read"),
        "worktree": bool(tspec.get("worktree", False)),
    }
    if subscription:
        out["subscription"] = subscription
    if rerouted_from:
        out["rerouted_from"] = rerouted_from
    if spec.get("service_tier") and not rerouted_from:
        out["service_tier"] = spec["service_tier"]
    return out


def _build_confirm(
    task: str,
    sid: str,
    spec: dict[str, Any],
    effort: str,
    runtime: str,
    reason_suffix: str,
    *,
    include_provider: bool = True,
    binding: tuple[str, str, str | None, str | None] | None = None,
) -> dict[str, Any]:
    if binding is not None and runtime != "t3":
        provider, model = binding[0], binding[1]
    else:
        provider, model, _ = _slot_binding(sid, spec, runtime)
    out: dict[str, Any] = {
        "status": "confirm",
        "task": task,
        "slot": sid,
        "model": model,
        "effort": effort,
        "reason": f"{provider}/{model} effort={effort!r} {reason_suffix}",
    }
    if include_provider:
        out["provider"] = provider
    if runtime == "t3":
        out["runtime"] = "t3"
    return out


def _explorers(
    task: str,
    tspec: dict[str, Any],
    slots: dict[str, dict[str, Any]],
    runtime: str,
    unavailable: set[str],
    available_efforts: Efforts,
    requested_effort: str | None,
    known_subscriptions: set[str] | None,
) -> dict[str, Any]:
    """Every isolated explorer that can run, and who merges their answers (e.g. ams-debate)."""
    delegates = []
    for ref in tspec["parallel"]:
        sid, effort = parse_ref(ref)
        spec = slots[sid]
        effort = requested_effort or effort
        binding = _pick_binding(sid, spec, runtime, unavailable, known_subscriptions)
        if binding is None:
            continue
        if effort in set(spec.get("confirm_efforts") or ()):
            reason = "requires owner headroom confirmation"
            return _build_confirm(
                task, sid, spec, effort, runtime, reason, include_provider=(runtime == "t3"), binding=binding
            )
        if _slot_supports_effort(sid, spec, effort, available_efforts):
            delegates.append(_build_dispatch(sid, spec, effort, tspec, runtime=runtime, binding=binding))
    if not delegates:
        return {"status": "blocked", "task": task, "reason": "no eligible explorers available"}

    synthesizer = None
    if tspec.get("synthesizer"):
        sid, effort = parse_ref(tspec["synthesizer"])
        spec = slots[sid]
        binding = _pick_binding(sid, spec, runtime, unavailable, known_subscriptions)
        if binding is not None and _slot_supports_effort(sid, spec, effort, available_efforts):
            synthesizer = _build_dispatch(sid, spec, effort, tspec, runtime=runtime, binding=binding)
    return {"status": "ok", "task": task, "delegates": delegates, "synthesizer": synthesizer}


def _author_problem(slots: dict[str, dict[str, Any]], author: str | None, same_family_ok: bool) -> str | None:
    """Why a judge can't be picked yet. Without a family we know, it could silently review its own work."""
    families = sorted({str(spec["family"]).lower() for spec in slots.values()})
    if author in families or (not author and same_family_ok):
        return None
    said = f"unknown author family {author!r}" if author else "the judge must not share the author's model family"
    return f"{said}; pass --author <family> ({', '.join(families)}) for whoever wrote the change"


def _first_in_chain(
    task: str,
    tspec: dict[str, Any],
    slots: dict[str, dict[str, Any]],
    runtime: str,
    unavailable: set[str],
    available_efforts: Efforts,
    requested_effort: str | None,
    author_family: str | None,
    dense: bool,
    allow_same_family_isolated: bool,
    known_subscriptions: set[str] | None,
) -> dict[str, Any]:
    """The first slot of the primary -> fallback chain that may do the task."""
    if tspec.get("cross_family") and (problem := _author_problem(slots, author_family, allow_same_family_isolated)):
        return {"status": "blocked", "task": task, "reason": problem}
    entries = [(idx, *parse_ref(ref)) for idx, ref in enumerate(tspec.get("chain") or ())]
    usable: list[tuple[int, str, str, tuple[str, str, str | None, str | None]]] = []
    for idx, sid, effort in entries:
        binding = _pick_binding(sid, slots[sid], runtime, unavailable, known_subscriptions)
        if binding is not None:
            usable.append((idx, sid, effort, binding))

    # A high-cost effort needs the owner before anything else is considered.
    if requested_effort and usable:
        _, sid, _, binding = usable[0]
        if requested_effort in set(slots[sid].get("confirm_efforts") or ()):
            return _build_confirm(
                task, sid, slots[sid], requested_effort, runtime, "requires owner confirmation first", binding=binding
            )

    same_family = None
    for idx, sid, effort, binding in usable:
        spec = slots[sid]
        effort = requested_effort or (dense and tspec.get("dense_effort")) or effort
        if not _slot_supports_effort(sid, spec, effort, available_efforts):
            continue
        if tspec.get("cross_family") and author_family and spec["family"].lower() == author_family:
            same_family = same_family or (sid, effort, binding)
            continue
        out = _build_dispatch(sid, spec, effort, tspec, runtime=runtime, binding=binding)
        out.update({"status": "ok", "task": task, "fallback_used": idx > 0 or bool(binding[3])})
        return out

    if allow_same_family_isolated and same_family:
        sid, effort, binding = same_family
        out = _build_dispatch(sid, slots[sid], effort, tspec, runtime=runtime, binding=binding)
        out.update({"status": "ok", "task": task, "fallback_used": True, "same_family_isolated": True})
        return out
    return {"status": "blocked", "task": task, "reason": f"no eligible slot with supported effort for task {task!r}"}


def _resolve(
    task: str,
    *,
    author_family: str | None = None,
    unavailable: tuple[str, ...] | list[str] | set[str] = (),
    available_efforts: Efforts = None,
    requested_effort: str | None = None,
    dense: bool = False,
    allow_same_family_isolated: bool = False,
    runtime: str = "tern",
    routes: dict[str, Any] | None = None,
    known_subscriptions: set[str] | None = None,
) -> dict[str, Any]:
    """Deterministically resolve a task to validated dispatch arguments, CONFIRM, or BLOCKED."""
    rt = runtime.strip().lower()
    if rt not in SUPPORTED_RUNTIMES:
        raise ValueError(f"Unsupported runtime {runtime!r}; expected one of {SUPPORTED_RUNTIMES}")
    data = routes if routes is not None else load_routes()
    validate_routes(data)

    tspec = data["tasks"].get(task)
    unavail = {u.strip().lower() for u in unavailable if u and u.strip()}
    if tspec is None:
        out = {"status": "blocked", "task": task, "reason": f"unknown task {task!r}; default to 'plan'"}
    elif tspec.get("direct"):
        out = {"status": "direct", "task": task, "reason": "handle directly without spawning delegates"}
    elif tspec.get("parallel"):
        out = _explorers(task, tspec, data["slots"], rt, unavail, available_efforts, requested_effort, known_subscriptions)
    else:
        author = author_family.strip().lower() if author_family else None
        out = _first_in_chain(
            task, tspec, data["slots"], rt, unavail, available_efforts, requested_effort,
            author, dense, allow_same_family_isolated, known_subscriptions,
        )
    if rt == "t3":
        out.setdefault("runtime", "t3")
    return out


def _quota_blocks(
    data: dict[str, Any], task: str, quota: dict[str, dict[str, Any]] | None
) -> tuple[dict[str, str], dict[str, str]]:
    """Providers to skip, as {provider: reason}: with this task's headroom, and only when truly near empty."""
    base = {k: float(v) for k, v in (data.get("quota") or {}).items()}
    own = data["tasks"].get(task, {})
    wanted = {**base, **{k: float(own[k]) for k in ("session_max", "week_max") if k in own}}

    def blocked(limits: dict[str, float]) -> dict[str, str]:
        found = {name: quota_mod.over_limit(reading, limits) for name, reading in (quota or {}).items()}
        return {name: why for name, why in found.items() if why}

    return blocked(wanted), blocked(base)


def resolve_route(
    task: str,
    *,
    unavailable: tuple[str, ...] | list[str] | set[str] = (),
    quota: dict[str, dict[str, Any]] | None = None,
    slices: int = 1,
    routes: dict[str, Any] | None = None,
    **options: Any,
) -> dict[str, Any]:
    """Resolve a task, skipping providers whose live quota is too low to finish it.

    When a slot's primary subscription is over quota in Tern mode and `quota` reports available
    overflow subscriptions (e.g. `stencil` / `opencode`), routes to the equivalent model on the
    next subscription in order before falling back to another model slot.

    `slices` > 1 asks for that many parallel delegates, each on a different subscription, so one
    empty quota can't kill the whole batch.
    """
    if slices < 1:
        raise ValueError("slices must be at least 1")
    data = routes if routes is not None else load_routes()
    roomy, near_empty = _quota_blocks(data, task, quota)
    known = {name.lower() for name in quota} if quota is not None else None

    def attempt(used: list[str]) -> dict[str, Any]:
        res = _resolve(
            task,
            unavailable=[*unavailable, *used, *roomy],
            routes=data,
            known_subscriptions=known,
            **options,
        )
        if res["status"] == "blocked" and len(near_empty) < len(roomy):
            # Nobody has comfortable headroom: take whoever can still run, and say so.
            res = _resolve(
                task,
                unavailable=[*unavailable, *used, *near_empty],
                routes=data,
                known_subscriptions=known,
                **options,
            )
            if res["status"] == "ok":
                res["low_headroom"] = True
        return res

    out = attempt([])
    if slices > 1 and out["status"] == "ok" and "delegates" not in out:
        placed, used = [], []
        res = out
        while res["status"] == "ok" and len(placed) < slices:
            placed.append(res)
            bucket = res.get("subscription") or str(data["slots"][res["slot"]]["provider"])
            used.append(bucket)
            res = attempt(used)
        out = {"status": "ok", "task": task, "slices": placed, "unplaced": slices - len(placed)}
        if "runtime" in placed[0]:
            out["runtime"] = placed[0]["runtime"]
    if quota is not None:
        out["quota"] = quota
        out["skipped"] = roomy
    return out
