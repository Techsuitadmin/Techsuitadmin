#!/usr/bin/env python3
"""Build the branded SVG cards for the GitHub profile README.

collect -> every repo the token can read (owned, org, collaborator): languages from
           the REST API, commit history + dependency manifests from a blob-less
           clone. Written to a temp JSON that never enters the repo, because it
           names private repositories.
render  -> light and dark SVGs in assets/. Only aggregates and the generic focus-area
           titles from config.json reach the cards: no repo, project or client names.

Env:
  PROFILE_STATS_TOKEN  classic PAT with `repo` scope
  PROFILE_IDENTITIES   JSON {"me": [...], "ignore": [...]}: substrings of your own
                       commit author names/emails, and of people to leave out
"""
import argparse, base64, collections, datetime as dt, json, math, os, re, subprocess, sys, tempfile, urllib.request
from xml.sax.saxutils import escape

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ASSETS = os.path.join(ROOT, "assets")
CONFIG = json.load(open(os.path.join(ROOT, "scripts", "config.json")))
from zoneinfo import ZoneInfo
TZ = ZoneInfo(CONFIG.get("timezone", "UTC"))
IDS = json.loads(os.environ.get("PROFILE_IDENTITIES") or '{"me": [], "ignore": []}')

# ============================================================ collect
def api(path, token):
    req = urllib.request.Request("https://api.github.com/" + path.lstrip("/"))
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("User-Agent", "profile-stats")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode())


def gh_api(path):  # local runs: reuse the gh CLI's auth
    r = subprocess.run(["gh", "api", path], capture_output=True, text=True)
    return json.loads(r.stdout) if r.returncode == 0 and r.stdout.strip() else None


def list_repos(token):
    out, page = [], 1
    while True:
        batch = api(f"user/repos?affiliation=owner,collaborator,organization_member&per_page=100&page={page}", token)
        if not batch:
            break
        out += [r["full_name"] for r in batch]
        page += 1
    return sorted(set(out))


def classify(name, email):
    s = f"{name} {email}".lower()
    if any(k.lower() in s for k in IDS.get("ignore", [])):
        return None
    if any(k in s for k in CONFIG["ai_identities"]):
        return "ai" if CONFIG.get("count_bot_commits") else None
    if not IDS.get("me") or any(k.lower() in s for k in IDS["me"]):
        return "me"
    return None


def git(dest, *args):
    return subprocess.run(["git", "-C", dest, *args], capture_output=True, text=True).stdout


def scan_stack(dest):
    """Dependency names + notable files at HEAD (blobs fetched on demand)."""
    files = git(dest, "ls-tree", "-r", "HEAD", "--name-only").splitlines()
    files = [f for f in files if "node_modules/" not in f and ".venv/" not in f and "site-packages/" not in f]
    deps = set()
    for f in [f for f in files if f.endswith("package.json")][:6]:
        try:
            j = json.loads(git(dest, "show", f"HEAD:{f}"))
            deps |= set(j.get("dependencies", {})) | set(j.get("devDependencies", {}))
        except Exception:  # noqa: BLE001
            pass
    for f in [f for f in files if f.endswith(("requirements.txt", "pyproject.toml"))][:4]:
        for line in git(dest, "show", f"HEAD:{f}").splitlines():
            m = re.match(r"\s*\"?([A-Za-z0-9_.\-]+)", line)
            if m and not line.strip().startswith("#"):
                deps.add("py:" + m.group(1).lower())
    signals = set()
    for f in files:
        base = f.rsplit("/", 1)[-1]
        if base == "Dockerfile" or base.startswith("docker-compose"): signals.add("docker")
        if base == "vercel.json": signals.add("vercel")
        if base == "netlify.toml": signals.add("netlify")
        if base == "components.json": signals.add("shadcn")
        if f.startswith(".github/workflows/"): signals.add("gh-actions")
        if f.startswith("supabase/"): signals.add("supabase")
        if f.startswith("supabase/functions/"): signals.add("edge-fn")
        if f.endswith(".sql"): signals.add("sql")
        if f.endswith(".ps1"): signals.add("powershell")
        if f.endswith(".py"): signals.add("python")
        if re.match(r"supabase/functions/[^/]*(ai|chat|gpt|llm|agent|assistant|summar|generat|transcri)", f): signals.add("ai-fn")
    return sorted(deps), sorted(signals)


def collect(repos, token, workdir):
    excl = {r.lower() for r in CONFIG["exclude_repos"]}
    data = []
    for full in repos:
        if full.lower() in excl:
            continue
        fetch = (lambda p: api(p, token)) if token else gh_api
        try:
            meta = fetch(f"repos/{full}") or {}
            langs = fetch(f"repos/{full}/languages") or {}
        except Exception as e:  # noqa: BLE001
            print(f"skip {full}: {e}", file=sys.stderr)
            continue
        if meta.get("fork") and CONFIG["exclude_forks"]:
            continue
        dest = os.path.join(workdir, full.replace("/", "__"))
        url = f"https://x-access-token:{token}@github.com/{full}.git" if token else f"https://github.com/{full}.git"
        if not os.path.isdir(dest):
            subprocess.run(["git", "clone", "-q", "--bare", "--filter=blob:none", url, dest], capture_output=True)
        else:
            subprocess.run(["git", "-C", dest, "fetch", "-q", "--all"], capture_output=True)
        daily = collections.defaultdict(lambda: [0, 0])
        punch = collections.Counter()
        for line in git(dest, "log", "--all", "--format=%an|%ae|%aI").splitlines():
            try:
                n, e, t = line.split("|")
                ts = dt.datetime.fromisoformat(t)
            except ValueError:
                continue
            k = classify(n, e)
            if k:
                daily[ts.date().isoformat()][0 if k == "me" else 1] += 1
                lt = ts.astimezone(TZ)  # bots commit in UTC, so normalise to one zone
                punch[f"{lt.weekday()}-{lt.hour}"] += 1
        logins = {CONFIG["login"].lower()} | {l.lower() for l in IDS.get("logins", [])}
        prs, page = [], 1
        while True:
            try:
                batch = fetch(f"repos/{full}/pulls?state=all&per_page=100&page={page}") or []
            except Exception:  # noqa: BLE001
                batch = []
            prs += [{"created": x["created_at"][:10], "merged": bool(x.get("merged_at")), "state": x["state"]}
                    for x in batch if (x.get("user") or {}).get("login", "").lower() in logins]
            if len(batch) < 100:
                break
            page += 1
        deps, signals = scan_stack(dest)
        hp = (meta.get("homepage") or "").lower()
        signals += [x for x, k in (("vercel", "vercel.app"), ("netlify", "netlify.app")) if k in hp]
        data.append({
            "repo": full, "owner": full.split("/")[0], "homepage": bool(meta.get("homepage")),
            "pushed": meta.get("pushed_at"), "langs": langs, "daily": dict(daily), "punch": dict(punch), "prs": prs,
            "deps": deps, "signals": signals,
        })
        print(f"{full}: {sum(sum(v) for v in daily.values())} commits", file=sys.stderr)
    return {"generated": dt.date.today().isoformat(), "login": CONFIG["login"], "repos": data}

# ============================================================ tech stack rules
def has(*names):
    return lambda r: any(n in r["deps"] for n in names)


def prefix(*ps):
    return lambda r: any(d.startswith(p) for d in r["deps"] for p in ps)


def sig(*names):
    return lambda r: any(n in r["signals"] for n in names)


def lang(name, share=0.05):
    return lambda r: (r["langs"].get(name, 0) / (sum(r["langs"].values()) or 1)) >= share


AI_LLM = lambda r: prefix("@lovable.dev/ai")(r) or has("openai", "@anthropic-ai/sdk", "ai", "py:openai", "py:anthropic")(r)
AI_AGENTS = has("mindstudio", "py:crewai", "langchain", "py:langchain", "@langchain/core")

STACK = [
    ("Frontend", [
        ("React", has("react")), ("TypeScript", has("typescript")), ("Tailwind CSS", has("tailwindcss")),
        ("shadcn/ui · Radix", lambda r: "shadcn" in r["signals"] or prefix("@radix-ui/")(r)),
        ("Vite", has("vite")), ("TanStack Query", has("@tanstack/react-query")),
        ("Recharts · visx · d3", lambda r: has("recharts", "d3", "d3-shape")(r) or prefix("@visx/")(r)),
        ("Framer Motion", has("framer-motion", "motion")), ("Next.js", has("next")),
    ]),
    ("Backend & data", [
        ("Supabase", lambda r: "supabase" in r["signals"] or has("@supabase/supabase-js")(r)),
        ("PostgreSQL", lambda r: "sql" in r["signals"] or lang("PLpgSQL", 0.001)(r) or has("postgres", "pg")(r)),
        ("Edge Functions · Deno", sig("edge-fn")), ("Stripe", has("stripe", "@stripe/stripe-js")),
        ("Python", lambda r: "python" in r["signals"]), ("Node.js · Bun", has("express", "tsx", "ts-node", "@types/bun", "hono", "fastify")),
    ]),
    ("AI", [
        ("LLM APIs", AI_LLM), ("AI functions", sig("ai-fn")), ("AI agents", AI_AGENTS),
        ("MCP", lambda r: prefix("@modelcontextprotocol/", "@lovable.dev/mcp")(r) or has("use-webmcp-tool")(r)),
    ]),
    ("Ship & ops", [
        ("Vercel", sig("vercel")), ("Netlify", sig("netlify")), ("GitHub Actions", sig("gh-actions")),
        ("Docker", sig("docker")), ("Vitest · Playwright", has("vitest", "@playwright/test", "jest")),
        ("PowerShell", sig("powershell")),
    ]),
]

# ============================================================ stats
def commits_of(r):
    return sum(sum(v) for v in r["daily"].values())


def compute(d):
    today = dt.date.fromisoformat(d["generated"])
    repos = [r for r in d["repos"] if commits_of(r) or r.get("prs")]  # only repos I actually worked in
    hidden = set(CONFIG["hidden_languages"])

    share, used_in = collections.Counter(), collections.Counter()
    for r in repos:  # every repo weighs the same, so vendored bundles can't dominate
        langs = {k: v for k, v in r["langs"].items() if k not in hidden}
        tot = sum(langs.values())
        for k, v in langs.items():
            share[k] += v / tot
            if v / tot >= 0.02:
                used_in[k] += 1
    tsum = sum(share.values()) or 1
    languages = [(k, v / tsum, used_in[k]) for k, v in share.most_common()]

    day = collections.defaultdict(lambda: [0, 0])
    punch = collections.Counter()
    for r in repos:
        for k, (m, a) in r["daily"].items():
            day[k][0] += m; day[k][1] += a
        punch.update(r.get("punch", {}))
    start = today - dt.timedelta(days=364)
    start -= dt.timedelta(days=(start.weekday() + 1) % 7)
    cal, x = [], start
    while x <= today:
        m, a = day.get(x.isoformat(), [0, 0]); cal.append((x, m + a)); x += dt.timedelta(days=1)
    year = [c for c in cal if c[0] > today - dt.timedelta(days=365)]
    longest = run = cur = 0
    for c in year:
        run = run + 1 if c[1] else 0; longest = max(longest, run)
    for c in reversed(year):
        if c[1]: cur += 1
        elif c[0] != today: break
    months = []
    for i in range(11, -1, -1):
        y, mo = today.year, today.month - i
        while mo <= 0: mo += 12; y -= 1
        key = f"{y}-{mo:02d}"
        months.append((dt.date(y, mo, 1), sum(v[0] for k, v in day.items() if k.startswith(key)),
                       sum(v[1] for k, v in day.items() if k.startswith(key))))

    # focus areas: generic, rule-based, never named after a repo
    left, areas = list(repos), []
    for fa in CONFIG["focus_areas"]:
        kw = [k.lower() for k in fa.get("keywords", [])]
        name = lambda r, kw=kw: any(k in r["repo"].split("/")[1].lower() for k in kw)
        rule = {
            "not_owned": lambda r: r["owner"].lower() != d["login"].lower(),
            "name": name,
            "ai": lambda r: lang("Python", 0.5)(r) or AI_AGENTS(r),
            "name_or_small": lambda r, fa=fa: name(r) or commits_of(r) < fa.get("max_commits", 0),
            "rest": lambda r: True,
        }[fa["rule"]]
        rs = [r for r in left if rule(r)]
        left = [r for r in left if r not in rs]
        weeks = [0] * 26
        for r in rs:
            for k, v in r["daily"].items():
                ago = (today - dt.date.fromisoformat(k)).days // 7
                if 0 <= ago < 26: weeks[25 - ago] += sum(v)
        areas.append({**fa, "repos": len(rs), "commits": sum(commits_of(r) for r in rs), "weeks": weeks,
                      "live": sum(r["homepage"] for r in rs)})
    areas = [a for a in areas if a["repos"]]

    stack = []
    for layer, items in STACK:
        rows = [(nm, sum(1 for r in repos if fn(r))) for nm, fn in items]
        stack.append((layer, sorted([x for x in rows if x[1]], key=lambda x: -x[1])))

    all_me = sum(v[0] for v in day.values()); all_ai = sum(v[1] for v in day.values())
    return {"today": today, "repos": len(repos), "live": sum(r["homepage"] for r in repos),
            "languages": languages, "cal": cal, "year_total": sum(c[1] for c in year),
            "active_days": sum(1 for c in year if c[1]), "longest": longest, "current": cur, "months": months,
            "all_me": all_me, "all_ai": all_ai, "punch": punch, "areas": areas, "stack": stack,
            "busiest": max(year, key=lambda c: c[1]) if year else None,
            "prs": sum(len(r.get("prs", [])) for r in repos),
            "prs_merged": sum(sum(p["merged"] for p in r.get("prs", [])) for r in repos),
            "prs_open": sum(sum(p["state"] == "open" for p in r.get("prs", [])) for r in repos),
            "prs_year": sum(1 for r in repos for p in r.get("prs", []) if p["created"] > (today - dt.timedelta(days=365)).isoformat())}

# ============================================================ drawing helpers
THEMES = {
    "light": dict(name="light", bg="#FDFBF7", card="#FFFFFF", line="#E6E1D6", text="#1B2433", muted="#6B7383",
                  deep="#2E4E7A", mid="#5A81B5", gold="#C9A24F", track="#EEF1F5", word="#2E4E7A", needle="#C9A24F",
                  heat=["#EEF1F5", "#C9D6E8", "#8FB0DA", "#5A81B5", "#2E4E7A"],
                  cat=["#2E4E7A", "#5A81B5", "#C9A24F", "#8FB0DA", "#A47F35", "#3E6A9E", "#C9D6E8", "#A7AFBB"],
                  tiles=[("#2E4E7A", "#FFFFFF"), ("#5A81B5", "#FFFFFF"), ("#C9A24F", "#1B2433"), ("#C9D6E8", "#1B2433"), ("#E9DDBE", "#1B2433")]),
    "dark": dict(name="dark", bg="#0D1726", card="#13213A", line="#22355A", text="#EAF0F8", muted="#93A3B8",
                 deep="#9FBDE4", mid="#5A81B5", gold="#D6B268", track="#1B2B47", word="#EAF0F8", needle="#D6B268",
                 heat=["#18263D", "#22406B", "#33609A", "#5A81B5", "#9FBDE4"],
                 cat=["#9FBDE4", "#5A81B5", "#D6B268", "#33609A", "#E7CD93", "#7FA3D3", "#A47F35", "#5E6B80"],
                 tiles=[("#5A81B5", "#FFFFFF"), ("#33609A", "#FFFFFF"), ("#D6B268", "#13213A"), ("#9FBDE4", "#13213A"), ("#22406B", "#FFFFFF")]),
}
W = 880
FONTS = None


def font_css():
    def b64(f):
        return base64.b64encode(open(os.path.join(ASSETS, "fonts", f), "rb").read()).decode()
    return ("@font-face{font-family:'PJS';font-weight:500;src:url(data:font/woff2;base64,%s) format('woff2')}"
            "@font-face{font-family:'PJS';font-weight:800;src:url(data:font/woff2;base64,%s) format('woff2')}"
            "@font-face{font-family:'JBM';font-weight:400;src:url(data:font/woff2;base64,%s) format('woff2')}"
            % (b64("plus-jakarta-sans-latin-500-normal.woff2"), b64("plus-jakarta-sans-latin-800-normal.woff2"),
               b64("jetbrains-mono-latin-400-normal.woff2")))


def svg(h, body, t, title):
    global FONTS
    FONTS = FONTS or font_css()
    css = (FONTS + f"text{{font-family:'PJS','Plus Jakarta Sans','Segoe UI',Helvetica,Arial,sans-serif;fill:{t['text']};font-weight:500}}"
           f".m{{font-family:'JBM','JetBrains Mono',ui-monospace,monospace;font-weight:400}}.mu{{fill:{t['muted']}}}.b{{font-weight:800}}")
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{h}" viewBox="0 0 {W} {h}" role="img" '
            f'aria-labelledby="t"><title id="t">{escape(title)}</title><style>{css}</style>'
            f'<rect x="0.5" y="0.5" width="{W-1}" height="{h-1}" rx="14" fill="{t["bg"]}" stroke="{t["line"]}"/>{body}</svg>')


def head(title, sub):
    return (f'<text x="32" y="44" font-size="17" class="b">{escape(title)}</text>'
            f'<text x="32" y="65" font-size="12" class="mu">{escape(sub)}</text>')


def fmt(n):
    return (f"{n/1000:.1f}k".replace(".0k", "k")) if n >= 10000 else f"{n:,}"


def needle_path(scale, ox, oy):
    """Official techSUIT needle: tilted 50 deg, long narrow eye."""
    def half(u):
        if u <= 76: return 4.5 * (1 - (1 - u / 76) ** 2.2) + 0.1
        if u <= 82: return 4.6
        return 4.6 * math.sqrt(max(0.0, 1 - ((u - 82) / 18) ** 2))
    us = [82 * i / 139 for i in range(140)] + [82 + 18 * math.sin(math.pi / 2 * i / 59) for i in range(60)]
    outline = [(u, half(u)) for u in us] + [(u, -half(u)) for u in reversed(us)]
    r, a, b = 3.05, 68.8 + 3.05, 88.6 - 3.05
    eye = [(b + r * math.cos(q), r * math.sin(q)) for q in [-math.pi / 2 + math.pi * i / 29 for i in range(30)]]
    eye += [(a + r * math.cos(q), r * math.sin(q)) for q in [math.pi / 2 + math.pi * i / 29 for i in range(30)]]
    ang = math.radians(50)
    tf = lambda p: (p[0] * math.cos(ang) - p[1] * math.sin(ang), -(p[0] * math.sin(ang) + p[1] * math.cos(ang)))
    O = [tf(p) for p in outline]; E = [tf(p) for p in eye]
    xs = [p[0] for p in O + E]; ys = [p[1] for p in O + E]
    mnx, mny = min(xs), min(ys)
    path = lambda pts: "M" + " L".join(f"{(x - mnx) * scale + ox:.2f},{(y - mny) * scale + oy:.2f}" for x, y in pts) + " Z"
    return f"{path(O)} {path(E)}", (max(xs) - mnx) * scale, (max(ys) - mny) * scale


def arc(cx, cy, r0, r1, a0, a1):
    def p(r, a): return cx + r * math.sin(a), cy - r * math.cos(a)
    large = 1 if a1 - a0 > math.pi else 0
    x0, y0 = p(r1, a0); x1, y1 = p(r1, a1); x2, y2 = p(r0, a1); x3, y3 = p(r0, a0)
    return (f"M{x0:.2f},{y0:.2f} A{r1},{r1} 0 {large} 1 {x1:.2f},{y1:.2f} L{x2:.2f},{y2:.2f} "
            f"A{r0},{r0} 0 {large} 0 {x3:.2f},{y3:.2f} Z")


def squarify(items, x, y, w, h):
    """Squarified treemap. items: (value, payload), sorted desc. Returns (x, y, w, h, payload)."""
    items = [i for i in items if i[0] > 0]
    total = sum(v for v, _ in items)
    out = []
    if not items: return out
    items = [(v * w * h / total, p) for v, p in items]

    def worst(row, side):
        s = sum(v for v, _ in row)
        return max(max(side * side * v / (s * s), (s * s) / (side * side * v)) for v, _ in row)

    def lay(row, x, y, w, h):
        s = sum(v for v, _ in row)
        if w >= h:
            cw = s / h; yy = y
            for v, p in row: out.append((x, yy, cw, v / cw, p)); yy += v / cw
            return x + cw, y, w - cw, h
        ch = s / w; xx = x
        for v, p in row: out.append((xx, y, v / ch, ch, p)); xx += v / ch
        return x, y + ch, w, h - ch

    row = []
    while items:
        side = min(w, h)
        if not row or worst(row + [items[0]], side) <= worst(row, side):
            row.append(items.pop(0))
        else:
            x, y, w, h = lay(row, x, y, w, h); row = []
    if row: lay(row, x, y, w, h)
    return out

# ============================================================ cards
def card_hero(s, t):
    H = 230
    d, nw, nh = needle_path(1.55, 34, 30)
    b = [f'<path d="{d}" fill="{t["needle"]}" fill-rule="evenodd"/>']
    x0 = 34 + nw + 22
    b.append(f'<line x1="{x0}" y1="44" x2="{x0}" y2="{30+nh-14}" stroke="{t["line"]}" stroke-width="1.5"/>')
    x1 = x0 + 22
    b.append(f'<text x="{x1}" y="84" font-size="40"><tspan fill="{t["mid"]}">tech</tspan><tspan class="b" fill="{t["word"]}">SUIT</tspan></text>')
    b.append(f'<text x="{x1+2}" y="110" class="m" font-size="12" fill="{t["mid"]}">{escape(CONFIG["tagline"])}</text>')
    b.append(f'<text x="{x1}" y="146" font-size="19" class="b">{escape(CONFIG["display_name"])}</text>')
    b.append(f'<text x="{x1}" y="170" font-size="13" class="mu">{escape(CONFIG["role"])}</text>')
    total = s["all_me"] + s["all_ai"]
    kp = [(fmt(total), "commits", "authored by me, all-time"), (str(s["prs_merged"]), "pull requests merged", f'of {s["prs"]} opened'),
          (str(s["active_days"]), "active days", "in the last 12 months"),
          (str(s["repos"]), "repositories", "I've committed to")]
    tx, ty, tw_, th = 548, 26, 152, 84
    for i, (v, lab, sub) in enumerate(kp):
        x = tx + (i % 2) * (tw_ + 12); y = ty + (i // 2) * (th + 12)
        b.append(f'<rect x="{x}" y="{y}" width="{tw_}" height="{th}" rx="10" fill="{t["card"]}" stroke="{t["line"]}"/>'
                 f'<rect x="{x}" y="{y+14}" width="3" height="22" rx="1.5" fill="{t["gold"]}"/>'
                 f'<text x="{x+16}" y="{y+34}" font-size="26" class="b">{v}</text>'
                 f'<text x="{x+16}" y="{y+55}" font-size="12">{lab}</text>'
                 f'<text x="{x+16}" y="{y+71}" font-size="10.5" class="mu">{sub}</text>')
    b.append(f'<text x="34" y="{H-20}" class="m mu" font-size="10">my own commits and PRs only · auto-generated {s["today"].isoformat()}</text>')
    return svg(H, "".join(b), t, f'{CONFIG["display_name"]}: {total} commits across {s["repos"]} repositories')


def card_focus(s, t):
    H = 372
    areas = sorted(s["areas"], key=lambda a: -a["commits"])
    total = sum(a["commits"] for a in areas) or 1
    b = [head("Where my commits go", "Focus areas sized by my commits · the line in each tile is my weekly commits over the last 6 months")]
    tiles = squarify([(a["commits"], (i, a)) for i, a in enumerate(areas)], 32, 82, W - 64, H - 82 - 70)
    # legend with every area, so small tiles still get a label
    lx = 32
    for i, a in enumerate(areas):
        fill = t["tiles"][i % len(t["tiles"])][0]
        lab = f'{a["title"]} {a["commits"]/total*100:.0f}%'.replace(" 0%", " <1%")
        sub = f'{a["repos"]} repo' + ("s" if a["repos"] != 1 else "")
        b.append(f'<rect x="{lx}" y="{H-46}" width="12" height="12" rx="3" fill="{fill}"/>'
                 f'<text x="{lx+18}" y="{H-36}" font-size="12">{escape(lab)}</text>'
                 f'<text x="{lx+18}" y="{H-20}" font-size="10.5" class="mu">{sub}</text>')
        lx += 30 + len(lab) * 6.9
    for x, y, w, h, (i, a) in tiles:
        g = 3
        x, y, w, h = x + g, y + g, w - 2 * g, h - 2 * g
        fill, fg = t["tiles"][i % len(t["tiles"])]
        b.append(f'<rect x="{x:.1f}" y="{y:.1f}" width="{w:.1f}" height="{h:.1f}" rx="10" fill="{fill}"/>')
        big = w > 220 and h > 120
        pct = f'{a["commits"]/total*100:.0f}%'
        if w > 56 and h > 40:
            b.append(f'<text x="{x+16:.1f}" y="{y+(38 if big else 28):.1f}" font-size="{30 if big else 20}" class="b" style="fill:{fg}">{pct}</text>')
        if w > 18 + len(a["title"]) * 7.6 and h > 56:
            b.append(f'<text x="{x+16:.1f}" y="{y+(62 if big else 48):.1f}" font-size="{14 if big else 12}" class="b" style="fill:{fg}">{escape(a["title"])}</text>')
        if big:
            b.append(f'<text x="{x+16:.1f}" y="{y+81:.1f}" font-size="11.5" style="fill:{fg};opacity:.8">{escape(a["blurb"])}</text>')
        if h > 80:
            meta = f'{a["repos"]} repos · {fmt(a["commits"])} commits' + (f' · {a["live"]} live' if a["live"] and w > 230 else "")
            if w > 24 + len(meta) * 6.2:
                b.append(f'<text x="{x+16:.1f}" y="{y+h-14:.1f}" font-size="11" style="fill:{fg};opacity:.8">{meta}</text>')
        if big and h > 160:
            wk = a["weeks"]; mx = max(wk) or 1
            sx0, sy0, sw, sh = x + 16, y + 98, w - 32, h - 98 - 34
            pts = [(sx0 + sw * k / (len(wk) - 1), sy0 + sh - sh * v / mx) for k, v in enumerate(wk)]
            b.append(f'<polyline points="{" ".join(f"{px:.1f},{py:.1f}" for px, py in pts)}" fill="none" '
                     f'stroke="{fg}" stroke-opacity=".75" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>')
    return svg(H, "".join(b), t, "Focus areas: " + ", ".join(f'{a["title"]} {a["commits"]/total*100:.0f}%' for a in areas))


def card_stack(s, t):
    """Simple version: the 4 most-used tools per layer as pills, no counts."""
    H = 236
    b = [head("Tech stack", f"What shows up most across the {s['repos']} repos I work in")]
    layers = [(l, [n.split(" · ")[0] for n, _ in r[:3]]) for l, r in s["stack"] if r]
    colw = (W - 64) / len(layers)
    for ci, (layer, items) in enumerate(layers):
        x = 32 + ci * colw
        b.append(f'<text x="{x}" y="100" font-size="11" class="m" fill="{t["gold"]}">{escape(layer.upper())}</text>')
        px, py = x, 114
        for nm in items:
            w = 22 + len(nm) * 7.2
            px = x
            b.append(f'<rect x="{px:.1f}" y="{py}" width="{w:.1f}" height="26" rx="13" fill="{t["card"]}" stroke="{t["line"]}"/>'
                     f'<text x="{px+w/2:.1f}" y="{py+17}" font-size="12.5" text-anchor="middle">{escape(nm)}</text>')
            py += 34
    return svg(H, "".join(b), t, "Tech stack: " + "; ".join(f"{l}: " + ", ".join(i) for l, i in layers))


def card_languages(s, t):
    H = 312
    langs = [l for l in s["languages"] if l[1] >= 0.005]
    top = langs[:7]
    other = 1 - sum(l[1] for l in top)
    rows = top + ([("Other", other, 0)] if other > 0.002 else [])
    cols = t["cat"]
    b = [head("Languages", "Repos I've committed to, each weighed the same by its code mix · 1 square = 1%")]
    cells, acc = [], 0.0
    for i, (k, v, n) in enumerate(rows):
        acc += v * 100
        while len(cells) < min(100, round(acc)):
            cells.append(i)
    while len(cells) < 100:
        cells.append(len(rows) - 1)
    c, g, x0, y0 = 18, 4, 32, 88
    for idx, ci in enumerate(cells):
        col, row = idx // 10, idx % 10
        b.append(f'<rect x="{x0+col*(c+g)}" y="{y0+row*(c+g)}" width="{c}" height="{c}" rx="4" fill="{cols[ci % len(cols)]}"/>')
    lx = x0 + 10 * (c + g) + 36
    for i, (k, v, n) in enumerate(rows):
        y = 104 + i * 25
        b.append(f'<rect x="{lx}" y="{y-10}" width="10" height="10" rx="3" fill="{cols[i % len(cols)]}"/>'
                 f'<text x="{lx+20}" y="{y}" font-size="13">{escape(k)}</text>'
                 f'<text x="{lx+160}" y="{y}" font-size="12.5" class="m" text-anchor="end">{v*100:.1f}%</text>')
        if n:
            b.append(f'<text x="{lx+174}" y="{y}" font-size="11" class="mu">in {n} repo{"s" if n != 1 else ""}</text>')
    merged, opened = s["prs_merged"], s["prs_open"]
    closed = max(0, s["prs"] - merged - opened)
    tot = s["prs"] or 1
    cx, cy, r1, r0 = W - 118, 176, 72, 50
    b.append(f'<text x="{cx}" y="92" font-size="12" class="b" text-anchor="middle">My pull requests</text>')
    a0 = 0.0
    for val, col in ((merged, t["gold"]), (opened, t["mid"]), (closed, t["track"])):
        if val:
            a1 = a0 + 2 * math.pi * val / tot
            b.append(f'<path d="{arc(cx, cy, r0, r1, a0, a1 - 1e-6)}" fill="{col}"/>')
            a0 = a1
    b.append(f'<text x="{cx}" y="{cy+4}" font-size="22" class="b" text-anchor="middle">{merged/tot*100:.0f}%</text>'
             f'<text x="{cx}" y="{cy+21}" font-size="10.5" class="mu" text-anchor="middle">merged</text>')
    lx0 = cx - 96
    for lab, col in ((f"merged {merged}", t["gold"]), (f"open {opened}", t["mid"]), (f"closed {closed}", t["track"])):
        b.append(f'<rect x="{lx0}" y="{cy+92}" width="9" height="9" rx="2" fill="{col}"/>'
                 f'<text x="{lx0+13}" y="{cy+100}" font-size="10.5" class="mu">{lab}</text>')
        lx0 += 22 + len(lab) * 5.6
    return svg(H, "".join(b), t, "Languages: " + ", ".join(f"{k} {v*100:.0f}%" for k, v, _ in rows))


def card_activity(s, t):
    H = 300
    cell, gap = 12, 3
    cal = s["cal"]
    vals = sorted(v for _, v in cal if v)
    q = [vals[int(len(vals) * p)] for p in (.25, .5, .75)] if vals else [1, 2, 3]
    lvl = lambda v: 0 if not v else 1 + sum(v > x for x in q)
    b = [head("Contribution activity", f'{fmt(s["year_total"])} of my commits in the last 12 months, private repos included')]
    gx, gy = 62, 100
    seen = set()
    for i, (d, v) in enumerate(cal):
        x = gx + (i // 7) * (cell + gap); y = gy + (i % 7) * (cell + gap)
        b.append(f'<rect x="{x}" y="{y}" width="{cell}" height="{cell}" rx="2.5" fill="{t["heat"][lvl(v)]}"><title>{d.isoformat()}: {v} commits</title></rect>')
        if d.day <= 7 and i % 7 == 0 and (d.year, d.month) not in seen:
            seen.add((d.year, d.month))
            b.append(f'<text x="{x}" y="{gy-8}" font-size="10" class="mu">{d.strftime("%b")}</text>')
    for wd, lab in ((1, "Mon"), (3, "Wed"), (5, "Fri")):
        b.append(f'<text x="{gx-8}" y="{gy+wd*(cell+gap)+10}" font-size="10" class="mu" text-anchor="end">{lab}</text>')
    ly = gy + 7 * (cell + gap) + 12
    lx = W - 32 - 5 * (cell + gap) - 34
    b.append(f'<text x="{lx-6}" y="{ly+10}" font-size="10" class="mu" text-anchor="end">less</text>')
    for i in range(5):
        b.append(f'<rect x="{lx+i*(cell+gap)}" y="{ly}" width="{cell}" height="{cell}" rx="2.5" fill="{t["heat"][i]}"/>')
    b.append(f'<text x="{lx+5*(cell+gap)+4}" y="{ly+10}" font-size="10" class="mu">more</text>')
    bd = s["busiest"]
    stats = [(f'{s["active_days"]}', "active days"), (f'{s["longest"]} days', "longest streak"),
             (f'{s["prs_year"]}', "PRs opened · last 12 months"),
             (f'{bd[1]}' if bd else "0", "busiest day" + (f' · {bd[0].strftime("%b %d")}' if bd else ""))]
    sw = (W - 64) / 4
    for i, (v, lab) in enumerate(stats):
        x = 32 + i * sw
        b.append(f'<rect x="{x}" y="{H-64}" width="3" height="36" rx="1.5" fill="{t["gold"]}"/>'
                 f'<text x="{x+14}" y="{H-42}" font-size="20" class="b">{v}</text>'
                 f'<text x="{x+14}" y="{H-25}" font-size="11" class="mu">{escape(lab)}</text>')
    return svg(H, "".join(b), t, f'Contribution activity: {s["year_total"]} commits in the last 12 months')


def card_rhythm(s, t):
    H = 320
    b = [head("When I build", "Commits by weekday and hour (Israel time), and volume per month over the last 12 months")]
    p = s["punch"]
    mx = max(p.values()) if p else 1
    days = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    gx, gy, cw, chh = 66, 104, 20, 26
    for h in range(0, 24, 3):
        b.append(f'<text x="{gx+h*cw}" y="{gy-16}" font-size="10" class="m mu" text-anchor="middle">{h:02d}</text>')
    for di in range(7):
        y = gy + di * chh
        b.append(f'<text x="{gx-20}" y="{y+4}" font-size="10.5" class="mu" text-anchor="end">{days[di]}</text>')
        for h in range(24):
            v = p.get(f"{di}-{h}", 0)
            r = 1.6 if not v else 2.4 + 8.4 * math.sqrt(v / mx)
            fill = t["track"] if not v else (t["gold"] if v >= mx * 0.55 else t["mid"])
            b.append(f'<circle cx="{gx+h*cw}" cy="{y}" r="{r:.2f}" fill="{fill}"><title>{days[di]} {h:02d}:00 · {v} commits</title></circle>')
    top = max(p.items(), key=lambda kv: kv[1])[0].split("-") if p else ["0", "0"]
    b.append(f'<text x="{gx-20}" y="{H-24}" font-size="11" class="mu">peak slot: {days[int(top[0])]} around {int(top[1]):02d}:00 · gold = busiest hours</text>')
    bx, by, bh = 600, 96, 150
    mxm = max(m + a for _, m, a in s["months"]) or 1
    bw = (W - 32 - bx) / 12
    b.append(f'<line x1="{bx-8}" y1="{by-12}" x2="{bx-8}" y2="{by+bh+20}" stroke="{t["line"]}"/>')
    peak = max(s["months"], key=lambda m: m[1] + m[2])
    for i, (d0, m, a) in enumerate(s["months"]):
        x = bx + i * bw + 3; hh = max(2, bh * (m + a) / mxm)
        col = t["gold"] if d0 == peak[0] else t["mid"]
        b.append(f'<rect x="{x:.1f}" y="{by+bh-hh:.1f}" width="{bw-6:.1f}" height="{hh:.1f}" rx="2.5" fill="{col}"><title>{d0.strftime("%b %Y")}: {m+a} commits</title></rect>')
        b.append(f'<text x="{x+(bw-6)/2:.1f}" y="{by+bh+16}" font-size="9" class="mu" text-anchor="middle">{d0.strftime("%b")[0]}</text>')
    b.append(f'<text x="{bx}" y="{H-24}" font-size="11" class="mu">peak month: {peak[0].strftime("%b %Y")} · {fmt(peak[1]+peak[2])}</text>')
    return svg(H, "".join(b), t, "Coding rhythm: commits by weekday and hour, and per month")


CARDS = (("hero", card_hero), ("focus", card_focus), ("stack", card_stack),
         ("languages", card_languages), ("activity", card_activity))


def render(d):
    s = compute(d)
    os.makedirs(ASSETS, exist_ok=True)
    for f in os.listdir(ASSETS):
        if f.endswith(".svg"):
            os.remove(os.path.join(ASSETS, f))
    for theme, t in THEMES.items():
        for name, fn in CARDS:
            open(os.path.join(ASSETS, f"{name}-{theme}.svg"), "w").write(fn(s, t))
    print(f"rendered {len(CARDS) * len(THEMES)} cards", file=sys.stderr)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--repos", help="file with owner/name per line (default: every repo the token can read)")
    p.add_argument("--data", default=os.path.join(tempfile.gettempdir(), "profile-stats.json"))
    p.add_argument("--workdir", default=os.path.join(tempfile.gettempdir(), "profile-clones"))
    p.add_argument("--render-only", action="store_true")
    a = p.parse_args()
    token = os.environ.get("PROFILE_STATS_TOKEN")
    if not a.render_only:
        repos = [l.strip() for l in open(a.repos) if l.strip()] if a.repos else list_repos(token)
        os.makedirs(a.workdir, exist_ok=True)
        json.dump(collect(repos, token, a.workdir), open(a.data, "w"))
    render(json.load(open(a.data)))


if __name__ == "__main__":
    main()
