#!/usr/bin/env python3
"""Reads the results of every post on every channel connected in Buffer (all Buffer accounts) and writes analytics.json,
which the Social tab of the Pathwei admin dashboard shows as real, per-channel analytics.

Buffer refreshes post metrics about once a day, so running this every few hours is plenty.
Env: BUFFER_API_KEY, BUFFER_API_KEY_2 ... (same as post.py). DAYS (default 90). Flags: --schema (print the fields Buffer offers).
"""
import os, sys, json, time, datetime
import common

ROOT = common.ROOT
DAYS = int(os.environ.get("DAYS", "90"))

def log(*a): print(*a, flush=True)

def fields(type_name, key):
    """The field names Buffer's API offers on a type, so the query only asks for what exists."""
    try:
        t = common.gql('query { __type(name: "%s") { fields { name type { kind name ofType { kind name } } } } }' % type_name, key)["__type"]
        return {f["name"]: f["type"] for f in (t or {}).get("fields") or []}
    except Exception as e:
        log(f"could not read the {type_name} fields: {str(e)[:160]}"); return {}

def scalar(t):
    while t and t.get("kind") in ("NON_NULL", "LIST"): t = t.get("ofType")
    return t and t.get("kind") in ("SCALAR", "ENUM")

def reason(e):
    if isinstance(e, dict): e = e.get("message")
    return str(e)[:300] if e else None

def brand_for(service, name):
    n = (name or "").lower().lstrip("@")
    for a in common.accounts():
        if (a.get(service) or "").lower() == n: return a
    return None

def main():
    keys = [(k, v) for k, v in sorted(common.secrets().items()) if k.startswith("BUFFER_API_KEY")]
    if not keys: log("no Buffer keys, nothing to read"); return 0
    since = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=DAYS)).strftime("%Y-%m-%dT00:00:00.000Z")
    PF = fields("Post", keys[0][1]); CF = fields("Channel", keys[0][1])
    if "--schema" in sys.argv or os.environ.get("DEBUG"):
        print("Post:", sorted(PF)); print("Channel:", sorted(CF))
        try:   # every input type about TikTok or post metadata, with its fields (to see what createPost accepts)
            T = common.gql('query { __schema { types { name kind inputFields { name type { kind name ofType { kind name ofType { kind name } } } } enumValues { name } } } }', keys[0][1])["__schema"]["types"]
            for t in T:
                n = t["name"].lower()
                if ("tiktok" in n or "metadata" in n or "music" in n or "sound" in n) and (t.get("inputFields") or t.get("enumValues")):
                    print("TYPE", t["name"], [ (f["name"], (f["type"].get("name") or (f["type"].get("ofType") or {}).get("name") or ((f["type"].get("ofType") or {}).get("ofType") or {}).get("name"))) for f in (t.get("inputFields") or [])], [v["name"] for v in (t.get("enumValues") or [])])
        except Exception as e: print("schema read failed:", str(e)[:300])
        if not os.environ.get("DEBUG"): return 0
    want_post = [f for f in ("id", "text", "sentAt", "dueAt", "createdAt", "status", "externalLink", "serviceLink", "permalink", "link", "type", "postType") if f in PF and scalar(PF[f])]
    want_chan = [f for f in ("id", "name", "displayName", "service", "avatar", "serviceId", "externalLink", "serviceLink", "url", "type", "isDisconnected", "isLocked") if f in CF and scalar(CF[f])]
    assets = " assets { __typename ... on ImageAsset { thumbnail } ... on VideoAsset { thumbnail } }" if "assets" in PF else ""
    # Which post statuses mean "not published": everything except sent, drafts and ones still waiting for their time
    try:
        st_t = common.gql('query { __type(name: "Post") { fields { name type { kind name ofType { kind name ofType { kind name } } } } } }', keys[0][1])
        en = next((f["type"] for f in st_t["__type"]["fields"] if f["name"] == "status"), None)
        while en and en.get("kind") in ("NON_NULL", "LIST"): en = en.get("ofType")
        vals = [v["name"] for v in common.gql('query { __type(name: "%s") { enumValues { name } } }' % en["name"], keys[0][1])["__type"]["enumValues"]]
    except Exception as e: vals = []; log(f"could not read the post statuses: {str(e)[:160]}")
    bad_status = [v for v in vals if v.lower() in ("error", "failed", "failure", "rejected")]
    log("post statuses:", vals, "-> problems:", bad_status)
    err_f = [f for f in ("error", "errorMessage", "failedReason") if f in PF]
    err_q = ""
    for f in err_f:
        err_q += " " + f if scalar(PF[f]) else " %s { message }" % f
    TAGS = common.buffer_ids()
    out = {"updated": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "days": DAYS, "channels": [], "errors": []}
    seen = set()
    for kname, key in keys:
        try: orgs = common.gql("query { account { organizations { id name } } }", key)["account"]["organizations"]
        except Exception as e: out["errors"].append(f"{kname}: {str(e)[:200]}"); continue
        if os.environ.get("DEBUG"):
            try: em = common.gql("query { account { email } }", key)["account"].get("email")
            except Exception: em = "?"
            print("DEBUG account", kname, em)
        for org in orgs:
            if os.environ.get("DEBUG"):   # every scalar field of each channel, to diagnose disconnects
                allf = [f for f in CF if scalar(CF[f])]
                try:
                    for c in common.gql('query { channels(input: {organizationId: "%s"}) { %s } }' % (org["id"], " ".join(allf)), key)["channels"]:
                        print("DEBUG channel", kname, json.dumps(c)[:1500])
                except Exception as e: print("DEBUG channel fields failed", str(e)[:300])
            try: chans = common.gql('query { channels(input: {organizationId: "%s"}) { %s } }' % (org["id"], " ".join(want_chan)), key)["channels"]
            except Exception as e: out["errors"].append(f"{kname} channels: {str(e)[:200]}"); continue
            for ch in chans:
                if ch["id"] in seen: continue
                seen.add(ch["id"])
                posts, after, pages = [], None, 0
                while pages < 10:
                    q = ('query { posts(input: {organizationId: "%s", filter: {channelIds: ["%s"], status: [sent]}}, first: 50%s) '
                         '{ edges { node { %s metrics { type value } metricsUpdatedAt%s } } pageInfo { hasNextPage endCursor } } }') % (
                         org["id"], ch["id"], (', after: "%s"' % after) if after else "", " ".join(want_post), assets)
                    try: r = common.gql(q, key)["posts"]
                    except Exception as e:
                        if assets and "assets" in str(e): assets = ""; continue      # retry once without thumbnails
                        out["errors"].append(f"{ch.get('service')} {ch.get('name')}: {str(e)[:200]}"); break
                    if os.environ.get("DEBUG") and pages == 0: log("DEBUG", ch.get("name"), json.dumps(r)[:600])
                    old = False
                    for ed in r["edges"]:
                        n = ed["node"]; m = {x["type"]: x["value"] for x in (n.get("metrics") or [])}
                        thumb = next((a.get("thumbnail") for a in (n.get("assets") or []) if a and a.get("thumbnail")), None)
                        kinds = [a.get("__typename") for a in (n.get("assets") or []) if a]
                        tg = TAGS.get(n.get("id"))
                        lk = n.get("externalLink") or ""
                        # posts made straight in the apps: tag the format only where Buffer's data shows it (a reel link, a video file,
                        # several images); a single thumbnail could be a video or a photo, so it stays untagged
                        tg = common.tags(*tg) if tg else {"format": "video" if ("/reel/" in lk or "VideoAsset" in kinds) else "carousel" if len(kinds) > 1
                                                          else "photo" if "/p/" in lk and kinds else "", "series": "", "hook": common.hook_of(n.get("text"))}
                        at = n.get("sentAt") or n.get("dueAt") or n.get("createdAt")
                        if at and at < since: old = True; continue
                        posts.append({"id": n.get("id"), "at": n.get("sentAt") or n.get("dueAt") or n.get("createdAt"),
                                      "text": (n.get("text") or "").split("\n")[0][:140], "link": n.get("externalLink") or n.get("serviceLink") or n.get("permalink") or n.get("link"),
                                      "thumb": thumb, "metrics": m, "metrics_at": n.get("metricsUpdatedAt"),
                                      "fmt": tg["format"], "series": tg["series"], "hook": tg["hook"], "tagged": bool(TAGS.get(n.get("id")))})
                    pages += 1
                    if old or not r["pageInfo"]["hasNextPage"]: break
                    after = r["pageInfo"]["endCursor"]; time.sleep(0.3)
                # Posts Buffer could not publish (or that are still stuck), with Buffer's reason, so they show on the dashboard
                problems = []
                if bad_status:
                    try:
                        q = ('query { posts(input: {organizationId: "%s", filter: {channelIds: ["%s"], status: [%s]}}, first: 20) '
                             '{ edges { node { %s%s } } } }') % (org["id"], ch["id"], ", ".join(bad_status), " ".join(want_post), err_q)
                        for ed in common.gql(q, key)["posts"]["edges"]:
                            n = ed["node"]; at = n.get("dueAt") or n.get("createdAt") or ""
                            if at and at < since: continue
                            problems.append({"id": n.get("id"), "at": at, "status": n.get("status"), "text": (n.get("text") or "").split("\n")[0][:140],
                                             "reason": reason(n.get("error") or n.get("errorMessage") or n.get("failedReason"))})
                    except Exception as e: out["errors"].append(f"{ch.get('service')} {ch.get('name')} problems: {str(e)[:200]}")
                b = brand_for(ch.get("service"), ch.get("name")) or brand_for(ch.get("service"), ch.get("displayName"))
                out["channels"].append({"service": ch.get("service"), "handle": ch.get("name") or ch.get("displayName"), "avatar": ch.get("avatar"),
                                        "brand": b["name"] if b else None, "brand_id": b["id"] if b else None,
                                        "mode": ("manual" if b and b.get("manual") else "off" if b and b.get("off") else "auto" if b else "unlisted"),
                                        "disconnected": bool(ch.get("isDisconnected")), "problems": sorted(problems, key=lambda p: p["at"], reverse=True), "posts": sorted(posts, key=lambda p: p["at"] or "", reverse=True)})
                log(f"{ch.get('service')} {ch.get('name')}: {len(posts)} sent posts in the last {DAYS} days")
    # Alerts: a disconnected channel, or a post that failed in the last 24 hours. The workflow turns these into a GitHub issue,
    # which emails the repository owner, and closes it again once everything is connected and posting.
    day_ago = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M")
    alerts = []
    for c in out["channels"]:
        who = f'{c.get("brand") or c["handle"]} {c["service"].capitalize()} (@{c["handle"]})'
        if c.get("disconnected"): alerts.append({"kind": "disconnected", "channel": who})
        for p in c.get("problems", []):
            if (p.get("at") or "") >= day_ago:
                alerts.append({"kind": "failed", "channel": who, "at": p["at"][:16], "text": p.get("text", "")[:80], "reason": p.get("reason") or ""})
    for e in out.get("errors", []):
        if "401" in e or "UNAUTHENTICATED" in e or "not valid" in e:
            alerts.append({"kind": "key", "channel": e.split(":")[0], "reason": "Buffer API key expired or revoked"})
    out["alerts"] = alerts
    json.dump(out, open(os.path.join(ROOT, "analytics.json"), "w"), indent=0, ensure_ascii=False)
    log(f"analytics.json written: {len(out['channels'])} channels, {sum(len(c['posts']) for c in out['channels'])} posts, {len(out['errors'])} errors")
    for e in out["errors"]: log("::warning::" + e)
    return 0

if __name__ == "__main__":
    sys.exit(main())
