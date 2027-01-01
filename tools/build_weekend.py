#!/usr/bin/env python3
"""Build https://madtonight.com/this-weekend/ from the public Buttondown RSS feed
and today's local issue draft.

Spec: Marketing Lead, promo/growth-feature-proposal-2026-12-16.md, section 3.
Published issues come from the RSS feed. If today's (America/Chicago)
/workspace/madtonight/YYYY-MM-DD.md exists and the RSS feed doesn't have today's
issue yet, that draft is merged as today's 3:00 PM CT issue. RSS wins when both
exist. Only the exact dated file is read; -notes.md and -checklist.md are ignored.
Nothing is written by hand.

Usage:
  python3 tools/build_weekend.py                      # fetch live feed, write this-weekend/index.html
  python3 tools/build_weekend.py --feed saved.xml --now 2026-12-10T16:00 --out /tmp/x.html
  python3 tools/build_weekend.py --local-dir /tmp/issues --now 2027-01-02T09:30 --out /tmp/x.html
  python3 tools/build_weekend.py --no-local           # RSS only
  --now is Central Time (America/Chicago), for testing against saved feeds.

Fails safely: on any parse problem or failed safety check it exits non-zero and
leaves the existing page untouched.
"""
import argparse, datetime as dt, html, os, re, sys, tempfile, urllib.request
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from xml.etree import ElementTree as ET
from zoneinfo import ZoneInfo

CT = ZoneInfo("America/Chicago")
FEED = "https://buttondown.com/madtonight/rss"
DEFAULT_LOCAL_DIR = "/workspace/madtonight"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_OUT = os.path.join(ROOT, "this-weekend", "index.html")

DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
DAYFULL = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
MON = {m: i + 1 for i, m in enumerate(["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"])}
MONFULL = ["January", "February", "March", "April", "May", "June", "July", "August",
           "September", "October", "November", "December"]
DAYRE = r"(Mon|Tue|Wed|Thu|Fri|Sat|Sun)"
MONRE = r"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)"
# "Fri Dec 18" / "Fri–Sat Dec 18–19" / "Thu Dec 31–Sat Jan 2"
DATE_PAT = re.compile(DAYRE + r"(?:\s*[–-]\s*" + DAYRE + r")?\.?,?\s+" + MONRE + r"\.?\s+(\d{1,2})"
                      r"(?:\s*[–-]\s*(?:" + DAYRE + r"\.?,?\s+)?(?:" + MONRE + r"\.?\s+)?(\d{1,2}))?")

VOID = {"br", "img", "hr", "input", "meta", "link"}


class Node:
    def __init__(self, tag, attrs=None):
        self.tag, self.attrs, self.children = tag, dict(attrs or []), []

    def text(self):
        return "".join(c if isinstance(c, str) else c.text() for c in self.children)

    def html(self):
        out = []
        for c in self.children:
            if isinstance(c, str):
                out.append(html.escape(c, quote=False))
            else:
                a = "".join(' %s="%s"' % (k, html.escape(v or "", quote=True)) for k, v in c.attrs.items())
                if c.tag in VOID:
                    out.append("<%s%s>" % (c.tag, a))
                else:
                    out.append("<%s%s>%s</%s>" % (c.tag, a, c.html(), c.tag))
        return "".join(out)

    def find_all(self, tag):
        res = []
        for c in self.children:
            if not isinstance(c, str):
                if c.tag == tag:
                    res.append(c)
                res.extend(c.find_all(tag))
        return res


class Tree(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = Node("#root")
        self.stack = [self.root]

    def handle_starttag(self, tag, attrs):
        n = Node(tag, attrs)
        self.stack[-1].children.append(n)
        if tag not in VOID:
            self.stack.append(n)

    def handle_startendtag(self, tag, attrs):
        self.stack[-1].children.append(Node(tag, attrs))

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                return

    def handle_data(self, data):
        self.stack[-1].children.append(data)


def parse_fragment(s):
    t = Tree()
    t.feed(s)
    t.close()
    return t.root


def strip_links(node):
    """Drop utm_* params (Buttondown adds them) and unwrap referral_code links."""
    new = []
    for c in node.children:
        if isinstance(c, str):
            new.append(c)
            continue
        strip_links(c)
        if c.tag == "a":
            href = c.attrs.get("href", "")
            if "referral_code" in href or "{{" in href or not href.startswith("https://"):
                new.extend(c.children)
                continue
            if "?" in href:
                base, q = href.split("?", 1)
                frag = ""
                if "#" in q:
                    q, frag = q.split("#", 1)
                    frag = "#" + frag
                keep = [p for p in q.replace("&amp;", "&").split("&") if p and not p.lower().startswith("utm_")]
                c.attrs["href"] = base + ("?" + "&".join(keep) if keep else "") + frag
            c.attrs.pop("target", None)
        new.append(c)
    node.children = new


HOOK = re.compile(r"\s*<em>\s*(?:Bring a friend|Come solo)\s*:\s*</em>.*?(?=\s*<a\b|\s*$)", re.S)


def clean_listing(node, drop_hooks):
    strip_links(node)
    h = node.html().strip()
    if drop_hooks:
        h = HOOK.sub("", h)
    h = re.sub(r"\s{2,}", " ", h)
    h = re.sub(r"\s+([.,;])", r"\1", h)
    return h.strip()


def plain(h):
    return html.unescape(re.sub(r"<[^>]+>", "", h))


def blocked(h):
    t = plain(h)
    return ("Vitense" in t) or ("{{" in h) or ("referral_code" in h)


class Issue:
    def __init__(self, title, link, pub, body):
        self.title, self.link, self.pub = title, link, pub
        self.local = False
        self.advance = False
        self.date = pub.astimezone(CT).date()
        self.root = parse_fragment(body)
        self.sections = {}  # heading -> [nodes]
        cur = None
        for c in self.root.children:
            if not isinstance(c, str) and c.tag == "h2":
                cur = c.text().strip()
                self.sections[cur] = []
            elif cur is not None:
                self.sections[cur].append(c)


def load_feed(path_or_none):
    if path_or_none:
        data = open(path_or_none, "rb").read()
    else:
        req = urllib.request.Request(FEED, headers={"User-Agent": "MadTonight-weekend-build"})
        data = urllib.request.urlopen(req, timeout=30).read()
    root = ET.fromstring(data)
    issues = []
    for it in root.iter("item"):
        pub = parsedate_to_datetime(it.findtext("pubDate"))
        issues.append(Issue(it.findtext("title") or "", it.findtext("link") or "", pub, it.findtext("description") or ""))
    issues.sort(key=lambda i: i.pub)
    return issues


try:
    import markdown as _markdown
except ImportError:
    _markdown = None


def md_inline(s):
    def emph(t):
        t = html.escape(t, quote=False)
        t = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", t)
        t = re.sub(r"(?<!\w)__(.+?)__(?!\w)", r"<strong>\1</strong>", t)
        t = re.sub(r"\*(?!\s)(.+?)(?<!\s)\*", r"<em>\1</em>", t)
        t = re.sub(r"(?<!\w)_(?!\s)(.+?)(?<!\s)_(?!\w)", r"<em>\1</em>", t)
        return t

    link = re.compile(r"\[([^\]]+)\]\(((?:[^()\s]|\([^()\s]*\))+)\)")
    out, pos = [], 0
    for m in link.finditer(s):
        out.append(emph(s[pos:m.start()]))
        out.append('<a href="%s">%s</a>' % (html.escape(html.unescape(m.group(2)), quote=True), emph(m.group(1))))
        pos = m.end()
    out.append(emph(s[pos:]))
    return "".join(out)


def small_markdown(text):
    """Convert the newsletter's Markdown to HTML when the markdown package is absent."""
    out, para, items = [], [], []

    def flush_para():
        if para:
            out.append("<p>" + md_inline(" ".join(para)) + "</p>")
            para.clear()

    def flush_list():
        if items:
            out.append("<ul>\n" + "\n".join("<li>" + md_inline(x) + "</li>" for x in items) + "\n</ul>")
            items.clear()

    for raw in text.splitlines():
        s = raw.strip()
        h = re.match(r"^(#{1,6})\s+(.+?)(?:\s+#+)?$", s)
        li = re.match(r"^[-*+]\s+(.*)$", s)
        if not s:
            flush_para()
        elif h:
            flush_para()
            flush_list()
            level = len(h.group(1))
            out.append("<h%d>%s</h%d>" % (level, md_inline(h.group(2)), level))
        elif li:
            flush_para()
            items.append(li.group(1))
        elif items and raw[:1].isspace():
            items[-1] += " " + s
        elif re.fullmatch(r"(?:-{3,}|\*{3,}|_{3,})", s):
            flush_para()
            flush_list()
            out.append("<hr>")
        else:
            flush_list()
            para.append(s)
    flush_para()
    flush_list()
    return "\n".join(out)


def load_local_issue(local_dir, day):
    """Read only the issue named YYYY-MM-DD.md, never its notes or checklist."""
    if not local_dir:
        return None
    path = os.path.join(local_dir, day.isoformat() + ".md")
    if not os.path.isfile(path):
        return None
    with open(path, encoding="utf-8-sig") as f:
        text = f.read()
    if text.startswith("---\n"):
        end = text.find("\n---", 4)
        if end != -1:
            text = text[end + 4:].lstrip("\n")
    text = re.sub(r"<!--.*?-->", "", text, flags=re.S)
    title = "MadTonight — %s" % day.isoformat()
    body_lines = []
    for line in text.splitlines():
        subject = re.match(r"^(?:\*\*Subject:\*\*|\*\*Subject\*\*:|Subject:)\s*(.*?)\s*$", line)
        if subject:
            title = subject.group(1)
            continue
        if re.match(r"^(?:\*\*Preview text:\*\*|\*\*Preview text\*\*:|Preview text:)", line):
            continue
        body_lines.append(line)
    body = "\n".join(body_lines)
    if _markdown is not None:
        body_html = _markdown.markdown(body)
    else:
        body_html = small_markdown(body)
    pub = dt.datetime(day.year, day.month, day.day, 15, 0, tzinfo=CT)
    issue = Issue(title, "", pub, body_html)
    issue.local = True
    issue.advance = True
    tonight_block(issue)  # fail safely on an incomplete or mismatched draft
    return issue


def section(issue, prefix):
    for h, nodes in issue.sections.items():
        if h.startswith(prefix):
            return h, nodes
    return None, []


def tonight_block(issue):
    """Rule 1: the issue's Tonight list exactly as published, plus its 'Also tonight:' line."""
    h, nodes = section(issue, "Tonight")
    if h is None:
        raise ValueError("no Tonight section in issue %s" % issue.date)
    m = re.search(MONRE + r"\.?\s+(\d{1,2})", h)
    if m:  # sanity: heading date should be the send date
        hd = (MON[m.group(1)], int(m.group(2)))
        if hd != (issue.date.month, issue.date.day):
            raise ValueError("Tonight heading %r does not match send date %s" % (h, issue.date))
    lis, also = [], None
    for n in nodes:
        if isinstance(n, str):
            continue
        if n.tag == "ul":
            lis += [li for li in n.children if not isinstance(li, str) and li.tag == "li"]
        elif n.tag == "p" and re.match(r"\s*Also (tonight|today)\s*:", n.text()):
            also = n
    items = []
    for li in lis:
        x = clean_listing(li, drop_hooks=True)
        if x and not blocked(x):
            items.append(x)
    also_html = None
    if also is not None:
        a = clean_listing(also, drop_hooks=True)
        if a and "Vitense" not in plain(a) and "{{" not in a:
            also_html = a
    return items, also_html


def year_for(month, ref):
    y = ref.year
    if month < ref.month - 6:
        y += 1
    elif month > ref.month + 6:
        y -= 1
    return y


def dates_named(text, ref):
    """Dates a bullet names, as a set of datetime.date. Handles ranges like 'Fri–Sat Dec 18–19'."""
    out = set()
    for m in DATE_PAT.finditer(text):
        mon1, d1, d2 = MON[m.group(3)], int(m.group(4)), m.group(7)
        start = dt.date(year_for(mon1, ref), mon1, d1)
        end = start
        if d2:
            mon2 = MON[m.group(6)] if m.group(6) else mon1
            try:
                end = dt.date(year_for(mon2, ref), mon2, int(d2))
            except ValueError:
                end = start
        if end < start or (end - start).days > 14:
            end = start
        d = start
        while d <= end:
            out.add(d)
            d += dt.timedelta(days=1)
    return out


def dedupe_key(h):
    """Same event = same Source URL (titles get reworded between issues); fall back to the title."""
    m = re.search(r'href="([^"]+)"[^>]*>\s*Source', h)
    if m:
        return "url:" + m.group(1).split("#")[0].rstrip("/").lower()
    return "title:" + norm_title(h)


def norm_title(h):
    m = re.search(r"<strong>(.*?)</strong>", h, re.S)
    t = plain(m.group(1) if m else h.split(",")[0])
    return re.sub(r"[^a-z0-9]+", " ", t.lower()).strip()


def preview_picks(issues, day, now):
    """Rule 2: bullets from This Week / This Month lists of issues published in the past 7 days."""
    window = [i for i in issues if (now - dt.timedelta(days=7) <= i.pub <= now)
              or (i.advance and i.date == now.astimezone(CT).date())]
    picks = {}  # key -> (html, issue) ; later issues overwrite earlier ones
    order = []
    by_title, alias = {}, {}
    for iss in window:  # oldest first
        for prefix in ("This Week", "This Month"):
            _, nodes = section(iss, prefix)
            for n in nodes:
                if isinstance(n, str) or n.tag != "ul":
                    continue  # skips the "Also:" / "Also on the radar:" lines
                for li in n.children:
                    if isinstance(li, str) or li.tag != "li":
                        continue
                    if day not in dates_named(li.text(), iss.date):
                        continue
                    x = clean_listing(li, drop_hooks=True)
                    if not x or blocked(x):
                        continue
                    k = dedupe_key(x)
                    # Same title on the same day from an earlier issue is the same event,
                    # even when the Source URL changed (e.g. calendar page vs event page).
                    t = norm_title(x)
                    prev = by_title.get(t)
                    if prev and prev != k and picks[prev][1] is not iss:
                        alias[k] = prev
                        k = prev
                    k = alias.get(k, k)
                    if k not in picks:
                        order.append(k)
                    picks[k] = (x, iss)
                    by_title[t] = k
    return [picks[k] for k in order]


def weekend_for(now):
    wd = now.weekday()  # Mon=0
    if wd <= 3:
        fri = now.date() + dt.timedelta(days=4 - wd)
    else:
        fri = now.date() - dt.timedelta(days=wd - 4)
    return [fri, fri + dt.timedelta(days=1), fri + dt.timedelta(days=2)]


def fmt_md(d):
    return "%s %d" % (MONFULL[d.month - 1][:3], d.day)


def li_html(h, src_date, indent="      "):
    return '%s<li data-src-date="%s">%s</li>' % (indent, src_date.isoformat(), h)


PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Things to do in Madison this weekend · MadTonight</title>
<meta name="description" content="What's on in Madison this Friday, Saturday and Sunday: shows, dancing, games and free nights, with times, places and prices. From the free daily MadTonight email.">
<link rel="canonical" href="https://madtonight.com/this-weekend/">
<meta property="og:title" content="This weekend in Madison · MadTonight">
<meta property="og:description" content="What's on in Madison this Friday, Saturday and Sunday: shows, dancing, games and free nights, with times, places and prices. From the free daily MadTonight email.">
<meta property="og:url" content="https://madtonight.com/this-weekend/">
<meta property="og:type" content="website">
<meta property="og:site_name" content="MadTonight">
<meta name="twitter:card" content="summary">
<meta name="twitter:title" content="This weekend in Madison · MadTonight">
<meta name="twitter:description" content="What's on in Madison this Friday, Saturday and Sunday: shows, dancing, games and free nights, with times, places and prices. From the free daily MadTonight email.">
<style>
*{box-sizing:border-box}body{margin:0;font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;line-height:1.55;color:#1b1b1f;background:#fffaf3}
main,footer{max-width:40rem;margin:0 auto;padding:1.25rem}
h1{font-size:1.9rem;line-height:1.2;margin:1.5rem 0 .5rem}h2{font-size:1.25rem;margin-top:2rem}
.sub{font-size:1.1rem}.brand{font-weight:800;color:#c5050c;text-decoration:none;letter-spacing:.02em}
.dates{font-weight:700;margin:.25rem 0 .75rem}.updated{font-size:.875rem;color:#555;margin:.25rem 0}
ul{padding-left:1.2rem}li{margin:.5rem 0}
.day.past h2{color:#555}.also{margin:.5rem 0}
form{background:#fff;border:2px solid #1b1b1f;border-radius:12px;padding:1rem;margin:1.5rem 0}
label{display:block;font-weight:600;margin-bottom:.35rem}
input[type=email]{width:100%;font-size:1rem;padding:.75rem;border:1px solid #888;border-radius:8px}
button{width:100%;margin-top:.75rem;font-size:1.05rem;font-weight:700;padding:.8rem;border:0;border-radius:8px;background:#c5050c;color:#fff;cursor:pointer}
button:focus,input:focus{outline:3px solid #f4b400;outline-offset:2px}
.small{font-size:.875rem;color:#555}
footer{border-top:1px solid #ddd;font-size:.875rem;color:#555;padding-bottom:2rem}footer a,main a{color:#c5050c}
li a{word-break:break-word}
@media(min-width:40rem){h1{font-size:2.5rem}button{width:auto;padding:.8rem 1.5rem}}
</style>
</head>
<body>
<main>
  <a class="brand" href="/">MadTonight</a>
  <h1>This weekend in Madison</h1>
  <p class="dates">@@DATELINE@@</p>
  <p class="sub">Friday, Saturday and Sunday around Madison, gathered from the free daily MadTonight email. Every pick here comes from a MadTonight issue, including today's 3 PM one, and was checked that day; tap Source before you go. Find your people and your night, in person.</p>
  <p class="updated">@@UPDATED@@</p>

  <div id="weekend">
@@DAYS@@
  </div>
  <p id="wk-empty" hidden>New picks land here after each day's 3 PM CT email.</p>

  <p>Want tonight's picks every afternoon? MadTonight is one free email a day at 3 PM CT.</p>
  <form action="https://buttondown.com/api/emails/embed-subscribe/madtonight" method="post" target="popupwindow">
    <label for="bd-email">Email</label>
    <input type="email" name="email" id="bd-email" placeholder="your@email.com" autocomplete="email" required>
    <input type="hidden" name="embed" value="1">
    <input type="hidden" name="metadata__utm_source" value="weekend-page">
    <input type="hidden" name="metadata__utm_medium" value="site">
    <input type="hidden" name="metadata__utm_campaign" value="this-weekend">
    <button type="submit">Get tonight's picks →</button>
    <p class="small">Free. One email a day at 3 PM CT. Unsubscribe in one click.</p>
    <p class="small">I only use your email to send MadTonight. I never sell or share it. <a href="/privacy/">Privacy policy</a></p>
  </form>
  <p><a href="https://buttondown.com/madtonight/archive">See every past issue →</a></p>
</main>
<footer>
  <p>MadTonight · Madison, Wisconsin · MadTonight, PO Box 260086, Madison, WI 53726</p>
  <p><a href="mailto:hello@madtonight.com">hello@madtonight.com</a> · <a href="/privacy/">Privacy policy</a></p>
</footer>
<script>
// Freshness guard: hide listings whose source issue is more than 8 days old (no network requests).
(function(){
  var cutoff=Date.now()-8*864e5, shown=0;
  document.querySelectorAll("#weekend [data-src-date]").forEach(function(el){
    var d=Date.parse(el.getAttribute("data-src-date")+"T23:59:59-06:00");
    if(!(d>=cutoff)){ el.hidden=true; } else { shown++; }
  });
  document.querySelectorAll("#weekend .day").forEach(function(s){
    var any=Array.prototype.some.call(s.querySelectorAll("[data-src-date]"),function(el){return !el.hidden;});
    var none=s.querySelector(".none");
    if(none){ none.hidden=any; if(!none.hidden) shown++; }
  });
  if(!shown){
    document.getElementById("weekend").hidden=true;
    document.getElementById("wk-empty").hidden=false;
  }
})();
</script>
</body>
</html>
"""


def build(feed, now, local_dir=DEFAULT_LOCAL_DIR):
    all_rss = load_feed(feed)
    issues = [i for i in all_rss if i.pub <= now]
    today_ct = now.astimezone(CT).date()
    same_day_rss = [i for i in all_rss if i.date == today_ct]
    if local_dir:
        if same_day_rss:
            # RSS always wins, even if today's RSS item is timestamped later today.
            for i in same_day_rss:
                if i.pub > now:
                    i.advance = True
                    issues.append(i)
        else:
            local = load_local_issue(local_dir, today_ct)
            if local is not None:
                issues.append(local)
        issues.sort(key=lambda i: i.pub)
    if not issues:
        raise ValueError("feed has no published issues")
    wk = weekend_for(now)
    today = now.date()
    by_date = {i.date: i for i in issues}
    blocks, counts = [], {}
    for d in wk:
        name = DAYFULL[d.weekday()]
        past = d < today
        head = "%s · %s%s" % (name, fmt_md(d), " (past)" if past else "")
        lines = ['    <section class="day%s">' % (" past" if past else ""), "      <h2>%s</h2>" % head]
        n = 0
        if d in by_date:  # rule 1
            iss = by_date[d]
            items, also = tonight_block(iss)
            if items:
                lines.append("      <ul>")
                lines += [li_html(x, iss.date, "        ") for x in items]
                lines.append("      </ul>")
                n += len(items)
            if also:
                lines.append('      <p class="also" data-src-date="%s">%s</p>' % (iss.date.isoformat(), also))
            if not iss.local:  # the individual issue link isn't available before sending
                lines.append('      <p><a href="%s">Full %s issue →</a></p>' % (html.escape(iss.link, quote=True), name))
        else:  # rule 2
            picks = preview_picks(issues, d, now)
            if picks:
                lines.append("      <ul>")
                lines += [li_html(x, iss.date, "        ") for x, iss in picks]
                lines.append("      </ul>")
                n = len(picks)
            else:  # rule 3
                lines.append('      <p class="none">More %s picks land here as they run in the daily email.</p>' % name)
        counts[name] = n
        lines.append("    </section>")
        blocks.append("\n".join(lines))
    last = issues[-1].date
    updated = "Updated %s, %s %d, after the 3 PM CT email." % (DAYFULL[last.weekday()], MONFULL[last.month - 1][:3], last.day)
    if issues[-1].local:
        updated = "Updated %s, %s %d, including the issue for 3 PM CT." % (DAYFULL[last.weekday()], MONFULL[last.month - 1][:3], last.day)
    dateline = "%s, %s – %s, %s" % (DAYFULL[wk[0].weekday()], fmt_md(wk[0]), DAYFULL[wk[2].weekday()], fmt_md(wk[2]))
    page = (PAGE.replace("@@DATELINE@@", dateline).replace("@@UPDATED@@", updated)
            .replace("@@DAYS@@", "\n".join(blocks)))
    for bad in ("{{", "Vitense", "referral_code", "Meyer", "www.madtonight"):
        if bad in page:
            raise ValueError("safety check failed: %r found in output" % bad)
    if 'action="https://buttondown.com/api/emails/embed-subscribe/madtonight"' not in page:
        raise ValueError("form action missing")
    return page, wk, counts


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--feed", help="saved RSS file (default: fetch live feed)")
    ap.add_argument("--now", help="Central Time 'YYYY-MM-DDTHH:MM' to simulate (default: now)")
    local = ap.add_mutually_exclusive_group()
    local.add_argument("--local-dir", default=DEFAULT_LOCAL_DIR,
                       help="directory of YYYY-MM-DD.md issues (default: %(default)s)")
    local.add_argument("--no-local", action="store_const", const=None, dest="local_dir",
                       help="use only the RSS feed")
    ap.add_argument("--out", default=DEFAULT_OUT)
    a = ap.parse_args()
    now = dt.datetime.fromisoformat(a.now).replace(tzinfo=CT) if a.now else dt.datetime.now(CT)
    try:
        page, wk, counts = build(a.feed, now, a.local_dir)
    except Exception as e:  # fail safely: keep the last good page
        print("build failed, leaving %s unchanged: %s" % (a.out, e), file=sys.stderr)
        return 1
    if os.path.exists(a.out) and open(a.out, encoding="utf-8").read() == page:
        print("no change")
        return 0
    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(a.out)))
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(page)
    os.replace(tmp, a.out)
    print("wrote %s | weekend %s – %s | counts %s" % (a.out, wk[0], wk[2], counts))
    return 0


if __name__ == "__main__":
    sys.exit(main())
