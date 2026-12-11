#!/usr/bin/env python3
"""ChemistryOnly comment watcher.

Sweeps the ChemistryOnly Facebook Page for new reels/posts and unanswered
comments, and posts first-comments / replies in the ChemistryOnly voice
using Gemini (free tier) to write the text.

Runs on GitHub Actions every 30 minutes. State is persisted by committing
the state/ directory back to the repo after each run.

Environment:
    FB_PAGE_TOKEN   (required) Page access token
    FB_PAGE_ID      (optional) defaults to 1546725888520078
    GEMINI_API_KEY  (required unless DRY_RUN=1 and no comments needed)
    DRY_RUN         "1" = report only, never POST to Facebook (default "1")
"""

import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

GRAPH = "https://graph.facebook.com/v27.0"
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
GEMINI_URL = (
    "https://generativelanguage.googleapis.com/v1beta/models/"
    f"{GEMINI_MODEL}:generateContent"
)

PAGE_ID = os.environ.get("FB_PAGE_ID", "1546725888520078")
TOKEN = os.environ.get("FB_PAGE_TOKEN", "")
GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "")
DRY_RUN = os.environ.get("DRY_RUN", "1") == "1"

WINDOW_DAYS = 7
MAX_FIRST_COMMENTS = 3
MAX_REPLIES = 8
MAX_REPLIES_PER_THREAD = 1
REPLY_COOLDOWN_HOURS = 6
# Hidden-author comments: Facebook omits `from` on comments under privacy or
# integrity holds while keeping the text readable. Reply only to substantive,
# link-free messages so genuine privacy-restricted users still get answers.
HIDDEN_MIN_CHARS = 30
_HAS_URL = re.compile(r"https?://|www\.", re.IGNORECASE)
REQUEST_TIMEOUT = 25
CTA_MEMORY = 5

STATE_DIR = Path(__file__).parent / "state"
STATE_FILE = STATE_DIR / "state.json"
REGISTRY_FILE = STATE_DIR / "posted_registry.json"
PUBLISHED_JSON = STATE_DIR / "published_posts.json"
PUBLISHED_MD = STATE_DIR / "PUBLISHED_POSTS.md"

CTA_VARIANTS = [
    "Follow for daily chemistry wow ✨",
    "More everyday science tomorrow ⚗️",
    "New experiment drops daily ⚡",
    "Follow along for more science gems 🧪",
    "Daily chemistry drops — hit follow 👇",
    "Follow for your daily dose of wow 🔬",
]

ANTI_SLOP = (
    "Never use these words or constructions: delve, unlock, unleash, game-changer, "
    "cutting-edge, harness, elevate, tapestry, realm, 'isn't just X, it's Y', "
    "'this changes everything', 'here's the thing'."
)


class SweepError(Exception):
    pass


# ---------------------------------------------------------------- Graph API

def graph(method: str, path: str, params: dict | None = None, body: dict | None = None) -> dict:
    params = dict(params or {})
    params["access_token"] = TOKEN
    url = f"{GRAPH}/{path}?{urllib.parse.urlencode(params)}"
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        try:
            payload = json.loads(e.read().decode())
        except Exception:
            payload = {}
        err = (payload.get("error") or {})
        code = err.get("code")
        msg = err.get("message", str(e))
        if code in (190, 102, 10):
            raise SweepError(f"TOKEN/PERMISSION ERROR (code {code}): {msg}")
        if code == 4 or code == 17:
            raise SweepError(f"RATE LIMITED (code {code}): {msg}")
        raise SweepError(f"Graph API error on {method} /{path}: {msg}")
    except urllib.error.URLError as e:
        raise SweepError(f"Network error on {method} /{path}: {e}")


# ---------------------------------------------------------------- Gemini

def gemini(prompt: str) -> str:
    if not GEMINI_KEY:
        raise SweepError("GEMINI_API_KEY missing but a comment needs to be written")
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 1.0, "maxOutputTokens": 200},
    }
    req = urllib.request.Request(
        f"{GEMINI_URL}?key={urllib.parse.quote(GEMINI_KEY)}",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
        out = json.loads(resp.read().decode())
    try:
        return out["candidates"][0]["content"]["parts"][0]["text"].strip()
    except (KeyError, IndexError):
        raise SweepError(f"Gemini returned no text: {json.dumps(out)[:300]}")


VOICE_RULES = f"""You write Facebook comments for "ChemistryOnly", a page about fun everyday
chemistry. Voice: friendly, warm, and appreciative, with light natural humor
(a playful aside, a funny comparison) — never forced, never sarcastic. PLAIN TEXT
ONLY: Facebook comments do NOT render Markdown — never use *asterisks*, #hashes,
or underscores for emphasis. NEVER use Latin/scientific species names — describe
things in everyday words ("a plastic-eating bacteria" not "Ideonella sakaiensis").
1-2 SHORT sentences, 1-3 emojis. Every comment gives ONE useful insight or fun
fact tied to the exact topic, with a concrete number or well-known fact.
ONLY state facts you are certain are scientifically true. NEVER invent or estimate
numbers or names — if you don't know a precise figure, use a well-known qualitative
fact instead. {ANTI_SLOP}
Never mention view counts, "viral", or that content is reposted.
NEVER give medical or health advice; never say anything cures or treats anything.
You may warmly acknowledge the commenter but stay on the science."""


def write_comment(caption: str, cta: str) -> str:
    caption = (caption or "")[:600] or "(no caption — judge from context)"
    prompt = f"""{VOICE_RULES}

Write ONE first-comment on this new ChemistryOnly post. It is NOT a greeting and
NOT a welcome — never say "welcome", "glad you're here", or address anyone. Start
straight with the fun fact about the post's topic. 2 sentences maximum, plain
text, no Markdown. End with exactly this
follow prompt (keep it verbatim, on its own or at the end): "{cta}"

Post caption:
\"\"\"{caption}\"\"\"

Reply with ONLY the comment text."""
    return gemini(prompt)


def write_reply(caption: str, user_comment: str, commenter_name: str, cta: str) -> str:
    caption = (caption or "")[:400] or "(no caption)"
    user_comment = (user_comment or "")[:400]
    if re.search(r"\w", user_comment):
        task = """Reply to this comment on a ChemistryOnly post. Base your reply FIRST and
primarily on the commenter's own message below — answer their actual words,
question, or reaction. Treat the post caption only as background context;
never talk about the caption if the comment isn't about it. Match the
commenter's language
(if they write in Hindi/Hinglish/other, reply in that language). If it is just a
one-word compliment or emoji, reply with a short warm thank-you + ONE quick fun
fact related to the post's topic (from the caption) + the follow prompt — keep
it tight, 2 sentences total. Otherwise add one small related science nugget."""
        comment_block = f"Commenter name: {commenter_name}\nTheir comment: \"{user_comment}\""
    else:
        # Reaction-only comment: sticker, GIF, photo, or emoji with no words.
        task = """The commenter posted NO readable words — only a reaction (sticker,
GIF, photo, or emoji-only). NEVER pretend they wrote anything and NEVER open
with agreement like "Haha true" or "So true" — do not quote or paraphrase them.
Open with a short warm thank-you for the reaction, then ONE fun fact tied to
the post's topic (from the caption). Keep it tight, 2 sentences total."""
        comment_block = f"Commenter name: {commenter_name}\nTheir comment: (reaction only — no text)"
    prompt = f"""{VOICE_RULES}

{task}. End with exactly this
follow prompt: "{cta}"

{comment_block}

Post caption for context:
\"\"\"{caption}\"\"\"

Reply with ONLY the reply text."""
    return gemini(prompt)


# ---------------------------------------------------------------- State

def load_json(path: Path, default):
    if path.exists():
        try:
            return json.loads(path.read_text())
        except Exception:
            pass
    return default


def save_json(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False))


def pick_cta(state: dict) -> str:
    recent = state.get("recent_ctas", [])
    fresh = [c for c in CTA_VARIANTS if c not in recent]
    if not fresh:
        fresh = CTA_VARIANTS[:]
        state["recent_ctas"] = []
    cta = random.choice(fresh)
    state["recent_ctas"] = (recent + [cta])[-CTA_MEMORY:]
    return cta


def render_published_md(published_list, stats, activity) -> str:
    first, replies, hidden, errors = stats
    lines = [
        "# ChemistryOnly — Published Posts Dashboard",
        "",
        f"_Auto-generated by the comment-watcher sweep. Latest run (UTC): "
        f"{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M')} — "
        f"first comments: {first} | replies: {replies} | hidden skipped: {hidden} | errors: {errors}_",
        "",
        "## Published posts & reels (last 7 days)",
        "",
        "| Post / Reel | Published (UTC) | Type | Page first-comment | Top-level comments |",
        "|---|---|---|---|---|",
    ]
    for p in published_list:
        cap = p["caption"].replace("|", "/") or "(no caption)"
        link = f"[{cap}]({p['permalink']})" if p["permalink"] else cap
        created = p["created_time"].replace("T", " ")[:16]
        fc = "yes" if p["page_first_comment"] else ("—" if not p["scanned"] else "NO")
        lines.append(f"| {link} | {created} | {p['kind']} | {fc} | {p['top_level_comments']} |")

    lines += ["", "## Recent user comments (newest per post, max 5)", ""]
    any_comments = False
    for p in published_list:
        for uc in p["user_comments"]:
            any_comments = True
            when = uc["created_time"].replace("T", " ")[:16]
            msg = uc["message"].replace("\n", " ").replace("|", "/")
            lines.append(f"- `{when}` **{uc['name'] or '(hidden)'}** on {p['kind']} {p['id']}: {msg}")
    if not any_comments:
        lines.append("- (none in the last 7 days)")

    lines += ["", "## Watcher activity log (latest 20 actions)", ""]
    if not activity:
        lines.append("- (no actions recorded yet)")
    for a in activity:
        ts = a.get("ts", "")[:16].replace("T", " ")
        kind = "FIRST COMMENT" if a.get("type") == "first_comment" else "REPLY"
        text = (a.get("text") or "").replace("\n", " ")
        lines.append(f"- `{ts}` **{kind}** on `{a.get('target', '')}`: {text}")

    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------- Sweep

def created_within(dt_str: str) -> bool:
    try:
        dt = datetime.strptime(dt_str, "%Y-%m-%dT%H:%M:%S%z")
    except (ValueError, TypeError):
        return False
    return dt >= datetime.now(timezone.utc) - timedelta(days=WINDOW_DAYS)


def main() -> int:
    if not TOKEN:
        print("FATAL: FB_PAGE_TOKEN not set")
        return 2

    print(f"=== ChemistryOnly sweep | DRY_RUN={DRY_RUN} | {datetime.now(timezone.utc).isoformat()}")

    me = graph("GET", "me", {"fields": "id,name"})
    if me.get("id") != PAGE_ID:
        print(f"FATAL: token resolves to {me.get('id')} ({me.get('name')}), expected {PAGE_ID}")
        return 2
    print(f"[health] OK: {me.get('name')} ({me.get('id')})")

    items: dict[str, dict] = {}
    for kind, edge in (("post", "posts"), ("reel", "video_reels")):
        fields = "id,permalink_url,created_time,message,description" if kind == "reel" \
            else "id,permalink_url,created_time,message"
        try:
            data = graph("GET", f"{PAGE_ID}/{edge}", {"fields": fields, "limit": 10})
        except SweepError as e:
            print(f"[warn] could not list {edge}: {e}")
            continue
        for it in data.get("data", []):
            # /posts and /video_reels return one reel under different ids
            # (post id vs bare video id); they share only the video id inside
            # their /reel/ permalink. Dedupe on that; /posts wins (canonical
            # id + absolute permalink). Reels are identified by permalink,
            # not by which edge they came from.
            if "/reel/" in (it.get("permalink_url") or ""):
                it["_kind"] = "reel"
            else:
                it["_kind"] = kind
            reel_match = re.search(r"/reel/(\d+)", it.get("permalink_url") or "")
            key = reel_match.group(1) if reel_match else it["id"].split("_", 1)[-1]
            link = it.get("permalink_url") or ""
            if link.startswith("/"):
                it["permalink_url"] = f"https://www.facebook.com{link}"
            items.setdefault(key, it)

    recent = [it for it in items.values() if created_within(it.get("created_time", ""))]
    recent.sort(key=lambda x: x.get("created_time", ""), reverse=True)
    print(f"[items] {len(items)} fetched, {len(recent)} within {WINDOW_DAYS} days")

    state = load_json(STATE_FILE, {"recent_ctas": []})
    registry = load_json(REGISTRY_FILE, [])
    posted_first, posted_replies, hidden, errors = 0, 0, 0, 0
    actions: list[str] = []

    def caption_of(it: dict) -> str:
        return it.get("message") or it.get("description") or ""

    # --- published posts ledger (kept in sync every sweep) ---
    published: dict[str, dict] = {}
    for it in items.values():
        published[it["id"]] = {
            "id": it["id"],
            "kind": it.get("_kind", "post"),
            "created_time": it.get("created_time", ""),
            "permalink": it.get("permalink_url", ""),
            "caption": caption_of(it)[:140],
            "scanned": False,
            "page_first_comment": False,
            "top_level_comments": 0,
            "user_comments": [],
        }

    for it in recent:
        if posted_first >= MAX_FIRST_COMMENTS and posted_replies >= MAX_REPLIES:
            break
        iid = it["id"]
        cap = caption_of(it)
        try:
            comments = graph("GET", f"{iid}/comments", {
                "fields": "id,from{id,name},message,created_time",
                "filter": "toplevel", "limit": 50,
            }).get("data", [])
        except SweepError as e:
            print(f"[warn] comments for {iid}: {e}")
            errors += 1
            continue

        page_commented = any((c.get("from") or {}).get("id") == PAGE_ID for c in comments)
        pub = published.get(iid)
        if pub is not None:
            pub["scanned"] = True
            pub["page_first_comment"] = pub["page_first_comment"] or page_commented
            pub["top_level_comments"] = len(comments)
            pub["user_comments"] = [
                {
                    "name": (c.get("from") or {}).get("name", "") or "(hidden)",
                    "message": (c.get("message") or "(no text)")[:140],
                    "created_time": c.get("created_time", ""),
                }
                for c in comments
                if (c.get("from") or {}).get("id") != PAGE_ID
            ][-5:]

        # --- first comment
        if not page_commented and posted_first < MAX_FIRST_COMMENTS:
            cta = pick_cta(state)
            try:
                text = write_comment(cap, cta)
            except SweepError as e:
                print(f"[warn] gemini first-comment for {iid}: {e}")
                errors += 1
            else:
                if DRY_RUN:
                    actions.append(f"FIRST COMMENT on {it['_kind']} {iid}:\n    {text}")
                else:
                    try:
                        res = graph("POST", f"{iid}/comments", body={"message": text})
                    except SweepError as e:
                        print(f"[warn] post first-comment on {iid}: {e}")
                        errors += 1
                    else:
                        actions.append(f"FIRST COMMENT on {it['_kind']} {iid} (id {res.get('id')}):\n    {text}")
                        if pub is not None:
                            pub["page_first_comment"] = True
                        registry.append({
                            "ts": datetime.now(timezone.utc).isoformat(),
                            "type": "first_comment", "target": iid,
                            "comment_id": res.get("id"), "text": text,
                        })
                posted_first += 1
                time.sleep(2)

        # --- replies
        for c in comments:
            if posted_replies >= MAX_REPLIES:
                break
            frm = c.get("from") or {}
            frm_id = frm.get("id")
            if frm_id == PAGE_ID:
                continue
            c_msg = (c.get("message") or "").strip()
            if not frm_id:
                # Identity hidden by Facebook. Answer readable, substantive,
                # link-free messages; skip short or link-bearing ones silently.
                if len(c_msg) < HIDDEN_MIN_CHARS or _HAS_URL.search(c_msg):
                    hidden += 1
                    continue
            # Registry-backed cooldown: guards against Graph API read lag,
            # where a Page reply posted minutes ago may not yet appear in the
            # thread listing and would trigger a duplicate reply.
            cooldown = state.setdefault("thread_last_reply", {})
            last_ts = cooldown.get(c["id"], "")
            if last_ts:
                try:
                    last_dt = datetime.fromisoformat(last_ts)
                    if datetime.now(timezone.utc) - last_dt < timedelta(hours=REPLY_COOLDOWN_HOURS):
                        continue
                except ValueError:
                    pass
            try:
                thread = graph("GET", f"{c['id']}/comments", {
                    "fields": "id,from{id,name},message,created_time",
                    "filter": "stream", "limit": 50,
                }).get("data", [])
            except SweepError as e:
                print(f"[warn] replies of {c['id']}: {e}")
                errors += 1
                continue
            page_replies = [r for r in thread if (r.get("from") or {}).get("id") == PAGE_ID]
            if len(page_replies) >= MAX_REPLIES_PER_THREAD:
                continue
            if page_replies:
                # Follow-up mode: answer the newest message posted after the
                # Page's last reply. If the Page has the last word, skip.
                last_page_ts = max(r.get("created_time", "") for r in page_replies)
                follow_ups = [
                    r for r in thread
                    if r.get("from") and r["from"].get("id") != PAGE_ID
                    and r.get("created_time", "") > last_page_ts
                ]
                if not follow_ups:
                    continue
                target = max(follow_ups, key=lambda r: r.get("created_time", ""))
                target_id = target["id"]
                target_msg = target.get("message", "")
                target_name = target["from"].get("name", "")
            else:
                target_id = c["id"]
                target_msg = c_msg
                target_name = frm.get("name", "") or "a reader"
            cta = pick_cta(state)
            try:
                text = write_reply(cap, target_msg, target_name, cta)
            except SweepError as e:
                print(f"[warn] gemini reply to {target_id}: {e}")
                errors += 1
                continue
            if DRY_RUN:
                actions.append(f"REPLY to {target_name} on {target_id}:\n    {text}")
            else:
                try:
                    res = graph("POST", f"{target_id}/comments", body={"message": text})
                except SweepError as e:
                    print(f"[warn] post reply to {target_id}: {e}")
                    errors += 1
                    continue
                actions.append(f"REPLY to {target_name} on {target_id} (id {res.get('id')}):\n    {text}")
                cooldown[c["id"]] = datetime.now(timezone.utc).isoformat()
                registry.append({
                    "ts": datetime.now(timezone.utc).isoformat(),
                    "type": "reply", "target": target_id,
                    "comment_id": res.get("id"), "text": text,
                })
            posted_replies += 1
            time.sleep(2)

        # --- follow-ups on threads rooted at the Page's own comments
        # The top-level fetch above only exposes threads rooted at user
        # comments. Replies to the Page's first comment are children of a
        # Page-owned top-level comment and would never be seen, so scan
        # Page-owned top-level comments for new user children here.
        for c in comments:
            if posted_replies >= MAX_REPLIES:
                break
            if (c.get("from") or {}).get("id") != PAGE_ID:
                continue
            cooldown = state.setdefault("thread_last_reply", {})
            last_ts = cooldown.get(c["id"], "")
            if last_ts:
                try:
                    last_dt = datetime.fromisoformat(last_ts)
                    if datetime.now(timezone.utc) - last_dt < timedelta(hours=REPLY_COOLDOWN_HOURS):
                        continue
                except ValueError:
                    pass
            try:
                thread = graph("GET", f"{c['id']}/comments", {
                    "fields": "id,from{id,name},message,created_time",
                    "filter": "stream", "limit": 50,
                }).get("data", [])
            except SweepError as e:
                print(f"[warn] replies of {c['id']}: {e}")
                errors += 1
                continue
            page_replies = [r for r in thread if (r.get("from") or {}).get("id") == PAGE_ID]
            if len(page_replies) >= MAX_REPLIES_PER_THREAD:
                continue
            last_page_ts = max((r.get("created_time", "") for r in page_replies), default="")
            follow_ups = [
                r for r in thread
                if r.get("from") and r["from"].get("id") != PAGE_ID
                and r.get("created_time", "") > last_page_ts
            ]
            if not follow_ups:
                continue
            target = max(follow_ups, key=lambda r: r.get("created_time", ""))
            cta = pick_cta(state)
            try:
                text = write_reply(cap, target.get("message", ""), target["from"].get("name", ""), cta)
            except SweepError as e:
                print(f"[warn] gemini reply to {target['id']}: {e}")
                errors += 1
                continue
            if DRY_RUN:
                actions.append(f"REPLY to {target['from'].get('name', '')} on {target['id']}:\n    {text}")
            else:
                try:
                    res = graph("POST", f"{target['id']}/comments", body={"message": text})
                except SweepError as e:
                    print(f"[warn] post reply to {target['id']}: {e}")
                    errors += 1
                    continue
                actions.append(f"REPLY to {target['from'].get('name', '')} on {target['id']} (id {res.get('id')}):\n    {text}")
                cooldown[c["id"]] = datetime.now(timezone.utc).isoformat()
                registry.append({
                    "ts": datetime.now(timezone.utc).isoformat(),
                    "type": "reply", "target": target["id"],
                    "comment_id": res.get("id"), "text": text,
                })
            posted_replies += 1
            time.sleep(2)

    save_json(STATE_FILE, state)
    if not DRY_RUN:
        save_json(REGISTRY_FILE, registry)

    # --- persist published posts ledger + dashboard (always, even in dry run)
    published_list = sorted(published.values(), key=lambda p: p["created_time"], reverse=True)
    save_json(PUBLISHED_JSON, {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "window_days": WINDOW_DAYS,
        "posts": published_list,
    })
    PUBLISHED_MD.write_text(
        render_published_md(
            published_list,
            (posted_first, posted_replies, hidden, errors),
            registry[-20:],
        ),
        encoding="utf-8",
    )

    print("\n=== SUMMARY ===")
    print(f"first comments: {posted_first} | replies: {posted_replies} | hidden skipped: {hidden} | errors: {errors}")
    if actions:
        print("\n".join(actions))
    else:
        print("nothing to do this sweep")
    if DRY_RUN:
        print("\n(DRY RUN — nothing was posted to Facebook)")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SweepError as e:
        print(f"FATAL: {e}")
        sys.exit(2)
