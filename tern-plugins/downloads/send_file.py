"""Save links for the owner's phone or laptop: `python send_file.py clip.mp4 [more...]` prints a line per file for a chat.

Tern's own browser can't save files, so the same server has a page with every file sent, newest first, for the
phone's real browser (`http://<this PC>:8090/`). A link or a Save button downloads from this PC over Tailscale. Other people may share
the tailnet, so a link only opens for a device signed in as the owner: Tailscale puts the caller's address in front of every connection
(the PROXY line), and says whose it is. Links use this PC's number, because a phone may not know its name.
On top of that each link has its own random address and ends after an hour. Only files named here can be reached.
The server starts when it is needed and ends with the last link. `--stop` ends all links now, `--list` shows them.
"""

import argparse
import html
import ipaddress
import json
import mimetypes
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote

PORT, LOCAL = 8090, 18090  # on the tailnet, and here behind it
KEEP_S = 3600  # active download window: 1 hour
HISTORY_S = 7 * 24 * 3600  # keep expired entries in links.json so Downloads can re-request them
MAX_EXPIRED = 20
KINDS = set(
    ".png .jpg .jpeg .webp .gif .svg .mp4 .mov .mkv .webm .m4v .avi .wav .mp3 .flac .ogg .m4a "
    ".pdf .zip .apk .txt .md .csv .html .glb .psd".split()
)
# Only files in here can be sent: the folder this repo is in, or the ones SEND_FILE_ROOTS names.
ROOTS = tuple(Path(p) for p in os.environ.get("SEND_FILE_ROOTS", "").split(os.pathsep) if p) or (
    Path(__file__).resolve().parents[3],
    Path.home() / ".t3" / "worktrees",
)
HOME = Path(os.environ.get("SEND_FILE_HOME") or Path(os.environ.get("LOCALAPPDATA", Path.home())) / "send-file")
QUEUE = Path(os.environ.get("SEND_FILE_QUEUE") or Path(__file__).resolve().parents[1] / ".send-queue")
LINKS, LOG = HOME / "links.json", HOME / "log.txt"
PLUGIN = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "Tern" / "plugin-data" / "saves"  # this plugin
HIDDEN = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def recent() -> dict[str, dict]:
    """Active links plus recently expired ones (for the Downloads page's Re-request button)."""
    try:
        saved = json.loads(LINKS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(saved, dict):
        return {}
    now = time.time()
    active: dict[str, dict] = {}
    expired: list[tuple[str, dict]] = []
    for token, link in saved.items():
        if not isinstance(link, dict) or not isinstance(link.get("until"), (int, float)):
            continue
        if link["until"] > now:
            active[token] = link
        elif link["until"] > now - HISTORY_S:
            expired.append((token, link))
    expired.sort(key=lambda item: -item[1]["until"])
    return active | dict(expired[:MAX_EXPIRED])


def links() -> dict[str, dict]:
    """Only active, unexpired links. Expired tokens never serve files and never keep the server alive."""
    now = time.time()
    return {token: link for token, link in recent().items() if link["until"] > now}


def save(kept: dict[str, dict]) -> None:
    HOME.mkdir(parents=True, exist_ok=True)
    part = LINKS.with_suffix(f".{os.getpid()}.tmp")
    part.write_text(json.dumps(kept, indent=1), encoding="utf-8")
    os.replace(part, LINKS)


def allowed(name: str, *, check_disk: bool = True) -> Path:
    path = Path(name).resolve()  # through any junction, so the real place is what counts
    if check_disk and not path.is_file():
        raise SystemExit(f"no such file: {name}")
    if not any(path.is_relative_to(root.resolve()) for root in ROOTS):
        raise SystemExit(f"outside the workspace, so not sent: {path}")
    if path.suffix.lower() not in KINDS:
        raise SystemExit(f"{path.suffix or 'this kind of file'} is not on the list of kinds to send")
    return path


def servable(link: dict | None) -> Path | None:
    """The file behind a link, checked again: it may have been swapped for a shortcut to somewhere else since."""
    try:
        return allowed(str(link["path"])) if link else None
    except (SystemExit, OSError, KeyError):
        return None


def tailscale(*args: str) -> dict:
    exe = shutil.which("tailscale") or r"C:\Program Files\Tailscale\tailscale.exe"
    done = subprocess.run(
        [exe, *args], capture_output=True, text=True, encoding="utf-8", timeout=20, creationflags=HIDDEN
    )
    if done.returncode:
        raise SystemExit(f"tailscale {args[0]} failed: {done.stderr.strip()}")
    return json.loads(done.stdout) if "--json" in args else {}


def owner() -> tuple[str, str]:
    """The owner's login, and this PC's number on the tailnet."""
    status = tailscale("status", "--json")
    return status["User"][str(status["Self"]["UserID"])]["LoginName"], next(ip for ip in status["Self"]["TailscaleIPs"] if "." in ip)


def only(login: str) -> Callable[[str], bool]:
    """Whether the device at an address is signed in as `login`. Asked again after a minute."""
    known: dict[str, tuple[float, bool]] = {}

    def check(ip: str) -> bool:
        at, yes = known.get(ip, (0.0, False))
        if time.time() - at > 60:
            try:
                yes = tailscale("whois", "--json", str(ipaddress.ip_address(ip)))["UserProfile"]["LoginName"] == login
            except (SystemExit, OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
                yes = False
            known[ip] = (time.time(), yes)
        return yes

    return check


def span(asked: str | None, size: int) -> tuple[int, int] | None:
    """The first and last byte to send. None when the range makes no sense."""
    match = re.fullmatch(r"bytes=(\d*)-(\d*)", asked or "")
    if not match or not (match[1] or match[2]):
        return 0, size - 1
    if not match[1]:
        return max(0, size - int(match[2])), size - 1
    first, last = int(match[1]), min(int(match[2] or size - 1), size - 1)
    return (first, last) if first <= last else None


PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8"><title>From the PC</title>
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="theme-color" content="#11141b">
<style>body{{margin:0 auto;max-width:640px;padding:20px 16px 48px;background:#11141b;color:#e8ebf2;font:17px/1.45 system-ui,sans-serif}}
h1{{font-size:24px;margin:8px 0 18px}}article{{background:#1b202a;border-radius:16px;overflow:hidden;margin:0 0 18px}}
img,video{{display:block;width:100%;max-height:70vh;object-fit:contain;background:#000}}audio{{display:block;width:calc(100% - 28px);margin:14px 14px 0}}
div{{padding:14px;overflow-wrap:anywhere}}small{{color:#a3acbd;display:block;margin:2px 0 12px}}
a{{display:block;padding:14px;border-radius:12px;background:#3b7cff;color:#fff;font-weight:600;text-align:center;text-decoration:none}}</style></head>
<body><h1>From the PC</h1>{cards}</body></html>"""


def page() -> bytes:
    cards = []
    for token, link in sorted(links().items(), key=lambda item: -item[1]["until"]):
        path = servable(link)
        if not path:
            continue
        name, to = html.escape(path.name), f"/{token}/{quote(path.name)}"
        kind = (mimetypes.guess_type(path.name)[0] or "").split("/")[0]
        shown = {
            "image": f'<img loading="lazy" alt="" src="{to}?view">',
            "video": f'<video controls playsinline preload="metadata" src="{to}?view"></video>',
            "audio": f'<audio controls preload="none" src="{to}?view"></audio>',
        }.get(kind, "")
        left_s = max(1, link["until"] - time.time())
        left = f"{max(1, round(left_s / 60))} min" if left_s < 3600 else f"{max(1, round(left_s / 3600))} h"
        about = f"{path.stat().st_size / 1e6:.1f} MB, here for {left}"
        cards.append(f'<article>{shown}<div>{name}<small>{about}</small><a href="{to}" download>Save</a></div></article>')
    return PAGE.format(cards="".join(cards) or "<p>Nothing here now. Ask an agent to send you a file.</p>").encode("utf-8")


def handler(may: Callable[[str], bool]) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 60
        caller = ""

        def handle(self) -> None:
            try:  # Tailscale's line comes before anything the caller sends. Without it, nobody is let in.
                if self.rfile.peek(6)[:6] == b"PROXY ":
                    words = self.rfile.readline(108).decode("ascii", "replace").split()
                    self.caller = words[2] if len(words) == 6 and words[1] in ("TCP4", "TCP6") else ""
                super().handle()
            except OSError:
                pass  # it hung up

        def note(self, what: str) -> None:
            """What was asked and how it went, never a link's address or who asked."""
            try:
                old = LOG.read_text(encoding="utf-8").splitlines()[-99:] if LOG.exists() else []
                agent = re.sub(r"[^ -~]", "", self.headers.get("User-Agent", ""))[:120]
                LOG.write_text("\n".join([*old, f"{time.strftime('%d %b %H:%M:%S')}  {what}  {agent}"]) + "\n", encoding="utf-8")
            except OSError:
                pass

        def refuse(self, code: int) -> None:
            self.note(f"refused {code}")
            self.send_response(code)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self) -> None:
            if not self.caller or not may(self.caller):
                return self.refuse(403)
            if self.path == "/":
                body = page()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "private, no-store")
                self.send_header("Content-Security-Policy", "default-src 'none'; img-src 'self'; media-src 'self'; style-src 'unsafe-inline'")
                self.end_headers()
                self.note("the page")
                self.wfile.write(b"" if self.command == "HEAD" else body)
                return None
            asked_for, _, how = self.path.partition("?")
            link = links().get(asked_for.split("/")[1])
            path = servable(link)
            if not path:
                return self.refuse(404)
            size, asked = path.stat().st_size, self.headers.get("Range")
            part = span(asked, size)
            if not part:
                return self.refuse(416)
            first, last = part
            self.send_response(206 if asked else 200)
            self.send_header("Content-Type", mimetypes.guess_type(path.name)[0] or "application/octet-stream")
            shown = how == "view" and re.match(r"(image/(?!svg)|video/|audio/)", mimetypes.guess_type(path.name)[0] or "")
            self.send_header("Content-Disposition", f"{'inline' if shown else 'attachment'}; filename*=UTF-8''{quote(path.name)}")
            self.send_header("Content-Length", str(last - first + 1))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", "private, no-store")
            if asked:
                self.send_header("Content-Range", f"bytes {first}-{last}/{size}")
            self.end_headers()
            if self.command == "HEAD":
                return None
            left = last - first + 1
            try:
                with path.open("rb") as file:
                    file.seek(first)
                    while left > 0 and (chunk := file.read(min(left, 1 << 20))):
                        self.wfile.write(chunk)
                        left -= len(chunk)
            except OSError:  # the device went away
                self.close_connection = True
            self.note(f"{path.name}: " + (f"stopped with {left / 1e6:.1f} MB to go" if left else f"sent {(last - first + 1) / 1e6:.1f} MB"))
            return None

        do_HEAD = do_GET

        def log_message(self, *_: object) -> None:
            pass

    return Handler


def serve() -> None:
    server = ThreadingHTTPServer(("127.0.0.1", LOCAL), handler(only(owner()[0])))
    server.daemon_threads = False  # closing waits for downloads that are still running
    server.timeout = 30
    while links():
        server.handle_request()
    server.server_close()
    if not links():  # a file sent just now has its own server, which needs the port
        tailscale("serve", f"--tcp={PORT}", "off")
        # Links are saved before their sender looks at the port. So one saved by now may have found it still open,
        # and gets it back here. A later one finds it closed and opens it itself.
        if links():
            start()


def answers() -> bool:
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{LOCAL}/", timeout=2)
    except urllib.error.HTTPError as e:
        return e.code == 403  # ours: it asks who is there
    except OSError:
        return False
    return False


def start() -> str:
    """Makes sure links work, and gives the address they start with."""
    if not answers():
        python = Path(sys.executable).with_name("pythonw.exe")
        argv = [str(python if python.exists() else sys.executable), "-I", str(Path(__file__).resolve()), "--serve"]
        quiet = {name: subprocess.DEVNULL for name in ("stdin", "stdout", "stderr")}
        try:  # it has to outlive the chat that starts it
            away = HIDDEN | getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0)
            subprocess.Popen(argv, creationflags=away, cwd=HOME, **quiet)
        except OSError:
            subprocess.Popen(argv, creationflags=HIDDEN, cwd=HOME, **quiet)
        until = time.time() + 15
        while not answers():
            if time.time() > until:
                raise SystemExit(f"the file server did not start (is something else on port {LOCAL}?)")
            time.sleep(0.3)
    number, here = owner()[1], f"127.0.0.1:{LOCAL}"
    now = (tailscale("serve", "status", "--json").get("TCP") or {}).get(str(PORT)) or {}
    if now.get("TCPForward") != here or now.get("ProxyProtocol") != 1:
        if now:
            tailscale("serve", f"--{'http' if now.get('HTTP') else 'tcp'}={PORT}", "off")
        tailscale("serve", "--bg", "--yes", f"--tcp={PORT}", "--proxy-protocol=1", f"tcp://{here}")
    return f"http://{number}:{PORT}"


def devices() -> dict[str, str]:
    """What each connection to Tern is: "here" for this PC, else the system Tailscale names, like "android"."""
    peers = (tailscale("status", "--json").get("Peer") or {}).values()
    systems = {ip: peer.get("OS") or "" for peer in peers for ip in peer.get("TailscaleIPs") or []}
    done = subprocess.run(["tern", "inspect", "--json"], capture_output=True, text=True, encoding="utf-8", timeout=20, creationflags=HIDDEN)
    found = {}
    for client in json.loads(done.stdout or "{}").get("clients", []):
        hop = (client["identity"]["hops"] or [{}])[-1]
        found[str(client["conn"])] = "here" if hop.get("method") == "local" else systems.get(hop.get("from"), "")
    return found


def register(paths: list[Path]) -> tuple[str, dict[str, dict]]:
    """Register active 1-hour links (deduplicating by path), start the server, and nudge Tern."""
    seen = {str(p).lower() for p in paths}
    kept = {t: link for t, link in recent().items() if str(link.get("path", "")).lower() not in seen}
    until = time.time() + KEEP_S
    new = {secrets.token_urlsafe(24): {"path": str(p), "size": p.stat().st_size, "until": until} for p in paths}
    save(kept | new)
    base = start()
    try:
        (PLUGIN / "open").touch()
    except OSError:
        pass  # no Tern here
    return base, new


def enqueue(paths: list[Path]) -> Path:
    """Drop a queue entry inside the workspace so sandboxed agents never need elevated approval."""
    QUEUE.mkdir(parents=True, exist_ok=True)
    target = QUEUE / f"{time.time_ns()}-{secrets.token_hex(4)}.json"
    part = target.with_suffix(".tmp")
    part.write_text(json.dumps({"paths": [str(p) for p in paths]}), encoding="utf-8")
    os.replace(part, target)
    return target


def drain() -> dict[str, object]:
    """Consume queued paths on the host, re-validating every path before serving."""
    paths: list[Path] = []
    if QUEUE.is_dir():
        for entry in sorted(QUEUE.glob("*.json")):
            try:
                doc = json.loads(entry.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                doc = {}
            try:
                entry.unlink(missing_ok=True)
            except OSError:
                continue
            asked = doc.get("paths") if isinstance(doc, dict) else None
            for raw in asked if isinstance(asked, list) else []:
                if not isinstance(raw, str):
                    continue
                try:
                    paths.append(allowed(raw))
                except SystemExit as exc:
                    print(f"skipped queued file: {exc}", file=sys.stderr)
    base = register(paths)[0] if paths else (start() if links() else "")
    return {"added": len(paths), "address": base, "devices": devices()}


def reopen(token: str) -> dict[str, object]:
    """Mint a fresh 1-hour link for a previously sent (even expired) item on the Downloads page."""
    entry = recent().get(token)
    if not entry or not isinstance(entry.get("path"), str):
        raise SystemExit("link not found or too old to re-request")
    path = allowed(entry["path"])
    base, _ = register([path])
    return {"address": base, "devices": devices()}


def _looks_sandboxed(exc: BaseException) -> bool:
    if isinstance(exc, PermissionError):
        return True
    msg = str(exc).lower()
    return any(
        hint in msg
        for hint in ("tailscale", "permission denied", "access is denied", "did not start")
    )


def main() -> None:
    ap = argparse.ArgumentParser(description="Links that save files from this PC to the owner's phone or laptop")
    ap.add_argument("files", nargs="*")
    ap.add_argument("--list", action="store_true", help="files with a link now, and the latest downloads")
    ap.add_argument("--stop", action="store_true", help="end every link and close the port")
    ap.add_argument("--queue", action="store_true", help="queue via workspace drop-box for the Downloads plugin")
    ap.add_argument("--drain", action="store_true", help=argparse.SUPPRESS)  # host plugin consumes queued drops
    ap.add_argument("--reopen", metavar="TOKEN", help=argparse.SUPPRESS)  # host plugin refreshes an expired item
    ap.add_argument("--page", action="store_true", help=argparse.SUPPRESS)  # for the Downloads page in Tern
    ap.add_argument("--serve", action="store_true", help=argparse.SUPPRESS)
    args = ap.parse_args()
    if args.serve:
        return serve()
    if args.drain:
        return print(json.dumps(drain()))
    if args.reopen:
        return print(json.dumps(reopen(args.reopen)))
    if args.page:
        return print(json.dumps({"address": start() if links() else "", "devices": devices()}))
    if args.stop:
        save({})
        tailscale("serve", f"--tcp={PORT}", "off")
        return print("all links are off")
    if args.list:
        for link in links().values():
            mins = max(1, round((link["until"] - time.time()) / 60))
            print(f"{link['path']}  ({mins} min left)")
        if LOG.exists():
            print("Lately:", *LOG.read_text(encoding="utf-8").splitlines()[-8:], sep="\n  ")
        return None
    if not args.files:
        ap.error("name at least one file")
    paths: list[Path] = []
    deferred_disk = False
    for name in args.files:
        try:
            paths.append(allowed(name))
        except PermissionError:
            # Strict sandboxes may block stat() on .t3/worktrees; host --drain re-validates on disk.
            paths.append(allowed(name, check_disk=False))
            deferred_disk = True
    if args.queue or deferred_disk:
        enqueue(paths)
        print(f"Queued {len(paths)} file(s) for the owner's Downloads page in Tern (ready in a few seconds, active for 1 h).")
        return None
    try:
        base, new = register(paths)
    except (PermissionError, OSError, SystemExit) as exc:
        if not _looks_sandboxed(exc):
            raise
        enqueue(paths)
        print(f"Queued {len(paths)} file(s) for the owner's Downloads page in Tern (ready in a few seconds, active for 1 h).")
        return None
    print("They are on the owner's Downloads page in Tern for 1 hour, with a Save button.", file=sys.stderr)
    for token, link in new.items():
        path = Path(link["path"])
        label = re.sub(r"([\[\]\\*_`])", r"\\\1", path.name)
        print(f"[⬇ Save {label} ({path.stat().st_size / 1e6:.1f} MB)]({base}/{token}/{quote(path.name)})")
    return None


if __name__ == "__main__":
    if sys.stdout:
        sys.stdout.reconfigure(encoding="utf-8")
    main()
