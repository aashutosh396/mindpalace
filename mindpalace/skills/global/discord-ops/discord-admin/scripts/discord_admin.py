#!/usr/bin/env python3
"""Discord server admin for the mindpalace agent, using THIS host's main bot token
(~/.mindpalace/secrets/bot_main.token). Stdlib only.

  discord_admin.py servers
  discord_admin.py channels [--guild G]
  discord_admin.py create-category NAME [--guild G]
  discord_admin.py create-channel NAME [--category C] [--topic T] [--voice] [--private] [--guild G]
  discord_admin.py rename CHANNEL NEW_NAME
  discord_admin.py move CHANNEL --category C [--position N]
  discord_admin.py topic CHANNEL TEXT
  discord_admin.py archive CHANNEL            # -> 🗄 ARCHIVE category, read-only (created if missing)
  discord_admin.py unarchive CHANNEL --category C
  discord_admin.py post CHANNEL TEXT
  discord_admin.py webhook CHANNEL [--name N] # prints a webhook URL (for logs / cron jobs)
  discord_admin.py project NAME [--intent "what the project agent does"] [--channels a,b,c] [--guild G]
                    # category "📁 NAME" + channels; the first channel becomes a mindpalace agent room
  discord_admin.py delete CHANNEL --yes       # ONLY when the owner explicitly asked to delete

CHANNEL / C accept an id, a #name, or a name fragment (must match exactly one).
--guild defaults to config.discord.guild_id, else the only server the bot is in.
"""
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

HOME = Path(os.environ.get("MINDPALACE_HOME", Path.home() / ".mindpalace")).expanduser()
API = "https://discord.com/api/v10"
SEND = (1 << 11) | (1 << 38) | (1 << 35)      # send messages / in threads / create threads
VIEW = 1 << 10


def token():
    return (HOME / "secrets" / "bot_main.token").read_text().strip()


def call(method, path, body=None):
    for _ in range(6):
        req = urllib.request.Request(
            API + path, method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Authorization": f"Bot {token()}", "Content-Type": "application/json",
                     "User-Agent": "DiscordBot (https://github.com/aashutosh396/mindpalace, 1.0)",
                     "X-Audit-Log-Reason": "mindpalace agent"})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                raw = r.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            if e.code == 429:
                time.sleep(float(json.loads(e.read() or b"{}").get("retry_after", 2)) + 0.3)
                continue
            sys.exit(f"Discord said {e.code} on {method} {path}: {e.read()[:300].decode(errors='replace')}")
    sys.exit("rate limited too long")


def arg(flag, default=None):
    if flag in sys.argv:
        i = sys.argv.index(flag)
        return sys.argv[i + 1] if i + 1 < len(sys.argv) else default
    return default


def guild_id():
    g = arg("--guild")
    if g:
        return g
    try:
        g = json.loads((HOME / "config.json").read_text()).get("discord", {}).get("guild_id")
        if g:
            return str(g)
    except Exception:
        pass
    gs = call("GET", "/users/@me/guilds")
    if len(gs) != 1:
        sys.exit("bot is in several servers; pass --guild: " + ", ".join(f"{g['name']}={g['id']}" for g in gs))
    return gs[0]["id"]


def chans(g):
    return call("GET", f"/guilds/{g}/channels")


def find(g, ref, kind=None):
    ref = str(ref).lstrip("#").strip()
    cs = [c for c in chans(g) if kind is None or (c["type"] == 4) == (kind == "category")]
    for c in cs:
        if c["id"] == ref:
            return c
    exact = [c for c in cs if c["name"].lower() == ref.lower()]
    if len(exact) == 1:
        return exact[0]
    part = [c for c in cs if ref.lower() in c["name"].lower()]
    if len(part) == 1:
        return part[0]
    what = "category" if kind == "category" else "channel"
    sys.exit(f"no single {what} matches {ref!r}: " + ", ".join(c["name"] for c in (exact or part)[:8]))


def category(g, ref, create=False):
    if not ref:
        return None
    try:
        return find(g, ref, "category")
    except SystemExit:
        if not create:
            raise
        return call("POST", f"/guilds/{g}/channels", {"name": ref, "type": 4})


def out(o):
    print(json.dumps(o, indent=1, ensure_ascii=False) if not isinstance(o, str) else o)


def main():
    if len(sys.argv) < 2 or sys.argv[1] in ("-h", "--help"):
        print(__doc__)
        return
    cmd, a = sys.argv[1], [x for x in sys.argv[2:]]
    if cmd == "servers":
        out([{"id": g["id"], "name": g["name"]} for g in call("GET", "/users/@me/guilds")])
        return
    g = guild_id()
    if cmd == "channels":
        cs = chans(g)
        cats = sorted([c for c in cs if c["type"] == 4], key=lambda c: c["position"])
        for cat in [{"id": None, "name": "(no category)"}] + cats:
            kids = sorted([c for c in cs if c.get("parent_id") == cat["id"] and c["type"] != 4], key=lambda c: c["position"])
            if kids or cat["id"]:
                print(cat["name"] + (f"  [{cat['id']}]" if cat["id"] else ""))
                for k in kids:
                    print(f"   {'🔊' if k['type'] == 2 else '#'}{k['name']}  [{k['id']}]")
    elif cmd == "create-category":
        out(call("POST", f"/guilds/{g}/channels", {"name": a[0], "type": 4})["id"])
    elif cmd == "create-channel":
        body = {"name": a[0], "type": 2 if "--voice" in a else 0}
        cat = category(g, arg("--category"), create=True)
        if cat:
            body["parent_id"] = cat["id"]
        if arg("--topic"):
            body["topic"] = arg("--topic")
        if "--private" in a:
            me = call("GET", "/users/@me")["id"]
            body["permission_overwrites"] = [{"id": g, "type": 0, "deny": str(VIEW), "allow": "0"},
                                             {"id": me, "type": 1, "allow": str(VIEW | SEND), "deny": "0"}]
        c = call("POST", f"/guilds/{g}/channels", body)
        out({"id": c["id"], "name": c["name"], "url": f"https://discord.com/channels/{g}/{c['id']}"})
    elif cmd == "rename":
        c = find(g, a[0])
        out(call("PATCH", f"/channels/{c['id']}", {"name": a[1]})["name"])
    elif cmd == "move":
        c = find(g, a[0])
        body = {"parent_id": category(g, arg("--category"), create=True)["id"]}
        if arg("--position"):
            body["position"] = int(arg("--position"))
        out(call("PATCH", f"/channels/{c['id']}", body)["name"] + " moved")
    elif cmd == "topic":
        c = find(g, a[0])
        call("PATCH", f"/channels/{c['id']}", {"topic": " ".join(a[1:])})
        out("topic set")
    elif cmd == "archive":
        c = find(g, a[0])
        arch = next((x for x in chans(g) if x["type"] == 4 and "archive" in x["name"].lower()), None) \
            or call("POST", f"/guilds/{g}/channels", {"name": "🗄 ARCHIVE", "type": 4})
        call("PATCH", f"/channels/{c['id']}", {"parent_id": arch["id"]})
        call("PUT", f"/channels/{c['id']}/permissions/{g}", {"type": 0, "deny": str(SEND), "allow": "0"})
        out(f"#{c['name']} archived (read-only, history kept)")
    elif cmd == "unarchive":
        c = find(g, a[0])
        call("PATCH", f"/channels/{c['id']}", {"parent_id": category(g, arg("--category"), create=True)["id"]})
        call("DELETE", f"/channels/{c['id']}/permissions/{g}")
        out(f"#{c['name']} restored")
    elif cmd == "post":
        c = find(g, a[0])
        out(call("POST", f"/channels/{c['id']}/messages", {"content": " ".join(a[1:])[:2000]})["id"])
    elif cmd == "webhook":
        c = find(g, a[0])
        w = call("POST", f"/channels/{c['id']}/webhooks", {"name": arg("--name", "mindpalace")})
        out(f"https://discord.com/api/webhooks/{w['id']}/{w['token']}")
    elif cmd == "project":
        name = a[0]
        subs = [s.strip() for s in (arg("--channels") or f"{name},{name}-logs").split(",") if s.strip()]
        cat = call("POST", f"/guilds/{g}/channels", {"name": f"📁 {name}", "type": 4})
        made = [call("POST", f"/guilds/{g}/channels", {"name": s, "type": 0, "parent_id": cat["id"]}) for s in subs]
        res = {"category": cat["id"], "channels": {m["name"]: m["id"] for m in made}}
        intent = arg("--intent")
        if intent:                                   # first channel = a mindpalace agent room
            r = subprocess.run([sys.executable, "-m", "mindpalace.cli", "add-scope", name, made[0]["id"],
                                "--intent", intent, "--tier", "full"], capture_output=True, text=True, timeout=300)
            res["agent_room"] = "created" if r.returncode == 0 else ("failed: " + (r.stderr or r.stdout)[-300:])
        out(res)
    elif cmd == "delete":
        if "--yes" not in a:
            sys.exit("refusing: deleting a channel destroys its history. Re-run with --yes ONLY if the owner asked.")
        c = find(g, a[0])
        call("DELETE", f"/channels/{c['id']}")
        out(f"#{c['name']} deleted")
    else:
        sys.exit(f"unknown command {cmd!r}\n" + __doc__)


if __name__ == "__main__":
    main()
