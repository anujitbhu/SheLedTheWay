#!/usr/bin/env python3
"""SheLedTheWay review board.

A small web app that shows every story's progress through the six pipeline
stages, lets the owner review scripts and videos, and edit the agent prompts.
It reads and writes the git repo it lives in; git is the only database.

Standard library only. Run:  python3 webapp/app.py
Settings come from the environment (see webapp/DEPLOY.md):
  SLTW_PASSWORD  login password (required)
  SLTW_SECRET    random string used to sign the session cookie (required)
  SLTW_PORT      port on 127.0.0.1 (default 8787)
  SLTW_GIT_SYNC  "0" turns off git pull/commit/push (for local testing)
"""
import contextlib, csv, hashlib, hmac, html, io, json, mimetypes, os, re, sqlite3, subprocess, sys, threading, time
from datetime import datetime, timedelta, timezone
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

REPO = Path(__file__).resolve().parent.parent
PASSWORD = os.environ.get("SLTW_PASSWORD", "")
SECRET = os.environ.get("SLTW_SECRET", "").encode()
PORT = int(os.environ.get("SLTW_PORT", "8787"))
GIT_SYNC = os.environ.get("SLTW_GIT_SYNC", "1") != "0"
IST = timezone(timedelta(hours=5, minutes=30))
SESSION_DAYS = 14
GIT_LOCK = threading.Lock()
SYNC = {"at": None, "ok": True, "msg": "not yet synced"}
APP_MTIME = Path(__file__).stat().st_mtime

STAGES = ["Research", "Draft", "Video", "Voice", "Review", "Publish"]
QUEUE_FIELDS = ["date", "time_ist", "format", "media", "pack", "voice", "status"]
REVIEW_FIELDS = ["date", "stage", "decision", "note", "at_ist"]
MEDIA_DIRS = ("reels", "carousels")
V2_DIR = REPO / "v2"


# ---------- git ----------
def git(*args, check=False):
    p = subprocess.run(["git", *args], cwd=REPO, capture_output=True, text=True, timeout=120)
    if check and p.returncode != 0:
        raise RuntimeError((p.stderr or p.stdout).strip()[-400:])
    return p.stdout.strip()


def pull():
    if not GIT_SYNC:
        return
    with GIT_LOCK:
        try:
            git("pull", "--rebase", "--autostash", check=True)
            SYNC.update(at=now(), ok=True, msg="in sync with GitHub")
        except Exception as e:  # keep serving the last good copy
            SYNC.update(at=now(), ok=False, msg=f"git pull failed: {e}")


def commit_push(message, paths):
    """Commit the given paths and push. Returns a message for the owner."""
    if not GIT_SYNC:
        return "Saved (git sync is off)."
    with GIT_LOCK:
        try:
            git("add", "--", *paths, check=True)
            if not git("status", "--porcelain", "--", *paths):
                return "Nothing changed."
            git("commit", "-m", message, "--", *paths, check=True)
            git("pull", "--rebase", "--autostash", check=True)
            git("push", check=True)
            SYNC.update(at=now(), ok=True, msg="in sync with GitHub")
            return "Saved and pushed."
        except Exception as e:
            SYNC.update(at=now(), ok=False, msg=f"git failed: {e}")
            return f"Saved on the server, but git failed: {e}"


def sync_loop():
    while True:
        pull()
        if Path(__file__).stat().st_mtime != APP_MTIME:
            with GIT_LOCK:  # let any save in progress finish, then let systemd restart us
                os._exit(3)
        time.sleep(120)


# ---------- jobs (server-side generation) ----------
JOBS_DB = Path(os.environ.get("SLTW_JOBS_DB", str(Path.home() / ".local/share/sheledtheway/jobs.db")))
JOB_TYPES = ("render", "answer")
RENDER_TIMEOUT = 900
TECH_RE = re.compile(r"\b(chip|chips|semiconductor|processor|transistor|software|computer|compiler|AMD|NVIDIA|Cisco|IBM|ARM)\b", re.I)


@contextlib.contextmanager
def jdb():
    """Commit on success and always close: sqlite3's own `with` leaves the connection (and its file handle) open."""
    JOBS_DB.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(JOBS_DB, timeout=30)
    c.row_factory = sqlite3.Row
    try:
        with c:
            yield c
    finally:
        c.close()


def init_jobs():
    with jdb() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS jobs(
            id INTEGER PRIMARY KEY AUTOINCREMENT, type TEXT, date TEXT, args TEXT DEFAULT '{}',
            status TEXT DEFAULT 'queued', log TEXT DEFAULT '', result TEXT DEFAULT '',
            created_at TEXT, started_at TEXT, finished_at TEXT)""")
        # a job left 'running' by a restart cannot be resumed: mark it failed, owner can re-queue
        c.execute("UPDATE jobs SET status='failed', finished_at=?, log=log||'\n[interrupted by restart]' WHERE status='running'",
                  (now().isoformat(timespec="seconds"),))


def enqueue(jtype, date, args=None):
    if jtype not in JOB_TYPES or not re.fullmatch(r"\d{4}-\d{2}-\d{2}|-", date):
        return "Bad job request."
    a = json.dumps(args or {})
    with jdb() as c:
        if c.execute("SELECT 1 FROM jobs WHERE type=? AND date=? AND (?='render' OR args=?) AND status IN ('queued','running')",
                     (jtype, date, jtype, a)).fetchone():
            return f"A {jtype} job for {date} is already queued or running."
        c.execute("INSERT INTO jobs(type,date,args,created_at) VALUES(?,?,?,?)",
                  (jtype, date, json.dumps(args or {}), now().isoformat(timespec="seconds")))
    return f"{jtype.capitalize()} queued for {date}."


def job_log(jid, text):
    with jdb() as c:
        c.execute("UPDATE jobs SET log=log||? WHERE id=?", (text, jid))


def render_job(jid, date, args):
    """Render a story's media from its approved pack. Ends at 'Awaiting approval'; never approves."""
    pull()
    st = next((x for x in stories() if x["date"] == date), None)
    if not st or not st["pack"]:
        raise RuntimeError("no pack for this date")
    q = st["queue"]
    if q and q["status"] in ("Approved", "Publishing", "Published", "Held"):
        raise RuntimeError(f"queue status is {q['status']}; refusing to overwrite live or approved media")
    script_ok = st["script"] and st["script"]["decision"] == "Approved"
    if not (script_ok or (q and q["status"] == "Changes requested")):
        raise RuntimeError("script is not approved and no media changes were requested")
    pack = st["pack"]
    stem = pack.stem
    fmt = st["row"].get("format", "")
    if fmt == "Reel":
        out_rel = f"reels/{stem}.mp4"
        out = REPO / out_rel
        if out.exists():
            drafts = REPO / "reels/drafts"
            drafts.mkdir(parents=True, exist_ok=True)
            out.replace(drafts / f"{stem}-{now().strftime('%Y%m%d-%H%M%S')}.mp4")
        cmd = [sys.executable, "render/cine.py", "reel", str(pack.relative_to(REPO)), out_rel]
        commit_paths = [out_rel]
    else:
        out_rel = f"carousels/{stem}"
        out = REPO / out_rel
        for old in out.glob("*.png"):  # stale slides must not survive a shorter re-render
            old.unlink()
        motif = args.get("motif") or ("circuit" if TECH_RE.search(st["text"][:800]) else "rays")
        if motif not in ("circuit", "rays"):
            motif = "rays"
        cmd = [sys.executable, "render/cine.py", "carousel", str(pack.relative_to(REPO)), out_rel + "/", "--motif", motif]
        commit_paths = [out_rel]
    job_log(jid, "$ " + " ".join(cmd) + "\n")
    p = subprocess.run(cmd, cwd=REPO, capture_output=True, text=True, timeout=RENDER_TIMEOUT)
    job_log(jid, (p.stdout + p.stderr)[-3000:])
    if p.returncode != 0:
        raise RuntimeError(f"renderer exited {p.returncode}")
    if fmt == "Reel":
        if not out.is_file() or out.stat().st_size < 100_000:
            raise RuntimeError("renderer produced no usable mp4")
    else:
        n = len(list(out.glob("*.png")))
        if n < 1:
            raise RuntimeError("renderer produced no slides")
        job_log(jid, f"{n} slide(s) written\n")
    pull()
    queue = read_csv("publish/queue.csv", QUEUE_FIELDS)
    row = next((r for r in queue if r["date"] == date), None)
    if not row:
        row = dict(date=date, time_ist="19:30", format="", media="", pack="", voice="no", status="")
        queue.append(row)
    row.update(format="Reel" if fmt == "Reel" else "Carousel", media=out_rel,
               pack=str(pack.relative_to(REPO)), voice="no", status="Awaiting approval")
    write_csv("publish/queue.csv", QUEUE_FIELDS, queue)
    msg = commit_push(f"video: {date} {stem[11:]}", ["publish/queue.csv"] + commit_paths)
    job_log(jid, msg + "\n")
    return out_rel


def run_job(j):
    jid = j["id"]
    with jdb() as c:
        c.execute("UPDATE jobs SET status='running', started_at=? WHERE id=?", (now().isoformat(timespec="seconds"), jid))
    status, result = "done", ""
    try:
        args = json.loads(j["args"] or "{}")
        if j["type"] == "render":
            result = render_job(jid, j["date"], args)
        elif j["type"] == "answer":
            rel = args["file"]
            result = (answer_chat if "/chat/" in rel else answer_alternatives)(jid, rel)
    except Exception as e:
        status, result = "failed", str(e)[:300]
        job_log(jid, f"FAILED: {result}\n")
    with jdb() as c:
        c.execute("UPDATE jobs SET status=?, result=?, finished_at=? WHERE id=?",
                  (status, result, now().isoformat(timespec="seconds"), jid))


def worker_loop():
    init_jobs()
    while True:
        try:
            scan_requests()
            with jdb() as c:
                j = c.execute("SELECT * FROM jobs WHERE status='queued' ORDER BY id LIMIT 1").fetchone()
            if j:
                run_job(j)
                continue
        except Exception as e:
            sys.stderr.write(f"worker error: {e}\n")
        time.sleep(3)


def jobs_page(jid=None):
    with jdb() as c:
        if jid:
            j = c.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
            if not j:
                return None
            body = (f'<h1>Job {j["id"]}: {E(j["type"])} {E(j["date"])}</h1>'
                    f'<p class="meta">{E(j["status"])} · created {E(j["created_at"] or "")} · finished {E(j["finished_at"] or "-")}</p>'
                    f'<pre style="white-space:pre-wrap;background:#161018;color:#eee;padding:12px;border-radius:6px">{E(j["log"] or "(no output yet)")}</pre>'
                    f'<p><a class="btn" href="/jobs">All jobs</a></p>')
            if j["status"] in ("queued", "running"):
                body = '<meta http-equiv="refresh" content="4">' + body
            return page(f"Job {jid}", body)
        rows = c.execute("SELECT * FROM jobs ORDER BY id DESC LIMIT 40").fetchall()
    live = any(r["status"] in ("queued", "running") for r in rows)
    trs = "".join(f'<tr><td><a href="/jobs/{r["id"]}">#{r["id"]}</a></td><td>{E(r["type"])}</td><td>{E(r["date"])}</td>'
                  f'<td>{E(r["status"])}</td><td>{E(r["result"] or "")}</td><td>{E(r["created_at"] or "")}</td></tr>' for r in rows) \
        or "<tr><td>No jobs yet.</td></tr>"
    body = (('<meta http-equiv="refresh" content="5">' if live else "") +
            f"<h1>Jobs</h1><table><tr><th>ID</th><th>Type</th><th>Date</th><th>Status</th><th>Result</th><th>Queued</th></tr>{trs}</table>")
    return page("Jobs", body)


def render_card(s, token):
    q = s["queue"]
    if not s["pack"] or (q and q["status"] in ("Approved", "Publishing", "Published", "Held")):
        return ""
    script_ok = s["script"] and s["script"]["decision"] == "Approved"
    if not (script_ok or (q and q["status"] == "Changes requested")):
        return '<div class="card meta">Approve the script to enable rendering.</div>'
    motif = ('<label class="meta">Motif <select name="motif"><option value="">auto</option>'
             '<option>rays</option><option>circuit</option></select></label> ' if s["row"].get("format") != "Reel" else "")
    label = "Re-render media" if s["media"] else "Render media"
    return (f'<form class="review" method="post" action="/job/render"><h3>Generate on server</h3>'
            f'<input type="hidden" name="csrf" value="{token}"><input type="hidden" name="date" value="{E(s["date"])}">'
            f'{motif}<button class="alt">{label}</button>'
            f'<p class="meta">Takes about a minute. Result lands as "Awaiting approval"; you still approve it yourself. '
            f'<a href="/jobs">See jobs</a></p></form>')


def do_render(form):
    d = form.get("date", "")
    args = {"motif": form["motif"]} if form.get("motif") in ("rays", "circuit") else {}
    return enqueue("render", d, args)


# ---------- local-LLM answers for the owner's board requests ----------
# Model: Phoneme AI gateway (llama3.2:3b, CPU, 4096-token context, 1024-token output). Prompts are kept short;
# one generation per call; options are checked against the pack so the small model cannot invent figures.
LLM_ENV = Path.home() / ".config/sheledtheway/llm.env"
SECTION_RULES = {
    "On-screen hook": "At most two short sentences (about 15 words). Works with sound off. True to the story.",
    "Slides": "The full numbered slide list, one beat per slide, in the same format as the current text.",
    "Voiceover": "80 to 100 words in the same line format as the current text. Ends with \"She led the way.\" Her full name appears in the first two sentences.",
    "Caption": "Keyword-first opening within 125 characters, a save/send line, then 3 to 5 hashtags.",
    "SEO": "The full SEO block in the same field format as the current text.",
    "Visual notes": "Concrete visual direction that follows the brand kit.",
}
FACT_RULES = ("Never invent a fact, quote, date or number: use only what the pack says. Keep 'interim' as 'interim'. "
              "No net-worth figures. Do not add disputes or claims that are not in the pack.")


def llm_cfg():
    cfg = {}
    if LLM_ENV.is_file():
        for line in LLM_ENV.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                cfg[k.strip()] = v.strip()
    return (cfg.get("LLM_API_KEY", ""), cfg.get("LLM_MODEL", "llama3.2:3b"),
            cfg.get("LLM_BASE_URL", "https://ai.phoneme.in/v1").rstrip("/"))


def llm(system, user, max_tokens=900, temperature=0.7):
    import urllib.error, urllib.request
    key, model, base = llm_cfg()
    if not key:
        raise RuntimeError("LLM key not configured (~/.config/sheledtheway/llm.env)")
    body = json.dumps({"model": model, "stream": False, "max_tokens": max_tokens, "temperature": temperature,
                       "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}).encode()
    for attempt in range(4):
        req = urllib.request.Request(base + "/chat/completions", data=body, method="POST",
                                     headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=180) as r:
                return json.load(r)["choices"][0]["message"]["content"].strip()
        except urllib.error.HTTPError as e:
            if e.code in (429, 502) and attempt < 3:  # busy or backend hiccup: wait and retry
                time.sleep(20 * (attempt + 1))
                continue
            raise RuntimeError(f"LLM API HTTP {e.code}")
    raise RuntimeError("LLM API busy")


def _read(rel, limit=None):
    p = (REPO / rel).resolve()
    if REPO.resolve() not in p.parents or not p.is_file():
        raise RuntimeError(f"bad path {rel}")
    t = p.read_text(encoding="utf-8")
    return t[:limit] if limit else t


BIG_NUM = re.compile(r"\d{3,}|\d+[.,]\d+")


def unsupported_numbers(option, source):
    """Figures and years in the option that the pack, current text or instruction never mention."""
    known = {m.replace(",", "") for m in BIG_NUM.findall(source)}
    return sorted({m for m in BIG_NUM.findall(option) if m.replace(",", "") not in known})


def answer_alternatives(jid, rel):
    r = json.loads(_read(rel))
    if r.get("status") != "pending":
        return "already answered"
    if not re.fullmatch(r"packs/[\w.-]+\.md", r.get("pack", "")):
        raise RuntimeError("request has bad pack path")
    section = r.get("section", "")
    rule = SECTION_RULES.get(section, "A complete replacement for the current text, same format.")
    pack = _read(r["pack"], 5500)
    brand = _read("brand/brand-kit.md", 1800)
    source = pack + " " + r.get("current", "") + " " + (r.get("instruction") or "")
    system = ("You write one part of a short-form post about a real woman for the SheLedTheWay channel. "
              f"{FACT_RULES} Reply with only the replacement text for the section: no preface, no notes, no quotes around it.")
    angles = ["Make it tighter and punchier than the current text.",
              "Lead with a different detail from the pack than the current text does.",
              "Make it warmer and more human, still strictly factual."]
    owner = (r.get("instruction") or "").strip()
    options, notes = [], []
    for i, angle in enumerate(angles):
        task = owner if owner else angle
        user = (f"BRAND KIT:\n{brand}\n\nPACK:\n{pack}\n\nSECTION TO REWRITE: {section}\nRULES FOR THIS SECTION: {rule}\n"
                f"CURRENT TEXT:\n{r.get('current', '')}\n\nOWNER INSTRUCTION / ANGLE (variant {i+1} of 3): {task}\n\nWrite the new {section} now.")
        for attempt in range(3):
            out = llm(system, user, temperature=0.6 + 0.15 * i + 0.1 * attempt)
            bad = unsupported_numbers(out, source)
            if out and not bad and out.strip() != r.get("current", "").strip() and out not in options:
                options.append(out)
                break
            job_log(jid, f"variant {i+1} try {attempt+1} rejected" + (f" (numbers not in pack: {', '.join(bad)})" if bad else "") + "\n")
    if not options:
        raise RuntimeError("model produced no usable option")
    if len(options) < 3:
        notes.append(f"Only {len(options)} of 3 options passed the fact check; the others used figures that are not in the pack.")
    r["options"] = options
    if notes:
        r["note"] = " ".join(notes)
    r["status"] = "answered"
    (REPO / rel).write_text(json.dumps(r, indent=2, ensure_ascii=False), encoding="utf-8")
    job_log(jid, commit_push(f"answer: {r.get('date')} {section} alternatives", [rel]) + "\n")
    return f"{len(options)} options for {section}"


def answer_chat(jid, rel):
    c = json.loads(_read(rel))
    if c.get("status") != "pending":
        return "already answered"
    if not re.fullmatch(r"agents/[\w.-]+\.md", c.get("agent", "")):
        raise RuntimeError("chat has bad agent path")
    sop = _read(c["agent"], 3500)
    system = ("You are a SheLedTheWay content agent talking with the owner about how you work. Answer plainly and briefly in the first person. "
              "You cannot change your own instructions. If the owner wants a change, say exactly what you would change and tell them to edit it on the Agents page. "
              "Never agree to weaken fact-check, child-safety or search (SEO) rules.")
    convo = "\n".join(f"{m.get('role')}: {m.get('text')}" for m in c.get("messages", [])[-6:])
    out = llm(system, f"YOUR CURRENT INSTRUCTIONS ({c['agent']}):\n{sop}\n\nCONVERSATION:\n{convo}\n\nReply to the owner's last message.", max_tokens=600)
    c["messages"].append({"role": "agent", "text": out or "(no reply)", "at": now().strftime("%Y-%m-%d %H:%M")})
    c["status"] = "answered"
    (REPO / rel).write_text(json.dumps(c, indent=2, ensure_ascii=False), encoding="utf-8")
    job_log(jid, commit_push(f"chat: {Path(rel).stem} reply", [rel]) + "\n")
    return "replied"


def scan_requests():
    """Queue an answer job for every pending board request (three failures: leave it, /jobs shows why)."""
    d = REPO / REQ_DIR
    if not d.is_dir():
        return
    for p in list(d.glob("*.json")) + list((d / "chat").glob("*.json")):
        try:
            r = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if r.get("status") != "pending":
            continue
        rel = str(p.relative_to(REPO))
        args = json.dumps({"file": rel})
        with jdb() as c:
            fails = c.execute("SELECT COUNT(*) FROM jobs WHERE type='answer' AND args=? AND status='failed'", (args,)).fetchone()[0]
            recent = c.execute("SELECT 1 FROM jobs WHERE type='answer' AND args=? AND created_at > ?", (
                args, (now() - timedelta(minutes=10)).isoformat(timespec="seconds"))).fetchone()
        if fails < 3 and not recent:
            enqueue("answer", r.get("date") or "-", {"file": rel})


# ---------- publishing controls ----------
PAUSE_FLAG = Path(os.environ.get("SLTW_CONF_DIR", str(Path.home() / ".config/sheledtheway"))) / "publish.paused"
DRY = {"at": "", "out": ""}
ATTN = ("Held", "Failed", "Publishing")


def publish_alerts():
    out = []
    if PAUSE_FLAG.exists():
        out.append("Publishing is PAUSED: nothing will post until you resume.")
    bad = [q for q in read_csv("publish/queue.csv", QUEUE_FIELDS) if q["status"].startswith(ATTN)]
    if bad:
        out.append(f"{len(bad)} post(s) need attention: " + ", ".join(f'{q["date"]} ({q["status"]})' for q in bad[:4]))
    return out


def publishing_page(token, flash=""):
    queue = read_csv("publish/queue.csv", QUEUE_FIELDS)
    paused = PAUSE_FLAG.exists()
    since = PAUSE_FLAG.read_text().strip() if paused else ""
    state = (f'<div class="card"><b>PAUSED</b> {E(since)}</div>' if paused else '<div class="card"><b>Active</b>: the publisher checks every 10 minutes and posts Approved rows when their slot arrives.</div>')

    def form(action, label, date="", cls="alt", extra=""):
        d = f'<input type="hidden" name="date" value="{E(date)}">' if date else ""
        return (f'<form method="post" action="{action}" style="display:inline"><input type="hidden" name="csrf" value="{token}">{d}{extra}'
                f'<button class="{cls}">{label}</button></form>')
    ctl = (form("/publish/pause", "Resume publishing", extra='<input type="hidden" name="on" value="0">') if paused else
           form("/publish/pause", "Pause all publishing", cls="no", extra='<input type="hidden" name="on" value="1">'))
    ctl += " " + form("/publish/dryrun", "Dry run (posts nothing)")
    rows = []
    for q in sorted(queue, key=lambda x: x["date"], reverse=True):
        if q["status"] == "Published":
            continue
        act = ""
        if q["status"] == "Approved":
            act = form("/publish/hold", "Hold", q["date"], "no")
        elif q["status"] == "Held - by owner":
            act = form("/publish/release", "Re-approve", q["date"],
                       extra='<label class="meta"><input type="checkbox" name="confirm" value="1"> post it at its slot</label> ')
        rows.append(f'<tr><td><a href="/story/{E(q["date"])}">{E(q["date"])}</a></td><td>{E(q["format"])}</td>'
                    f'<td>{E(q["time_ist"])}</td><td>{E(q["status"])}</td><td>{act}</td></tr>')
    last = read_csv("publish/log.csv")[-5:][::-1]
    lrows = "".join(f'<tr><td>{E(r.get("date",""))}</td><td>{E(r.get("format",""))}</td><td>{E(r.get("published_at_ist",""))}</td>'
                    f'<td><a href="{E(r.get("notes","")) if str(r.get("notes","")).startswith("http") else "#"}">{E(r.get("notes",""))}</a></td></tr>' for r in last)
    dry = (f'<h3>Last dry run ({E(DRY["at"])})</h3><pre style="white-space:pre-wrap;background:#161018;color:#eee;padding:12px;border-radius:6px">{E(DRY["out"])}</pre>'
           if DRY["at"] else "")
    body = (f'<h1>Publishing</h1>{state}<p>{ctl}</p><h3>Queue (not yet published)</h3>'
            f'<table><tr><th>Date</th><th>Format</th><th>Slot (IST)</th><th>Status</th><th></th></tr>{"".join(rows) or "<tr><td>Nothing queued.</td></tr>"}</table>'
            f'{dry}<h3>Recently published</h3><table>{lrows or "<tr><td>None.</td></tr>"}</table>')
    return page("Publishing", body, flash)


def do_pause(form):
    if form.get("on") == "1":
        PAUSE_FLAG.parent.mkdir(parents=True, exist_ok=True)
        PAUSE_FLAG.write_text(f"since {now().strftime('%Y-%m-%d %H:%M')} IST (set on the board)\n")
        return "Publishing paused. Nothing will post until you resume."
    PAUSE_FLAG.unlink(missing_ok=True)
    return "Publishing resumed."


def _set_status(date, expect, new, msg):
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
        return "Bad request."
    pull()
    queue = read_csv("publish/queue.csv", QUEUE_FIELDS)
    row = next((q for q in queue if q["date"] == date), None)
    if not row or row["status"] != expect:
        return f"Not changed: the row is {row['status'] if row else 'missing'}, not {expect}."
    row["status"] = new
    write_csv("publish/queue.csv", QUEUE_FIELDS, queue)
    return msg + " " + commit_push(f"{'hold' if new.startswith('Held') else 'release'}: {date} by owner", ["publish/queue.csv"])


def do_hold(form):
    return _set_status(form.get("date", ""), "Approved", "Held - by owner", "Held; it will not post.")


def do_release(form):
    if form.get("confirm") != "1":
        return "Tick the box to confirm it should post at its slot."
    return _set_status(form.get("date", ""), "Held - by owner", "Approved", "Approved again.")


def do_dryrun():
    p = subprocess.run([sys.executable, "publish/instagram.py", "run", "--dry-run"], cwd=REPO, capture_output=True,
                       text=True, timeout=120, env={**os.environ, "SLTW_GIT_SYNC": "0"})
    DRY.update(at=now().strftime("%H:%M IST"), out=((p.stdout + p.stderr).strip() or "(no output)")[-3000:])
    return "Dry run finished."


# ---------- data ----------
def now():
    return datetime.now(IST)


def read_csv(rel, fields=None):
    p = REPO / rel
    if not p.exists():
        return []
    with p.open(newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    if fields:
        rows = [{k: (r.get(k) or "") for k in fields} for r in rows]
    return rows


def write_csv(rel, fields, rows):
    p = REPO / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=fields, lineterminator="\n", extrasaction="ignore")
    w.writeheader()
    w.writerows(rows)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(buf.getvalue(), encoding="utf-8")
    tmp.replace(p)


def pack_for(date):
    hits = sorted((REPO / "packs").glob(f"{date}-*.md"))
    return hits[0] if hits else None


def media_for(date, queue_row):
    """Return (kind, [relative paths]) for a story's rendered media."""
    if queue_row and queue_row["media"]:
        p = REPO / queue_row["media"]
        if p.is_file():
            return "video", [queue_row["media"]]
    for v in sorted((REPO / "reels").glob(f"{date}-*.mp4")):
        return "video", [str(v.relative_to(REPO))]
    for d in sorted((REPO / "carousels").glob(f"{date}-*")):
        imgs = sorted(x for x in d.iterdir() if x.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp"))
        if imgs:
            return "images", [str(x.relative_to(REPO)) for x in imgs]
    return None, []


def split_pack(text):
    """Return (preamble, [(heading, body), ...]) split on '## ' headings."""
    pre, sections, cur = [], [], None
    for line in text.replace("\r\n", "\n").split("\n"):
        if line.startswith("## "):
            cur = [line[3:].strip(), []]
            sections.append(cur)
        elif cur is None:
            pre.append(line)
        else:
            cur[1].append(line)
    return "\n".join(pre).strip("\n"), [(h, "\n".join(b).strip("\n")) for h, b in sections]


def join_pack(pre, sections):
    parts = [pre] if pre else []
    parts += [f"## {h}\n{b}".rstrip("\n") for h, b in sections]
    return "\n\n".join(parts) + "\n"


def text_hash(text):
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def latest_review(reviews, date, stage):
    hits = [r for r in reviews if r["date"] == date and r["stage"] == stage]
    return hits[-1] if hits else None


def stories():
    cal = read_csv("calendar/calendar.csv")
    queue = {r["date"]: r for r in read_csv("publish/queue.csv", QUEUE_FIELDS)}
    log = {r["date"]: r for r in read_csv("publish/log.csv")}
    reviews = read_csv("review/reviews.csv", REVIEW_FIELDS)
    out = []
    for row in cal:
        d = row.get("date", "")
        pack = pack_for(d)
        text = pack.read_text(encoding="utf-8") if pack else ""
        q = queue.get(d)
        kind, media = media_for(d, q)
        script = latest_review(reviews, d, "script")
        video = latest_review(reviews, d, "video")
        fmt = row.get("format", "")
        needs_voice = fmt == "Reel"
        st = {}
        st["Research"] = ("done", "sources listed") if re.search(r"https?://", text) else (
            ("todo", "no sources yet") if pack else ("todo", "not started"))
        if not pack:
            st["Draft"] = ("todo", "not written")
        elif script and script["decision"] == "Approved":
            st["Draft"] = ("done", "script approved")
        elif script and script["decision"] == "Changes requested":
            st["Draft"] = ("back", "changes requested")
        else:
            st["Draft"] = ("wait", "needs your review")
        st["Video"] = ("done", "rendered") if media else ("todo", "not rendered")
        if not needs_voice:
            st["Voice"] = ("na", "not needed")
        elif q and q["voice"].lower() == "yes":
            st["Voice"] = ("done", "voice added")
        else:
            st["Voice"] = ("todo", "no voice yet")
        qs = q["status"] if q else ""
        if qs in ("Approved", "Published"):
            st["Review"] = ("done", "approved")
        elif qs == "Rejected":
            st["Review"] = ("back", "rejected")
        elif qs == "Changes requested":
            st["Review"] = ("back", "changes requested")
        elif qs.startswith(("Held", "Failed")):
            st["Review"] = ("back", qs)
        elif qs == "Publishing":
            st["Review"] = ("done", "approved")
        elif media:
            st["Review"] = ("wait", "needs your review")
        else:
            st["Review"] = ("todo", "nothing to review")
        if d in log or qs == "Published":
            st["Publish"] = ("done", "published")
        elif qs == "Approved":
            st["Publish"] = ("wait", f"scheduled {q['time_ist']} IST")
        elif qs == "Publishing":
            st["Publish"] = ("back", "interrupted; check Instagram")
        else:
            st["Publish"] = ("todo", "not approved")
        seo = "ready" if re.search(r"^Primary keyword:\s*\S", text, re.M) or re.search(r"^- `?Primary keyword:?`?\s*\S", text, re.M) else ("pending" if pack else "-")
        out.append(dict(row=row, date=d, pack=pack, text=text, queue=q, kind=kind, media=media, seo=seo,
                        stages=st, script=script, video=video, log=log.get(d)))
    return out


# ---------- rendering ----------
E = html.escape
CSS = """
:root{--plum:#3B1C4A;--gold:#C9A24B;--ivory:#F7F1E8;--rose:#B5544B;--ink:#1E1A22;--line:#e3d9c8}
*{box-sizing:border-box}body{margin:0;background:var(--ivory);color:var(--ink);font:16px/1.5 Inter,system-ui,sans-serif}
header{background:var(--plum);color:var(--ivory);padding:14px 20px;display:flex;gap:18px;align-items:center;flex-wrap:wrap}
header b{font-family:'Playfair Display',Georgia,serif;font-size:20px;color:var(--gold)}
header a{color:var(--ivory);text-decoration:none;opacity:.85}header a:hover{opacity:1}
header .sync{margin-left:auto;font-size:13px;opacity:.8}
main{max-width:1100px;margin:0 auto;padding:20px}
h1,h2,h3{font-family:'Playfair Display',Georgia,serif;color:var(--plum);line-height:1.25}h1{font-size:26px;margin:.2em 0 .6em}
a{color:var(--plum)}
.flash{background:#fff;border-left:4px solid var(--gold);padding:10px 14px;margin-bottom:16px}
.card{background:#fff;border:1px solid var(--line);border-radius:10px;padding:14px 16px;margin-bottom:12px}
.card h3{margin:0 0 2px;font-size:19px}.meta{font-size:13px;color:#6b6170}
.stages{display:grid;grid-template-columns:repeat(6,1fr);gap:6px;margin-top:10px}
.stage{border-radius:6px;padding:6px 8px;font-size:12px;border:1px solid var(--line);background:#faf7f1}
.stage b{display:block;font-size:12px}
.done{background:#e8f1e4;border-color:#b9d3ae}.wait{background:#fbf0d2;border-color:var(--gold)}
.back{background:#f6dedb;border-color:var(--rose)}.na{opacity:.5}
@media(max-width:700px){.stages{grid-template-columns:repeat(3,1fr)}}
.pack{background:#fff;border:1px solid var(--line);border-radius:10px;padding:6px 20px 14px}
.pack li{margin:.25em 0}
video,img.slide{max-width:320px;width:100%;border-radius:10px;background:#000;display:block}
.slides{display:flex;gap:10px;flex-wrap:wrap}
form.review{background:#fff;border:1px solid var(--line);border-radius:10px;padding:14px 16px;margin:12px 0}
textarea,input[type=password]{width:100%;font:inherit;padding:8px;border:1px solid #cbbfa9;border-radius:6px}
textarea.prompt{min-height:60vh;font:14px/1.5 ui-monospace,Menlo,monospace}
button{font:inherit;padding:8px 16px;border-radius:6px;border:1px solid var(--plum);background:var(--plum);color:#fff;cursor:pointer;margin:8px 6px 0 0}
button.alt{background:#fff;color:var(--plum)}button.no{background:var(--rose);border-color:var(--rose)}
table{border-collapse:collapse;width:100%;background:#fff}td,th{border:1px solid var(--line);padding:6px 10px;text-align:left;font-size:14px}
a.btn{display:inline-block;padding:7px 14px;border-radius:6px;background:var(--gold);color:var(--ink);text-decoration:none;font-weight:600}
.sec{background:#fff;border:1px solid var(--line);border-radius:10px;padding:10px 16px 14px;margin-bottom:10px}.sec h3{margin:4px 0 8px;font-size:17px}
.sec textarea{font:15px/1.5 Inter,system-ui,sans-serif}
.cols{display:grid;grid-template-columns:minmax(0,1fr) 340px;gap:20px}@media(max-width:900px){.cols{grid-template-columns:1fr}}

.sechead{display:flex;align-items:center;gap:10px;justify-content:space-between}
.chip{background:var(--gold);color:var(--ink);font-size:12px;padding:2px 9px;border-radius:10px;font-weight:600;white-space:nowrap}
.chip.muted{background:#ded3bf;color:#5b5365}
.askform{display:flex;gap:8px;margin-top:10px;flex-wrap:wrap}
.askform input[type=text],.askform input[name=instruction]{flex:1;min-width:220px;padding:8px;border:1px solid #cbbfa9;border-radius:6px;font:inherit}
.opt{border:1px dashed var(--gold);border-radius:8px;padding:4px 12px 10px;margin:8px 0;background:#fffdf8}
.pending{background:#fbf0d2;border:1px solid var(--gold);border-radius:6px;padding:8px 10px;margin:8px 0;font-size:14px}
.chat{display:flex;flex-direction:column;gap:8px;margin:12px 0}
.msg{border-radius:12px;padding:8px 14px;max-width:88%}
.msg div{margin:0}.msg b{font-size:12px;opacity:.8;display:block;margin-bottom:2px}
.msg.owner{align-self:flex-end;background:var(--plum);color:var(--ivory)}
.msg.owner a{color:var(--gold)}
.msg.agent{align-self:flex-start;background:#fff;border:1px solid var(--line)}
.msg.system{align-self:center;background:#e8f1e4;font-size:13px;color:#2f5a27}
.proposal{border:2px solid var(--gold);border-radius:10px;padding:12px 16px;margin:12px 0;background:#fffdf8}
details summary{cursor:pointer;margin:12px 0;color:var(--plum);font-weight:600}
.cinema{background:#140b1c;border-radius:16px;padding:6px 20px 24px;margin:14px 0;color:#f3ecf8}
.cinema h2{font-family:'Playfair Display',Georgia,serif;color:#f3ecf8;font-size:20px;margin:22px 4px 6px}
.rail{display:flex;gap:16px;overflow-x:auto;padding:12px 4px 18px;scroll-snap-type:x mandatory}
.rail::-webkit-scrollbar{height:8px}.rail::-webkit-scrollbar-thumb{background:#3a2b47;border-radius:8px}
.pcard{flex:0 0 184px;scroll-snap-align:start;text-decoration:none;color:inherit;transition:transform .15s}
.pcard:hover{transform:translateY(-5px)}
.poster{position:relative;height:272px;border-radius:12px;overflow:hidden;background:linear-gradient(160deg,#3B1C4A,#2a1436);border:1px solid #2c1d38;box-shadow:0 8px 24px rgba(0,0,0,.4)}
.poster .num{position:absolute;left:-4px;bottom:-22px;font-family:'Playfair Display',Georgia,serif;font-size:132px;font-weight:800;color:rgba(255,255,255,.06);line-height:1}
.poster .pillar{position:absolute;top:11px;left:13px;font-size:10px;letter-spacing:1.5px;color:#C9A24B;text-transform:uppercase}
.poster .pname{position:absolute;left:14px;right:14px;top:60px;font-family:'Playfair Display',Georgia,serif;font-size:24px;line-height:1.08;font-weight:800}
.poster .phook{position:absolute;left:14px;right:14px;bottom:48px;font-size:12px;opacity:.82}
.poster .pbadge{position:absolute;bottom:12px;left:14px;font-size:10.5px;font-weight:600;padding:3px 9px;border-radius:20px}
.b-pub{background:#2f6b36;color:#eafbe8}.b-sched{background:#8a6d1f;color:#fff6df}.b-draft{background:#5a4a2a;color:#f3e6c9}
.b-needs{background:#B5544B;color:#fff}.b-over{background:#7a2d27;color:#ffe3df}.b-plan{background:#33243f;color:#cdbfe0}
.pdate{text-align:center;margin-top:9px;font-size:12.5px;color:#cdbfe0;border:1px solid #2c1d38;border-radius:8px;padding:5px}
.pfmt{font-size:10.5px;color:#9b8bb0;text-align:center;margin-top:3px}
.railempty{color:#9b8bb0;padding:10px 4px;font-size:14px}

"""



# ---------- agent requests (alternatives + SOP chat) ----------
REQ_DIR = "requests"
SECTION_AGENT = {
    "On-screen hook": ("2-factcheck-draft", "Draft agent"),
    "Slides": ("2-factcheck-draft", "Draft agent"),
    "Voiceover": ("2-factcheck-draft", "Draft agent"),
    "Caption": ("2b-seo", "Search agent"),
    "SEO": ("2b-seo", "Search agent"),
    "Visual notes": ("3-video", "Video agent"),
}


def new_id():
    return now().strftime("%Y%m%d-%H%M%S-") + os.urandom(2).hex()


def load_requests(kind="alternatives"):
    d = REPO / REQ_DIR
    out = []
    if d.is_dir():
        for p in sorted(d.glob("*.json")):
            try:
                r = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                continue
            if r.get("kind") == kind:
                out.append(r)
    return out


def save_request(r, commit=True):
    d = REPO / REQ_DIR
    d.mkdir(parents=True, exist_ok=True)
    (d / f'{r["id"]}.json').write_text(json.dumps(r, indent=2, ensure_ascii=False), encoding="utf-8")
    if commit:
        return commit_push(f'request: {r["kind"]} {r.get("section","")}'.strip(), [f'{REQ_DIR}/{r["id"]}.json'])
    return ""


def section_requests(date, section):
    return [r for r in load_requests("alternatives")
            if r.get("date") == date and r.get("section") == section and r.get("status") in ("pending", "answered")]


def chat_path(stem):
    return REPO / REQ_DIR / "chat" / f"{stem}.json"


def load_chat(stem):
    p = chat_path(stem)
    if p.is_file():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"agent": f"agents/{stem}.md", "status": "idle", "messages": [], "proposal": None}


def save_chat(stem, c, commit=True):
    p = chat_path(stem)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(c, indent=2, ensure_ascii=False), encoding="utf-8")
    if commit:
        return commit_push(f"chat: {stem}", [f"{REQ_DIR}/chat/{stem}.json"])
    return ""


def page(title, body, flash="", authed=True):
    nav = ""
    if authed:
        s = SYNC
        when = s["at"].strftime("%H:%M") if s["at"] else "-"
        mark = "" if s["ok"] else "⚠ "
        nav = (f'<a href="/">Board</a><a href="/agents">Agents</a><a href="/activity">Activity</a><a href="/jobs">Jobs</a><a href="/publishing">Publishing</a>'
               f'<a href="/v2/">New desk (v2)</a>'
               f'<span class="sync">{mark}{E(s["msg"])} · {when} IST</span>')
    fl = f'<div class="flash">{E(flash)}</div>' if flash else ""
    if authed:
        al = publish_alerts()
        if al:
            fl = '<div class="flash" style="background:#fbe3e0;border-color:#c0392b"><a href="/publishing">' + E(" \u00b7 ".join(al)) + '</a></div>' + fl
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{E(title)} · SheLedTheWay</title><style>{CSS}</style></head><body>'
            f'<header><b>SheLedTheWay</b>{nav}</header><main>{fl}{body}</main></body></html>')


def md(text):
    """Very small Markdown renderer: headings, lists, links, paragraphs."""
    def inline(s):
        s = E(s)
        s = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", s)
        s = re.sub(r"`(.+?)`", r"<code>\1</code>", s)
        return re.sub(r"(https?://[^\s<)]+)", r'<a href="\1" target="_blank" rel="noopener noreferrer">\1</a>', s)
    out, lst = [], None
    def close():
        nonlocal lst
        if lst:
            out.append(f"</{lst}>")
            lst = None
    for line in text.splitlines():
        m = re.match(r"^(#{1,4})\s+(.*)", line)
        b = re.match(r"^\s*[-*]\s+(.*)", line)
        n = re.match(r"^\s*\d+\.\s+(.*)", line)
        if m:
            close(); lv = min(len(m.group(1)) + 1, 4); out.append(f"<h{lv}>{inline(m.group(2))}</h{lv}>")
        elif b or n:
            want = "ul" if b else "ol"
            if lst != want:
                close(); out.append(f"<{want}>"); lst = want
            out.append(f"<li>{inline((b or n).group(1))}</li>")
        elif not line.strip():
            close()
        else:
            close(); out.append(f"<p>{inline(line)}</p>")
    close()
    return "\n".join(out)


def live_state(s, now_):
    """One owner-facing status per story for /v2: (state, note)."""
    q = s["queue"] or {}
    qs = q.get("status", "")
    if s["log"] or qs == "Published":
        return "published", ""
    if qs in ("Approved", "Publishing"):
        slot = q["time_ist"] if len(q["time_ist"]) > 5 else f'{s["date"]} {q["time_ist"]}'
        if slot <= now_.strftime("%Y-%m-%d %H:%M"):
            return "scheduled", "In the publishing queue: one post every 10 minutes, oldest first."
        return "scheduled", f"Posts on {slot} IST."
    if qs.startswith(("Held", "Failed", "Rejected")):
        return "problem", qs
    if qs == "Changes requested":
        return "changes", ""
    if s["media"]:
        return "video", ""
    if s["pack"]:
        status = s["row"].get("status", "")
        if status == "Script approved":
            return "rendering", ""
        return ("changes", "") if status == "Changes requested" else ("script", "")
    return "planned", ""


def api_stories(token):
    out = []
    for s in stories():
        state, note = live_state(s, now())
        kind, files = s["kind"], s["media"]
        sections = []
        if s["pack"]:
            _, parts = split_pack(s["pack"].read_text(encoding="utf-8"))
            wanted = ("On-screen hook", "Slides", "One-slide text", "Voiceover", "Caption")
            sections = [dict(title=h.split(" \u2014 ")[0], body=b) for h, b in parts
                        if h.split(" \u2014 ")[0] in wanted]
        log = s["log"] or {}
        out.append(dict(date=s["date"], woman=s["row"].get("woman", ""), pillar=s["row"].get("pillar", ""),
                        format=s["row"].get("format", ""), state=state, note=note, kind=kind, media=files,
                        time=(s["queue"] or {}).get("time_ist", ""), link=log.get("notes", ""), sections=sections))
    return json.dumps(dict(csrf=token, stories=out))


def card_status(s):
    q = s["queue"]
    qs = q["status"] if q else ""
    today = now().strftime("%Y-%m-%d")
    if s["log"] or qs == "Published":
        return ("Published", "b-pub")
    if qs == "Approved":
        return ("Scheduled", "b-sched")
    if qs and qs.startswith(("Held", "Failed")):
        return ("Needs you", "b-needs")
    if s["media"]:
        return ("Needs review", "b-needs")
    if s["pack"]:
        return ("Overdue", "b-over") if s["date"] < today else ("Draft", "b-draft")
    return ("Planned", "b-plan")


def poster_card(s, n):
    r = s["row"]
    label, cls = card_status(s)
    hook = r.get("hook", "") or ""
    return (f'<a class="pcard" href="/story/{E(s["date"])}">'
            f'<div class="poster"><div class="num">{n}</div>'
            f'<div class="pillar">{E(r.get("pillar","") or "—")}</div>'
            f'<div class="pname">{E(r.get("woman",""))}</div>'
            f'<div class="phook">{E(hook[:90])}</div>'
            f'<div class="pbadge {cls}">{E(label)}</div></div>'
            f'<div class="pdate">{E(s["date"])}</div>'
            f'<div class="pfmt">{E(r.get("format",""))}</div></a>')


def board(flash=""):
    items = stories()
    today = now().strftime("%Y-%m-%d")
    need = [s for s in items if any(v[0] == "wait" and k in ("Draft", "Review") for k, v in s["stages"].items())]
    alt_ready = [r for r in load_requests("alternatives") if r.get("status") == "answered"]
    chat_ready = [stem for stem in [p.stem for p in agent_files()]
                  if load_chat(stem).get("status") == "answered"]
    banner = ""
    if alt_ready or chat_ready or need:
        bits = []
        if need:
            bits.append(f'{len(need)} story(ies) to review')
        if alt_ready:
            bits.append(f'{len(alt_ready)} set(s) of alternatives ready')
        if chat_ready:
            links = ", ".join(f'<a href="/agents?f={quote(st)}.md">{E(st)}</a>' for st in chat_ready)
            bits.append(f'agent replies: {links}')
        banner = f'<div class="flash">Waiting for you: {"; ".join(bits)}.</div>'
    recent = [s for s in items if s["date"] <= today][::-1]
    upcoming = [s for s in items if s["date"] > today]
    rr = "".join(poster_card(s, i + 1) for i, s in enumerate(recent[:16])) or '<div class="railempty">Nothing yet.</div>'
    ru = "".join(poster_card(s, i + 1) for i, s in enumerate(upcoming[:16])) or '<div class="railempty">Nothing scheduled yet.</div>'
    todo = [s for s in items if s in need or card_status(s)[0] in ("Needs review", "Needs you")]
    rn = "".join(poster_card(s, i + 1) for i, s in enumerate(todo))
    needs = (f'<div class="cinema"><h2>Needs you ({len(todo)})</h2><div class="rail">{rn}</div></div>' if todo else "")
    body = (f'{banner}<h1>Studio</h1>{needs}'
            f'<div class="cinema"><h2>Recent &amp; live</h2><div class="rail">{rr}</div>'
            f'<h2>Coming up</h2><div class="rail">{ru}</div></div>'
            f'<p class="meta">Click a story to review it scene by scene. Posters are typographic \u2014 faceless, on brand.</p>')
    return page("Studio", body, flash)


def story_page(date, token, flash=""):
    s = next((x for x in stories() if x["date"] == date), None)
    if not s:
        return None
    r = s["row"]
    left = [f'<h1>{E(r.get("woman",""))}</h1>'
            f'<p class="meta">{E(date)} \u00b7 {E(r.get("format",""))} \u00b7 {E(r.get("pillar",""))} \u00b7 Search (SEO): {E(s["seo"])}</p>']
    if not s["pack"]:
        left.append('<div class="card">No pack written yet. The research and draft agents build it on their next run.</div>')
    else:
        left.append(f'<p><a class="btn" href="/story/{E(date)}/edit">Edit all sections</a> '
                    f'<span class="meta">or ask the owning agent to rework one part below.</span></p>')
        pre, sections = split_pack(s["text"])
        for h, b in sections:
            owner = SECTION_AGENT.get(h)
            chip = (f'<span class="chip">{E(owner[1])}</span>' if owner
                    else '<span class="chip muted">reference</span>')
            card = [f'<div class="sec"><div class="sechead"><h3>{E(h)}</h3>{chip}</div>',
                    f'<div class="pack">{md(b)}</div>']
            if owner:
                for rq in section_requests(date, h):
                    if rq["status"] == "pending":
                        card.append(f'<div class="pending">Asked the {E(owner[1].lower())}: '
                                    f'\u201c{E(rq.get("instruction") or "give three alternatives")}\u201d \u2014 waiting for a reply.</div>')
                    else:
                        card.append(f'<div class="meta">Alternatives for: \u201c{E(rq.get("instruction") or "alternatives")}\u201d</div>')
                        for i, opt in enumerate(rq.get("options", [])):
                            card.append(f'<div class="opt"><div class="pack">{md(opt)}</div>'
                                        f'<form method="post" action="/use" style="margin:0">'
                                        f'<input type="hidden" name="csrf" value="{token}">'
                                        f'<input type="hidden" name="rid" value="{E(rq["id"])}">'
                                        f'<input type="hidden" name="date" value="{E(date)}">'
                                        f'<input type="hidden" name="idx" value="{i}">'
                                        f'<button class="alt">Use this</button></form></div>')
                card.append(f'<form method="post" action="/ask" class="askform">'
                            f'<input type="hidden" name="csrf" value="{token}">'
                            f'<input type="hidden" name="date" value="{E(date)}">'
                            f'<input type="hidden" name="section" value="{E(h)}">'
                            f'<input type="text" name="instruction" '
                            f'placeholder="Tell the {E(owner[1].lower())} what to change, then get 3 options">'
                            f'<button class="alt">Ask for alternatives</button></form>')
            card.append('</div>')
            left.append("".join(card))
        last = s["script"]
        note = f'<p class="meta">Last decision: {E(last["decision"])} at {E(last["at_ist"])}. {E(last["note"])}</p>' if last else ""
        left.append(f'<form class="review" method="post" action="/review"><h3>Review the script</h3>{note}'
                    f'<input type="hidden" name="csrf" value="{token}"><input type="hidden" name="date" value="{E(date)}">'
                    f'<input type="hidden" name="stage" value="script">'
                    f'<textarea name="note" rows="3" placeholder="Note for the draft agent (needed when asking for changes)"></textarea>'
                    f'<button name="decision" value="Approved">Approve script</button>'
                    f'<button class="alt" name="decision" value="Changes requested">Ask for changes</button></form>')
    right = [render_card(s, token), "<h3>Media</h3>"]
    if s["kind"] == "video":
        right.append(f'<video controls playsinline preload="metadata" src="/media/{quote(s["media"][0])}"></video>')
    elif s["kind"] == "images":
        right.append('<div class="slides">' + "".join(
            f'<a href="/media/{quote(m)}" target="_blank"><img class="slide" src="/media/{quote(m)}" alt="slide"></a>'
            for m in s["media"]) + "</div>")
    else:
        right.append('<div class="card">Not rendered yet.</div>')
    if s["media"]:
        q = s["queue"]
        status = q["status"] if q else "not queued"
        when = (q["time_ist"] if len(q["time_ist"]) > 5 else f'{q["date"]} {q["time_ist"]}') + " IST" if q else "-"
        last = s["video"]
        note = f'<p class="meta">Last decision: {E(last["decision"])} at {E(last["at_ist"])}. {E(last["note"])}</p>' if last else ""
        right.append(f'<form class="review" method="post" action="/review"><h3>Review the media</h3>'
                     f'<p class="meta">Queue status: <b>{E(status)}</b> \u00b7 slot: {E(when)}</p>{note}'
                     f'<input type="hidden" name="csrf" value="{token}"><input type="hidden" name="date" value="{E(date)}">'
                     f'<input type="hidden" name="stage" value="video">'
                     f'<textarea name="note" rows="3" placeholder="Note for the video agent"></textarea>'
                     f'<label class="meta"><input type="checkbox" name="confirm" value="1"> I understand that approving lets the publish agent post this to Instagram at its slot.</label><br>'
                     f'<button name="decision" value="Approved">Approve for publishing</button>'
                     f'<button class="alt" name="decision" value="Changes requested">Ask for changes</button>'
                     f'<button class="no" name="decision" value="Rejected">Reject</button></form>')
    if s["queue"] and s["queue"]["status"] != "Published":
        q = s["queue"]
        right.append(f'<form class="review" method="post" action="/schedule"><h3>Posting slot</h3>'
                     f'<input type="hidden" name="csrf" value="{token}"><input type="hidden" name="date" value="{E(date)}">'
                     f'<label class="meta">Slot (IST, 24-hour: HH:MM or YYYY-MM-DD HH:MM) <input name="time_ist" value="{E(q["time_ist"])}" size="16" '
                     f'pattern="([0-9]{4}-[0-9]{2}-[0-9]{2} )?[0-2][0-9]:[0-5][0-9]" required></label> '
                     f'<button class="alt">Change time</button>'
                     f'<p class="meta">Best reach in India is usually 19:00 to 21:00.</p></form>')
    if s["log"]:
        right.append(f'<div class="card">Published {E(s["log"].get("published_at_ist",""))}. {E(s["log"].get("notes",""))}</div>')
    body = f'<div class="cols"><div>{"".join(left)}</div><div>{"".join(right)}</div></div>'
    return page(r.get("woman", date), body, flash)


def edit_page(date, token, flash=""):
    s = next((x for x in stories() if x["date"] == date), None)
    if not s or not s["pack"]:
        return None
    pre, sections = split_pack(s["text"])
    out = [f'<h1>Edit: {E(s["row"].get("woman",""))}</h1><p class="meta"><a href="/story/{E(date)}">Back to the story</a> · '
           f'Change any part, then save. Section titles stay fixed so the agents can find each part.</p>'
           f'<form method="post" action="/edit"><input type="hidden" name="csrf" value="{token}">'
           f'<input type="hidden" name="date" value="{E(date)}"><input type="hidden" name="hash" value="{text_hash(s["text"])}">'
           f'<input type="hidden" name="count" value="{len(sections)}">']
    for i, (h, b) in enumerate(sections):
        rows = max(3, min(24, b.count("\n") + 2 + len(b) // 90))
        out.append(f'<div class="sec"><h3>{E(h)}</h3><textarea name="s{i}" rows="{rows}">{E(b)}</textarea></div>')
    has_media = bool(s["media"])
    regen = ("Save and regenerate the video" if has_media else "Save and send to the video agent")
    out.append(f'<div class="sec"><h3>Instructions for the regeneration (optional)</h3>'
               f'<textarea name="note" rows="3" placeholder="For example: slow down scene 4, re-record the narration, keep the visuals"></textarea>'
               f'<p class="meta">Save keeps your text only. {E(regen)} also marks the script as approved by you and asks the '
               f'video and voice agents to rebuild the media to match; the new version comes back here for your review.</p>'
               f'<button name="action" value="save">Save</button>'
               f'<button class="alt" name="action" value="regen">{E(regen)}</button></div></form>')
    return page("Edit " + s["row"].get("woman", date), "".join(out), flash)


def do_edit(form):
    """Returns (message, saved)."""
    date, action = form.get("date", ""), form.get("action", "")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date) or action not in ("save", "regen"):
        return "Bad request.", False
    s = next((x for x in stories() if x["date"] == date), None)
    if not s or not s["pack"]:
        return "There is no script to edit.", False
    if form.get("hash") != text_hash(s["text"]):
        return "This story changed on the server while you were editing. Reload the page and redo your edit.", False
    pre, sections = split_pack(s["text"])
    if str(len(sections)) != form.get("count"):
        return "Section mismatch; reload the page.", False
    new = [(h, form.get(f"s{i}", b).replace("\r\n", "\n").strip("\n")) for i, (h, b) in enumerate(sections)]
    if any(re.search(r"^## ", b, re.M) for _, b in new):
        return "A section cannot contain a line starting with '## '.", False
    rel = str(s["pack"].relative_to(REPO))
    changed = new != sections
    if changed:
        s["pack"].write_text(join_pack(pre, new), encoding="utf-8")
    paths = [rel]
    if action == "save":
        if not changed:
            return "Nothing changed.", True
        return "Saved. " + commit_push(f"edit: {date} script edited by owner", paths), True
    note = form.get("note", "").strip()[:1000]
    stamp = now().strftime("%Y-%m-%d %H:%M")
    cal = read_csv("calendar/calendar.csv")
    for row in cal:
        if row["date"] == date:
            row["status"] = "Script approved"
    write_csv("calendar/calendar.csv", list(cal[0].keys()), cal)
    reviews = read_csv("review/reviews.csv", REVIEW_FIELDS)
    reviews.append(dict(date=date, stage="script", decision="Approved", note="Edited by the owner on the board", at_ist=stamp))
    queue = read_csv("publish/queue.csv", QUEUE_FIELDS)
    row = next((q for q in queue if q["date"] == date), None)
    if row and row["status"] == "Published":
        return "Already published; the media was not sent for regeneration.", changed
    if row:
        row["status"] = "Changes requested"
        row["voice"] = "no"
        write_csv("publish/queue.csv", QUEUE_FIELDS, queue)
        reviews.append(dict(date=date, stage="video", decision="Changes requested", at_ist=stamp,
                            note=("Script edited on the board. Regenerate the video and narration to match the pack. " + note).strip()))
    write_csv("review/reviews.csv", REVIEW_FIELDS, reviews)
    paths += ["calendar/calendar.csv", "review/reviews.csv", "publish/queue.csv"]
    return "Sent for regeneration. " + commit_push(f"edit: {date} script edited by owner, regeneration requested", paths), True


def do_schedule(form):
    date, t = form.get("date", ""), form.get("time_ist", "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date) or not re.fullmatch(r"(\d{4}-\d{2}-\d{2} )?([01]\d|2[0-3]):[0-5]\d", t):
        return "Enter HH:MM (for example 19:30) or a full slot such as 2026-12-17 19:30."
    queue = read_csv("publish/queue.csv", QUEUE_FIELDS)
    row = next((q for q in queue if q["date"] == date), None)
    if not row:
        return "This story is not in the queue yet."
    if row["status"] in ("Published", "Publishing"):
        return "Already published; the time was not changed."
    row["time_ist"] = t
    write_csv("publish/queue.csv", QUEUE_FIELDS, queue)
    return f"Posting time set to {t} IST. " + commit_push(f"queue: {date} time set to {t} IST", ["publish/queue.csv"])


def agent_files():
    return sorted((REPO / "agents").glob("*.md"))


def agents_page(token, name="", flash=""):
    files = agent_files()
    links = " \u00b7 ".join(f'<a href="/agents?f={quote(p.name)}">{E(p.stem)}</a>' for p in files)
    body = [f"<h1>Agents</h1><p class='meta'>Each stage follows its own instruction file (its SOP). "
            f"Chat with an agent to improve its SOP \u2014 your feedback becomes a proposed change you approve or reject. "
            f"Nothing changes an agent without your approval.</p><p>{links}</p>"]
    cur = next((p for p in files if p.name == name), None)
    if cur:
        stem = cur.stem
        c = load_chat(stem)
        body.append(f'<h2>{E(cur.name)}</h2>')
        body.append('<div class="chat">')
        if not c.get("messages"):
            body.append('<p class="meta">No conversation yet. Tell the agent what to do differently \u2014 for example '
                        '\u201copen hooks with a year and a place\u201d, or \u201ckeep carousels to six slides\u201d. '
                        'It replies here and proposes an SOP change for you to approve.</p>')
        for m in c.get("messages", []):
            who = "You" if m["role"] == "owner" else ("System" if m["role"] == "system" else stem)
            body.append(f'<div class="msg {E(m["role"])}"><b>{E(who)}</b><div>{md(m["text"])}</div></div>')
        body.append('</div>')
        if c.get("status") == "pending":
            body.append('<div class="pending">Waiting for the agent to reply\u2026 (Hermes answers on its next run.)</div>')
        if c.get("proposal"):
            pr = c["proposal"]
            body.append(f'<div class="proposal"><h3>Proposed SOP change</h3>'
                        f'<p class="meta">{E(pr.get("rationale",""))}</p>'
                        f'<textarea class="prompt" readonly>{E(pr.get("new_sop",""))}</textarea>'
                        f'<form method="post" action="/sop" style="display:inline">'
                        f'<input type="hidden" name="csrf" value="{token}"><input type="hidden" name="f" value="{E(cur.name)}">'
                        f'<button name="action" value="approve">Approve and apply</button>'
                        f'<button class="no" name="action" value="reject">Reject</button></form></div>')
        body.append(f'<form method="post" action="/chat" class="askform">'
                    f'<input type="hidden" name="csrf" value="{token}"><input type="hidden" name="stem" value="{E(stem)}">'
                    f'<textarea name="text" rows="3" placeholder="Message the {E(stem)} agent about how it should work"></textarea>'
                    f'<button class="alt">Send</button></form>')
        body.append(f'<details><summary>View / edit the raw SOP directly</summary>'
                    f'<form method="post" action="/agents"><input type="hidden" name="csrf" value="{token}">'
                    f'<input type="hidden" name="f" value="{E(cur.name)}">'
                    f'<textarea class="prompt" name="text">{E(cur.read_text(encoding="utf-8"))}</textarea>'
                    f'<button>Save and push</button></form></details>')
    return page("Agents", "".join(body), flash)


def activity_page():
    log = git("log", "-25", "--format=%ad\t%an\t%s", "--date=format:%d %b %H:%M")
    rows = "".join("<tr>" + "".join(f"<td>{E(c)}</td>" for c in l.split("\t")) + "</tr>" for l in log.splitlines())
    pub = read_csv("publish/log.csv")
    prow = "".join("<tr>" + "".join(f"<td>{E(v or '')}</td>" for v in r.values()) + "</tr>" for r in pub) \
        or "<tr><td>Nothing published yet.</td></tr>"
    rev = read_csv("review/reviews.csv", REVIEW_FIELDS)[-15:][::-1]
    rrow = "".join("<tr>" + "".join(f"<td>{E(r[k])}</td>" for k in REVIEW_FIELDS) + "</tr>" for r in rev) \
        or "<tr><td>No reviews yet.</td></tr>"
    body = (f"<h1>Activity</h1><h3>Published</h3><table>{prow}</table><h3>Your recent reviews</h3><table>{rrow}</table>"
            f"<h3>Repo history</h3><table>{rows}</table>")
    return page("Activity", body)


# ---------- actions ----------
def do_review(form):
    date, stage = form.get("date", ""), form.get("stage", "")
    decision, note = form.get("decision", ""), form.get("note", "").strip()[:1000]
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date) or stage not in ("script", "video"):
        return "Bad request."
    allowed = ("Approved", "Changes requested") + (("Rejected",) if stage == "video" else ())
    if decision not in allowed:
        return "Bad decision."
    if decision == "Changes requested" and not note:
        return "Add a note saying what to change."
    s = next((x for x in stories() if x["date"] == date), None)
    if not s:
        return "Unknown story."
    paths = ["review/reviews.csv"]
    if stage == "script":
        if not s["pack"]:
            return "There is no script to review."
        cal = read_csv("calendar/calendar.csv")
        fields = list(cal[0].keys())
        for row in cal:
            if row["date"] == date:
                row["status"] = "Script approved" if decision == "Approved" else "Changes requested"
        write_csv("calendar/calendar.csv", fields, cal)
        paths.append("calendar/calendar.csv")
    else:
        if not s["media"]:
            return "There is no media to review."
        if decision == "Approved" and form.get("confirm") != "1":
            return "Tick the confirmation box to approve for publishing."
        queue = read_csv("publish/queue.csv", QUEUE_FIELDS)
        row = next((q for q in queue if q["date"] == date), None)
        if not row:
            row = dict(date=date, time_ist="19:30", format=s["row"].get("format", ""), media=s["media"][0],
                       pack=str(s["pack"].relative_to(REPO)) if s["pack"] else "", voice="no", status="")
            queue.append(row)
        if row["status"] == "Published":
            return "Already published; nothing changed."
        row["status"] = decision
        write_csv("publish/queue.csv", QUEUE_FIELDS, queue)
        paths.append("publish/queue.csv")
    reviews = read_csv("review/reviews.csv", REVIEW_FIELDS)
    reviews.append(dict(date=date, stage=stage, decision=decision, note=note,
                        at_ist=now().strftime("%Y-%m-%d %H:%M")))
    write_csv("review/reviews.csv", REVIEW_FIELDS, reviews)
    msg = f"{stage.capitalize()} {decision.lower()}. " + commit_push(f"review: {date} {stage} {decision}", paths)
    if stage == "video" and decision == "Changes requested":
        msg += " " + enqueue("render", date)
    return msg


def do_agent_save(form):
    name = form.get("f", "")
    if not re.fullmatch(r"[A-Za-z0-9._-]+\.md", name) or not (REPO / "agents" / name).is_file():
        return "Unknown agent file."
    text = form.get("text", "").replace("\r\n", "\n")
    if not text.strip():
        return "Refusing to save an empty instruction file."
    (REPO / "agents" / name).write_text(text if text.endswith("\n") else text + "\n", encoding="utf-8")
    return commit_push(f"agents: owner edited {name}", [f"agents/{name}"])


# ---------- auth ----------
def do_ask(form):
    date, section = form.get("date", ""), form.get("section", "")
    instruction = form.get("instruction", "").strip()[:500]
    if section not in SECTION_AGENT:
        return "That part cannot be reworked by an agent."
    s = next((x for x in stories() if x["date"] == date), None)
    if not s or not s["pack"]:
        return "Story not found."
    pre, sections = split_pack(s["text"])
    cur = next((b for h, b in sections if h == section), "")
    stem, label = SECTION_AGENT[section]
    rid = new_id()
    rq = {"id": rid, "kind": "alternatives", "date": date, "section": section,
          "pack": str(s["pack"].relative_to(REPO)), "agent": f"agents/{stem}.md",
          "instruction": instruction, "current": cur, "status": "pending",
          "created": now().strftime("%Y-%m-%d %H:%M"), "options": []}
    return (f"Asked the {label.lower()} to rework {section}; it will reply here within a few minutes. "
            + save_request(rq))


def do_use(form):
    rid, idx = form.get("rid", ""), form.get("idx", "")
    rq = next((r for r in load_requests("alternatives") if r.get("id") == rid), None)
    if not rq or rq.get("status") != "answered":
        return "Those alternatives are no longer available."
    try:
        opt = rq["options"][int(idx)]
    except Exception:
        return "Option not found."
    date, section = rq["date"], rq["section"]
    s = next((x for x in stories() if x["date"] == date), None)
    if not s or not s["pack"]:
        return "Story not found."
    pre, sections = split_pack(s["text"])
    found, new = False, []
    for h, b in sections:
        if h == section and not found:
            new.append((h, opt.strip())); found = True
        else:
            new.append((h, b))
    if not found:
        return "That section no longer exists."
    s["pack"].write_text(join_pack(pre, new), encoding="utf-8")
    rq["status"] = "applied"; rq["applied_index"] = int(idx)
    save_request(rq, commit=False)
    rel = str(s["pack"].relative_to(REPO))
    extra = ""
    if section in ("On-screen hook", "Slides", "Voiceover", "Visual notes") and s["media"]:
        extra = " The media still shows the old version \u2014 use \u201cEdit all sections\u201d then \u201cregenerate\u201d to rebuild it."
    return f"Updated {section}. " + commit_push(f"edit: {date} {section} via alternatives", [rel, f"{REQ_DIR}/{rid}.json"]) + extra


def do_chat(form):
    stem = form.get("stem", "")
    if not re.fullmatch(r"[A-Za-z0-9._-]+", stem) or not (REPO / "agents" / f"{stem}.md").is_file():
        return "Unknown agent."
    text = form.get("text", "").strip()[:2000]
    if not text:
        return "Type a message first."
    c = load_chat(stem)
    c.setdefault("messages", []).append({"role": "owner", "text": text, "at": now().strftime("%Y-%m-%d %H:%M")})
    c["status"] = "pending"
    return "Sent. The agent replies here within a few minutes. " + save_chat(stem, c)


def do_sop(form):
    name, action = form.get("f", ""), form.get("action", "")
    if not re.fullmatch(r"[A-Za-z0-9._-]+\.md", name) or not (REPO / "agents" / name).is_file():
        return "Unknown agent file."
    stem = name[:-3]
    c = load_chat(stem)
    pr = c.get("proposal")
    if not pr:
        return "No proposal to act on."
    stamp = now().strftime("%Y-%m-%d %H:%M")
    if action == "approve":
        new = pr.get("new_sop", "")
        if not new.strip():
            return "The proposed SOP is empty; not applying."
        (REPO / "agents" / name).write_text(new if new.endswith("\n") else new + "\n", encoding="utf-8")
        c.setdefault("messages", []).append({"role": "system", "text": "SOP updated by owner approval.", "at": stamp})
        c["proposal"] = None; c["status"] = "idle"
        save_chat(stem, c, commit=False)
        return "SOP updated. " + commit_push(f"agents: {name} updated via chat approval",
                                             [f"agents/{name}", f"{REQ_DIR}/chat/{stem}.json"])
    c.setdefault("messages", []).append({"role": "system", "text": "Owner rejected the proposed SOP change.", "at": stamp})
    c["proposal"] = None; c["status"] = "idle"
    return "Proposal rejected. " + save_chat(stem, c)


def sign(value):
    return hmac.new(SECRET, value.encode(), hashlib.sha256).hexdigest()


def make_session():
    exp = str(int(time.time()) + SESSION_DAYS * 86400)
    return f"{exp}.{sign(exp)}"


def valid_session(raw):
    try:
        exp, sig = raw.split(".", 1)
        return hmac.compare_digest(sig, sign(exp)) and int(exp) > time.time()
    except Exception:
        return False


class Handler(BaseHTTPRequestHandler):
    server_version = "SLTW"

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (self.log_date_time_string(), fmt % args))

    def session(self):
        c = cookies.SimpleCookie(self.headers.get("Cookie", ""))
        raw = c["sltw"].value if "sltw" in c else ""
        return raw if valid_session(raw) else None

    def send_html(self, text, code=200, extra=()):
        data = text.encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in extra:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def redirect(self, to, extra=()):
        self.send_response(303)
        self.send_header("Location", to)
        for k, v in extra:
            self.send_header(k, v)
        self.end_headers()

    def login_page(self, msg=""):
        body = (f'<h1>Sign in</h1><form method="post" action="/login" style="max-width:340px">'
                f'<input type="password" name="password" placeholder="Password" autofocus>'
                f'<button>Sign in</button></form>')
        self.send_html(page("Sign in", body, msg, authed=False), 200 if not msg else 401)

    def serve_media(self, rel):
        p = (REPO / rel).resolve()
        ok = any(p.is_relative_to((REPO / d).resolve()) for d in MEDIA_DIRS) and p.is_file()
        if not ok:
            return self.send_error(404)
        size = p.stat().st_size
        start, end, code = 0, size - 1, 200
        m = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", "") or "")
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1)); end = int(m.group(2)) if m.group(2) else end
            else:
                start = max(0, size - int(m.group(2)))
            end = min(end, size - 1)
            if start > end:
                self.send_response(416); self.send_header("Content-Range", f"bytes */{size}"); self.end_headers(); return
            code = 206
        self.send_response(code)
        self.send_header("Content-Type", mimetypes.guess_type(p.name)[0] or "application/octet-stream")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Cache-Control", "private, no-cache")
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if self.command == "HEAD":
            return
        with p.open("rb") as f:
            f.seek(start)
            left = end - start + 1
            try:
                while left > 0:
                    chunk = f.read(min(65536, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk); left -= len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def serve_v2(self, rel):
        """Serve the static v2 design snapshot, behind the same login as the board."""
        from urllib.parse import unquote
        rel = unquote(rel).lstrip("/")
        if not rel or rel.endswith("/"):
            rel += "index.html"
        base = V2_DIR.resolve()
        p = (base / rel).resolve()
        try:
            p.relative_to(base)
        except ValueError:
            return self.send_error(404)
        if p.is_dir():
            p = p / "index.html"
        if not p.is_file():
            return self.send_error(404)
        data = p.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", mimetypes.guess_type(p.name)[0] or "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def serve_public(self, rest):
        """Signed, login-free link to one approved media file, for Instagram's servers to fetch."""
        from urllib.parse import unquote
        sig, _, rel = rest.partition("/")
        rel = unquote(rel)
        want = hmac.new(SECRET, ("pub:" + rel).encode(), hashlib.sha256).hexdigest()[:32]
        # a Reel is the file itself; a carousel is the JPEG copies in <folder>/ig/
        live = any((q["media"] == rel or re.fullmatch(re.escape(q["media"].rstrip("/")) + r"/ig/\d\d\.jpg", rel))
                   and q["status"] in ("Approved", "Publishing")
                   for q in read_csv("publish/queue.csv", QUEUE_FIELDS))
        if not (hmac.compare_digest(sig, want) and live):
            return self.send_error(404)
        return self.serve_media(rel)

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        u = urlparse(self.path)
        qs = {k: v[0] for k, v in parse_qs(u.query).items()}
        sess = self.session()
        if u.path == "/health":
            return self.send_html("ok")
        if u.path == "/v2/health":
            ok = (V2_DIR / "index.html").is_file() and (V2_DIR / "images/processed/lynn-conway-a.jpg").is_file()
            return self.send_html("ok v2" if ok else "v2 missing", 200 if ok else 503)
        if u.path.startswith("/pub/"):
            return self.serve_public(u.path[5:])
        if not sess:
            return self.login_page() if u.path in ("/", "/login") else self.redirect("/login")
        token = sign("csrf:" + sess)
        flash = qs.get("m", "")
        if u.path == "/v2":
            return self.redirect("/v2/")
        if u.path == "/v2/api/stories":
            body = api_stories(token).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return self.wfile.write(body)
        if u.path.startswith("/v2/"):
            return self.serve_v2(u.path[4:])
        if u.path in ("/", "/login"):
            return self.send_html(board(flash))
        if u.path.startswith("/story/") and u.path.endswith("/edit"):
            html_ = edit_page(u.path[7:-5], token, flash)
            return self.send_html(html_) if html_ else self.send_error(404)
        if u.path.startswith("/story/"):
            html_ = story_page(u.path[7:], token, flash)
            return self.send_html(html_) if html_ else self.send_error(404)
        if u.path == "/agents":
            return self.send_html(agents_page(token, qs.get("f", ""), flash))
        if u.path == "/activity":
            return self.send_html(activity_page())
        if u.path == "/publishing":
            return self.send_html(publishing_page(token, flash))
        if u.path == "/jobs" or re.fullmatch(r"/jobs/\d+", u.path):
            h = jobs_page(int(u.path[6:]) if u.path != "/jobs" else None)
            return self.send_html(h) if h else self.send_error(404)
        if u.path.startswith("/media/"):
            from urllib.parse import unquote
            return self.serve_media(unquote(u.path[7:]))
        if u.path == "/logout":
            return self.redirect("/login", [("Set-Cookie", "sltw=; Path=/; Max-Age=0")])
        self.send_error(404)

    def do_POST(self):
        u = urlparse(self.path)
        n = int(self.headers.get("Content-Length", "0") or 0)
        if n > 400_000:
            return self.send_error(413)
        form = {k: v[0] for k, v in parse_qs(self.rfile.read(n).decode("utf-8", "replace"),
                                             keep_blank_values=True).items()}
        if u.path == "/login":
            if PASSWORD and hmac.compare_digest(form.get("password", "").encode(), PASSWORD.encode()):
                ck = f"sltw={make_session()}; Path=/; HttpOnly; SameSite=Strict; Secure; Max-Age={SESSION_DAYS*86400}"
                if os.environ.get("SLTW_INSECURE_COOKIE") == "1":
                    ck = ck.replace(" Secure;", "")
                return self.redirect("/", [("Set-Cookie", ck)])
            time.sleep(2)  # slow down guessing
            return self.login_page("Wrong password.")
        sess = self.session()
        if not sess:
            return self.redirect("/login")
        if not hmac.compare_digest(form.get("csrf", ""), sign("csrf:" + sess)):
            return self.send_error(403, "Bad form token; reload the page.")
        d = form.get("date", "")
        v2 = form.get("back") == "v2" and re.fullmatch(r"\d{4}-\d{2}-\d{2}", d)
        if u.path == "/review":
            msg = do_review(form)
            return self.redirect(f"/v2/?m={quote(msg)}#/" if v2 else f"/?m={quote(msg)}")
        if u.path == "/schedule":
            msg = do_schedule(form)
            return self.redirect(f"/v2/?m={quote(msg)}#/" if v2 else f"/story/{quote(d)}?m={quote(msg)}")
        if u.path == "/edit":
            msg, ok = do_edit(form)
            d = quote(form.get("date", ""))
            return self.redirect(f"/story/{d}{'' if ok else '/edit'}?m={quote(msg)}")
        if u.path.startswith("/publish/"):
            act = {"/publish/pause": do_pause, "/publish/hold": do_hold, "/publish/release": do_release,
                   "/publish/dryrun": lambda f: do_dryrun()}.get(u.path)
            if act:
                return self.redirect(f"/publishing?m={quote(act(form))}")
        if u.path == "/job/render":
            msg = do_render(form)
            return self.redirect(f"/story/{quote(d)}?m={quote(msg)}")
        if u.path == "/agents":
            msg = do_agent_save(form)
            return self.redirect(f"/agents?f={quote(form.get('f',''))}&m={quote(msg)}")
        if u.path == "/ask":
            msg = do_ask(form)
            return self.redirect(f"/story/{quote(form.get('date',''))}?m={quote(msg)}")
        if u.path == "/use":
            msg = do_use(form)
            return self.redirect(f"/story/{quote(form.get('date',''))}?m={quote(msg)}")
        if u.path == "/chat":
            msg = do_chat(form)
            return self.redirect(f"/agents?f={quote(form.get('stem',''))}.md&m={quote(msg)}")
        if u.path == "/sop":
            msg = do_sop(form)
            return self.redirect(f"/agents?f={quote(form.get('f',''))}&m={quote(msg)}")
        self.send_error(404)


def main():
    if not PASSWORD or len(SECRET) < 16:
        sys.exit("Set SLTW_PASSWORD and SLTW_SECRET (16+ characters) first; see webapp/DEPLOY.md")
    if GIT_SYNC:
        threading.Thread(target=sync_loop, daemon=True).start()
    threading.Thread(target=worker_loop, daemon=True).start()
    print(f"SheLedTheWay board on http://127.0.0.1:{PORT}  repo={REPO}")
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
