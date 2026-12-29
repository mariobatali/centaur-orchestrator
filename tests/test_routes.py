import copy
import unittest

from open_centaur.routes import load_routes, validate_routes
from open_centaur.routing import _pick_binding, resolve_route


class TabRenamerRoutes(unittest.TestCase):
    def test_optional(self):
        routes = load_routes()
        self.assertEqual(routes.pop("tab_renamer")["order"], ["subscriptions", "glimmer"])
        validate_routes(routes)

    def test_invalid(self):
        routes = load_routes()
        for section in ([], {}, {"order": []}, {"order": ["opencode"]}, {"order": ["stencil"]},
                        {"order": ["glimmer"], "glimmer_effort": " "},
                        {"order": ["glimmer"], "glimmer_model": 1},
                        {"order": ["subscriptions"], "subscription_slots": ["missing"]}):
            with self.subTest(section=section), self.assertRaisesRegex(ValueError, "tab_renamer"):
                validate_routes({**routes, "tab_renamer": section})


class SubscriptionModelBindingTests(unittest.TestCase):
    def _tampered_routes(self):
        data = copy.deepcopy(load_routes())
        for fb in data["slots"]["astra"]["fallbacks"]:
            if fb["subscription"] == "stencil":
                fb["model"] = "OpEnCoDe-Go/anything:high"
                break
        return data

    def test_validate_routes_rejects_inconsistent_subscription_and_model(self):
        data = self._tampered_routes()
        with self.assertRaisesRegex(ValueError, "subscription 'stencil' does not match"):
            validate_routes(data)
        with self.assertRaisesRegex(ValueError, "subscription 'stencil' does not match"):
            resolve_route("build", routes=data, unavailable=("codex", "claude", "agy"), quota={"stencil": {"available": True}})

    def test_pick_binding_excludes_disabled_model_regardless_of_subscription_label(self):
        data = self._tampered_routes()
        spec = data["slots"]["astra"]
        picked = _pick_binding(
            "astra", spec, "tern",
            unavailable={"codex", "opencode"},
            known_subscriptions={"stencil"},
            skip=set(),
            effort="medium",
            wrappers=data.get("wrappers", {}),
        )
        self.assertIsNone(picked)
        picked_skip = _pick_binding(
            "astra", spec, "tern",
            unavailable={"codex"},
            known_subscriptions={"stencil"},
            skip={"opencode"},
            effort="medium",
            wrappers=data.get("wrappers", {}),
        )
        self.assertIsNone(picked_skip)
