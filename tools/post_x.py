#!/usr/bin/env python3
"""Post newly published insights and case studies to X.

Usage:
  python3 tools/post_x.py                 # posts files added in HEAD~1..HEAD
  python3 tools/post_x.py --since <sha>   # posts files added since <sha>
  python3 tools/post_x.py --slug <slug>   # posts one insight or case study
  add --dry-run to print the posts without sending them

Credentials come from the environment (GitHub repository secrets):
  X_API_KEY, X_API_SECRET, X_ACCESS_TOKEN, X_ACCESS_SECRET
A post is skipped if its meta has "x": false.
"""
import base64, hashlib, hmac, json, os, re, secrets, subprocess, sys, time, urllib.parse, urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SITE = "https://asksumanta.com"
API = "https://api.x.com/2/tweets"
URL_LEN = 23  # X counts every link as 23 characters
HASHTAGS = {"ai": "#AI", "llm": "#LLM", "agents": "#AIAgents", "mcp": "#MCP", "rag": "#RAG", "private-ai": "#PrivateAI",
            "platform": "#PlatformEngineering", "kubernetes": "#Kubernetes", "cloud": "#CloudComputing", "terraform": "#Terraform",
            "observability": "#Observability", "opentelemetry": "#OpenTelemetry", "security": "#CyberSecurity",
            "governance": "#AIGovernance", "regulation": "#Regulation", "eu-ai-act": "#EUAIAct", "data": "#DataEngineering",
            "streaming": "#DataStreaming", "analytics": "#Analytics", "mongodb": "#MongoDB", "architecture": "#SoftwareArchitecture",
            "healthcare": "#HealthTech", "fhir": "#FHIR", "omop": "#OMOP", "ontology": "#Ontology",
            "knowledge-graph": "#KnowledgeGraph", "finops": "#FinOps", "fintech": "#Fintech", "leadership": "#TechLeadership",
            "strategy": "#TechStrategy", "fractional-cto": "#FractionalCTO", "ecommerce": "#Ecommerce"}
GENERIC = {"ai", "platform", "architecture", "data", "cloud", "security", "governance", "leadership", "strategy"}


def meta(path):
    m = re.match(r"\s*<!--\s*(\{.*?\})\s*-->", path.read_text(), re.S)
    return json.loads(m.group(1))


def url_for(path):
    section = "insights" if path.parent.name == "insights" else "case-studies"
    return f"{SITE}/{section}/{path.stem}/"


def compose(path):
    m = meta(path)
    if m.get("x") is False:
        return None
    head = m.get("h1") or m["title"]
    if path.stem.startswith("tech-news-"):
        head = "\U0001F4F0 " + head
    elif path.parent.name == "case-studies":
        head = "\U0001F6E0\ufe0f " + (head if head.lower().startswith("case study") else "Case study: " + head)
    else:
        head = "\U0001F4A1 " + head
    tags = [t for t in m.get("tags", []) if t in HASHTAGS]
    tags = sorted(tags, key=lambda t: (t in GENERIC, tags.index(t)))
    picked = [HASHTAGS[t] for t in tags]
    if path.stem.startswith("tech-news-"):
        picked = ["#TechNews"] + picked
    tags = " ".join(list(dict.fromkeys(picked))[:3])
    desc = m.get("description", "")
    fixed = len(head) + 2 + 2 + URL_LEN + (1 + len(tags) if tags else 0)  # +2: emoji counts double on X
    room = 280 - fixed - 2
    if room < 40:
        desc = ""
    elif len(desc) > room:
        desc = desc[:room - 1].rsplit(" ", 1)[0].rstrip(",;:.") + "\u2026"
    parts = [head] + ([desc] if desc else []) + [url_for(path) + (" " + tags if tags else "")]
    return "\n\n".join(parts)



# Official accounts of projects and organisations an article may be built on, keyed by citation domain.
# Handles are confirmed against the X API before use (see xpost.py), and at most one is mentioned per post.
SOURCE_HANDLES = {"kubernetes.io": "kubernetesio", "opentelemetry.io": "opentelemetry", "platform.claude.com": "AnthropicAI",
                  "docs.anthropic.com": "AnthropicAI", "www.anthropic.com": "AnthropicAI", "cncf.io": "CloudNativeFdn",
                  "www.cncf.io": "CloudNativeFdn", "iceberg.apache.org": "ApacheIceberg", "hl7.org": "HL7", "www.hl7.org": "HL7",
                  "build.fhir.org": "HL7", "ohdsi.org": "OHDSIorg", "www.ohdsi.org": "OHDSIorg", "www.nist.gov": "NIST",
                  "nvlpubs.nist.gov": "NIST", "www.cisa.gov": "CISAgov", "openai.com": "OpenAI", "mongodb.com": "MongoDB",
                  "www.mongodb.com": "MongoDB", "github.blog": "github", "docs.github.com": "github"}


def source_candidates(path):
    """Handles for the article's cited sources, most-cited first."""
    m = meta(path)
    body = path.read_text()
    counts = {}
    for i, c in enumerate(m.get("citations", []), 1):
        host = urllib.parse.urlparse(c["url"]).netloc.lower()
        h = SOURCE_HANDLES.get(host)
        if h:
            counts[h] = counts.get(h, 0) + body.count(f'href="#ref-{i}"')
    return [h for h, n in sorted(counts.items(), key=lambda kv: -kv[1]) if n]


def _weight(s):
    # X counts most emoji and symbols as two characters; links are counted separately.
    return sum(2 if ord(ch) > 0x2000 and ch != "\u2026" else 1 for ch in s)


def compose_thread(path, mention=None):
    """Main post (hook, key point, mention, two hashtags) and a reply carrying the link."""
    m = meta(path)
    if m.get("x") is False:
        return None
    head = m.get("h1") or m["title"]
    if path.stem.startswith("tech-news-"):
        head = "\U0001F4F0 " + head
    elif path.parent.name == "case-studies":
        head = "\U0001F6E0\ufe0f " + (head if head.lower().startswith("case study") else "Case study: " + head)
    else:
        head = "\U0001F4A1 " + head
    tags = [t for t in m.get("tags", []) if t in HASHTAGS]
    tags = sorted(tags, key=lambda t: (t in GENERIC, tags.index(t)))
    picked = [HASHTAGS[t] for t in tags]
    if path.stem.startswith("tech-news-"):
        picked = ["#TechNews"] + picked
    tags = " ".join(list(dict.fromkeys(picked))[:2])
    src = f"Sources include @{mention}." if mention else ""
    if mention and path.stem.startswith("tech-news-"):
        src = ""
    desc = m.get("description", "")
    fixed = _weight(head) + 2 + (2 + len(src) if src else 0) + (2 + len(tags) if tags else 0)
    room = 280 - fixed - 2
    if len(desc) > room:
        desc = desc[:room - 1].rsplit(" ", 1)[0].rstrip(",;:.") + "\u2026"
    main = "\n\n".join(p for p in [head, desc, src, tags] if p)
    reply = "Read the full " + ("case study" if path.parent.name == "case-studies" else "brief" if path.stem.startswith("tech-news-") else "article") + ", with diagrams and sources \U0001F447\n" + url_for(path)
    return main, reply

def _pct(s):
    return urllib.parse.quote(str(s), safe="~-._")


def oauth_header(method, url, params, ck, cs, tk, ts, nonce=None, stamp=None):
    oauth = {"oauth_consumer_key": ck, "oauth_nonce": nonce or secrets.token_hex(16), "oauth_signature_method": "HMAC-SHA1",
             "oauth_timestamp": str(stamp or int(time.time())), "oauth_token": tk, "oauth_version": "1.0"}
    allp = {**params, **oauth}
    pstr = "&".join(f"{k}={v}" for k, v in sorted((_pct(k), _pct(v)) for k, v in allp.items()))
    base = "&".join([method.upper(), _pct(url), _pct(pstr)])
    key = f"{_pct(cs)}&{_pct(ts)}"
    oauth["oauth_signature"] = base64.b64encode(hmac.new(key.encode(), base.encode(), hashlib.sha1).digest()).decode()
    return "OAuth " + ", ".join(f'{_pct(k)}="{_pct(v)}"' for k, v in sorted(oauth.items()))


def post(text):
    env = [os.environ.get(k, "") for k in ("X_API_KEY", "X_API_SECRET", "X_ACCESS_TOKEN", "X_ACCESS_SECRET")]
    if not all(env):
        raise SystemExit("X credentials are not set; skipping.")
    req = urllib.request.Request(API, data=json.dumps({"text": text}).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "Authorization": oauth_header("POST", API, {}, *env)})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)["data"]["id"]
    except urllib.error.HTTPError as err:
        raise SystemExit(f"X API error {err.code}: {err.read().decode()[:500]}")


def wait_live(url, minutes=10):
    for _ in range(minutes * 4):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "site-poster"}), timeout=15) as r:
                if r.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(15)
    return False


def added_since(rev):
    out = subprocess.run(["git", "diff", "--name-only", "--diff-filter=A", rev, "HEAD", "--", "src/insights/*.part",
                          "src/case-studies/*.part"], cwd=ROOT, capture_output=True, text=True, check=True).stdout
    return [ROOT / p for p in out.split()]


def main(argv):
    dry = "--dry-run" in argv
    if "--slug" in argv:
        s = argv[argv.index("--slug") + 1]
        files = [p for p in (ROOT / "src/insights" / f"{s}.part", ROOT / "src/case-studies" / f"{s}.part") if p.exists()]
    else:
        files = added_since(argv[argv.index("--since") + 1] if "--since" in argv else "HEAD~1")
    if not files:
        print("Nothing new to post.")
    for p in files:
        text = compose(p)
        if not text:
            print(f"Skipped {p.stem} (x: false)")
            continue
        print(f"--- {p.stem} ---\n{text}\n")
        if dry:
            continue
        if not wait_live(url_for(p)):
            raise SystemExit(f"{url_for(p)} is not live yet; not posting.")
        print("Posted:", f"https://x.com/i/web/status/{post(text)}")


if __name__ == "__main__":
    main(sys.argv[1:])
