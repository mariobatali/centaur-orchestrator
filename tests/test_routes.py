import unittest

from open_centaur.routes import load_routes, validate_routes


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
