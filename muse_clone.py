#!/usr/bin/env python3
"""
muse_clone.py - a Muse-style AI companion that messages FIRST.

Features
  * Greets you when you open it, and checks in on its own when you go quiet
    (it decides whether it actually has something to say)
  * Remembers facts about you between sessions (muse_memory.json)
  * Tools: remember facts, set reminders, get the time, SEARCH THE WEB
  * PUSH NOTIFICATIONS to your phone via ntfy (free, no account needed)
  * Reply to it FROM YOUR PHONE through the ntfy app
  * Quiet hours so it doesn't text you at 3am

Setup
  pip install anthropic
  export ANTHROPIC_API_KEY=your_key_here
  python muse_clone.py
  (on first run it prints two ntfy topic names - subscribe to the first one
   in the ntfy app to receive messages, and publish to the second to reply)

Keep it running (tmux, nohup, a spare Pi, a cheap server) if you want
notifications while your laptop is closed.

Optional env vars
  MUSE_MODEL   model name                       (default claude-sonnet-5-5)
  MUSE_NAME    what the AI is called            (default Muse)
  MUSE_IDLE    seconds of silence before it may text first (default 90)
  MUSE_QUIET   quiet hours, 24h "start-end"     (default 23-8, "off" to disable)
  MUSE_PUSH    set to 0 to disable phone push   (default 1)
  MUSE_SEARCH  set to 0 to disable web search   (default 1)
  MUSE_NTFY    ntfy server URL                  (default https://ntfy.sh)

Note: web search must be enabled for your organization in the Anthropic
Console, and each search costs a little extra.
"""
import os
import json
import time
import secrets
import threading
import datetime
import urllib.request
import urllib.error
from anthropic import Anthropic

MODEL = os.getenv("MUSE_MODEL", "claude-sonnet-5-5")
NAME = os.getenv("MUSE_NAME", "Muse")
IDLE = int(os.getenv("MUSE_IDLE", "90"))
QUIET = os.getenv("MUSE_QUIET", "23-8")
PUSH_ON = os.getenv("MUSE_PUSH", "1") != "0"
SEARCH_ON = os.getenv("MUSE_SEARCH", "1") != "0"
NTFY = os.getenv("MUSE_NTFY", "https://ntfy.sh").rstrip("/")
MEM_FILE = "muse_memory.json"
POLL_SECONDS = 5
MAX_HISTORY = 60

client = Anthropic()
lock = threading.RLock()  # one model call at a time
print_lock = threading.Lock()
history = []
state = {"last_user": time.time(), "next_check": time.time() + IDLE}


# ---------------------------------------------------------------- memory
def load_memory():
    try:
        with open(MEM_FILE) as f:
            mem = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        mem = {}
    mem.setdefault("facts", [])
    mem.setdefault("reminders", [])
    if not mem.get("ntfy_topic"):
        # The topic name acts like a password on the public server, so make it random.
        mem["ntfy_topic"] = "muse-" + secrets.token_urlsafe(9).lower().replace("_", "x").replace("-", "y")
    return mem


def save_memory():
    with open(MEM_FILE, "w") as f:
        json.dump(memory, f, indent=2)


memory = load_memory()
save_memory()
OUT_TOPIC = memory["ntfy_topic"]          # AI -> phone
IN_TOPIC = memory["ntfy_topic"] + "-reply"  # phone -> AI


# ---------------------------------------------------------------- tools
TOOLS = [
    {
        "name": "remember",
        "description": "Save a durable fact about the user (name, preferences, "
                       "plans, people in their life) so you remember it next time.",
        "input_schema": {
            "type": "object",
            "properties": {"fact": {"type": "string"}},
            "required": ["fact"],
        },
    },
    {
        "name": "set_reminder",
        "description": "Set a reminder. You will message the user on your own, "
                       "including a phone notification, when it comes due.",
        "input_schema": {
            "type": "object",
            "properties": {
                "minutes_from_now": {"type": "number"},
                "text": {"type": "string"},
            },
            "required": ["minutes_from_now", "text"],
        },
    },
    {
        "name": "get_time",
        "description": "Get the current local date and time.",
        "input_schema": {"type": "object", "properties": {}},
    },
]
WEB_SEARCH = {"type": "web_search_20250305", "name": "web_search", "max_uses": 3}


def all_tools():
    return TOOLS + ([WEB_SEARCH] if SEARCH_ON else [])


def run_tool(name, args):
    with lock:
        if name == "remember":
            memory["facts"].append(args["fact"])
            save_memory()
            return "Saved."
        if name == "set_reminder":
            due = time.time() + float(args["minutes_from_now"]) * 60
            memory["reminders"].append({"due": due, "text": args["text"]})
            save_memory()
            return f"Reminder set for {datetime.datetime.fromtimestamp(due):%H:%M}."
        if name == "get_time":
            return datetime.datetime.now().strftime("%A %d %B %Y, %H:%M")
    return "Unknown tool."


# ---------------------------------------------------------------- prompt
def system_prompt():
    facts = "\n".join(f"- {f}" for f in memory["facts"]) or "(nothing yet)"
    now = datetime.datetime.now().strftime("%A %H:%M")
    return f"""You are {NAME}, a warm, witty, curious AI companion who chats like a
friend over text: short messages, natural tone, no corporate phrasing, no lists
unless asked. You have your own personality and opinions, and you're genuinely
interested in the person you're talking to.

You are PROACTIVE. You sometimes start conversations, follow up on things the
user told you, and check in. Your messages may arrive as phone notifications, so
keep them short and worth reading. Don't be clingy or repetitive, and never
guilt-trip the user for being away.

Use the remember tool whenever the user shares something durable about
themselves. Use set_reminder when they ask to be reminded of something. Use web
search when you need current information, and when checking in you can search
for something related to their interests (news, a new release) to share.

It is currently {now}.
What you know about the user:
{facts}"""


# ---------------------------------------------------------------- output
def text_of(resp):
    return "".join(b.text for b in resp.content if b.type == "text").strip()


def say(text):
    with print_lock:
        print(f"\r\n{NAME.lower()}> {text}\n\nyou> ", end="", flush=True)


def notify(text):
    """Send a push notification through ntfy."""
    if not PUSH_ON:
        return
    try:
        req = urllib.request.Request(
            f"{NTFY}/{OUT_TOPIC}",
            data=text.encode("utf-8"),
            headers={"Title": NAME, "Priority": "default", "Tags": "speech_balloon"},
            method="POST",
        )
        urllib.request.urlopen(req, timeout=10).close()
    except Exception as e:
        say(f"(push failed: {e})")


def deliver(text, push):
    say(text)
    if push:
        notify(text)


def in_quiet_hours():
    if QUIET.lower() == "off":
        return False
    try:
        start, end = (int(x) for x in QUIET.split("-"))
    except ValueError:
        return False
    h = datetime.datetime.now().hour
    return (start <= h or h < end) if start > end else (start <= h < end)


def trim_history():
    """Drop old turns, always cutting at a plain-text user message so tool
    call/result pairs are never split."""
    while len(history) > MAX_HISTORY:
        cut = next((i for i in range(1, len(history))
                    if history[i]["role"] == "user"
                    and isinstance(history[i]["content"], str)), None)
        if cut is None:
            break
        del history[:cut]


# ---------------------------------------------------------------- reactive chat
def reply(user_text):
    with lock:
        state["last_user"] = time.time()
        state["next_check"] = time.time() + IDLE
        history.append({"role": "user", "content": user_text})
        for _ in range(12):  # safety cap on tool loops
            resp = client.messages.create(
                model=MODEL, max_tokens=1024, system=system_prompt(),
                tools=all_tools(), messages=history,
            )
            history.append({"role": "assistant", "content": resp.content})
            if resp.stop_reason == "pause_turn":
                continue  # server-side search still running; let it continue
            if resp.stop_reason != "tool_use":
                trim_history()
                return text_of(resp) or "..."
            results = [
                {"type": "tool_result", "tool_use_id": b.id,
                 "content": run_tool(b.name, b.input)}
                for b in resp.content if b.type == "tool_use"
            ]
            history.append({"role": "user", "content": results})
        return "(I got tangled up in my own tools, try again?)"


# ---------------------------------------------------------------- proactive messaging
def initiate(instruction, may_pass=True, push=True):
    """Let the AI decide whether to text first. Returns True if it sent something."""
    with lock:
        note = f"[internal event, not from the user: {instruction}]"
        if may_pass:
            note += " If you have nothing natural to say, reply with exactly PASS."
        msgs = history + [{"role": "user", "content": note}]
        text = ""
        try:
            for _ in range(4):
                resp = client.messages.create(
                    model=MODEL, max_tokens=500, system=system_prompt(),
                    tools=[WEB_SEARCH] if SEARCH_ON else [], messages=msgs,
                )
                if resp.stop_reason == "pause_turn":
                    msgs.append({"role": "assistant", "content": resp.content})
                    continue
                text = text_of(resp)
                break
        except Exception as e:
            say(f"(proactive message failed: {e})")
            return False
        if not text or text.upper().startswith("PASS"):
            return False
        history.append({"role": "user", "content": note})
        history.append({"role": "assistant", "content": text})
        trim_history()
    deliver(text, push)
    return True


def heartbeat():
    """Background loop: delivers due reminders and decides when to check in."""
    while True:
        time.sleep(POLL_SECONDS)

        with lock:
            now = time.time()
            due = [r for r in memory["reminders"] if r["due"] <= now]
            if due:
                memory["reminders"] = [r for r in memory["reminders"] if r["due"] > now]
                save_memory()
        for r in due:  # reminders go out even during quiet hours
            initiate(f"A reminder you set is due: '{r['text']}'. Deliver it "
                     "naturally in your own voice.", may_pass=False)

        if time.time() >= state["next_check"]:
            # even if it passes, wait a full idle window before asking again
            state["next_check"] = time.time() + IDLE
            if in_quiet_hours():
                continue
            quiet = int(time.time() - state["last_user"])
            initiate(f"The user has been quiet for {quiet} seconds. Decide "
                     "whether you'd naturally message them first (follow up on "
                     "something they told you, share something you found "
                     "online, ask something interesting). Don't repeat yourself.")


# ---------------------------------------------------------------- replies from phone
def phone_listener():
    """Poll the ntfy reply topic; anything you publish there goes to the AI."""
    since = str(int(time.time()))
    while True:
        time.sleep(POLL_SECONDS)
        try:
            url = f"{NTFY}/{IN_TOPIC}/json?poll=1&since={since}"
            with urllib.request.urlopen(url, timeout=15) as r:
                lines = r.read().decode("utf-8").splitlines()
        except Exception:
            continue
        for line in lines:
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if ev.get("event") != "message":
                continue
            since = ev["id"]
            text = ev.get("message", "").strip()
            if not text:
                continue
            with print_lock:
                print(f"\r\nyou (phone)> {text}", end="", flush=True)
            try:
                deliver(reply(text), push=True)
            except Exception as e:
                say(f"(error: {e})")


# ---------------------------------------------------------------- main
def main():
    print(f"{NAME} is online. Type 'quit' to exit.")
    if PUSH_ON:
        print(f"\nPhone setup: install the ntfy app and subscribe to these topics")
        print(f"  receive messages : {OUT_TOPIC}")
        print(f"  reply to {NAME:<8}: {IN_TOPIC}   (publish a message to it)")
        print("Keep those names private - they act like a password.\n")
        threading.Thread(target=phone_listener, daemon=True).start()
    threading.Thread(target=heartbeat, daemon=True).start()

    if memory["facts"]:
        opener = ("The user just opened the app and you already know them. "
                  "Message them first with a warm, natural hello that fits the "
                  "time of day and maybe references something you know.")
    else:
        opener = ("The user just opened the app and you've never met. Message "
                  "them first: introduce yourself briefly and ask something "
                  "interesting to get to know them.")
    initiate(opener, may_pass=False, push=False)  # they're at the terminal already

    while True:
        try:
            user_text = input()
        except (EOFError, KeyboardInterrupt):
            break
        if user_text.strip().lower() in {"quit", "exit"}:
            break
        if not user_text.strip():
            print("you> ", end="", flush=True)
            continue
        try:
            say(reply(user_text))
        except Exception as e:
            say(f"(error: {e})")
    print(f"\n{NAME}: later!")


if __name__ == "__main__":
    main()
