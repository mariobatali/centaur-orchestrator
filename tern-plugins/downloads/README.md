# Downloads (Tern plugin)

The files your agents made for you, with a **Save** button that works on a phone. Tern's own browser can't
save files, so on Android **Save** opens Chrome and Chrome does the saving.

<img src="../../docs/plugins/downloads.png" width="320" alt="The Downloads page on a phone: a picture with its preview, a clip and a song, each with Save and View, and an expired file with Re-request. Made-up files.">

An agent, or you, sends files with:

```powershell
uv run --offline --no-project python <this repo>\tern-plugins\downloads\send_file.py clip.mp4 song.wav
```

The page opens by itself once something was sent. Links last an hour. The newest 15 expired files stay listed for up
to a week, and **Re-request** opens one for another hour. The arrows at the top (or **R**) look again, and
**Sessions** opens that page. The layout uses Tern's own elements, because the phone app
ignores `downloads.css`, which only polishes the desktop.

## Setup

```powershell
tern plugin link <this repo>\tern-plugins\downloads
```

It needs [uv](https://docs.astral.sh/uv/), PowerShell 7 (`pwsh`), and [Tailscale](https://tailscale.com) on this computer and the phone, signed in to
the same account. Built and tested on Windows with an Android phone.

Then tell your agents about it, for example in `AGENTS.md`: "Send me every file you make for me with `send_file.py`."

## Who can open a link

- **Only your devices.** Tailscale says which account a caller is signed in to, and only yours gets an answer.
  Nothing is on the public internet. This guards against other devices, not against programs already running on this
  computer: those can reach the local port, and could read the files anyway.
- **Only files you sent.** Each has its own random link. The file must be in the folder that holds this repo or in
  T3 Code's worktrees (`~/.t3/worktrees`), and be a picture, clip, track, document, archive or app. To allow other
  folders instead of those two, list them in `SEND_FILE_ROOTS` (separated like `PATH`). Each download checks this again.
- **Only while needed.** The server starts with the first link. After the last one ends it lets running downloads
  finish, then closes the port. `send_file.py --list` shows what is open, and `--stop` ends it all.

It uses port 8090 on your tailnet (`tailscale serve`) and 18090 on this computer. A sandboxed agent that can't reach
Tailscale leaves a note in `tern-plugins/.send-queue/`, and the page picks it up after checking the file again.

Tests, from this folder: `uv run --no-project python -m unittest send_file_test`
