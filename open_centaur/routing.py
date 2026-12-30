"""Resolve a task to one dispatch: which model, at what effort, with what access."""

from __future__ import annotations

from typing import Any

from open_centaur import quota as quota_mod
from open_centaur.routes import (
    PREPAID,
    SUPPORTED_RUNTIMES,
    approvals,
    load_routes,
    overflow,
    parse_ref,
    subscription_for,
    validate_routes,
)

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
    skip: set[str],
    effort: str,
    wrappers: dict[str, dict[str, Any]],
) -> tuple[str, str, str | None, str | None] | None:
    """Pick `(provider, model, subscription, rerouted_from)` for a slot, or None if no backend can run.

    `skip`: overflow subscriptions to leave out for now, i.e. the paid ones while an included one may do.
    A wrapper that lacks the effort is no option: the effort is never changed to fit.
    """
    if _slot_excluded(sid, spec, runtime, unavailable):
        return None
    primary_provider, primary_model, _ = _slot_binding(sid, spec, runtime)
    primary_sub = subscription_for(primary_provider, primary_model)
    primary_keys = {str(spec["provider"]).lower(), primary_provider.lower(), primary_sub}
    if not (primary_keys & unavailable) and primary_sub not in skip:
        return primary_provider, primary_model, None, None
    if runtime == "tern" and known_subscriptions:
        for fb in spec.get("fallbacks") or ():
            fb_prov = str(fb["provider"])
            fb_sub = str(fb["subscription"])
            fb_model = str(fb["model"])
            implied_sub = subscription_for(fb_prov, fb_model)
            if fb_sub.lower() not in known_subscriptions or implied_sub not in known_subscriptions:
                continue
            if fb_sub.lower() in skip or implied_sub in skip:
                continue
            if {fb_prov.lower(), fb_sub.lower(), implied_sub, fb_model.lower()} & unavailable:
                continue
            if fb_prov in wrappers and effort not in wrappers[fb_prov]["efforts"]:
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


def _ask_first(res: dict[str, Any], needs: list[str]) -> dict[str, Any]:
    """Mark a dispatch as one the owner must approve: which spawn flags it `needs`, and why."""
    rows = [r for r in (*res["delegates"], res.get("synthesizer")) if r] if "delegates" in res else [res]

    def first(flag: str) -> dict[str, Any]:
        return next((r for r in rows if flag in r.get("needs", needs)), rows[0])

    why = []
    if "confirm_effort" in needs:
        row, kind = first("confirm_effort"), "headroom confirmation" if "delegates" in res else "confirmation first"
        why.append(f"{row['provider']}/{row['model']} effort={row['effort']!r} requires owner {kind}")
    if "confirm_spend" in needs:
        row = first("confirm_spend")
        why.append(
            f"{row['provider']}/{row['model']} costs the owner money ({row['subscription']}), and no included "
            "subscription can take this: ask first, then spawn with confirm_spend=true"
        )
    if "delegates" in res:  # what the first question is about, as for a single dispatch
        res.update({k: first(needs[0])[k] for k in ("slot", "provider", "model", "effort")})
    res.update({"status": "confirm", "needs": needs, "reason": "; ".join(why)})
    return res


def _explorers(
    task: str,
    tspec: dict[str, Any],
    slots: dict[str, dict[str, Any]],
    runtime: str,
    unavailable: set[str],
    available_efforts: Efforts,
    requested_effort: str | None,
    known_subscriptions: set[str] | None,
    skip: set[str],
    data: dict[str, Any],
) -> dict[str, Any]:
    """Every isolated explorer that can run, and who merges their answers (e.g. ams-debate)."""
    left_out: list[str] = []

    def place(ref: str, wanted: str | None) -> dict[str, Any] | None:
        sid, effort = parse_ref(ref)
        spec, effort = slots[sid], wanted or effort

        def pick(leave: set[str]) -> tuple[str, str, str | None, str | None] | None:
            return _pick_binding(
                sid, spec, runtime, unavailable, known_subscriptions, leave, effort, data.get("wrappers", {})
            )

        binding = pick(skip)
        if binding is None:
            if pick(set()):
                left_out.append(sid)
            return None
        needs = approvals(data, sid, effort, binding[2])
        if "confirm_effort" not in needs and not _slot_supports_effort(sid, spec, effort, available_efforts):
            return None
        row = _build_dispatch(sid, spec, effort, tspec, runtime=runtime, binding=binding)
        return {**row, "needs": needs} if needs else row

    delegates = [row for ref in tspec["parallel"] if (row := place(ref, requested_effort))]
    if not delegates:
        return {"status": "blocked", "task": task, "reason": "no eligible explorers available"}
    synthesizer = place(tspec["synthesizer"], None) if tspec.get("synthesizer") else None
    out = {"status": "ok", "task": task, "delegates": delegates, "synthesizer": synthesizer}
    if left_out:  # only paid overflow could run these
        out["left_out"] = left_out
    needs = sorted({flag for row in (*delegates, synthesizer or {}) for flag in row.get("needs", ())})
    return _ask_first(out, needs) if needs else out


def _author_problem(slots: dict[str, dict[str, Any]], author: str | None, same_family_ok: bool) -> str | None:
    """Why a judge can't be picked yet. Without a family we know, it could silently review its own work."""
    families = sorted({str(spec["family"]).lower() for spec in slots.values()})
    if (author and all(a.strip() in families for a in author.split(","))) or (not author and same_family_ok):
        return None
    said = f"unknown author family {author!r}" if author else "the judge must not share the author's model family"
    return f"{said}; pass --author <families> ({', '.join(families)}) for whoever wrote the change"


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
    skip: set[str],
    own_family: bool,
    data: dict[str, Any],
) -> dict[str, Any]:
    """The first slot of the primary -> fallback chain that may do the task.

    `own_family`: the pass that may give a judge the author's own family, once every other one failed.
    """
    if tspec.get("cross_family") and (problem := _author_problem(slots, author_family, allow_same_family_isolated)):
        return {"status": "blocked", "task": task, "reason": problem}
    authors = {a.strip() for a in (author_family or "").split(",")}
    seen = False
    for idx, ref in enumerate(tspec.get("chain") or ()):
        sid, effort = parse_ref(ref)
        spec = slots[sid]
        same_family = bool(tspec.get("cross_family") and spec["family"].lower() in authors)
        effort = requested_effort or (dense and tspec.get("dense_effort")) or effort
        binding = _pick_binding(
            sid, spec, runtime, unavailable, known_subscriptions, skip, effort, data.get("wrappers", {})
        )
        if binding is None:
            continue
        needs = approvals(data, sid, effort, binding[2])
        if same_family and not own_family:
            seen = seen or "confirm_effort" not in needs
            continue
        first, seen = not seen, True
        if runtime == "t3" and "confirm_effort" in needs and not first:
            continue  # T3 only asks about the first model that can run, but never about the author's own
        if "confirm_effort" not in needs and not _slot_supports_effort(sid, spec, effort, available_efforts):
            continue
        out = _build_dispatch(sid, spec, effort, tspec, runtime=runtime, binding=binding)
        out.update({"status": "ok", "task": task, "fallback_used": same_family or idx > 0 or bool(binding[3])})
        if same_family:
            out["same_family_isolated"] = True
        return _ask_first(out, needs) if needs else out
    reason = f"no eligible slot with supported effort for task {task!r}"
    if tspec.get("cross_family") and not allow_same_family_isolated:
        reason += "; if the owner agrees to a judge from the author's own family, add --allow-same-family"
    return {"status": "blocked", "task": task, "reason": reason}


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
    skip: set[str] = frozenset(),
    own_family: bool = False,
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
        out = _explorers(
            task, tspec, data["slots"], rt, unavail, available_efforts, requested_effort, known_subscriptions, skip, data
        )
    else:
        author = author_family.strip().lower() if author_family else None
        out = _first_in_chain(
            task, tspec, data["slots"], rt, unavail, available_efforts, requested_effort,
            author, dense, allow_same_family_isolated, known_subscriptions, skip, own_family, data,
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
        found["stencil"] = found.get("stencil") or reserve
        return {name: why for name, why in found.items() if why}

    # The pass is also the owner's own, so helpers only get part of its week, as in `delegate_spawn`.
    reserve = None
    overflow_subs = {str(fb["subscription"]) for spec in data["slots"].values() for fb in spec.get("fallbacks") or ()}
    if quota and "stencil" in overflow_subs and overflow_subs & set(quota):  # else omp isn't set up here
        reserve = quota_mod.helper_reserve(quota.get("stencil"), overflow(data)["stencil_week_max"])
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

    In Tern mode, with the overflow subscriptions in `quota`, the order is: each slot of the chain
    on its own subscription, then the same model on the omp pass (`stencil`); then whoever is
    included but low; and only then prepaid OpenCode, as `confirm` with the flags it `needs`.
    A subscription in `[overflow] off` is never offered, nor shown with the quotas.
    A judge from the author's own family, where allowed, comes after even that.

    `slices` > 1 asks for that many parallel delegates, each on a different subscription, so one
    empty quota can't kill the whole batch. Those that don't fit are `queued` for the subscriptions
    already used, never for paid ones.
    """
    if slices < 1:
        raise ValueError("slices must be at least 1")
    data = routes if routes is not None else load_routes()
    off = overflow(data)["off"]
    if quota is not None:
        quota = {name: reading for name, reading in quota.items() if name.lower() not in off}
    roomy, near_empty = _quota_blocks(data, task, quota)
    known = {name.lower() for name in quota} if quota is not None else None

    paid = {*PREPAID, *overflow(data)["confirm_spend"]}
    same_family_ok = bool(options.get("allow_same_family_isolated"))

    def attempt(used: list[str], pay: bool = True) -> dict[str, Any]:
        first = None
        for own_family in (False, True) if same_family_ok else (False,):
            for skip in (paid, set()) if pay else (paid,):
                # Second try: nobody has comfortable headroom, so take whoever can still run, and say so.
                for out_now in (roomy, near_empty) if len(near_empty) < len(roomy) else (roomy,):
                    res = _resolve(
                        task,
                        unavailable=[*unavailable, *off, *used, *out_now],
                        routes=data,
                        known_subscriptions=known,
                        skip=skip,
                        own_family=own_family,
                        **options,
                    )
                    if res["status"] != "blocked":
                        if out_now is not roomy:
                            res["low_headroom"] = True
                        return res
                    first = first or res
        return first

    out = attempt([])
    if slices > 1 and out["status"] == "ok" and "delegates" not in out:
        placed, used = [], []
        res = out
        while res["status"] == "ok" and len(placed) < slices:
            placed.append(res)
            bucket = res.get("subscription") or str(data["slots"][res["slot"]]["provider"])
            used.append(bucket)
            res = attempt(used, pay=False)
        left = slices - len(placed)
        out = {"status": "ok", "task": task, "slices": placed, "unplaced": left}
        if left:
            out["queued"] = [placed[i % len(placed)] for i in range(left)]
        if "runtime" in placed[0]:
            out["runtime"] = placed[0]["runtime"]
    if quota is not None:
        out["quota"] = quota
        out["skipped"] = roomy
    return out
