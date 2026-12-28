import http.client
import json
import os
import tempfile
import threading
import time
import unittest
import unittest.mock
from http.server import ThreadingHTTPServer
from pathlib import Path

os.environ["SEND_FILE_HOME"] = tempfile.mkdtemp()
os.environ["SEND_FILE_QUEUE"] = tempfile.mkdtemp()
import send_file  # noqa: E402

ME = "100.64.0.1"


class SendFile(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.clip = self.dir / "clip ü.mp4"
        self.clip.write_bytes(bytes(range(200)))
        roots = unittest.mock.patch.object(send_file, "ROOTS", (self.dir, Path(send_file.__file__).parent))
        roots.start()
        self.addCleanup(roots.stop)
        send_file.save({"good": {"path": str(self.clip), "until": time.time() + 60}, "old": {"path": str(self.clip), "until": time.time() - 1}})
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), send_file.handler(lambda ip: ip == ME))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def ask(self, path, who=ME, method="GET", **headers):
        talk = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        talk.connect()
        if who:
            talk.sock.sendall(who if isinstance(who, bytes) else f"PROXY TCP4 {who} 100.64.0.9 5000 8090\r\n".encode())
        talk.request(method, path, headers=headers)
        answer = talk.getresponse()
        body = answer.read()
        talk.close()
        return answer.status, body, answer.headers

    def test_only_the_owner_gets_a_file(self):
        self.assertEqual(self.ask("/good/clip.mp4")[:2], (200, self.clip.read_bytes()))
        for who in (None, "100.64.0.2", ME + "1", b"PROXY UNKNOWN\r\n", b"PROXY TCP4 100.64.0.1\r\n"):
            self.assertEqual(self.ask("/good/clip.mp4", who)[:2], (403, b""))

    def test_a_caller_cannot_claim_to_be_the_owner(self):
        # Tailscale's line is first. A second one from the caller is just a broken request.
        twice = b"PROXY TCP4 100.64.0.2 100.64.0.9 1 2\r\nPROXY TCP4 100.64.0.1 100.64.0.9 1 2\r\n"
        with self.assertRaises(http.client.BadStatusLine):  # not even an HTTP answer
            self.ask("/good/clip.mp4", twice)
        self.assertEqual(self.ask("/good/clip.mp4", None, **{"Tailscale-User-Login": ME})[0], 403)

    def test_whose_device_it_is_comes_from_tailscale(self):
        asked = []

        def whois(*args):
            asked.append(args[-1])
            if args[-1] == "100.64.0.3":
                raise SystemExit("no such device")
            return {"UserProfile": {"LoginName": "me@x" if args[-1] == ME else "friend@x"}}

        with unittest.mock.patch.object(send_file, "tailscale", whois):
            may = send_file.only("me@x")
            self.assertEqual([may(ip) for ip in (ME, ME, "100.64.0.2", "100.64.0.3", "--help")], [True, True, False, False, False])
        self.assertEqual(asked, [ME, "100.64.0.2", "100.64.0.3"])

    def test_only_a_live_link_opens_and_nothing_else_on_the_disk(self):
        for path in ("/old/clip.mp4", "/nope/clip.mp4", "/../send_file.py", "/links.json"):
            self.assertEqual(self.ask(path)[0], 404, path)
        send_file.save({})
        self.assertEqual(self.ask("/good/clip.mp4")[0], 404)

    def test_it_saves_instead_of_opening_and_can_go_on_halfway(self):
        status, body, headers = self.ask("/good/x", Range="bytes=190-")
        self.assertEqual((status, body, headers["Content-Range"]), (206, bytes(range(190, 200)), "bytes 190-199/200"))
        self.assertTrue(headers["Content-Disposition"].startswith("attachment"))
        self.assertEqual(self.ask("/good/x", Range="bytes=-5")[1], bytes(range(195, 200)))
        self.assertEqual(self.ask("/good/x", Range="bytes=500-")[0], 416)
        self.assertEqual(self.ask("/good/x", method="HEAD")[1], b"")

    def test_the_page_lists_live_files_for_the_owner_only(self):
        self.assertEqual(self.ask("/", "100.64.0.2")[:2], (403, b""))
        odd = self.dir / "a&b 'x'.png"
        odd.write_bytes(b"png")
        send_file.save(send_file.links() | {"odd": {"path": str(odd), "until": time.time() + 99}})
        status, body, headers = self.ask("/")
        text = body.decode("utf-8")
        self.assertEqual((status, text.count("<article>")), (200, 2))
        self.assertIn("a&amp;b &#x27;x&#x27;.png", text)
        self.assertLess(text.index("/odd/"), text.index("/good/"))  # newest first
        self.assertNotIn("/old/", text)
        self.assertNotIn(str(self.dir), text)  # no folders of this PC
        self.assertTrue(self.ask("/good/x?view")[2]["Content-Disposition"].startswith("inline"))

    def test_what_may_be_sent(self):
        root = Path(send_file.__file__).parent
        with tempfile.TemporaryDirectory() as away:
            (Path(away) / "clip.mp4").write_bytes(b"x")
            self.assertRaises(SystemExit, send_file.allowed, str(Path(away) / "clip.mp4"))  # outside the workspace
        self.assertRaises(SystemExit, send_file.allowed, str(root / "send_file.py"))  # not a kind to send
        self.assertRaises(SystemExit, send_file.allowed, str(root / "missing.png"))
        self.assertEqual(send_file.allowed(str(root / "README.md")).name, "README.md")

    def test_a_file_that_now_leads_outside_is_not_served(self):
        self.assertEqual(self.ask("/good/clip.mp4")[0], 200)
        with unittest.mock.patch.object(send_file, "ROOTS", (Path(send_file.__file__).parent,)):
            self.assertEqual(self.ask("/good/clip.mp4")[:2], (404, b""))
            self.assertNotIn(b"/good/", self.ask("/")[1])

    def test_the_port_closes_with_the_last_link(self):
        send_file.save({})
        with (
            unittest.mock.patch.object(send_file, "LOCAL", 0),
            unittest.mock.patch.object(send_file, "owner", return_value=("me@x", "100.64.0.9")),
            unittest.mock.patch.object(send_file, "tailscale") as asked,
        ):
            send_file.serve()
        asked.assert_called_once_with("serve", f"--tcp={send_file.PORT}", "off")

    def test_a_file_sent_while_the_port_closes_gets_it_back(self):
        def closing(*_):
            send_file.save({"new": {"path": str(self.clip), "until": time.time() + 60}})

        for sent, reopened in ((closing, 1), (None, 0)):
            send_file.save({})
            with (
                unittest.mock.patch.object(send_file, "LOCAL", 0),
                unittest.mock.patch.object(send_file, "owner", return_value=("me@x", "100.64.0.9")),
                unittest.mock.patch.object(send_file, "tailscale", side_effect=sent),
                unittest.mock.patch.object(send_file, "start") as start,
            ):
                send_file.serve()
            self.assertEqual(start.call_count, reopened)

    def test_links_survive_a_broken_file(self):
        send_file.LINKS.write_text("{", encoding="utf-8")
        self.assertEqual(send_file.links(), {})
        send_file.save({"a": {"path": "x", "until": time.time() + 9}})
        self.assertEqual(list(json.loads(send_file.LINKS.read_text(encoding="utf-8"))), ["a"])

    def test_one_hour_expiry_and_reopen_retires_old_token(self):
        self.assertEqual(send_file.KEEP_S, 3600)
        root = Path(send_file.__file__).parent
        doc = root / "README.md"
        send_file.save({
            "expired1": {"path": str(doc), "size": doc.stat().st_size, "until": time.time() - 120},
            "ancient": {"path": str(doc), "size": doc.stat().st_size, "until": time.time() - send_file.HISTORY_S - 60},
        })
        # Expired items stay in recent() for Re-request, never in active links(), and ancient ones drop.
        self.assertEqual(send_file.links(), {})
        self.assertEqual(set(send_file.recent()), {"expired1"})
        self.assertEqual(self.ask("/expired1/README.md")[0], 404)

        with (
            unittest.mock.patch.object(send_file, "start", return_value="http://100.64.0.9:8090"),
            unittest.mock.patch.object(send_file, "devices", return_value={"1": "android"}),
        ):
            res = send_file.reopen("expired1")
        self.assertEqual(res["address"], "http://100.64.0.9:8090")
        live = send_file.links()
        self.assertEqual(len(live), 1)
        new_token = next(iter(live))
        self.assertNotEqual(new_token, "expired1")
        self.assertNotIn("expired1", send_file.recent())
        self.assertGreater(live[new_token]["until"], time.time() + 3500)
        self.assertLessEqual(live[new_token]["until"], time.time() + 3610)
        # Counterfactual: unknown token or deleted file cannot be reopened.
        self.assertRaises(SystemExit, send_file.reopen, "does-not-exist")
        send_file.save({"gone": {"path": str(root / "missing.png"), "until": time.time() - 10}})
        self.assertRaises(SystemExit, send_file.reopen, "gone")

    def test_queue_and_drain_validate_strictly_on_host(self):
        root = Path(send_file.__file__).parent
        ok_file = root / "README.md"
        send_file.save({})
        away = tempfile.TemporaryDirectory()
        self.addCleanup(away.cleanup)
        outside = Path(away.name) / "clip.mp4"
        outside.write_bytes(b"x")
        # Valid drop + forged malicious drops + corrupt or odd JSON.
        send_file.enqueue([ok_file])
        (send_file.QUEUE / "forged.json").write_text(
            json.dumps({"paths": [str(outside), str(root / "send_file.py"), str(root / "missing.png")]}),
            encoding="utf-8",
        )
        (send_file.QUEUE / "broken.json").write_text("{bad", encoding="utf-8")
        for n, odd in enumerate(("[1]", "7", '{"paths": 7}')):
            (send_file.QUEUE / f"z-odd{n}.json").write_text(odd, encoding="utf-8")

        with (
            unittest.mock.patch.object(send_file, "start", return_value="http://100.64.0.9:8090"),
            unittest.mock.patch.object(send_file, "devices", return_value={}),
        ):
            out = send_file.drain()
        self.assertEqual(out["added"], 1)
        self.assertEqual(list(send_file.QUEUE.glob("*.json")), [])
        live = send_file.links()
        self.assertEqual([Path(v["path"]).name for v in live.values()], ["README.md"])

    def test_sandbox_permission_error_falls_back_to_queue(self):
        root = Path(send_file.__file__).parent
        ok_file = root / "README.md"
        for leftover in send_file.QUEUE.glob("*.json"):
            leftover.unlink()
        with (
            unittest.mock.patch.object(send_file, "register", side_effect=PermissionError("sandbox blocked")),
            unittest.mock.patch("sys.argv", ["send_file.py", str(ok_file)]),
        ):
            send_file.main()
        drops = list(send_file.QUEUE.glob("*.json"))
        self.assertEqual(len(drops), 1)
        payload = json.loads(drops[0].read_text(encoding="utf-8"))
        self.assertEqual(payload["paths"], [str(ok_file.resolve())])
        drops[0].unlink()


if __name__ == "__main__":
    unittest.main()
